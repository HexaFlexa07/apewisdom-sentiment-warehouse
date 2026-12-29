"""One-time reconstruction of the past market cap (run by hand, after
backfill_prices.py).

The result is COMPUTED, not observed, and goes only into mcap_reconstructed
(method 'round2_edgar_v1'); the live tables are never written.

1. EDGAR: ticker_cik is refreshed from SEC's ticker list, then the XBRL
   companyfacts of every collected ticker's CIK go into edgar_shares (share
   counts with their filing date). CIKs that already have rows (the nightly
   job stores a company's whole history) are not fetched again, so the step
   resumes where it stopped.
2. Market cap per (Date, Ticker) of price_daily = point-in-time share count
   x unadjusted close, following the round-2 method without its yfinance part:
   - share count: dei:EntityCommonStockSharesOutstanding (cover page); only
     for issuers without any such fact us-gaap:CommonStockSharesOutstanding.
     Counts of several share classes in one filing are summed.
   - a count is known from the day after it was filed (strictly
     point-in-time); on each day the known count with the latest as-of date
     is used, if it is at most STALE_DAYS old, and carried across the splits
     between its as-of date and the day (corporate_action).
   - split basis: a count that lies more than 2x from the median of its +-3
     neighbours and is brought within 1.5x by the factor of a split within 90
     days is corrected (split_corrected = 1). The neighbours include LATER
     share counts (never prices): the one known departure from a strictly
     point-in-time view. Isolated outliers (> 40% from both neighbours) are
     dropped.
   - results below $1M are taken as measurement errors and not stored.
   - foreign filers (replaces round 2's Yahoo check): a CIK with any share
     count from a 20-F or 40-F (or amendment) is skipped, because the basis
     of its count is unknown (ADRs: EDGAR counts ordinary shares, not ADS).
     The rule depends only on the EDGAR facts, not on other tables or on
     when the script runs.

Idempotent: existing (Date, Ticker, method) rows are skipped, so running it
again later only adds the days and tickers new in price_daily.

    python3 -m backfill.backfill_mcap
    python3 -m backfill.backfill_mcap --from 2025-11-11 --to 2026-12-21
"""

import argparse
import html
import math
import statistics
import sys
import time
import traceback
from datetime import timedelta

from dotenv import load_dotenv

from collectors.collector_common import (
    DB_RETRY_DELAYS,
    close_quietly,
    connect_db,
    insert_run,
    is_transient_db_error,
    log,
    record_run,
    retry,
    rollback_quietly,
    send_telegram_msg,
    short_reason,
    utc_now,
)
from collectors.market_sources import (
    ALL_TICKERS_SQL,
    DEI_SHARES,
    EDGAR_INSERT_SQL,
    TICKER_CIK_INSERT_SQL,
    TICKER_CIK_SQL,
    SecClient,
    fetch_column,
    insert_new,
    latest_ciks,
    new_ticker_cik_rows,
    parse_day,
    share_facts,
    ticker_key,
    to_decimal,
    us_market_day,
)

JOB = "backfill_mcap"
METHOD = "round2_edgar_v1"
FIRST_DAY = "2025-11-11"

STALE_DAYS = 400                  # share counts older than this are not used
MIN_MCAP = 1_000_000              # below: measurement error
BASIS_OFF = math.log(2)           # a count this far from its neighbours ...
BASIS_FIXED = math.log(1.5)       # ... is corrected if a split factor brings it this close
BASIS_SPLIT_WINDOW = 90           # days between the count's as-of date and the split
OUTLIER = 0.4                     # log distance to both neighbours: isolated outlier
NEIGHBOURS = 3
FOREIGN_FORMS = ("20-F", "40-F", "20-F/A", "40-F/A")   # share basis unknown: skipped

EDGAR_CIKS_SQL = "SELECT DISTINCT cik FROM edgar_shares"
EDGAR_ROWS_SQL = "SELECT cik, accn, concept, period_end, shares, filed FROM edgar_shares"
CLOSES_SQL = """SELECT Date, Ticker, close_ FROM price_daily
    WHERE Date >= %s AND Date <= %s AND close_ IS NOT NULL ORDER BY Date, source"""
MAX_PRICE_DAY_SQL = "SELECT MAX(Date) FROM price_daily"
SPLITS_SQL = """SELECT Ticker, effective_date, split_from, split_to FROM corporate_action
    WHERE kind = 'split' ORDER BY effective_date, source"""
FOREIGN_CIKS_SQL = ("SELECT DISTINCT cik FROM edgar_shares WHERE form IN ("
                    + ", ".join(f"'{form}'" for form in FOREIGN_FORMS) + ")")
EXISTING_SQL = """SELECT Date, Ticker FROM mcap_reconstructed
    WHERE method = %s AND Date >= %s AND Date <= %s"""
INSERT_SQL = """INSERT INTO mcap_reconstructed
    (Date, Ticker, method, shares, shares_source, shares_known_from, split_corrected,
     close_price, market_cap, created_utc)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""


# --------------------------------------------------------------------------
# Method (pure functions)
# --------------------------------------------------------------------------

def share_records(edgar_rows):
    """Share-count records of one CIK from edgar_shares rows
    (accn, concept, period_end, shares, filed): the cover-page concept if
    the issuer has any, else the balance-sheet one. One record per (as-of,
    filing day) (of several filings that day the last accession number wins).
    Returns [{'asof', 'known', 'val'}]."""
    rows = [r for r in edgar_rows if r[3] and r[3] > 0]
    if any(r[1] == DEI_SHARES for r in rows):
        rows = [r for r in rows if r[1] == DEI_SHARES]
    best = {}
    for accn, _, asof, val, filed in rows:
        key = (asof, filed)
        if key not in best or accn > best[key][0]:
            best[key] = (accn, val)
    return [{"asof": asof, "known": filed, "val": val} for (asof, filed), (_, val) in best.items()]


def splits_after(splits, day):
    """Product of the split ratios (new/old shares) of the splits after day."""
    factor = 1.0
    for when, ratio in splits:
        if when > day:
            factor *= ratio
    return factor


def to_today(records, splits):
    """The records in today's share basis (all splits applied), with the
    round-2 split-basis correction. Returns records sorted by as-of date with
    'lv' (log of the count in today's basis) and 'fixed'; isolated outliers
    are dropped."""
    recs = sorted(records, key=lambda r: (r["asof"], r["known"]))
    lv = [math.log(r["val"]) + math.log(splits_after(splits, r["asof"])) for r in recs]
    fixed = [False] * len(recs)
    for i, rec in enumerate(recs):
        nb = lv[max(i - NEIGHBOURS, 0):i] + lv[i + 1:i + 1 + NEIGHBOURS]
        if len(nb) < 2:
            continue
        med = statistics.median(nb)
        if abs(lv[i] - med) <= BASIS_OFF:
            continue
        best = lv[i]
        for when, ratio in splits:
            if abs((rec["asof"] - when).days) <= BASIS_SPLIT_WINDOW:
                for cand in (lv[i] + math.log(ratio), lv[i] - math.log(ratio)):
                    if abs(cand - med) < BASIS_FIXED and abs(cand - med) < abs(best - med):
                        best = cand
        if best != lv[i]:
            lv[i], fixed[i] = best, True
    keep = [True] * len(recs)
    if len(recs) >= 3:
        for i in range(1, len(recs) - 1):
            if abs(lv[i] - lv[i - 1]) > OUTLIER and abs(lv[i] - lv[i + 1]) > OUTLIER:
                keep[i] = False
    return [{**rec, "lv": lv[i], "fixed": fixed[i]} for i, rec in enumerate(recs) if keep[i]]


def pit_counts(records, days):
    """{day: record} with the share count known on each day: among records
    filed strictly before the day, the one with the latest as-of date (of
    equal as-of dates the later published); None-free, stale ones left out."""
    recs = sorted(records, key=lambda r: (r["known"], r["asof"]))
    out, best, k = {}, None, 0
    for day in sorted(days):
        while k < len(recs) and recs[k]["known"] < day:
            if best is None or recs[k]["asof"] >= best["asof"]:
                best = recs[k]
            k += 1
        if best is not None and (day - best["asof"]).days <= STALE_DAYS:
            out[day] = best
    return out


def reconstruct(ticker, closes, records, splits, created):
    """mcap_reconstructed rows of one ticker: closes {day: unadjusted close},
    records from share_records(), splits [(day, ratio)]."""
    today = to_today(records, splits)
    rows = []
    for day, rec in sorted(pit_counts(today, closes).items()):
        shares = math.exp(rec["lv"]) / splits_after(splits, day)
        mcap = shares * closes[day]
        if mcap < MIN_MCAP:
            continue
        rows.append((day, ticker, METHOD, int(round(shares)), "edgar",
                     rec["known"] + timedelta(days=1), int(rec["fixed"]),
                     to_decimal(closes[day], 6), to_decimal(mcap, 2), created))
    return rows


# --------------------------------------------------------------------------
# Database and EDGAR
# --------------------------------------------------------------------------

def db_call(func, sleep, label="Database"):
    def once():
        db = connect_db()
        try:
            result = func(db.cursor())
            db.commit()
            return result
        except BaseException:
            rollback_quietly(db)
            raise
        finally:
            close_quietly(db)
    return retry(once, DB_RETRY_DELAYS, is_transient_db_error, label, sleep)


def rows_of(cursor, sql, params=()):
    cursor.execute(sql, params)
    return [tuple(r) for r in cursor.fetchall()]


def fetch_edgar(sec, sleep, day):
    """Step 1; returns (CIKs fetched, facts inserted, CIKs failed)."""
    everyone = db_call(lambda c: fetch_column(c, ALL_TICKERS_SQL), sleep)
    mapping = db_call(lambda c: rows_of(c, TICKER_CIK_SQL), sleep)
    new = new_ticker_cik_rows(sec.ticker_ciks(), everyone, mapping, day)
    if new:
        db_call(lambda c: insert_new(c, TICKER_CIK_INSERT_SQL, new), sleep)
    current = latest_ciks(mapping + new)
    ciks = sorted({current[ticker_key(t)] for t in everyone if ticker_key(t) in current})
    have = set(db_call(lambda c: fetch_column(c, EDGAR_CIKS_SQL), sleep))
    todo = [cik for cik in ciks if cik not in have]
    log(f"EDGAR: {len(ciks)} CIKs of collected tickers, {len(todo)} to fetch")
    inserted, failed = 0, []
    for n, cik in enumerate(todo, 1):
        try:
            facts = sec.companyfacts(cik)
        except Exception as exc:
            log(f"companyfacts for CIK {cik} failed: {short_reason(exc)}")
            failed.append(cik)
            continue
        if facts is not None:
            fetched = utc_now()
            rows = [(cik, *fact, fetched) for fact in share_facts(facts)]
            inserted += db_call(lambda c: insert_new(c, EDGAR_INSERT_SQL, rows)[0], sleep)
        if n % 50 == 0 or n == len(todo):
            log(f"EDGAR [{n}/{len(todo)}] {inserted} share facts stored")
    return len(todo), inserted, failed


def load_inputs(cursor, first, last):
    closes = {}
    for day, ticker, close in rows_of(cursor, CLOSES_SQL, (first, last)):
        closes.setdefault(ticker, {}).setdefault(day, float(close))
    splits = {}
    seen = set()
    for ticker, when, split_from, split_to in rows_of(cursor, SPLITS_SQL):
        key = (ticker_key(ticker), when)
        if split_from and split_to and key not in seen:
            seen.add(key)
            splits.setdefault(key[0], []).append((when, float(split_to) / float(split_from)))
    edgar = {}
    for cik, accn, concept, period_end, shares, filed in rows_of(cursor, EDGAR_ROWS_SQL):
        edgar.setdefault(cik, []).append((accn, concept, period_end, shares, filed))
    mapping = rows_of(cursor, TICKER_CIK_SQL)
    foreign = set(fetch_column(cursor, FOREIGN_CIKS_SQL))
    existing = {(d, ticker_key(t)) for d, t in rows_of(cursor, EXISTING_SQL, (METHOD, first, last))}
    return closes, splits, edgar, mapping, foreign, existing


def compute(first, last, sleep):
    """Step 2; returns (rows inserted, tickers with rows, tickers discarded, notes)."""
    closes, splits, edgar, mapping, foreign, existing = db_call(
        lambda c: load_inputs(c, first, last), sleep)
    created = utc_now()
    inserted = with_rows = 0
    discarded, pending = [], []
    mapping_by_key = {}
    for row in mapping:
        mapping_by_key.setdefault(ticker_key(row[0]), []).append(row)
    for n, (ticker, prices) in enumerate(sorted(closes.items()), 1):
        key = ticker_key(ticker)
        own_mapping = mapping_by_key.get(key, [])
        by_cik = {}
        for day in prices:
            cik = latest_ciks(own_mapping, day).get(key)
            if cik is not None:
                by_cik.setdefault(cik, {})[day] = prices[day]
        rows = []
        for cik, part in by_cik.items():
            if cik in foreign:
                discarded.append(f"{ticker}: 20-F/40-F (CIK {cik})")
                continue
            records = share_records(edgar.get(cik, []))
            if records:
                rows += reconstruct(ticker, part, records, splits.get(key, []), created)
        rows = [r for r in rows if (r[0], key) not in existing]
        if rows:
            with_rows += 1
            pending += rows
        if len(pending) >= 2000 or n == len(closes):
            batch = pending
            inserted += db_call(lambda c: insert_new(c, INSERT_SQL, batch)[0], sleep)
            pending = []
            log(f"[{n}/{len(closes)}] tickers done, {inserted} rows stored")
    if pending:
        inserted += db_call(lambda c: insert_new(c, INSERT_SQL, pending)[0], sleep)
    return inserted, with_rows, discarded


def main(argv=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="first", type=parse_day, default=parse_day(FIRST_DAY),
                        help=f"first day YYYY-MM-DD (default {FIRST_DAY})")
    parser.add_argument("--to", dest="last", type=parse_day,
                        help="last day YYYY-MM-DD (default: the newest day in price_daily)")
    args = parser.parse_args(argv)
    load_dotenv()
    run = {"job": JOB, "collection_date": args.last or us_market_day(), "start_utc": utc_now()}
    try:
        last = args.last or db_call(lambda c: fetch_column(c, MAX_PRICE_DAY_SQL), sleep)[0]
        if last is None:
            raise ValueError("price_daily is empty: run python3 -m backfill.backfill_prices first")
        run["collection_date"] = last
        fetched, facts, failed = fetch_edgar(SecClient(sleep=sleep), sleep, us_market_day())
        notes = [f"EDGAR: {fetched} CIKs fetched, {facts} facts"]
        if failed:
            notes.append(f"{len(failed)} CIKs failed: "
                         + ", ".join(map(str, failed[:15])))
        inserted, tickers, discarded = compute(args.first, last, sleep)
    except (Exception, KeyboardInterrupt) as exc:
        traceback.print_exc()
        log("Market cap backfill stopped; run it again to resume.")
        if not isinstance(exc, KeyboardInterrupt):
            send_telegram_msg(f"Market cap backfill failed!\n"
                              f"Reason: {html.escape(short_reason(exc))}", sleep)
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": short_reason(exc)})
        return 1
    notes.append(f"{args.first}..{last}: {inserted} rows for {tickers} tickers ({METHOD})")
    if discarded:
        notes.append(f"{len(discarded)} tickers discarded: " + ", ".join(discarded[:10]))
        for line in discarded:
            log(f"discarded {line}")
    status = "partial" if failed else "ok"
    db_call(lambda c: insert_run(c, {**run, "end_utc": utc_now(), "status": status,
                                     "rows_written": inserted, "remark": "; ".join(notes)}), sleep)
    log("Market cap backfill done. " + "; ".join(notes))
    if failed:
        send_telegram_msg("Market cap backfill incomplete.\n" + html.escape("; ".join(notes)), sleep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
