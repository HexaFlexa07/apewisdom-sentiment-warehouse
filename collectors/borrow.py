"""Daily snapshot of borrow availability and borrow fee from Interactive Brokers.

Interactive Brokers publishes its current short-stock list anonymously as
``usa.txt`` (fee, rebate and shares available per symbol). It keeps no
history, so a day that is not archived is lost. This script downloads the
file (HTTPS, with an FTP fallback), checks that it is complete and stores one
row per ticker collected today in apewisdom_daily, plus the benchmarks SPY and
IWM and the tickers whose hype warning check is still open (hype_warning.py;
also when they left the Reddit list), in borrow_snapshot for the given slot:

    python3 -m collectors.borrow --slot 1605   # 16:05 Berlin, with the mention snapshot
    python3 -m collectors.borrow --slot 2145   # 21:45 Berlin, shortly before the US close

With no tickers stored for today yet, the run waits up to 30 minutes while
the day's collector run may still be retrying; if the collection failed, only
the benchmarks and the tickers of open hype warning checks are stored (run
status 'skipped').

A ticker that is not in the file is stored explicitly with in_file = 0: at
IBKR it is not borrowable or not listed. Rows are written with a plain
INSERT and never updated or added to: once any row is stored for the day and
slot, the slot is done, and a later run of it exits with status 0 without
downloading (run status 'skipped'). Tickers collected by an 18:00
fallback run are covered by the 21:45 slot.

Every run is logged to collector_run (job borrow_<slot>). Telegram is used only
for failures; the exit status is non-zero on failure.
"""

import argparse
import ftplib
import html
import io
import sys
import time
import traceback
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import mysql.connector
import requests
from dotenv import load_dotenv

from collectors.collector_common import (
    DB_RETRY_DELAYS,
    DUPLICATE_KEY_ERRNO,
    HTTP_TIMEOUT,
    TICKER_MAX,
    USER_AGENT,
    close_quietly,
    connect_db,
    insert_run,
    is_transient_db_error,
    is_transient_fetch_error,
    log,
    record_run,
    retry,
    rollback_quietly,
    send_telegram_msg,
    short_reason,
    utc_now,
)
from collectors.hype_warning import open_warning_tickers

SLOTS = ("1605", "2145")
BENCHMARKS = ("SPY", "IWM")

HTTPS_URL = "https://www.interactivebrokers.com/shortstock/usa.txt"
FTP_HOST = "ftp2.interactivebrokers.com"
FTP_USER = "shortstock"
FTP_FILE = "usa.txt"
FTP_TIMEOUT = 60

# Seconds to wait before each retry of the whole download (HTTPS, then FTP):
# about 7.5 minutes in total.
DOWNLOAD_RETRY_DELAYS = (30, 60, 120, 240)

# With no tickers for today yet, wait while the day's collector run may still
# be retrying (it logs to collector_run only when it ends, after at most ~25
# minutes): check every 2 minutes, for up to 30 minutes.
COLLECTOR_WAIT_DELAYS = (120,) * 15

COLUMNS = ("SYM", "CUR", "NAME", "CON", "ISIN", "REBATERATE", "FEERATE", "AVAILABLE", "FIGI")
CAPPED_PREFIX = ">"

TICKERS_SQL = "SELECT Ticker FROM apewisdom_daily WHERE Date = %s ORDER BY `Rank`, Ticker"
SLOT_STORED_SQL = "SELECT 1 FROM borrow_snapshot WHERE Date = %s AND slot = %s LIMIT 1"
COLLECTOR_DONE_SQL = ("SELECT 1 FROM collector_run WHERE job = 'apewisdom' AND collection_date = %s "
                      "LIMIT 1")
INSERT_SQL = """INSERT INTO borrow_snapshot
    (Date, Ticker, slot, file_time_et, in_file, available, available_capped,
     fee_pct, rebate_pct, ibkr_conid, fetched_utc)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""


class IncompleteFile(ValueError):
    """The downloaded file is truncated or not the expected format (retried)."""


# --------------------------------------------------------------------------
# Download and parsing
# --------------------------------------------------------------------------

def download_https():
    resp = requests.get(HTTPS_URL, headers={"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.content


def download_ftp():
    buffer = io.BytesIO()
    with ftplib.FTP(FTP_HOST, timeout=FTP_TIMEOUT) as ftp:
        ftp.login(FTP_USER, "")
        ftp.retrbinary(f"RETR {FTP_FILE}", buffer.write)
    return buffer.getvalue()


def download_file():
    """The parsed file from the first source that delivers a complete one.

    Raises the last source's error when none does; download and parse errors
    are both ValueError or network errors, so the caller retries them.
    """
    error = None
    for name, fetch in (("HTTPS", download_https), ("FTP", download_ftp)):
        try:
            return parse_file(fetch().decode("utf-8", "replace"))
        except (requests.RequestException, ValueError, *ftplib.all_errors) as exc:
            log(f"IBKR download via {name} failed: {short_reason(exc)}")
            error = exc
    raise error


def is_transient_download_error(exc):
    return is_transient_fetch_error(exc) or isinstance(exc, ftplib.all_errors)


def ibkr_to_ticker(symbol):
    """IBKR writes share classes with a space (BRK B), ApeWisdom with a dot (BRK.B)."""
    return symbol.strip().replace(" ", ".").upper()


def parse_decimal(value):
    value = value.strip()
    if not value or value.upper() == "NA":
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValueError(f"not a number: {value!r}") from None


def parse_available(value):
    """(shares, capped): '>10000000' means at least 10,000,000 shares."""
    value = value.strip()
    if not value or value.upper() == "NA":
        return None, 0
    capped = value.startswith(CAPPED_PREFIX)
    digits = value[len(CAPPED_PREFIX):] if capped else value
    if not digits.isdigit():
        raise ValueError(f"not a share count: {value!r}")
    return int(digits), int(capped)


def parse_conid(value):
    value = value.strip()
    return int(value) if value.isdigit() else None


def parse_file(text):
    """Parse usa.txt into {'file_time': datetime (New York time), 'bof': header,
    'rows': {ticker: row}} for the USD symbols.

    The file starts with '#BOF|YYYY.MM.DD|HH:MM:SS' and ends with '#EOF|n',
    where n is the number of data lines. A missing header or trailer, or a
    line count that does not match, raises IncompleteFile. Of a symbol
    listed twice the first line wins.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("#BOF|"):
        raise IncompleteFile("IBKR file does not start with #BOF")
    if not lines[-1].startswith("#EOF|"):
        raise IncompleteFile("IBKR file does not end with #EOF (truncated)")
    bof = lines[0].strip()
    try:
        _, day, clock = bof.split("|")[:3]
        file_time = datetime.strptime(f"{day} {clock}", "%Y.%m.%d %H:%M:%S")
    except ValueError:
        raise IncompleteFile(f"IBKR file header not understood: {bof[:40]!r}") from None
    try:
        expected = int(lines[-1].strip().split("|")[1])
    except (IndexError, ValueError):
        raise IncompleteFile(f"IBKR file trailer not understood: {lines[-1][:40]!r}") from None
    data = [line for line in lines[1:-1] if not line.startswith("#")]
    if len(data) != expected:
        raise IncompleteFile(f"IBKR file has {len(data)} data lines, #EOF says {expected}")

    rows = {}
    for line in data:
        fields = line.split("|")
        if len(fields) < len(COLUMNS):
            raise IncompleteFile(f"IBKR file line has {len(fields)} fields: {line[:60]!r}")
        record = dict(zip(COLUMNS, fields))
        if record["CUR"].strip() != "USD":
            continue
        ticker = ibkr_to_ticker(record["SYM"])
        if not ticker or ticker in rows:
            continue
        available, capped = parse_available(record["AVAILABLE"])
        rows[ticker] = {
            "available": available,
            "available_capped": capped,
            "fee_pct": parse_decimal(record["FEERATE"]),
            "rebate_pct": parse_decimal(record["REBATERATE"]),
            "ibkr_conid": parse_conid(record["CON"]),
        }
    return {"file_time": file_time, "bof": bof, "rows": rows}


def snapshot_rows(tickers, ibkr, day, slot, fetched_utc):
    """One borrow_snapshot row per ticker, in_file = 0 when IBKR does not list it."""
    rows = []
    for ticker in tickers:
        found = ibkr["rows"].get(ticker.upper())
        if found is None:
            values = (0, None, 0, None, None, None)
        else:
            values = (1, found["available"], found["available_capped"], found["fee_pct"],
                      found["rebate_pct"], found["ibkr_conid"])
        rows.append((day, ticker, slot, ibkr["file_time"], *values, fetched_utc))
    return rows


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def wanted_tickers(collected, watched=()):
    """Today's collected tickers plus the benchmarks and the tickers of open
    hype warning checks, each once (case-insensitive).

    A ticker longer than the Ticker column is skipped, so it cannot fail the
    snapshot's insert."""
    result, seen = [], set()
    for ticker in list(collected) + list(BENCHMARKS) + list(watched):
        if len(ticker) > TICKER_MAX:
            log(f"Ticker {ticker!r} longer than {TICKER_MAX} characters skipped")
            continue
        key = ticker.upper()
        if key not in seen:
            seen.add(key)
            result.append(ticker)
    return result


def load_tickers(day, slot):
    """(tickers collected on day, whether the slot is stored for day already,
    whether a collector run for day has finished)."""
    db = connect_db()
    try:
        cursor = db.cursor()
        cursor.execute(TICKERS_SQL, (day,))
        collected = [row[0] for row in cursor.fetchall()]
        cursor.execute(SLOT_STORED_SQL, (day, slot))
        stored = bool(cursor.fetchall())
        cursor.execute(COLLECTOR_DONE_SQL, (day,))
        collector_done = bool(cursor.fetchall())
        return collected, stored, collector_done
    finally:
        close_quietly(db)


def load_watched(day):
    """(tickers of open hype warning checks, note or None). Their IBKR rows are
    kept for later analysis only, so this lookup never stops, delays or
    shortens the snapshot: one attempt on its own connection. A missing hype
    warning table (schema not imported yet) silently means no extra tickers;
    any other error also means none, and is logged and noted."""
    db = None
    try:
        db = connect_db()
        return open_warning_tickers(db.cursor(), day), None
    except Exception as exc:
        log(f"Open hype warning checks not read: {short_reason(exc)}")
        return [], f"open hype warning checks not read: {short_reason(exc, 100)}"
    finally:
        if db is not None:
            close_quietly(db)


def wait_for_tickers(day, slot, sleep):
    """(collected tickers, slot stored), waiting while the day's collector run
    may still be busy and the slot is not stored yet."""
    for delay in (*COLLECTOR_WAIT_DELAYS, None):
        collected, stored, collector_done = retry(
            lambda: load_tickers(day, slot), DB_RETRY_DELAYS, is_transient_db_error,
            "Database read", sleep)
        if stored or collected or collector_done or delay is None:
            return collected, stored
        log(f"No tickers for {day} yet and the collector run has not finished; "
            f"checking again in {delay}s")
        sleep(delay)


def write_snapshot(rows, run):
    """Insert all rows and the run's collector_run entry in one transaction.

    Returns the number of rows inserted, or None when another run stored one
    of the rows meanwhile (then nothing is written).
    """
    db = connect_db()
    try:
        cursor = db.cursor()
        count = 0
        for row in rows:
            try:
                cursor.execute(INSERT_SQL, row)
            except mysql.connector.errors.IntegrityError as exc:
                if exc.errno != DUPLICATE_KEY_ERRNO:
                    raise
                db.rollback()
                return None
            count += cursor.rowcount
        insert_run(cursor, {**run, "rows_written": count})
        db.commit()
        return count
    except BaseException:
        rollback_quietly(db)
        raise
    finally:
        close_quietly(db)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def collect(day, slot, run, sleep):
    """Store the slot's snapshot; returns the log line describing the outcome."""
    collected, stored = wait_for_tickers(day, slot, sleep)
    if stored:
        record_run({**run, "end_utc": utc_now(), "status": "skipped",
                    "remark": "slot already stored"})
        return f"Slot {slot} for {day} is already stored; nothing to do."

    watched, watched_note = load_watched(day)
    ibkr = retry(download_file, DOWNLOAD_RETRY_DELAYS, is_transient_download_error,
                 "IBKR download", sleep)
    fetched_utc = utc_now()
    # The file lists every symbol: the tickers of open hype warning checks
    # need no extra download.
    rows = snapshot_rows(wanted_tickers(collected, watched), ibkr, day, slot, fetched_utc)
    in_file = sum(row[4] for row in rows)
    notes = [f"{in_file} of {len(rows)} in file"]
    status = "ok"
    if not collected:
        # The day's mention collection has not succeeded (yet); it reports that
        # itself. Store the benchmarks and open checks so the slot is not empty.
        status = "skipped"
        notes.append(f"no ApeWisdom tickers for {day}, benchmarks and open checks only")
    if watched:
        notes.append(f"{len(watched)} tickers of open hype warning checks")
    if watched_note:
        notes.append(watched_note)
    run.update(status=status, end_utc=fetched_utc, source_timestamp=ibkr["bof"],
               remark="; ".join(notes))
    count = retry(lambda: write_snapshot(rows, run), DB_RETRY_DELAYS,
                  is_transient_db_error, "Database write", sleep)
    if count is None:
        record_run({**run, "end_utc": utc_now(), "status": "skipped",
                    "remark": "slot stored by another run"})
        return f"Slot {slot} for {day} was stored by another run meanwhile; nothing written."
    return (f"{count} rows stored for slot {slot} ({in_file} in the IBKR file, "
            f"file time {ibkr['file_time']:%Y-%m-%d %H:%M:%S} New York).")


def main(argv=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--slot", required=True, choices=SLOTS,
                        help="snapshot time in Berlin: 1605 (with the mention "
                             "snapshot) or 2145 (before the US close)")
    args = parser.parse_args(argv)

    load_dotenv()
    today = date.today()
    run = {"job": f"borrow_{args.slot}", "collection_date": today, "start_utc": utc_now()}
    try:
        log(collect(today, args.slot, run, sleep))
    except Exception as exc:
        traceback.print_exc()
        log("Borrow snapshot failed.")
        send_telegram_msg(
            f"Borrow snapshot {args.slot} failed: no data stored!\n"
            f"Reason: {html.escape(short_reason(exc))}",
            sleep,
        )
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": short_reason(exc)})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
