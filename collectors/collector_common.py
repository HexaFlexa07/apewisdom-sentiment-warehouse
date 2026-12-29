"""Helpers shared by the collectors (ApeWisdom.py, borrow.py, market_data.py, shares.py,
finra.py, hype_warning.py and the backfills).

Logging, retry with backoff, the database connection and the Telegram
notification. Every collector run is also logged to the collector_run table
through insert_run().
"""

import os
import time
from datetime import datetime, timezone

import mysql.connector
import requests

# (connect, read) timeouts in seconds, so a hung request cannot block forever.
HTTP_TIMEOUT = (10, 30)

# Sent with every request to a data source: names the project, no personal data.
USER_AGENT = "apewisdom-sentiment-warehouse/1.0 (daily data collector)"

# Seconds to wait before each retry. The database gets about 4 minutes, e.g.
# for MariaDB still starting after a reboot.
DB_RETRY_DELAYS = (10, 30, 60, 120)
TELEGRAM_RETRY_DELAYS = (5, 15)

# MySQL/MariaDB client and server error numbers worth retrying: server not
# reachable (yet), connection lost, too many connections, lock conflicts.
# The C extension reports connection failures as a plain DatabaseError, so
# the error number is checked as well as the exception class.
TRANSIENT_DB_ERRNOS = {1040, 1205, 1213, 2002, 2003, 2005, 2006, 2013, 2055}

# A duplicate primary key on a plain INSERT: the row was stored already.
DUPLICATE_KEY_ERRNO = 1062

# Column size of Ticker (varchar(10)) in apewisdom_daily and borrow_snapshot.
TICKER_MAX = 10

# One row per run of a collector job (also failed and skipped runs), times in UTC.
RUN_INSERT_SQL = """INSERT INTO collector_run
    (job, collection_date, start_utc, end_utc, status, api_count, api_pages, pages_ok,
     rows_written, source_timestamp, remark)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
RUN_FIELDS = ("job", "collection_date", "start_utc", "end_utc", "status", "api_count",
              "api_pages", "pages_ok", "rows_written", "source_timestamp", "remark")
REMARK_MAX = 300


def log(message):
    print(f"{datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


def utc_now():
    """The current UTC time as a naive datetime, as stored in DATETIME columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def connect_db():
    return mysql.connector.connect(
        host="localhost",
        user=os.environ.get("DB_USER") or "root",
        password=os.environ.get("DB_PASSWORD"),
        database="apewisdom_database",
        connection_timeout=10,
    )


def close_quietly(db):
    try:
        db.close()
    except Exception:
        pass


def rollback_quietly(db):
    # Best effort: on a lost connection the rollback fails too, and must not
    # replace the original error. The server discards an uncommitted
    # transaction anyway when the connection goes away.
    try:
        db.rollback()
    except Exception:
        pass


def run_values(run):
    """The collector_run INSERT parameters for a run dict (missing fields are NULL)."""
    values = [run.get(field) for field in RUN_FIELDS]
    remark = values[-1]
    if remark and len(remark) > REMARK_MAX:
        values[-1] = remark[:REMARK_MAX - 3] + "..."
    return tuple(values)


def insert_run(cursor, run):
    """Add the run to collector_run within the caller's transaction."""
    cursor.execute(RUN_INSERT_SQL, run_values(run))


def record_run(run):
    """Store a run that wrote no data (failed or skipped) in its own transaction.

    Best effort and a single attempt: the run's outcome is already decided
    (and reported), so a failure here is only logged and never raised.
    """
    try:
        db = connect_db()
    except Exception as exc:
        log(f"Run log (collector_run) not written: {short_reason(exc)}")
        return False
    try:
        insert_run(db.cursor(), run)
        db.commit()
        return True
    except Exception as exc:
        rollback_quietly(db)
        log(f"Run log (collector_run) not written: {short_reason(exc)}")
        return False
    finally:
        close_quietly(db)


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
