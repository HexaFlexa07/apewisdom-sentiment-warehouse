"""Nightly share count / market cap snapshot from Massive's Ticker Overview.

Runs from cron at 02:40 Berlin, after market_data.py. Massive answers one
ticker per call at 5 calls per minute, so not every ticker is asked every
night. The tickers of the newest collection day (apewisdom_daily) are asked

- daily when ANY of these holds:
  - its last known market cap is below DAILY_MCAP_LIMIT ($10B),
  - it is volatile: over the last VOL_WINDOW trading days in price_daily the
    annualized close-to-close volatility is above VOL_LIMIT (60%), or one day
    moved by BIG_MOVE (10%) or more (closes are corrected for splits),
  - it was listed less than NEW_LISTING_DAYS ago (Ticker Overview list_date:
    recent IPOs have too little price history for the volatility test),
  - no share count is stored for it yet (never asked, or Massive gave none
    although it is a company share; ETFs/funds and tickers Massive does not
    know never get one and fall to the slower class),
- otherwise every OTHER_INTERVAL_DAYS days (3).

Each night's queue starts with the never-asked tickers (collection rank
order); every other due ticker follows by how overdue it is: days since its
last fetch divided by its class interval (1 for the daily class,
OTHER_INTERVAL_DAYS for the others), highest first, on a tie the daily class
first. So a calm large cap two intervals behind outranks a daily ticker asked
yesterday, and no class starves the other. All Massive calls go through the
shared pacing (5/min across processes), and the run stops before RUN_END
(06:30 Berlin; at most MAX_RUN_HOURS for a manual run); tickers not reached
carry over to the next night. On days with many tickers the daily class may
therefore only be refreshed every 2nd day. One row per ticker and day goes into
shares_snapshot (plain INSERT, never updated); Date is the US date of the
fetch, matching that evening's price_daily row. A ticker without shares
(ETF) is stored with empty values and is not an error.

The run is logged to collector_run (job 'shares'). Telegram only when the run
failed, or was partial: tickers failed, a never-asked ticker was not reached
before the deadline, or a ticker not reached has gone unfetched for more than
STALE_FACTOR (2) times its class interval (daily: more than 2 days, others:
more than 6). Any other carry-over to the next night is normal (status ok,
the count is in the remark).
"""

import argparse
import html
import math
import statistics
import sys
import time
import traceback
from datetime import date, datetime, time as dtime, timedelta, timezone

from dotenv import load_dotenv

from collectors.collector_common import (
    DB_RETRY_DELAYS,
    TICKER_MAX,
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
    BERLIN,
    DeadlineReached,
    MassiveClient,
    MassivePacer,
    fetch_column,
    insert_new,
    parse_day,
    ticker_key,
    to_decimal,
    to_int,
    us_market_day,
)

# ---- rotation thresholds -------------------------------------------------
DAILY_MCAP_LIMIT = 10_000_000_000   # $: below this market cap, asked daily
VOL_WINDOW = 20                     # trading days of price_daily for the volatility test
VOL_LIMIT = 0.60                    # annualized realized volatility above this: daily
BIG_MOVE = 0.10                     # any day-to-day close move of 10% or more: daily
VOL_MIN_RETURNS = 5                 # fewer day returns: no volatility estimate
TRADING_DAYS_PER_YEAR = 252
NEW_LISTING_DAYS = 365              # listed less than 12 months ago: daily
OTHER_INTERVAL_DAYS = 3             # all other tickers: every 3rd day
STALE_FACTOR = 2                    # unreached and unfetched for more intervals than this: alert
# ---- run-time bound ------------------------------------------------------
RUN_END = dtime(6, 30)              # Berlin: the nightly run ends before this
MAX_RUN_HOURS = 4                   # cap for a manual run started at another time
FLUSH_EVERY = 20                    # snapshot rows per database transaction
MAX_FAILURES_IN_A_ROW = 5           # then Massive is taken to be down: stop

JOB = "shares"
SOURCE = "massive"

# Massive ticker types of company shares: only these are expected to have a
# share count (ETF, ETN, FUND, WARRANT, ... are not).
COMPANY_TYPES = frozenset({"CS", "ADRC", "ADRP", "ADRR", "OS", "GDR", "NYRS", "PFD"})

LAST_DAY_SQL = "SELECT MAX(Date) FROM apewisdom_daily WHERE Date <= %s"
DAY_TICKERS_SQL = "SELECT Ticker FROM apewisdom_daily WHERE Date = %s ORDER BY `Rank`, Ticker"
LAST_FETCH_SQL = """SELECT s.Ticker, s.Date, s.ticker_type FROM shares_snapshot s
    JOIN (SELECT Ticker, MAX(Date) AS d FROM shares_snapshot WHERE source = 'massive'
          GROUP BY Ticker) m ON s.Ticker = m.Ticker AND s.Date = m.d
    WHERE s.source = 'massive'"""
LAST_MCAP_SQL = """SELECT s.Ticker, s.market_cap FROM shares_snapshot s
    JOIN (SELECT Ticker, MAX(Date) AS d FROM shares_snapshot
          WHERE source = 'massive' AND market_cap IS NOT NULL GROUP BY Ticker) m
      ON s.Ticker = m.Ticker AND s.Date = m.d
    WHERE s.source = 'massive'"""
LIST_DATE_SQL = """SELECT Ticker, MAX(list_date) FROM shares_snapshot
    WHERE source = 'massive' AND list_date IS NOT NULL GROUP BY Ticker"""
HAS_SHARES_SQL = """SELECT DISTINCT Ticker FROM shares_snapshot
    WHERE source = 'massive' AND shares IS NOT NULL"""
CALENDAR_SQL = """SELECT DISTINCT Date FROM price_daily WHERE Date <= %s
    ORDER BY Date DESC LIMIT %s"""
CLOSES_SQL = """SELECT Date, Ticker, close_ FROM price_daily
    WHERE Date >= %s AND Date <= %s AND close_ IS NOT NULL ORDER BY Date, source"""
SPLITS_SQL = """SELECT Ticker, effective_date, split_from, split_to FROM corporate_action
    WHERE kind = 'split' AND effective_date > %s AND effective_date <= %s"""
INSERT_SQL = """INSERT INTO shares_snapshot
    (Date, Ticker, source, shares, shares_weighted, market_cap, list_date, ticker_type,
     fetched_utc, reconstructed)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""


# --------------------------------------------------------------------------
# Rotation
# --------------------------------------------------------------------------

def volatility_flags(calendar, closes, splits):
    """{ticker_key: (annualized volatility or None, largest absolute day move)}.

    calendar: the last trading days, ascending; closes: {(day, key): close};
    splits: {key: [(day, ratio new/old)]}. Only pairs of consecutive trading
    days with both closes count; a split between them is taken out of the move.
    """
    out = {}
    keys = {key for (_, key) in closes}
    for key in keys:
        moves = []
        for prev, cur in zip(calendar, calendar[1:]):
            a, b = closes.get((prev, key)), closes.get((cur, key))
            if not a or not b or a <= 0 or b <= 0:
                continue
            ratio = 1.0
            for when, r in splits.get(key, ()):
                if prev < when <= cur:
                    ratio *= r
            moves.append(math.log(b * ratio / a))
        if not moves:
            continue
        vol = (statistics.stdev(moves) * math.sqrt(TRADING_DAYS_PER_YEAR)
               if len(moves) >= VOL_MIN_RETURNS else None)
        out[key] = (vol, max(abs(math.exp(m) - 1) for m in moves))
    return out


def daily_reasons(state, vol, day):
    """Why the ticker belongs to the daily class (empty list: it does not).

    state: {'last_fetch', 'ticker_type', 'market_cap', 'list_date', 'has_shares'}."""
    reasons = []
    if state.get("market_cap") is not None and state["market_cap"] < DAILY_MCAP_LIMIT:
        reasons.append("mcap")
    if vol is not None:
        volatility, biggest = vol
        if volatility is not None and volatility > VOL_LIMIT:
            reasons.append("volatile")
        if biggest >= BIG_MOVE:
            reasons.append("big_move")
    if state.get("list_date") is not None and (day - state["list_date"]).days < NEW_LISTING_DAYS:
        reasons.append("new_listing")
    if not state.get("has_shares") and (state.get("last_fetch") is None
                                        or state.get("ticker_type") in COMPANY_TYPES):
        reasons.append("no_shares")
    return reasons


def plan_queue(tickers, states, vols, day):
    """(queue, counts): the tickers due today in priority order.

    Priority 0: never asked (collection rank order), always first; 1: due
    daily class; 2: the rest, due when last asked OTHER_INTERVAL_DAYS or more
    days ago. Classes 1 and 2 are ordered together by days since the last
    fetch / class interval, highest first, ties daily class first. Tickers
    asked today are not due. Returns [(ticker, priority, stale)], stale when
    unfetched for more than STALE_FACTOR class intervals, and the number of
    due tickers per priority.
    """
    entries, seen = [], set()
    for rank, ticker in enumerate(tickers):
        key = ticker_key(ticker)
        if key in seen or len(ticker) > TICKER_MAX:
            continue
        seen.add(key)
        state = states.get(key, {})
        last = state.get("last_fetch")
        if last is None:
            entries.append(((0, 0, 0, rank), ticker, 0, False))
            continue
        days = (day - last).days
        if days <= 0:
            continue
        if daily_reasons(state, vols.get(key), day):
            prio, interval = 1, 1
        elif days >= OTHER_INTERVAL_DAYS:
            prio, interval = 2, OTHER_INTERVAL_DAYS
        else:
            continue
        entries.append(((1, -days / interval, prio, rank), ticker, prio,
                        days > STALE_FACTOR * interval))
    entries.sort(key=lambda e: e[0])
    counts = {p: sum(1 for e in entries if e[2] == p) for p in (0, 1, 2)}
    return [entry[1:] for entry in entries], counts


def run_deadline(start_utc):
    """The run's end (UTC, aware): the next RUN_END in Berlin, at most
    MAX_RUN_HOURS after the start."""
    local = start_utc.astimezone(BERLIN)
    end = datetime.combine(local.date(), RUN_END, tzinfo=BERLIN)
    if end <= local:
        end = datetime.combine(local.date() + timedelta(days=1), RUN_END, tzinfo=BERLIN)
    return min(end.astimezone(timezone.utc), start_utc + timedelta(hours=MAX_RUN_HOURS))


def snapshot_row(day, ticker, overview, fetched_utc):
    """The shares_snapshot row of a Ticker Overview result (None: unknown ticker)."""
    o = overview or {}
    list_date = o.get("list_date")
    try:
        list_date = parse_day(list_date[:10]) if isinstance(list_date, str) else None
    except ValueError:
        list_date = None
    ticker_type = o.get("type")
    ticker_type = ticker_type[:10] if isinstance(ticker_type, str) else None
    return (day, ticker, SOURCE, to_int(o.get("share_class_shares_outstanding")),
            to_int(o.get("weighted_shares_outstanding")), to_decimal(o.get("market_cap"), 2),
            list_date, ticker_type, fetched_utc, 0)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def load_inputs(day):
    """(tickers of the newest collection day <= day, per-ticker states, vol flags,
    collection day)."""
    db = connect_db()
    try:
        cursor = db.cursor()
        collection_day = fetch_column(cursor, LAST_DAY_SQL, (day,))[0]
        tickers = fetch_column(cursor, DAY_TICKERS_SQL, (collection_day,)) if collection_day else []
        states = {}

        def state(ticker):
            return states.setdefault(ticker_key(ticker), {})

        cursor.execute(LAST_FETCH_SQL)
        for ticker, last, ticker_type in cursor.fetchall():
            state(ticker).update(last_fetch=last, ticker_type=ticker_type)
        cursor.execute(LAST_MCAP_SQL)
        for ticker, mcap in cursor.fetchall():
            state(ticker)["market_cap"] = float(mcap)
        cursor.execute(LIST_DATE_SQL)
        for ticker, listed in cursor.fetchall():
            state(ticker)["list_date"] = listed
        for ticker in fetch_column(cursor, HAS_SHARES_SQL):
            state(ticker)["has_shares"] = True

        calendar = sorted(fetch_column(cursor, CALENDAR_SQL, (day, VOL_WINDOW + 1)))
        closes, splits = {}, {}
        if len(calendar) >= 2:
            cursor.execute(CLOSES_SQL, (calendar[0], calendar[-1]))
            for when, ticker, close in cursor.fetchall():
                closes.setdefault((when, ticker_key(ticker)), float(close))
            cursor.execute(SPLITS_SQL, (calendar[0], calendar[-1]))
            for ticker, when, split_from, split_to in cursor.fetchall():
                if split_from and split_to:
                    splits.setdefault(ticker_key(ticker), []).append(
                        (when, float(split_to) / float(split_from)))
        return tickers, states, volatility_flags(calendar, closes, splits), collection_day
    finally:
        close_quietly(db)


def write_rows(rows, run=None):
    """Insert rows (stored keys skipped) and, at the end of the run, its
    collector_run entry, in one transaction; returns the rows inserted."""
    db = connect_db()
    try:
        cursor = db.cursor()
        inserted = insert_new(cursor, INSERT_SQL, rows)[0]
        if run is not None:
            insert_run(cursor, run)
        db.commit()
        return inserted
    except BaseException:
        rollback_quietly(db)
        raise
    finally:
        close_quietly(db)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def collect(day, run, sleep, clock, deadline_utc):
    """Fetch the due tickers; returns (status, log line, notes for Telegram)."""
    tickers, states, vols, collection_day = retry(
        lambda: load_inputs(day), DB_RETRY_DELAYS, is_transient_db_error, "Database read", sleep)
    queue, counts = plan_queue(tickers, states, vols, day)
    log(f"{len(tickers)} tickers of {collection_day}: {counts[0]} never asked, "
        f"{counts[1]} daily class, {counts[2]} others due; deadline "
        f"{deadline_utc.astimezone(BERLIN):%H:%M} Berlin")
    if not queue:
        note = "nothing due" if tickers else "no collected tickers"
        record_run({**run, "end_utc": utc_now(), "status": "skipped", "remark": note})
        return "skipped", f"No ticker due on {day} ({note}).", None

    deadline = clock() + (deadline_utc - datetime.now(timezone.utc)).total_seconds()
    client = MassiveClient(pacer=MassivePacer(sleep=sleep, clock=clock), sleep=sleep,
                           deadline=deadline)
    pending, stored, failed, in_a_row = [], 0, [], 0
    done = {0: 0, 1: 0, 2: 0}
    stop = None
    reached = set()
    for ticker, prio, _ in queue:
        try:
            overview = client.ticker_overview(ticker)
        except DeadlineReached:
            stop = "time limit"
            break
        except Exception as exc:
            log(f"Ticker Overview for {ticker} failed: {short_reason(exc)}")
            failed.append(ticker)
            in_a_row += 1
            if in_a_row >= MAX_FAILURES_IN_A_ROW:
                stop = f"{in_a_row} failures in a row ({short_reason(exc, 120)})"
                break
            continue
        in_a_row = 0
        done[prio] += 1
        reached.add(ticker)
        pending.append(snapshot_row(day, ticker, overview, utc_now()))
        if len(pending) >= FLUSH_EVERY:
            rows = pending
            stored += retry(lambda: write_rows(rows), DB_RETRY_DELAYS, is_transient_db_error,
                            "Database write", sleep)
            pending = []

    failed_set = set(failed)
    left = {p: counts[p] - done[p] - sum(1 for t, q, _ in queue if q == p and t in failed_set)
            for p in counts}
    stale = [t for t, _, old in queue if old and t not in reached and t not in failed_set]
    notes = [f"{sum(done.values())} of {len(queue)} due fetched "
             f"(new {done[0]}/{counts[0]}, daily {done[1]}/{counts[1]}, "
             f"others {done[2]}/{counts[2]})"]
    if stop:
        notes.append(f"stopped: {stop}; {sum(left.values())} carried over to the next night "
                     f"(new {left[0]}, daily {left[1]}, others {left[2]})")
    if stale:
        notes.append(f"{len(stale)} not fetched for more than {STALE_FACTOR} intervals: "
                     f"{', '.join(stale[:15])}")
    if failed:
        notes.append(f"{len(failed)} failed: {', '.join(failed[:15])}")
    partial = bool(failed) or left[0] > 0 or bool(stale)
    status = "partial" if partial else "ok"
    run.update(status=status, end_utc=utc_now(), api_count=client.calls,
               remark="; ".join(notes))
    rows = pending
    stored += retry(lambda: write_rows(rows, {**run, "rows_written": stored + len(rows)}),
                    DB_RETRY_DELAYS, is_transient_db_error, "Database write", sleep)
    return status, f"{stored} share snapshots stored for {day}. {'; '.join(notes)}", run["remark"]


def main(argv=None, sleep=time.sleep, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args(argv)
    load_dotenv()
    start = datetime.now(timezone.utc)
    day = us_market_day(start)
    run = {"job": JOB, "collection_date": day, "start_utc": utc_now()}
    try:
        status, message, notes = collect(day, run, sleep, clock, run_deadline(start))
    except Exception as exc:
        traceback.print_exc()
        log("Share snapshot failed.")
        send_telegram_msg(f"Share snapshot {day} failed!\n"
                          f"Reason: {html.escape(short_reason(exc))}", sleep)
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": short_reason(exc)})
        return 1
    log(message)
    if status == "partial":
        send_telegram_msg(f"Share snapshot {day} incomplete.\n{html.escape(notes or '')}",
                          sleep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
