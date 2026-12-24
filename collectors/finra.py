"""Nightly FINRA short data: daily short volume and short interest.

Runs from cron at 02:20 Berlin, i.e. 20:20 (or 21:20) New York time of the
US trading day just ended. Both datasets are free, need no account and are
for your own non-commercial use under FINRA's terms of use. One collector_run
entry (job 'finra') per run.

Short volume   Reg SHO daily short sale volume from FINRA's CDN, one file per
               trading day for NMS (exchange-listed) stocks (CNMSshvol) and one
               for OTC stocks (FORFshvol). Volume of trades sold short that were
               reported to FINRA's facilities (off-exchange trades), next to
               the total volume reported there: trading data, not borrow data
               and not short interest. Stored in finra_short_volume for the
               tickers collected in apewisdom_daily on the same calendar day
               (the 16:00 Berlin collection is 10:00 New York time of that
               trading day) plus SPY and IWM. The last finished trading day
               is fetched, and missed days of the last SV_LOOKBACK_DAYS days
               are caught up.
Short interest Consolidated short interest (exchange-listed and OTC) per
               settlement date, twice a month (the 15th and the month end, or
               the trading day before). FINRA publishes it 7 trading days
               after the settlement date; its CDN file appears a few days
               later. Each run looks for settlement dates published within the
               last SI_LOOKBACK_DAYS days that are not stored yet, and stores
               them for every ticker collected so far plus SPY and IWM, with
               the publication date (published): analyses must not use a
               value before that day. When a wanted ticker has no row for the
               newest published settlement date (collected for the first time
               after it was stored, or not in FINRA's file), that one file is
               downloaded again and the tickers found are added
               (reconstructed = 1): at most one extra download per run.

A weekend, a market holiday or a file not published yet is not an error (run
status 'skipped' when nothing is stored); a file still missing a few
days after it was due is reported. Rows are written with plain INSERTs and
never updated; a stored key is skipped. Telegram only for failed or partial
runs; the exit status is non-zero when the run failed.

    python3 -m collectors.finra   # the last finished US trading day (cron)

A single missed day is fetched by hand with
`python3 -m backfill.backfill_finra --from D --to D`.
"""

import argparse
import calendar
import csv
import html
import sys
import time
import traceback
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from functools import lru_cache

import requests
from dotenv import load_dotenv

from collectors.collector_common import (
    DB_RETRY_DELAYS,
    HTTP_TIMEOUT,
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
from collectors.market_sources import (
    ALL_TICKERS_SQL,
    DAY_TICKERS_SQL,
    NEW_YORK,
    fetch_column,
    insert_new,
    ticker_key,
    wanted_tickers,
)

JOB = "finra"

CDN_BASE = "https://cdn.finra.org/equity"
SHORT_VOLUME_URL = CDN_BASE + "/regsho/daily/{file}shvol{ymd}.txt"
# NMS stocks (exchange-listed, all FINRA trade reporting facilities) and OTC
# stocks (OTC Reporting Facility); the two files never list the same symbol.
SHORT_VOLUME_FILES = ("CNMS", "FORF")
SHORT_INTEREST_URL = CDN_BASE + "/otcmarket/biweekly/shrt{ymd}.csv"

# FINRA's daily files are on the CDN from about 17:15 New York time; the
# 02:20 Berlin run is 20:20 (or 21:20) New York time.
FILE_READY_NY = dtime(19, 0)

# Polite pacing: seconds before every request to FINRA.
REQUEST_INTERVAL = 1.0
# Seconds before each retry of a failed download (about 7.5 minutes).
FETCH_RETRY_DELAYS = (30, 60, 120, 240)

# Missed short-volume days of this many calendar days are caught up; a file
# more than SV_LATE_DAYS trading days overdue is reported.
SV_LOOKBACK_DAYS = 10
SV_LATE_DAYS = 2

# FINRA publishes short interest this many trading days after the settlement
# date (2 to the reporting deadline, 5 more to publication).
PUBLICATION_TRADING_DAYS = 7
# Settlement dates published within this many days are looked for; older
# ones are the backfill's job.
SI_LOOKBACK_DAYS = 30
# FINRA's CDN file appears some days after the publication date (it seems to
# be refreshed weekly, on Mondays); a file missing longer than this is reported.
SI_CDN_GRACE_DAYS = 14

# Markets on which FINRA's short interest file lists share classes, written
# without separator (BRK.B is 'BRKB' on NYSE); see match_rows(). Elsewhere a
# joined symbol is another security (BRKC on ARCA is an ETF).
CLASS_SUFFIX_MARKETS = frozenset({"NYSE", "AMEX"})

SV_HEADER = ("Date", "Symbol", "ShortVolume", "ShortExemptVolume", "TotalVolume", "Market")
SI_FIELDS = ("settlementDate", "symbolCode", "marketClassCode", "currentShortPositionQuantity",
             "previousShortPositionQuantity", "averageDailyVolumeQuantity",
             "daysToCoverQuantity", "revisionFlag", "stockSplitFlag")

SV_INSERT_SQL = """INSERT INTO finra_short_volume
    (Date, Ticker, short_volume, short_exempt_volume, total_volume, market,
     fetched_utc, reconstructed)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""
SI_INSERT_SQL = """INSERT INTO finra_short_interest
    (settlement_date, Ticker, short_interest, short_interest_prev, avg_daily_volume,
     days_to_cover, market, revised, split, published, file_time_utc,
     fetched_utc, reconstructed)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
SV_DAYS_STORED_SQL = "SELECT DISTINCT Date FROM finra_short_volume WHERE Date >= %s"
SI_STORED_SQL = ("SELECT DISTINCT settlement_date FROM finra_short_interest "
                 "WHERE settlement_date >= %s")
SI_TICKERS_SQL = "SELECT Ticker FROM finra_short_interest WHERE settlement_date = %s"

SV_DECIMAL = Decimal("0.000001")
DAYS_TO_COVER_DECIMAL = Decimal("0.01")


class IncompleteFile(ValueError):
    """The downloaded file is truncated or not the expected format (retried)."""


# --------------------------------------------------------------------------
# US trading calendar (NYSE holidays; FINRA counts the same business days)
# --------------------------------------------------------------------------

def easter(year):
    """Easter Sunday (Gregorian calendar, anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def nth_weekday(year, month, weekday, n):
    """The n-th weekday (0 = Monday) of the month; n = -1 is the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year, month, calendar.monthrange(year, month)[1])
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def observed(day):
    """A fixed holiday on a Saturday is observed on Friday, on a Sunday on Monday."""
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


@lru_cache(maxsize=None)
def market_holidays(year):
    """The NYSE full-day holidays of the year (by rule; unscheduled closures
    such as a national day of mourning are not known in advance)."""
    holidays = {
        nth_weekday(year, 1, 0, 3),               # Martin Luther King Jr. Day
        nth_weekday(year, 2, 0, 3),               # Washington's Birthday
        easter(year) - timedelta(days=2),         # Good Friday
        nth_weekday(year, 5, 0, -1),              # Memorial Day
        observed(date(year, 7, 4)),               # Independence Day
        nth_weekday(year, 9, 0, 1),               # Labor Day
        nth_weekday(year, 11, 3, 4),              # Thanksgiving
        observed(date(year, 12, 25)),             # Christmas
    }
    new_year = date(year, 1, 1)
    # On a Saturday it is not observed: the NYSE stays open on 31 December.
    if new_year.weekday() != 5:
        holidays.add(observed(new_year))
    if year >= 2022:
        holidays.add(observed(date(year, 6, 19)))  # Juneteenth
    return frozenset(holidays)


def is_trading_day(day):
    return day.weekday() < 5 and day not in market_holidays(day.year)


def trading_day_on_or_before(day):
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def add_trading_days(day, count):
    while count > 0:
        day += timedelta(days=1)
        if is_trading_day(day):
            count -= 1
    return day


def trading_days(first, last):
    day, result = first, []
    while day <= last:
        if is_trading_day(day):
            result.append(day)
        day += timedelta(days=1)
    return result


def last_finished_trading_day(now_utc=None):
    """The newest US trading day whose short volume files should be out at now_utc."""
    now_utc = now_utc or datetime.now(timezone.utc)
    ny = now_utc.astimezone(NEW_YORK)
    day = ny.date() if ny.time() >= FILE_READY_NY else ny.date() - timedelta(days=1)
    return trading_day_on_or_before(day)


def new_york_today(now_utc=None):
    return (now_utc or datetime.now(timezone.utc)).astimezone(NEW_YORK).date()


def settlement_dates(first, last):
    """FINRA's short interest settlement dates between first and last: the
    15th and the last day of each month, or the trading day before."""
    result = []
    year, month = first.year, first.month
    while date(year, month, 1) <= last:
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        for day in (date(year, month, 15), month_end):
            settlement = trading_day_on_or_before(day)
            if first <= settlement <= last:
                result.append(settlement)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return result


def publication_date(settlement):
    """The day FINRA publishes the short interest of a settlement date.

    FINRA's schedule: reporting deadline 2 trading days after the settlement
    date, publication 5 trading days after that. The rule gives every
    publication date of FINRA's published schedules for 2025 to 2027. An
    unscheduled market closure is not known to it.
    """
    return add_trading_days(settlement, PUBLICATION_TRADING_DAYS)


# --------------------------------------------------------------------------
# Download and parsing
# --------------------------------------------------------------------------

def is_transient_finra_error(exc):
    """Network errors, garbled files, 429 and 5xx are retried; other HTTP
    errors are not."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        return status == 429 or status >= 500
    return is_transient_fetch_error(exc)


def file_key(symbol):
    """Match key of a FINRA symbol. Share classes are written BRK/B (short
    volume) and are matched like the ApeWisdom spelling BRK.B. The case is
    kept, so a preferred series (BFHpA) never matches an ApeWisdom ticker."""
    return symbol.strip().replace("/", ".").replace(" ", ".")


def parse_volume(value):
    """A non-negative volume (FINRA reports fractional shares) as a Decimal."""
    try:
        number = Decimal(value.strip())
    except InvalidOperation:
        raise ValueError(f"not a volume: {value!r}") from None
    if not number.is_finite() or number < 0:
        raise ValueError(f"not a volume: {value!r}")
    return number.quantize(SV_DECIMAL)


def parse_short_volume(text, day):
    """Parse a Reg SHO daily file into {file_key: (short, exempt, total, market)}.

    The file starts with the header line and ends with a line holding only
    the number of data lines. A missing header or trailer, a count that does
    not match or a line of another day raises IncompleteFile / ValueError.
    Of a symbol listed twice the first line wins. A file without data lines
    gives {}.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or tuple(lines[0].split("|")) != SV_HEADER:
        raise IncompleteFile("FINRA short volume file has no header line")
    if len(lines) < 2 or not lines[-1].isdigit():
        raise IncompleteFile("FINRA short volume file has no line count at the end (truncated)")
    data = lines[1:-1]
    if len(data) != int(lines[-1]):
        raise IncompleteFile(f"FINRA short volume file has {len(data)} data lines, "
                             f"the trailer says {lines[-1]}")
    ymd = day.strftime("%Y%m%d")
    rows = {}
    for line in data:
        fields = line.split("|")
        if len(fields) != len(SV_HEADER):
            raise IncompleteFile(f"FINRA short volume line has {len(fields)} fields: "
                                 f"{line[:60]!r}")
        if fields[0] != ymd:
            raise ValueError(f"FINRA short volume line of {fields[0]}, expected {ymd}")
        key = file_key(fields[1])
        if key and key not in rows:
            rows[key] = (parse_volume(fields[2]), parse_volume(fields[3]),
                         parse_volume(fields[4]), fields[5].strip() or None)
    return rows


def parse_int(value):
    value = value.strip()
    if not value:
        return None
    try:
        return int(Decimal(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"not a number: {value!r}") from None


def parse_days_to_cover(value):
    value = value.strip()
    if not value:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"not a number: {value!r}") from None
    if not number.is_finite():
        raise ValueError(f"not a number: {value!r}")
    return number.quantize(DAYS_TO_COVER_DECIMAL)


def split_si_lines(text):
    """The '|'-separated records of a short interest file. Newer files quote
    every field ("A"|"B"), older ones do not; an unquoted file is split
    plainly so a quote inside an issue name cannot shift the fields."""
    lines = [line for line in text.splitlines() if line.strip()]
    if lines and lines[0].startswith('"'):
        return list(csv.reader(lines, delimiter="|"))
    return [line.split("|") for line in lines]


def parse_short_interest(text, settlement):
    """Parse a short interest file into {file_key: record dict}.

    The header names the fields; every line must have as many fields as the
    header and the requested settlement date. A file without data lines
    raises IncompleteFile. Of a symbol listed twice the first line wins.
    """
    records = split_si_lines(text)
    header = [name.strip() for name in records[0]] if records else []
    missing = [name for name in SI_FIELDS if name not in header]
    if missing:
        raise IncompleteFile(f"FINRA short interest file lacks fields: {', '.join(missing)}")
    col = {name: header.index(name) for name in SI_FIELDS}
    rows = {}
    for record in records[1:]:
        if len(record) != len(header):
            raise IncompleteFile(f"FINRA short interest line has {len(record)} fields: "
                                 f"{'|'.join(record)[:60]!r}")
        value = {name: record[i].strip() for name, i in col.items()}
        if value["settlementDate"] != settlement.isoformat():
            raise ValueError(f"FINRA short interest line of {value['settlementDate']}, "
                             f"expected {settlement}")
        key = file_key(value["symbolCode"])
        current = parse_int(value["currentShortPositionQuantity"])
        if not key or key in rows or current is None:
            continue
        rows[key] = {
            "short_interest": current,
            "prev": parse_int(value["previousShortPositionQuantity"]),
            "avg_volume": parse_int(value["averageDailyVolumeQuantity"]),
            "days_to_cover": parse_days_to_cover(value["daysToCoverQuantity"]),
            "market": value["marketClassCode"] or None,
            "revised": int(value["revisionFlag"].upper() == "R"),
            "split": int(value["stockSplitFlag"].upper() == "S"),
        }
    if not rows:
        raise IncompleteFile("FINRA short interest file has no data lines")
    return rows


def last_modified_utc(resp):
    """The response's Last-Modified time as naive UTC, None if absent."""
    value = (getattr(resp, "headers", None) or {}).get("Last-Modified")
    if not value:
        return None
    try:
        stamp = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp


class FinraClient:
    """FINRA CDN downloads with polite pacing and retry. FINRA's CDN answers
    403 (or 404) for a file that does not exist (yet): that is None, not an
    error."""

    def __init__(self, sleep=time.sleep, session=None):
        self.sleep = sleep
        self.session = session or requests
        self.requests = 0

    def _get_once(self, url, parse):
        self.sleep(REQUEST_INTERVAL)
        self.requests += 1
        resp = self.session.get(url, headers={"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT)
        if resp.status_code in (403, 404):
            return None
        resp.raise_for_status()
        return parse(resp)

    def get(self, url, parse, label):
        # Parsing is part of the attempt: a truncated file is downloaded again.
        return retry(lambda: self._get_once(url, parse), FETCH_RETRY_DELAYS,
                     is_transient_finra_error, label, self.sleep)

    def short_volume(self, day):
        """{file_key: (short, exempt, total, market)} of both files of the day
        and the newest file time; None while a file is not published."""
        rows, newest = {}, None
        for name in SHORT_VOLUME_FILES:
            url = SHORT_VOLUME_URL.format(file=name, ymd=day.strftime("%Y%m%d"))
            result = self.get(url, lambda r: (parse_short_volume(
                r.content.decode("utf-8", "replace"), day), last_modified_utc(r)),
                f"FINRA {name} {day}")
            if result is None:
                return None
            for key, value in result[0].items():
                rows.setdefault(key, value)
            if result[1] and (newest is None or result[1] > newest):
                newest = result[1]
        return rows, newest

    def short_interest(self, settlement):
        """({file_key: record}, file time) of the settlement date, None while
        the file is not on the CDN."""
        url = SHORT_INTEREST_URL.format(ymd=settlement.strftime("%Y%m%d"))
        return self.get(url, lambda r: (parse_short_interest(
            r.content.decode("utf-8", "replace"), settlement), last_modified_utc(r)),
            f"FINRA short interest {settlement}")


# --------------------------------------------------------------------------
# Rows
# --------------------------------------------------------------------------

def match_rows(file_rows, wanted, joined_classes=False):
    """[(ApeWisdom ticker, file record)] for the wanted tickers in the file,
    and the wanted tickers not found.

    Exact spelling first (BRK.B = BRK/B). With joined_classes (the short
    interest file, which writes a class without separator: BRKB), a dotted
    ticker not found otherwise takes the joined symbol if that is listed on
    NYSE or AMEX (the only markets whose symbols carry a joined class; ABCB on
    Nasdaq or BRKC on ARCA is another security) and is not itself a wanted
    ticker.
    """
    found, missing = [], []
    for key, ticker in wanted.items():
        record = file_rows.get(key)
        if record is None and joined_classes and "." in key:
            joined = key.replace(".", "")
            candidate = file_rows.get(joined)
            if (candidate is not None and joined not in wanted
                    and candidate["market"] in CLASS_SUFFIX_MARKETS):
                record = candidate
        if record is None:
            missing.append(ticker)
        else:
            found.append((ticker, record))
    return found, missing


def short_volume_rows(file_rows, wanted, day, fetched_utc, reconstructed):
    """finra_short_volume rows of the wanted tickers, and the tickers missing."""
    found, missing = match_rows(file_rows, wanted)
    rows = [(day, ticker, short, exempt, total, market, fetched_utc, reconstructed)
            for ticker, (short, exempt, total, market) in found]
    return rows, missing


def missing_tickers(wanted, stored):
    """The wanted tickers (ApeWisdom spelling) without a stored row."""
    have = {ticker_key(t) for t in stored}
    return {t for k, t in wanted.items() if k not in have}


def short_interest_rows(file_rows, wanted, settlement, file_time_utc, fetched_utc, reconstructed,
                        only=None):
    """finra_short_interest rows of the wanted tickers (with only: of those of
    them in only), and the tickers missing."""
    found, missing = match_rows(file_rows, wanted, joined_classes=True)
    if only is not None:
        found = [(ticker, r) for ticker, r in found if ticker in only]
    published = publication_date(settlement)
    rows = [(settlement, ticker, r["short_interest"], r["prev"], r["avg_volume"],
             r["days_to_cover"], r["market"], r["revised"], r["split"], published,
             file_time_utc, fetched_utc, reconstructed)
            for ticker, r in found]
    return rows, missing


def file_time_text(stamp):
    return f"{stamp:%Y-%m-%d %H:%M:%S} UTC" if stamp else None


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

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


def insert_batches(cursor, batches):
    """Insert every (sql, rows) batch (stored keys skipped); rows inserted."""
    return sum(insert_new(cursor, sql, rows)[0] for sql, rows in batches)


# --------------------------------------------------------------------------
# The nightly run
# --------------------------------------------------------------------------

def due_volume_days(target, stored):
    """Trading days of the last SV_LOOKBACK_DAYS up to target not stored yet."""
    return [d for d in trading_days(target - timedelta(days=SV_LOOKBACK_DAYS), target)
            if d not in stored]


def due_settlements(today, stored):
    """Settlement dates published in the last SI_LOOKBACK_DAYS not stored yet."""
    first = today - timedelta(days=SI_LOOKBACK_DAYS)
    candidates = settlement_dates(first - timedelta(days=31), today)
    return [s for s in candidates
            if first <= publication_date(s) <= today and s not in stored]


def newest_published_settlement(today):
    return max(s for s in settlement_dates(today - timedelta(days=62), today)
               if publication_date(s) <= today)


def load_inputs(cursor, target, today, newest):
    stored_days = set(fetch_column(cursor, SV_DAYS_STORED_SQL,
                                   (target - timedelta(days=SV_LOOKBACK_DAYS),)))
    stored_si = set(fetch_column(cursor, SI_STORED_SQL,
                                 (today - timedelta(days=SI_LOOKBACK_DAYS + 31),)))
    wanted = wanted_tickers(fetch_column(cursor, ALL_TICKERS_SQL))
    stored_newest = fetch_column(cursor, SI_TICKERS_SQL, (newest,))
    return stored_days, stored_si, wanted, missing_tickers(wanted, stored_newest)


def collect_short_volume(days, target, client, sleep, batches, notes, problems):
    """Fetch the due short-volume days into batches; returns the newest file time.

    A day before target is caught up afterwards and marked reconstructed = 1."""
    newest = None
    for day in days:
        result = client.short_volume(day)
        if result is None:
            late = len(trading_days(day + timedelta(days=1), target))
            if late > SV_LATE_DAYS:
                problems.append(f"short volume {day} still missing on FINRA's CDN")
            else:
                notes.append(f"short volume {day} not published yet")
            continue
        file_rows, file_time = result
        collected = db_call(lambda c: fetch_column(c, DAY_TICKERS_SQL, (day,)), sleep,
                            "Database read")
        wanted = wanted_tickers(collected)
        rows, missing = short_volume_rows(file_rows, wanted, day, utc_now(),
                                          int(day != target))
        batches.append((SV_INSERT_SQL, rows))
        note = f"short volume {day}: {len(rows)} of {len(wanted)} tickers"
        if not collected:
            note += " (no ApeWisdom tickers, benchmarks only)"
        notes.append(note)
        log(f"{note}; not in FINRA's files: {', '.join(missing[:30])}"
            f"{', ...' if len(missing) > 30 else ''}")
        if file_time and (newest is None or file_time > newest):
            newest = file_time
    return newest


def collect_short_interest(settlements, refill, wanted, today, client, batches, notes,
                           problems):
    """Fetch the due settlement dates into batches, then refill = (newest
    settlement date, its missing tickers) if given."""
    for settlement in settlements:
        published = publication_date(settlement)
        result = client.short_interest(settlement)
        if result is None:
            if (today - published).days > SI_CDN_GRACE_DAYS:
                problems.append(f"short interest {settlement} (published {published}) "
                                "still missing on FINRA's CDN")
            else:
                notes.append(f"short interest {settlement} not on the CDN yet")
            continue
        file_rows, file_time = result
        rows, _ = short_interest_rows(file_rows, wanted, settlement, file_time, utc_now(), 0)
        batches.append((SI_INSERT_SQL, rows))
        notes.append(f"short interest {settlement}: {len(rows)} of {len(wanted)} tickers")
    if refill:
        settlement, missing = refill
        result = client.short_interest(settlement)
        if result is None:
            notes.append(f"short interest {settlement} for the refill not on the CDN")
            return
        file_rows, file_time = result
        rows, _ = short_interest_rows(file_rows, wanted, settlement, file_time, utc_now(), 1,
                                      only=missing)
        batches.append((SI_INSERT_SQL, rows))
        notes.append(f"short interest {settlement} refilled: {len(rows)} of {len(missing)} "
                     "missing tickers")


def collect(target, today, client, sleep):
    """Run the job; returns (status, log line, notes) and writes the run entry."""
    run = {"job": JOB, "collection_date": target, "start_utc": utc_now()}
    newest = newest_published_settlement(today)
    stored_days, stored_si, wanted, missing = db_call(
        lambda c: load_inputs(c, target, today, newest), sleep, "Database read")
    days = due_volume_days(target, stored_days)
    settlements = due_settlements(today, stored_si)
    refill = (newest, missing) if missing and newest not in settlements else None
    if not days and not settlements and not refill:
        note = f"short volume up to {target} and short interest already stored"
        record_run({**run, "end_utc": utc_now(), "status": "skipped", "remark": note})
        return "skipped", f"Nothing to do: {note}.", None

    batches, notes, problems = [], [], []
    file_time = None
    try:
        file_time = collect_short_volume(days, target, client, sleep, batches, notes, problems)
    except Exception as exc:
        traceback.print_exc()
        problems.append(f"short volume failed: {short_reason(exc, 150)}")
    try:
        collect_short_interest(settlements, refill, wanted, today, client, batches, notes,
                               problems)
    except Exception as exc:
        traceback.print_exc()
        problems.append(f"short interest failed: {short_reason(exc, 150)}")

    rows = sum(len(r) for _, r in batches)
    if problems:
        status = "partial" if rows else "failed"
    else:
        status = "ok" if rows else "skipped"
    remark = "; ".join(problems + notes)
    run.update(status=status, source_timestamp=file_time_text(file_time), remark=remark)
    if batches:
        def write(cursor):
            count = insert_batches(cursor, batches)
            insert_run(cursor, {**run, "end_utc": utc_now(), "rows_written": count})
            return count
        count = db_call(write, sleep, "Database write")
    else:
        count = 0
        record_run({**run, "end_utc": utc_now(), "rows_written": 0})
    return status, f"{count} FINRA rows stored (status {status}): {remark}", remark


def main(argv=None, sleep=time.sleep):
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)

    load_dotenv()
    target = last_finished_trading_day()
    today = new_york_today()
    start = utc_now()
    try:
        status, message, notes = collect(target, today, FinraClient(sleep=sleep), sleep)
    except Exception as exc:
        traceback.print_exc()
        log("FINRA run failed.")
        send_telegram_msg(f"FINRA {target} failed!\n"
                          f"Reason: {html.escape(short_reason(exc))}", sleep)
        record_run({"job": JOB, "collection_date": target, "start_utc": start, "end_utc": utc_now(),
                    "status": "failed", "remark": short_reason(exc)})
        return 1
    log(message)
    if status == "failed":
        send_telegram_msg(f"FINRA {target} failed!\n{html.escape(notes or '')}", sleep)
        return 1
    if status == "partial":
        send_telegram_msg(f"FINRA {target} incomplete.\n{html.escape(notes or '')}", sleep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
