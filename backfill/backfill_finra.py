"""One-time backfill of FINRA short volume and short interest (run by hand).

Short volume: for every US trading day from --from (default 2025-11-11, the
first collection day) to --to (default: the trading day before the newest
one, which the nightly finra.py fetches), FINRA's Reg SHO daily files (CNMS
and FORF) are filtered like the nightly job, to the tickers stored in
apewisdom_daily for that day plus SPY and IWM, into finra_short_volume.

Short interest: every settlement date published from --from to today, plus
the last one published before --from (the value current on that day), for
every ticker collected so far plus SPY and IWM, into finra_short_interest with
its publication date.

All rows are marked reconstructed = 1. FINRA's files reach back years, so
there is no deadline. With a pause before every request (polite pacing) the
~280 trading days take about 15 minutes.

Idempotent and resumable: a short-volume day that already has rows, and a
settlement date that has a row for every wanted ticker, is skipped without a
download; a settlement date with wanted tickers missing (collected after it
was stored, or not in FINRA's file) is downloaded again for those tickers
only. A stored key is never written again (rows of the nightly job stay as
they are). Interrupt it (Ctrl-C) and start it
again at any time.

    python3 -m backfill.backfill_finra
    python3 -m backfill.backfill_finra --from 2025-11-11 --to 2026-12-21
"""

import argparse
import html
import sys
import time
import traceback
from datetime import timedelta

from dotenv import load_dotenv

from collectors.finra import (
    SI_CDN_GRACE_DAYS,
    SI_INSERT_SQL,
    SI_TICKERS_SQL,
    SV_INSERT_SQL,
    FinraClient,
    db_call,
    last_finished_trading_day,
    missing_tickers,
    new_york_today,
    publication_date,
    settlement_dates,
    short_interest_rows,
    short_volume_rows,
    trading_days,
)
from collectors.collector_common import insert_run, log, record_run, send_telegram_msg, short_reason, utc_now
from collectors.market_sources import ALL_TICKERS_SQL, DAY_TICKERS_SQL, fetch_column, insert_new, parse_day, \
    wanted_tickers

JOB = "backfill_finra"
FIRST_DAY = "2025-11-11"

SV_DAY_STORED_SQL = "SELECT 1 FROM finra_short_volume WHERE Date = %s LIMIT 1"


def stored(cursor, sql, day):
    cursor.execute(sql, (day,))
    return bool(cursor.fetchall())


def backfill_settlements(first, today):
    """Settlement dates published from first to today, plus the last one
    published before first, oldest first."""
    candidates = settlement_dates(first - timedelta(days=62), today)
    before = [s for s in candidates if publication_date(s) < first]
    return before[-1:] + [s for s in candidates if first <= publication_date(s) <= today]


def backfill_short_volume(days, client, sleep, clock):
    """Returns (days stored, rows inserted, days skipped, days missing on the CDN)."""
    stored_days = rows_total = skipped = 0
    missing_days = []
    started, fetched_days = clock(), 0
    for n, day in enumerate(days, 1):
        def inputs(cursor):
            return (fetch_column(cursor, DAY_TICKERS_SQL, (day,)),
                    stored(cursor, SV_DAY_STORED_SQL, day))
        collected, done = db_call(inputs, sleep, "Database read")
        if done:
            skipped += 1
            continue
        result = client.short_volume(day)
        fetched_days += 1
        if result is None:
            missing_days.append(day)
            log(f"[{n}/{len(days)}] {day}: short volume files not on FINRA's CDN")
            continue
        wanted = wanted_tickers(collected)
        rows, _ = short_volume_rows(result[0], wanted, day, utc_now(), 1)
        count = db_call(lambda c: insert_new(c, SV_INSERT_SQL, rows)[0], sleep,
                        "Database write")
        rows_total += count
        stored_days += 1
        eta = (clock() - started) / fetched_days * (len(days) - n) / 60
        log(f"[{n}/{len(days)}] {day}: short volume of {len(rows)} of {len(wanted)} tickers, "
            f"{count} new; about {eta:.0f} min left")
    return stored_days, rows_total, skipped, missing_days


def backfill_short_interest(settlements, today, client, sleep):
    """Returns (dates with new rows, dates downloaded without new rows, rows
    inserted, dates skipped, dates overdue on the CDN)."""
    everyone = db_call(lambda c: fetch_column(c, ALL_TICKERS_SQL), sleep, "Database read")
    wanted = wanted_tickers(everyone)
    stored_dates = unchanged = rows_total = skipped = 0
    overdue = []
    for settlement in settlements:
        missing = missing_tickers(wanted, db_call(
            lambda c: fetch_column(c, SI_TICKERS_SQL, (settlement,)), sleep, "Database read"))
        if not missing:
            skipped += 1
            continue
        result = client.short_interest(settlement)
        published = publication_date(settlement)
        if result is None:
            if (today - published).days > SI_CDN_GRACE_DAYS:
                overdue.append(settlement)
            log(f"Short interest {settlement} (published {published}) not on FINRA's CDN")
            continue
        file_rows, file_time = result
        rows, _ = short_interest_rows(file_rows, wanted, settlement, file_time, utc_now(), 1,
                                      only=missing)
        count = db_call(lambda c: insert_new(c, SI_INSERT_SQL, rows)[0], sleep,
                        "Database write")
        rows_total += count
        if count:
            stored_dates += 1
        else:
            unchanged += 1
        log(f"Short interest {settlement} (published {published}): {len(rows)} of "
            f"{len(missing)} missing tickers, {count} new"
            f"{'' if count else ' (no new rows)'}")
    return stored_dates, unchanged, rows_total, skipped, overdue


def backfill(first, last, today, client, sleep, clock=time.monotonic):
    """Backfill both datasets; returns (status, rows inserted, remark)."""
    sv_days, sv_rows, sv_skipped, sv_missing = backfill_short_volume(
        trading_days(first, last), client, sleep, clock)
    si_dates, si_unchanged, si_rows, si_skipped, si_overdue = backfill_short_interest(
        backfill_settlements(first, today), today, client, sleep)
    notes = [f"short volume {first}..{last}: {sv_days} days stored, {sv_skipped} already "
             f"there",
             f"short interest: {si_dates} settlement dates stored, {si_unchanged} without new "
             f"rows, {si_skipped} already complete"]
    problems = []
    if sv_missing:
        problems.append("short volume missing on the CDN: " + ", ".join(map(str, sv_missing[:10])))
    if si_overdue:
        problems.append("short interest missing on the CDN: " + ", ".join(map(str, si_overdue)))
    return ("partial" if problems else "ok"), sv_rows + si_rows, "; ".join(problems + notes)


def main(argv=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="first", type=parse_day, default=parse_day(FIRST_DAY),
                        help=f"first day YYYY-MM-DD (default {FIRST_DAY})")
    parser.add_argument("--to", dest="last", type=parse_day,
                        help="last short-volume day YYYY-MM-DD (default: the trading day "
                             "before the newest one)")
    args = parser.parse_args(argv)
    load_dotenv()
    last = args.last or last_finished_trading_day() - timedelta(days=1)
    if args.first > last:
        parser.error(f"--from {args.first} is after --to {last}")

    run = {"job": JOB, "collection_date": last, "start_utc": utc_now()}
    try:
        status, rows, note = backfill(args.first, last, new_york_today(),
                                      FinraClient(sleep=sleep), sleep)
    except (Exception, KeyboardInterrupt) as exc:
        traceback.print_exc()
        interrupted = isinstance(exc, KeyboardInterrupt)
        log("Backfill interrupted; run it again to resume." if interrupted
            else "Backfill failed; run it again to resume.")
        if not interrupted:
            send_telegram_msg(f"FINRA backfill failed!\n"
                              f"Reason: {html.escape(short_reason(exc))}", sleep)
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": f"{args.first}..{last}: {short_reason(exc)}"})
        return 1
    db_call(lambda c: insert_run(c, {**run, "end_utc": utc_now(), "status": status,
                                     "rows_written": rows, "remark": note}), sleep)
    if status == "partial":
        send_telegram_msg(f"FINRA backfill incomplete.\n{html.escape(note)}", sleep)
    log(f"Backfill done ({status}): {rows} rows. {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
