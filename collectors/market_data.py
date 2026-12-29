"""Nightly market data: unadjusted day prices, splits/dividends and SEC filings.

Runs from cron at 02:30 Berlin, i.e. 20:30 (or 21:30) New York time of the US
trading day just ended; Massive publishes the free plan's day data from 20:15
ET. Two jobs, each logged to collector_run:

prices  Massive Grouped Daily (adjusted=false, include_otc=true) of the US
        trading day, filtered to the tickers stored in apewisdom_daily for the
        same calendar day (the 16:00 Berlin collection is 10:00 New York time
        of that trading day) plus SPY and IWM, the tickers that were in the
        top 100 on one of the 20 trading days before (top_tickers) and the
        tickers of hype warnings still being checked (hype_warning.py), into
        price_daily (source 'massive'). Share classes are matched across
        spellings (BRK.B, BRK-B) and stored in the ApeWisdom spelling. Splits
        and dividends of the last CA_LOOKBACK_DAYS days (so late announcements
        are caught) for every ticker ever collected go into corporate_action.
        An empty Grouped Daily (weekend, holiday) is status 'skipped', not an
        error.
edgar   SEC EDGAR daily index of the previous days: for every collected
        ticker's CIK that filed a 10-Q/10-K/20-F/40-F (or an amendment), the
        share counts from companyfacts go into edgar_shares with their filing
        date. ticker_cik is refreshed from SEC's ticker list first. One
        collector_run entry per index day handled (these entries mark the day
        as done), none when no index day is due; a day whose index is not
        published yet is tried again by the next run.

Rows are written with plain INSERTs and never updated; a stored key is
skipped. Telegram only for failed or partial jobs; the exit status is non-zero
when a job failed.

    python3 -m collectors.market_data                     # the newest US day (cron)
    python3 -m collectors.market_data --date 2026-12-18   # catch up a missed day by hand
"""

import argparse
import html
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
from collectors.finra import add_trading_days
from collectors.hype_warning import open_warning_tickers, subtract_trading_days
from collectors.market_sources import (
    ALL_TICKERS_SQL,
    DAY_TICKERS_SQL,
    EDGAR_INSERT_SQL,
    PRICE_DAY_STORED_SQL,
    PRICE_INSERT_SQL,
    CORPORATE_ACTION_INSERT_SQL,
    TICKER_CIK_INSERT_SQL,
    TICKER_CIK_SQL,
    TOP_DAYS_AFTER,
    TOP_DAYS_BEFORE,
    TOP_RANK,
    TOP_TICKERS_SQL,
    MassiveClient,
    SecClient,
    corporate_action_rows,
    fetch_column,
    filing_ciks,
    insert_new,
    is_weekday,
    latest_ciks,
    new_ticker_cik_rows,
    parse_day,
    price_rows,
    share_facts,
    ticker_key,
    us_market_day,
    wanted_tickers,
)

SOURCE = "massive"
JOB_PRICES = "prices"
JOB_EDGAR = "edgar"

# A weekday with an empty Grouped Daily is either a holiday or data that is
# late: ask again after 5 and after 10 more minutes before giving up.
EMPTY_RETRY_DELAYS = (300, 600)

# Splits/dividends are asked for this many days back (a stored key is skipped).
CA_LOOKBACK_DAYS = 7

# EDGAR index days looked at (catch-up after missed runs), and how long a
# missing weekday index is waited for before the day counts as without filings.
EDGAR_LOOKBACK_DAYS = 7
EDGAR_INDEX_GRACE_DAYS = 3

EDGAR_DONE_SQL = """SELECT DISTINCT collection_date FROM collector_run
    WHERE job = 'edgar' AND status IN ('ok', 'skipped') AND collection_date >= %s"""


# --------------------------------------------------------------------------
# prices
# --------------------------------------------------------------------------

def top_tickers(cursor, day):
    """The tickers whose price of day is stored although they may not be
    collected that day: those in the top TOP_RANK on a day from TOP_DAYS_AFTER
    trading days before day to TOP_DAYS_BEFORE trading days after it, i.e. day
    lies in the price window of one of their top-100 days (rule in
    market_sources.py). The nightly run has no later collection yet, so for it
    only the days before count; the backfill also gets the days after."""
    first = subtract_trading_days(day, TOP_DAYS_AFTER)
    last = add_trading_days(day, TOP_DAYS_BEFORE)
    return fetch_column(cursor, TOP_TICKERS_SQL, (TOP_RANK, first, last))


def load_price_inputs(day):
    """(tickers collected on day, all tickers ever collected, day already stored,
    tickers of hype warnings still being checked, top-100 tickers of the
    surrounding days)."""
    db = connect_db()
    try:
        cursor = db.cursor()
        collected = fetch_column(cursor, DAY_TICKERS_SQL, (day,))
        everyone = fetch_column(cursor, ALL_TICKERS_SQL)
        cursor.execute(PRICE_DAY_STORED_SQL, (day, SOURCE))
        stored = bool(cursor.fetchall())
        watched = open_warning_tickers(cursor, day)
        top = top_tickers(cursor, day)
        return collected, everyone, stored, watched, top
    finally:
        close_quietly(db)


def write_rows(batches, run):
    """Insert every (sql, rows) batch and the run's collector_run entry in one
    transaction; returns the number of rows inserted (stored keys skipped)."""
    db = connect_db()
    try:
        cursor = db.cursor()
        inserted = 0
        for sql, rows in batches:
            inserted += insert_new(cursor, sql, rows)[0]
        insert_run(cursor, {**run, "rows_written": inserted})
        db.commit()
        return inserted
    except BaseException:
        rollback_quietly(db)
        raise
    finally:
        close_quietly(db)


def fetch_grouped(client, day, sleep):
    """Grouped Daily of day; on a weekday an empty answer is asked again."""
    results = client.grouped_daily(day)
    if results or not is_weekday(day):
        return results
    for delay in EMPTY_RETRY_DELAYS:
        log(f"Grouped Daily for {day} is empty; asking again in {delay}s")
        sleep(delay)
        results = client.grouped_daily(day)
        if results:
            break
    return results


def collect_prices(day, reconstructed, client, sleep):
    """Run the prices job; returns (status, log line, notes)."""
    run = {"job": JOB_PRICES, "collection_date": day, "start_utc": utc_now()}
    collected, everyone, stored, watched, top = retry(
        lambda: load_price_inputs(day), DB_RETRY_DELAYS, is_transient_db_error,
        "Database read", sleep)
    if stored:
        record_run({**run, "end_utc": utc_now(), "status": "skipped",
                    "remark": "day already stored"})
        return "skipped", f"Prices for {day} are already stored; nothing to do.", None

    results = fetch_grouped(client(), day, sleep)
    if not results:
        note = "no prices: not a trading day (weekend/holiday)"
        record_run({**run, "end_utc": utc_now(), "status": "skipped", "remark": note})
        return "skipped", f"No trading on {day} (Grouped Daily is empty).", note

    fetched = utc_now()
    # Tickers of open hype warnings and of the recent top 100 get their price
    # from the same Grouped Daily download even on days they were not
    # collected (no extra call).
    wanted = wanted_tickers(list(collected) + list(watched) + list(top))
    prices, missing = price_rows(results, wanted, day, SOURCE, fetched, reconstructed)
    status, notes = "ok", [f"{len(prices)} of {len(wanted)} tickers with a price"]
    if watched:
        notes.append(f"{len(watched)} tickers of open hype warnings")
    collected_keys = {ticker_key(t) for t in collected}
    earlier_top = [t for t in top if ticker_key(t) not in collected_keys]
    if earlier_top:
        notes.append(f"{len(earlier_top)} tickers of the recent top 100 not collected today")
    if not collected:
        status = "skipped"
        notes.append(f"no ApeWisdom tickers for {day}, benchmarks, "
                     "recent top 100 and open checks only")
    elif not prices:
        status = "partial"
        notes.append("no collected ticker found in Grouped Daily")

    actions = []
    try:
        first = day - timedelta(days=CA_LOOKBACK_DAYS)
        splits = client().splits(first, day)
        dividends = client().dividends(first, day)
        actions = corporate_action_rows(splits, dividends, wanted_tickers(everyone),
                                        SOURCE, fetched, reconstructed)
        notes.append(f"{len(actions)} corporate actions {first}..{day}")
    except Exception as exc:
        traceback.print_exc()
        status = "partial"
        notes.append(f"splits/dividends failed: {short_reason(exc)}")

    run.update(status=status, end_utc=utc_now(), api_count=len(results),
               remark="; ".join(notes))
    count = retry(lambda: write_rows([(PRICE_INSERT_SQL, prices),
                                      (CORPORATE_ACTION_INSERT_SQL, actions)], run),
                  DB_RETRY_DELAYS, is_transient_db_error, "Database write", sleep)
    if missing:
        log(f"No price on {day} for {len(missing)} tickers: {', '.join(missing[:30])}"
            f"{', ...' if len(missing) > 30 else ''}")
    message = (f"{count} rows stored for {day}: {len(prices)} prices of {len(wanted)} "
               f"tickers, {len(actions)} splits/dividends (status {status}).")
    return status, message, run["remark"]


# --------------------------------------------------------------------------
# edgar
# --------------------------------------------------------------------------

def load_edgar_inputs(first_day):
    db = connect_db()
    try:
        cursor = db.cursor()
        everyone = fetch_column(cursor, ALL_TICKERS_SQL)
        cursor.execute(TICKER_CIK_SQL)
        mapping = [tuple(row) for row in cursor.fetchall()]
        done = set(fetch_column(cursor, EDGAR_DONE_SQL, (first_day,)))
        return everyone, mapping, done
    finally:
        close_quietly(db)


def insert_rows(sql, rows):
    """Insert rows in their own transaction (stored keys skipped)."""
    db = connect_db()
    try:
        cursor = db.cursor()
        inserted = insert_new(cursor, sql, rows)[0]
        db.commit()
        return inserted
    except BaseException:
        rollback_quietly(db)
        raise
    finally:
        close_quietly(db)


def refresh_ticker_cik(sec, tickers, mapping, day, sleep):
    """Add new or changed ticker -> CIK mappings; returns all mapping rows."""
    rows = new_ticker_cik_rows(sec.ticker_ciks(), tickers, mapping, day)
    if rows:
        retry(lambda: insert_rows(TICKER_CIK_INSERT_SQL, rows), DB_RETRY_DELAYS,
              is_transient_db_error, "Database write", sleep)
        log(f"ticker_cik: {len(rows)} new mappings")
    return mapping + rows


def collected_ciks(tickers, mapping):
    """The CIKs of the collected tickers (latest mapping)."""
    current = latest_ciks(mapping)
    return {current[ticker_key(t)] for t in tickers if ticker_key(t) in current}


def edgar_days(ref_day, done):
    """Index days to handle, oldest first: the weekdays of the last
    EDGAR_LOOKBACK_DAYS days before ref_day that are not done yet."""
    days = [ref_day - timedelta(days=n) for n in range(EDGAR_LOOKBACK_DAYS, 0, -1)]
    return [d for d in days if is_weekday(d) and d not in done]


def fetch_facts(sec, ciks, fetched):
    """(edgar_shares rows, CIKs that failed) for the CIKs' companyfacts."""
    rows, failed = [], []
    for cik in ciks:
        try:
            facts = sec.companyfacts(cik)
        except Exception as exc:
            log(f"companyfacts for CIK {cik} failed: {short_reason(exc)}")
            failed.append(cik)
            continue
        if facts is None:
            continue
        rows.extend((cik, *fact, fetched) for fact in share_facts(facts))
    return rows, failed


def edgar_index_day(sec, index_day, ref_day, ciks, sleep):
    """Handle one EDGAR index day; returns its status, or None when the index
    is not published yet (no run entry, tried again next time)."""
    run = {"job": JOB_EDGAR, "collection_date": index_day, "start_utc": utc_now()}
    # An exception while an index day is handled is logged here with that
    # index day as collection_date; one before any index day (inputs, ticker_cik) is
    # logged by run_job with ref_day.
    step = "index"
    try:
        index = sec.daily_index(index_day)
        if index is None:
            if (ref_day - index_day).days <= EDGAR_INDEX_GRACE_DAYS:
                log(f"EDGAR index for {index_day} not published yet; tried again next run")
                return None
            record_run({**run, "end_utc": utc_now(), "status": "skipped",
                        "remark": "no EDGAR index (holiday)"})
            return "skipped"
        step = "facts"
        filers = filing_ciks(index, ciks)
        rows, failed = fetch_facts(sec, filers, utc_now())
        status = "partial" if failed else "ok"
        notes = [f"{len(filers)} collected CIKs with 10-Q/10-K/20-F/40-F"]
        if failed:
            notes.append("companyfacts failed: " + ", ".join(map(str, failed[:20])))
        done = {**run, "status": status, "end_utc": utc_now(), "api_count": len(index),
                "pages_ok": len(filers), "remark": "; ".join(notes)}
        count = retry(lambda: write_rows([(EDGAR_INSERT_SQL, rows)], done), DB_RETRY_DELAYS,
                      is_transient_db_error, "Database write", sleep)
    except Exception as exc:
        traceback.print_exc()
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": f"{step}: {short_reason(exc)}"})
        return "failed"
    log(f"EDGAR {index_day}: {len(filers)} filers of interest, {count} new share facts"
        f"{f', {len(failed)} failed' if failed else ''}.")
    return status


def collect_edgar(ref_day, sleep):
    """Run the edgar job; returns (status, log line, notes)."""
    first = ref_day - timedelta(days=EDGAR_LOOKBACK_DAYS)
    everyone, mapping, done = retry(lambda: load_edgar_inputs(first), DB_RETRY_DELAYS,
                                    is_transient_db_error, "Database read", sleep)
    days = edgar_days(ref_day, done)
    if not days:
        return "skipped", "EDGAR: every index day is handled already.", None
    sec = SecClient(sleep=sleep)
    mapping = refresh_ticker_cik(sec, everyone, mapping, ref_day, sleep)
    ciks = collected_ciks(everyone, mapping)
    results = {d: edgar_index_day(sec, d, ref_day, ciks, sleep) for d in days}
    bad = {d: s for d, s in results.items() if s in ("failed", "partial")}
    status = "failed" if "failed" in bad.values() else "partial" if bad else "ok"
    summary = ", ".join(f"{d}: {s or 'not published yet'}" for d, s in results.items())
    return status, f"EDGAR index days handled ({summary}).", (
        "; ".join(f"{d}: {s}" for d, s in bad.items()) or None)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def run_job(job, day, label, func, sleep):
    """Run one job; failures and partial runs are reported via Telegram, an
    exception is also logged to collector_run with collection_date day. Returns False if
    the job failed."""
    start = utc_now()
    try:
        status, message, notes = func()
    except Exception as exc:
        traceback.print_exc()
        log(f"{label} failed.")
        send_telegram_msg(f"{label} failed!\nReason: {html.escape(short_reason(exc))}",
                          sleep)
        record_run({"job": job, "collection_date": day, "start_utc": start, "end_utc": utc_now(),
                    "status": "failed", "remark": short_reason(exc)})
        return False
    log(message)
    if status == "failed":
        send_telegram_msg(f"{label} failed!\n{html.escape(notes or '')}", sleep)
        return False
    if status == "partial":
        send_telegram_msg(f"{label} incomplete.\n{html.escape(notes or '')}", sleep)
    return True


def main(argv=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=parse_day,
                        help="US trading day YYYY-MM-DD (default: the newest one available)")
    args = parser.parse_args(argv)

    load_dotenv()
    auto_day = us_market_day()
    day = args.date or auto_day
    # Fetched later than the evening of the trading day: marked as reconstructed.
    reconstructed = int(day != auto_day)
    clients = []

    def client():
        if not clients:
            clients.append(MassiveClient(sleep=sleep))
        return clients[0]

    ok = run_job(JOB_PRICES, day, f"Prices {day}",
                 lambda: collect_prices(day, reconstructed, client, sleep), sleep)
    ok = run_job(JOB_EDGAR, day, f"EDGAR {day}", lambda: collect_edgar(day, sleep),
                 sleep) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
