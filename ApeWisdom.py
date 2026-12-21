"""Daily collector: fetch the apewisdom.io snapshot and store it in MariaDB.

Runs once a day from cron at 16:00. The API only serves the current snapshot,
so a missed run loses that day for good: transient network and database
failures are retried with backoff, and every outcome, success or failure, is
reported via Telegram. The exit status is non-zero on failure so cron.log
shows it.

All pages of the all-stocks list are stored (100 tickers per page), not only
the top 100: the top 100 of a day are the rows with Rang <= 100. Page 1 is
mandatory and retried for about 25 minutes; pages 2..n get a short retry of
their own. When a later page still fails, the pages that were fetched are
stored, the run is marked 'teilweise' and a Telegram warning names the
missing pages: an incomplete long tail is better than a lost day. For the
same reason a single malformed result does not cost the day: a name longer
than its column is truncated, and a result whose ticker or numbers do not fit
the table is left out, named in the Telegram message and the run marked
'teilweise'.

Every run (also failed and skipped ones) is logged to the sammel_lauf table
with its UTC start and end, the API's count and pages, and its status.

A day's stored data is never overwritten: when rows for today already exist,
the run exits quietly (status 0) without calling the API. A later run on the
same day therefore only fetches when the scheduled run failed, which makes a
manual retry or an extra fallback cron entry safe.
"""

import functools
import html
import re
import sys
import time
import traceback
from datetime import date

import mysql.connector
import requests
from dotenv import load_dotenv

from sammel_common import (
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

API_URL = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/{n}"
JOB = "apewisdom"

# Seconds to wait before each retry. Page 1 rides out roughly 25 minutes of
# DNS/network outage (7 attempts); without it there is nothing to store.
# Pages 2..n get 3 attempts each, so a broken page adds about 40 s of waiting.
FETCH_RETRY_DELAYS = (30, 60, 120, 240, 480, 600)
PAGE_RETRY_DELAYS = (10, 30)

# Pause before each page after the first, to keep the crawl polite.
PAGE_PAUSE = 2

# Upper bound on pages fetched per run (5,000 tickers; a busy day has ~12).
MAX_PAGES = 50

RESULT_FIELDS = ("rank", "ticker", "name", "mentions", "upvotes",
                 "rank_24h_ago", "mentions_24h_ago")

# Column limits of daten_sammlung: Name varchar(100), the numbers int(11).
NAME_MAX = 100
INT_MIN, INT_MAX = -2 ** 31, 2 ** 31 - 1
INT_FIELDS = ("rank", "mentions", "upvotes", "rank_24h_ago", "mentions_24h_ago")
NULLABLE_INT_FIELDS = {"mentions_24h_ago"}
INT_PATTERN = re.compile(r"[+-]?[0-9]+")

# Dropped tickers named in the run log and the Telegram message.
DROPPED_LISTED_MAX = 20

DAY_STORED_SQL = "SELECT 1 FROM daten_sammlung WHERE Date = %s LIMIT 1"

# Plain INSERT: stored rows are never updated or replaced. Rows are checked
# against the column limits beforehand (to_rows), so one malformed result
# cannot fail the whole day. A duplicate (Date, Ticker) key means another run
# stored the day meanwhile.
INSERT_SQL = """INSERT INTO daten_sammlung
    (Date, Rang, Ticker, Name, Mentions, Upvotes, rank_24h_ago, mentions_24h_ago)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""

# Server errors on the sammel_lauf insert that must not cost the day's data:
# the table is missing (schema.sql not applied yet) or the user lacks INSERT on it.
RUN_LOG_SKIPPABLE_ERRNOS = {1142, 1146}


def fetch_page(n):
    """One page of the all-stocks list as the decoded JSON object.

    A response that is not a JSON object with a list of complete results is
    treated as garbled (ValueError), so it is retried like a network error.
    """
    resp = requests.get(API_URL.format(n=n), headers={"User-Agent": USER_AGENT},
                        timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError(f"API response for page {n} contains no results list")
    for result in data["results"]:
        if not isinstance(result, dict) or any(f not in result for f in RESULT_FIELDS):
            raise ValueError(f"API response for page {n} contains an incomplete result")
    return data


def fetch_first_page():
    data = fetch_page(1)
    if not data["results"]:
        raise ValueError("API response contains no results")
    return data


def positive_int(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def fetch_all_pages(sleep=time.sleep):
    """Fetch page 1 (mandatory), then pages 2..pages as announced by page 1.

    Returns (results, meta). results holds the API results of all fetched
    pages in page order. meta has count and pages as reported by the API (None
    if missing), seiten_ok (pages fetched with results), fehlende_seiten
    (pages that failed after their retries), bemerkungen (notes for the run
    log), complete (False when pages are missing or not all were requested)
    and start_utc / ende_utc of the crawl. A failure on page 1 is raised.
    """
    start_utc = utc_now()
    first = retry(fetch_first_page, FETCH_RETRY_DELAYS, is_transient_fetch_error,
                  "apewisdom.io fetch", sleep)
    results = list(first["results"])
    count = positive_int(first.get("count"))
    pages = positive_int(first.get("pages"))
    seiten_ok, missing, notes, complete = 1, [], [], True

    if pages is None:
        notes.append("API meldet keine Seitenzahl; nur Seite 1 abgerufen")
        complete = False
        last = 1
    elif pages > MAX_PAGES:
        notes.append(f"API meldet {pages} Seiten; nur {MAX_PAGES} abgerufen")
        complete = False
        last = MAX_PAGES
    else:
        last = pages

    for n in range(2, last + 1):
        sleep(PAGE_PAUSE)
        try:
            data = retry(functools.partial(fetch_page, n), PAGE_RETRY_DELAYS,
                         is_transient_fetch_error, f"apewisdom.io fetch page {n}", sleep)
        except Exception as exc:
            log(f"Page {n} not fetched: {short_reason(exc)}")
            missing.append(n)
            continue
        if not data["results"]:
            # The list shrank while it was being crawled: later pages are empty too.
            notes.append(f"Seite {n} leer, Abruf beendet")
            break
        seiten_ok += 1
        results.extend(data["results"])

    if missing:
        complete = False
    meta = {"count": count, "pages": pages, "seiten_ok": seiten_ok,
            "fehlende_seiten": missing, "bemerkungen": notes, "complete": complete,
            "start_utc": start_utc, "ende_utc": utc_now()}
    return results, meta


def to_int(value):
    """value as an int that fits an INT column, or None. A whole number sent
    as a string is accepted (the column would take it too); bool is not."""
    if isinstance(value, str) and INT_PATTERN.fullmatch(value.strip()):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not INT_MIN <= value <= INT_MAX:
        return None
    return value


def valid_row(r, day):
    """The daten_sammlung row for an API result, or None if it does not fit
    the table: the ticker is not a string of 1..TICKER_MAX characters, the
    name is neither a string nor null, or a number is not a valid INT (only
    mentions_24h_ago may be null). A name longer than NAME_MAX is truncated."""
    ticker, name = r["ticker"], r["name"]
    if not isinstance(ticker, str) or not ticker.strip() or len(ticker) > TICKER_MAX:
        return None
    if name is not None and not isinstance(name, str):
        return None
    numbers = {}
    for field in INT_FIELDS:
        if r[field] is None and field in NULLABLE_INT_FIELDS:
            numbers[field] = None
            continue
        numbers[field] = to_int(r[field])
        if numbers[field] is None:
            return None
    if name is not None and len(name) > NAME_MAX:
        log(f"Name of {ticker!r} truncated to {NAME_MAX} characters")
        name = name[:NAME_MAX]
    return (day, numbers["rank"], ticker, name, numbers["mentions"], numbers["upvotes"],
            numbers["rank_24h_ago"], numbers["mentions_24h_ago"])


def to_rows(results, day):
    """(rows, dropped): one row per ticker, and the tickers of the results
    left out because they do not fit the table (see valid_row).

    A ticker listed twice keeps its first (best-ranked) valid entry. Tickers
    are compared case-insensitively, as the table's _ci collation does for the
    (Date, Ticker) primary key."""
    rows, dropped, seen = [], [], set()
    for r in results:
        row = valid_row(r, day)
        if row is None:
            log(f"Invalid API result skipped: {r!r}")
            dropped.append(r["ticker"])
            continue
        key = row[2].casefold()
        if key in seen:
            log(f"Duplicate ticker {row[2]!r} in API response skipped")
            continue
        seen.add(key)
        rows.append(row)
    return rows, dropped


def day_is_stored(cursor, day):
    cursor.execute(DAY_STORED_SQL, (day,))
    return bool(cursor.fetchall())


def today_already_stored(day):
    db = connect_db()
    try:
        return day_is_stored(db.cursor(), day)
    finally:
        close_quietly(db)


def write_rows(rows, day, run):
    """Insert all rows and the run's sammel_lauf entry in a single transaction.

    Returns (rows inserted, run log error), or None when data for the day was
    stored in the meantime (then nothing is written). The run log error is
    None, or the reason the sammel_lauf entry could not be added because the
    table is missing or not writable; the data is committed anyway.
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
        run_log_error = None
        try:
            insert_run(cursor, {**run, "zeilen": count})
        except mysql.connector.Error as exc:
            if exc.errno not in RUN_LOG_SKIPPABLE_ERRNOS:
                raise
            # Only the failed statement is undone; the rows stay in the transaction.
            run_log_error = short_reason(exc)
            log(f"Run log (sammel_lauf) not written: {run_log_error}")
        db.commit()
        return count, run_log_error
    except BaseException:
        rollback_quietly(db)
        raise
    finally:
        close_quietly(db)


def page_summary(meta):
    pages = meta["pages"] if meta["pages"] is not None else "?"
    count = meta["count"] if meta["count"] is not None else "?"
    return f"{meta['seiten_ok']}/{pages} Seiten, count {count}"


def dropped_note(dropped):
    listed = ", ".join(repr(t) for t in dropped[:DROPPED_LISTED_MAX])
    more = ", ..." if len(dropped) > DROPPED_LISTED_MAX else ""
    return f"{len(dropped)} ungültige Zeilen verworfen: {listed}{more}"


def run_notes(meta, stored, dropped):
    """Remarks for the run log: missing pages, dropped results, crawl notes,
    count mismatch."""
    notes = []
    if meta["fehlende_seiten"]:
        notes.append("Seiten fehlen: " + ", ".join(map(str, meta["fehlende_seiten"])))
    if dropped:
        notes.append(dropped_note(dropped))
    notes.extend(meta["bemerkungen"])
    if meta["count"] is not None and stored != meta["count"]:
        notes.append(f"count {meta['count']}, gespeichert {stored}")
    return "; ".join(notes) or None


def main(sleep=time.sleep):
    load_dotenv()
    today = date.today()
    run = {"job": JOB, "datum": today, "start_utc": utc_now()}
    try:
        if retry(lambda: today_already_stored(today), DB_RETRY_DELAYS,
                 is_transient_db_error, "Database check", sleep):
            log(f"Data for {today} is already stored; nothing to do.")
            record_run({**run, "ende_utc": utc_now(), "status": "uebersprungen",
                        "bemerkung": "Tag schon gespeichert"})
            return 0
        results, meta = fetch_all_pages(sleep)
        rows, dropped = to_rows(results, today)
        if not rows:
            raise ValueError(f"API response contains no valid results ({dropped_note(dropped)})")
        log(f"{len(rows)} tickers from {page_summary(meta)}")
        complete = meta["complete"] and not dropped
        run.update(status="ok" if complete else "teilweise",
                   ende_utc=meta["ende_utc"], api_count=meta["count"],
                   api_pages=meta["pages"], seiten_ok=meta["seiten_ok"],
                   bemerkung=run_notes(meta, len(rows), dropped))
        written = retry(lambda: write_rows(rows, today, run), DB_RETRY_DELAYS,
                        is_transient_db_error, "Database write", sleep)
    except Exception as exc:
        traceback.print_exc()
        log("Update failed.")
        send_telegram_msg(
            "Update fehlgeschlagen: keine Daten gespeichert!\n"
            f"Grund: {html.escape(short_reason(exc))}",
            sleep,
        )
        record_run({**run, "ende_utc": utc_now(), "status": "fehler",
                    "bemerkung": short_reason(exc)})
        return 1

    if written is None:
        log(f"Data for {today} was stored by another run meanwhile; nothing written.")
        record_run({**run, "ende_utc": utc_now(), "status": "uebersprungen",
                    "bemerkung": "Tag von einem anderen Lauf gespeichert"})
        return 0
    count, run_log_error = written
    log(f"{count} Datensätze wurden eingefügt ({page_summary(meta)}).")
    if complete:
        message = (f"Update durchgeführt: {count} Datensätze erfolgreich in MYSQL "
                   f"gespeichert! ({page_summary(meta)})")
    else:
        message = (f"Update unvollständig: {count} Datensätze in MYSQL gespeichert "
                   f"({page_summary(meta)}).\n{html.escape(run['bemerkung'] or '')}")
    if run_log_error:
        message += ("\nWarnung: Lauf nicht in sammel_lauf protokolliert: "
                    f"{html.escape(run_log_error)}")
    send_telegram_msg(message, sleep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
