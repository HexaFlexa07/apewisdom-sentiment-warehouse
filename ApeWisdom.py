"""Daily collector: fetch the apewisdom.io snapshot and store it in MariaDB.

Runs once a day from cron at 16:00. The API only serves the current snapshot,
so a missed run loses that day for good: transient network and database
failures are retried with backoff, and every outcome, success or failure, is
reported via Telegram. The exit status is non-zero on failure so cron.log
shows it.

A day's stored data is never overwritten: when rows for today already exist,
the run exits quietly (status 0) without calling the API. A later run on the
same day therefore only fetches when the scheduled run failed, which makes a
manual retry or an extra fallback cron entry safe.
"""

import html
import os
import sys
import time
import traceback
from datetime import date, datetime

import mysql.connector
import requests
from dotenv import load_dotenv

API_URL = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/1"

# (connect, read) timeouts in seconds, so a hung request cannot block forever.
HTTP_TIMEOUT = (10, 30)

# Seconds to wait before each retry. The API fetch rides out roughly 25
# minutes of DNS/network outage (7 attempts); the database gets about 4
# minutes, e.g. for MariaDB still starting after a reboot.
FETCH_RETRY_DELAYS = (30, 60, 120, 240, 480, 600)
DB_RETRY_DELAYS = (10, 30, 60, 120)
TELEGRAM_RETRY_DELAYS = (5, 15)

# MySQL/MariaDB client and server error numbers worth retrying: server not
# reachable (yet), connection lost, too many connections, lock conflicts.
# The C extension reports connection failures as a plain DatabaseError, so
# the error number is checked as well as the exception class.
TRANSIENT_DB_ERRNOS = {1040, 1205, 1213, 2002, 2003, 2005, 2006, 2013, 2055}

DAY_STORED_SQL = "SELECT 1 FROM daten_sammlung WHERE Date = %s LIMIT 1"

# Plain INSERT: stored rows are never updated or replaced, and invalid data
# (too long, out of range) fails the run instead of being silently coerced.
# A duplicate (Date, Ticker) key means another run stored the day meanwhile.
DUPLICATE_KEY_ERRNO = 1062
INSERT_SQL = """INSERT INTO daten_sammlung
    (Date, Rang, Ticker, Name, Mentions, Upvotes, rank_24h_ago, mentions_24h_ago)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""


def log(message):
    print(f"{datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


def retry(func, delays, is_transient, label, sleep=time.sleep, describe=None):
    """Call func(); on a transient error wait delays[i] and try again.

    Makes len(delays) + 1 attempts in total. A non-transient error, or the
    last attempt's error, is raised to the caller. describe(exc) gives the
    text logged for a failed attempt (default: short_reason).
    """
    describe = describe or short_reason
    attempts = len(delays) + 1
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except Exception as exc:
            if attempt == attempts or not is_transient(exc):
                raise
            delay = delays[attempt - 1]
            log(f"{label}: attempt {attempt}/{attempts} failed ({describe(exc)}); "
                f"retrying in {delay}s")
            sleep(delay)


def is_transient_fetch_error(exc):
    # Network errors, timeouts, HTTP errors and garbled or empty responses are
    # all retried: a missed day cannot be recovered, so waiting is cheap.
    return isinstance(exc, (requests.RequestException, ValueError))


def is_transient_db_error(exc):
    if isinstance(exc, (mysql.connector.errors.InterfaceError,
                        mysql.connector.errors.OperationalError)):
        return True
    return isinstance(exc, mysql.connector.Error) and exc.errno in TRANSIENT_DB_ERRNOS


def fetch_results():
    resp = requests.get(API_URL, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    results = resp.json().get("results")
    if not results:
        raise ValueError("API response contains no results")
    return results


def to_rows(results, day):
    """One row per ticker: a ticker listed twice keeps its first (best-ranked)
    entry. Tickers are compared case-insensitively, as the table's _ci
    collation does for the (Date, Ticker) primary key."""
    rows, seen = [], set()
    for r in results:
        key = r["ticker"].casefold()
        if key in seen:
            log(f"Duplicate ticker {r['ticker']!r} in API response skipped")
            continue
        seen.add(key)
        rows.append((day, r["rank"], r["ticker"], r["name"], r["mentions"], r["upvotes"],
                     r["rank_24h_ago"], r["mentions_24h_ago"]))
    return rows


def connect_db():
    return mysql.connector.connect(
        host="localhost",
        user=os.environ.get("DB_USER") or "root",
        password=os.environ.get("DB_PASSWORD"),
        database="apewisdom_database",
        connection_timeout=10,
    )


def day_is_stored(cursor, day):
    cursor.execute(DAY_STORED_SQL, (day,))
    return bool(cursor.fetchall())


def today_already_stored(day):
    db = connect_db()
    try:
        return day_is_stored(db.cursor(), day)
    finally:
        try:
            db.close()
        except Exception:
            pass


def write_rows(rows, day):
    """Insert all rows in a single transaction.

    Returns the number of rows inserted, or None when data for the day was
    stored in the meantime (then nothing is written).
    """
    db = connect_db()
    try:
        cursor = db.cursor()
        if day_is_stored(cursor, day):
            db.rollback()
            return None
        count = 0
        for row in rows:
            try:
                cursor.execute(INSERT_SQL, row)
            except mysql.connector.errors.IntegrityError as exc:
                if exc.errno != DUPLICATE_KEY_ERRNO:
                    raise
                db.rollback()
                if day_is_stored(cursor, day):
                    return None
                raise
            count += cursor.rowcount
        db.commit()
        return count
    except BaseException:
        # Best effort: on a lost connection the rollback fails too, and must
        # not replace the original error. The server discards an uncommitted
        # transaction anyway when the connection goes away.
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            db.close()
        except Exception:
            pass


def error_type(exc):
    # For Telegram errors only the type is logged: requests puts the request
    # URL, and with it the bot token, into its error messages.
    return type(exc).__name__


def short_reason(exc, limit=300):
    reason = f"{type(exc).__name__}: {exc}"
    return reason if len(reason) <= limit else reason[:limit - 3] + "..."


def send_telegram_msg(message, sleep=time.sleep):
    """Send a Telegram message; returns True on success and never raises."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log("Telegram: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set; message not sent")
        return False

    def post():
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": message, "parse_mode": "HTML"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()

    try:
        retry(post, TELEGRAM_RETRY_DELAYS, is_transient_fetch_error, "Telegram", sleep,
              describe=error_type)
        return True
    except Exception as exc:
        # Never let a notification failure hide the real outcome of the run.
        log(f"Telegram: message not sent ({error_type(exc)})")
        return False


def main(sleep=time.sleep):
    load_dotenv()
    today = date.today()
    try:
        if retry(lambda: today_already_stored(today), DB_RETRY_DELAYS,
                 is_transient_db_error, "Database check", sleep):
            log(f"Data for {today} is already stored; nothing to do.")
            return 0
        results = retry(fetch_results, FETCH_RETRY_DELAYS, is_transient_fetch_error,
                        "apewisdom.io fetch", sleep)
        rows = to_rows(results, today)
        count = retry(lambda: write_rows(rows, today), DB_RETRY_DELAYS,
                      is_transient_db_error, "Database write", sleep)
    except Exception as exc:
        traceback.print_exc()
        log("Update failed.")
        send_telegram_msg(
            "Update fehlgeschlagen: keine Daten gespeichert!\n"
            f"Grund: {html.escape(short_reason(exc))}",
            sleep,
        )
        return 1

    if count is None:
        log(f"Data for {today} was stored by another run meanwhile; nothing written.")
        return 0
    log(f"{count} Datensätze wurden eingefügt.")
    send_telegram_msg(
        f"Update durchgeführt: {count} Datensätze erfolgreich in MYSQL gespeichert!",
        sleep,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
