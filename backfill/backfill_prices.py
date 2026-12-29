"""One-time backfill of unadjusted day prices from Massive (run by hand).

For every weekday from --from (default 2025-11-11, the first collection day)
to --to (default: the day before the newest US day available), Massive
Grouped Daily (adjusted=false, include_otc=true) is fetched and filtered to
the tickers stored in apewisdom_daily for that day plus SPY and IWM, and the
tickers that were in the top 100 on a day from 20 trading days before to 5
trading days after it (market_data.top_tickers, the rule shared with the
nightly job), without the tickers of open hype warnings, which only the
nightly job adds. Rows go into price_daily with source 'massive_backfill' and
reconstructed = 1, next to (never instead of) live 'massive' rows. Splits and
dividends of the whole range for every ticker ever collected go into
corporate_action, marked the same way; splits from SPLIT_LOOKBACK_DAYS before
--from on, as backfill_mcap.py needs them for older share counts.

Massive's free plan reaches back 2 years: data from November 2025 drops out
around November 2027, so run this before then. At 5 calls per minute (the
pacing shared with the nightly jobs) ~280 trading days take about an hour.

Idempotent: a day on which every wanted ticker already has a
'massive_backfill' row is skipped without a call; on any other day the missing
tickers are added and stored rows are never written again. A rerun fills the
gaps of days stored by an earlier, narrower run. A day whose remaining gap is a
ticker Massive has no price for is asked again on every rerun, and nearly every
day has one: to continue an interrupted run (Ctrl-C) without asking the earlier
days again, start it with --from and the last day it printed.

    python3 -m backfill.backfill_prices
    python3 -m backfill.backfill_prices --from 2025-11-11 --to 2026-12-21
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
from collectors.market_data import top_tickers
from collectors.market_sources import (
    ALL_TICKERS_SQL,
    DAY_TICKERS_SQL,
    PRICE_INSERT_SQL,
    CORPORATE_ACTION_INSERT_SQL,
    MassiveClient,
    corporate_action_rows,
    daterange,
    fetch_column,
    insert_new,
    is_weekday,
    parse_day,
    price_rows,
    ticker_key,
    us_market_day,
    wanted_tickers,
)

JOB = "backfill_prices"
SOURCE = "massive_backfill"
FIRST_DAY = "2025-11-11"
# Massive Stocks Basic serves 2 years of history.
HISTORY_DAYS = 2 * 365
# Splits this many days before --from are fetched too: backfill_mcap.py
# carries share counts up to 400 days old across the splits since.
SPLIT_LOOKBACK_DAYS = 400

DAY_BACKFILLED_SQL = "SELECT Ticker FROM price_daily WHERE Date = %s AND source = %s"


def db_call(func, sleep, label="Database"):
    """Run func(cursor) in one transaction, with the usual database retry."""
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


def day_inputs(cursor, day):
    """({ticker_key: ApeWisdom spelling} of the tickers wanted on day: the
    collected ones, the top-100 ones of the surrounding days and the
    benchmarks; the subset without a backfilled row on day yet)."""
    collected = fetch_column(cursor, DAY_TICKERS_SQL, (day,))
    wanted = wanted_tickers(list(collected) + list(top_tickers(cursor, day)))
    stored = {ticker_key(t) for t in fetch_column(cursor, DAY_BACKFILLED_SQL, (day, SOURCE))}
    return wanted, {k: t for k, t in wanted.items() if k not in stored}


def backfill(first, last, client, sleep, clock=time.monotonic):
    """Backfill the range; returns (days stored, rows inserted, days without trading,
    days skipped)."""
    everyone = db_call(lambda c: fetch_column(c, ALL_TICKERS_SQL), sleep)
    fetched = utc_now()
    split_first = first - timedelta(days=SPLIT_LOOKBACK_DAYS)
    actions = corporate_action_rows(client.splits(split_first, last),
                                    client.dividends(first, last),
                                    wanted_tickers(everyone), SOURCE, fetched, 1)
    inserted = db_call(lambda c: insert_new(c, CORPORATE_ACTION_INSERT_SQL, actions)[0], sleep)
    log(f"Splits {split_first}..{last} and dividends {first}..{last}: {len(actions)} for "
        f"collected tickers, {inserted} new")

    days = [d for d in daterange(first, last) if is_weekday(d)]
    stored_days = empty_days = skipped = 0
    rows_total = inserted
    started = clock()
    calls = 0
    for n, day in enumerate(days, 1):
        wanted, gaps = db_call(lambda c: day_inputs(c, day), sleep)
        if not gaps:
            skipped += 1
            continue
        results = client.grouped_daily(day)
        calls += 1
        if not results:
            empty_days += 1
            log(f"[{n}/{len(days)}] {day}: no trading (holiday)")
            continue
        rows, missing = price_rows(results, gaps, day, SOURCE, utc_now(), 1)
        count = db_call(lambda c: insert_new(c, PRICE_INSERT_SQL, rows)[0], sleep)
        rows_total += count
        stored_days += 1
        remaining = len(days) - n
        eta = (clock() - started) / calls * remaining / 60 if calls else 0
        log(f"[{n}/{len(days)}] {day}: {count} new prices for {len(gaps)} of {len(wanted)} "
            f"tickers not stored yet ({len(missing)} without price); "
            f"about {eta:.0f} min left")
    return stored_days, rows_total, empty_days, skipped


def main(argv=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="first", type=parse_day, default=parse_day(FIRST_DAY),
                        help=f"first day YYYY-MM-DD (default {FIRST_DAY})")
    parser.add_argument("--to", dest="last", type=parse_day,
                        help="last day YYYY-MM-DD (default: the day before the newest US day)")
    args = parser.parse_args(argv)
    load_dotenv()
    newest = us_market_day()
    last = args.last or newest - timedelta(days=1)
    if args.first > last:
        parser.error(f"--from {args.first} is after --to {last}")
    if (newest - args.first).days > HISTORY_DAYS:
        log(f"Warning: {args.first} is more than 2 years back; Massive's free plan "
            "may not serve it any more")

    run = {"job": JOB, "collection_date": last, "start_utc": utc_now()}
    try:
        stored, rows, empty, skipped = backfill(args.first, last, MassiveClient(sleep=sleep),
                                                sleep)
    except (Exception, KeyboardInterrupt) as exc:
        traceback.print_exc()
        interrupted = isinstance(exc, KeyboardInterrupt)
        log(f"Backfill {'interrupted' if interrupted else 'failed'}; to resume, run it again "
            "with --from and the last day printed above (unchanged if none was printed).")
        if not interrupted:
            send_telegram_msg(f"Price backfill failed!\n"
                              f"Reason: {html.escape(short_reason(exc))}", sleep)
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": f"{args.first}..{last}: {short_reason(exc)}"})
        return 1
    note = (f"{args.first}..{last}: {stored} days stored, {skipped} already there, "
            f"{empty} without trading")
    db_call(lambda c: insert_run(c, {**run, "end_utc": utc_now(), "status": "ok",
                                     "rows_written": rows, "remark": note}), sleep)
    log(f"Backfill done: {rows} rows. {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
