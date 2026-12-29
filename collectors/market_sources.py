"""Market-data sources shared by market_data.py, shares.py and the backfills.

- Massive (formerly Polygon.io), Stocks Basic plan: Grouped Daily, splits,
  dividends and Ticker Overview. The free plan allows 5 calls per minute; every
  Massive call of every script goes through one pacing rule (MassivePacer),
  which is shared between processes through a lock file, so two jobs running
  at the same time still stay below the limit together.
- SEC EDGAR: the ticker -> CIK list, the daily filing index and the XBRL
  companyfacts (share counts with their filing date).

The API key is read from MASSIVE_API_KEY in .env and sent in the
Authorization header only, so it never appears in a URL, a log line or an
error message. SEC requires a User-Agent with contact information; it is read
from SEC_USER_AGENT in .env, with a generic default without personal data.
"""

import fcntl
import math
import os
import tempfile
import time
from datetime import datetime, time as dtime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import mysql.connector
import requests

from collectors.collector_common import DUPLICATE_KEY_ERRNO, HTTP_TIMEOUT, TICKER_MAX, log, retry

NEW_YORK = ZoneInfo("America/New_York")
BERLIN = ZoneInfo("Europe/Berlin")

BENCHMARKS = ("SPY", "IWM")

# --------------------------------------------------------------------------
# Massive
# --------------------------------------------------------------------------

MASSIVE_BASE = "https://api.massive.com"
GROUPED_DAILY_PATH = "/v2/aggs/grouped/locale/us/market/stocks/{day}"
SPLITS_PATH = "/stocks/v1/splits"
DIVIDENDS_PATH = "/stocks/v1/dividends"
TICKER_OVERVIEW_PATH = "/v3/reference/tickers/{ticker}"

# The free plan's day aggregates are available from 20:15 New York time.
DATA_READY_NY = dtime(20, 15)

# 5 calls per minute: at least 13 s between any two Massive calls, across all
# processes (5 calls never fit into less than 52 s, a 6th comes after 65 s).
MASSIVE_MIN_INTERVAL = 13.0
DEFAULT_PACING_FILE = os.path.join(tempfile.gettempdir(), "apewisdom-massive-pacing")

# Seconds before each retry of a failed Massive call (about 8.5 minutes).
MASSIVE_RETRY_DELAYS = (30, 60, 120, 300)

# Upper bound on pages followed via next_url, so a looping cursor cannot run forever.
MAX_NEXT_PAGES = 100
CORPORATE_ACTION_PAGE_LIMIT = 5000

# --------------------------------------------------------------------------
# SEC EDGAR
# --------------------------------------------------------------------------

SEC_USER_AGENT_ENV = "SEC_USER_AGENT"
# SEC rejects a bare product name; an e-mail-like contact on the reserved
# example.org domain is accepted and contains no personal data.
DEFAULT_SEC_USER_AGENT = "apewisdom-sentiment-warehouse research-collector admin@example.org"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_DAILY_INDEX_URL = ("https://www.sec.gov/Archives/edgar/daily-index/"
                       "{year}/QTR{quarter}/master.{ymd}.idx")
SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
# SEC allows 10 requests per second.
SEC_MIN_INTERVAL = 0.12
SEC_RETRY_DELAYS = (10, 30, 60)

# Reports whose cover page carries the share count.
SHARE_FORMS = frozenset({"10-Q", "10-K", "20-F", "40-F",
                         "10-Q/A", "10-K/A", "20-F/A", "40-F/A"})

# Share-count concepts stored in edgar_shares: the cover-page count first; the
# balance-sheet count is used only for issuers without any cover-page fact.
DEI_SHARES = "dei:EntityCommonStockSharesOutstanding"
GAAP_SHARES = "us-gaap:CommonStockSharesOutstanding"
SHARE_CONCEPTS = (DEI_SHARES, GAAP_SHARES)

# --------------------------------------------------------------------------
# SQL shared by several jobs
# --------------------------------------------------------------------------

DAY_TICKERS_SQL = "SELECT Ticker FROM apewisdom_daily WHERE Date = %s ORDER BY `Rank`, Ticker"
ALL_TICKERS_SQL = "SELECT DISTINCT Ticker FROM apewisdom_daily"

# Price coverage of the Reddit top 100: the nightly prices job and the price
# backfill store a ticker's day price on every trading day from TOP_DAYS_BEFORE
# trading days before to TOP_DAYS_AFTER trading days after each day it was in
# the top TOP_RANK, also once it is no longer collected. So the 20-day outcome
# of every top-100 entry can be recomputed from price_daily
# (research/market-cap-curve). The rule is applied by market_data.top_tickers.
TOP_RANK = 100
TOP_DAYS_BEFORE = 5
TOP_DAYS_AFTER = 20
TOP_TICKERS_SQL = """SELECT DISTINCT Ticker FROM apewisdom_daily
    WHERE `Rank` <= %s AND Date >= %s AND Date <= %s ORDER BY Ticker"""

PRICE_INSERT_SQL = """INSERT INTO price_daily
    (Date, Ticker, source, open_, high_, low_, close_, volume, vwap, trades,
     fetched_utc, reconstructed)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
PRICE_DAY_STORED_SQL = "SELECT 1 FROM price_daily WHERE Date = %s AND source = %s LIMIT 1"

CORPORATE_ACTION_INSERT_SQL = """INSERT INTO corporate_action
    (Ticker, kind, effective_date, source, split_from, split_to, amount, currency,
     fetched_utc, reconstructed)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""

EDGAR_INSERT_SQL = """INSERT INTO edgar_shares
    (cik, accn, concept, period_end, shares, filed, form, fetched_utc)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""

TICKER_CIK_SQL = "SELECT Ticker, cik, valid_from FROM ticker_cik ORDER BY Ticker, valid_from"
TICKER_CIK_INSERT_SQL = "INSERT INTO ticker_cik (Ticker, cik, valid_from) VALUES (%s, %s, %s)"


class MissingApiKey(RuntimeError):
    """MASSIVE_API_KEY is not set (not retried)."""


class DeadlineReached(Exception):
    """The next Massive call could not start before the run's deadline."""


# --------------------------------------------------------------------------
# Dates and ticker spelling
# --------------------------------------------------------------------------

def us_market_day(now_utc=None):
    """The US date whose day data is the newest available at now_utc.

    New York's date once the day data is published (20:15 ET), else the day
    before. The nightly run at 02:30 Berlin is 20:30 (or 21:30) ET of the
    previous calendar day, so it gets that day; a manual run during the
    Berlin day gets the previous US evening's day as well.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    ny = now_utc.astimezone(NEW_YORK)
    return ny.date() if ny.time() >= DATA_READY_NY else ny.date() - timedelta(days=1)


def is_weekday(day):
    return day.weekday() < 5


def ticker_key(ticker):
    """Spelling-independent key: Massive and SEC write share classes as BRK.B,
    BRK-B or 'BRK B'; ApeWisdom (and the database) as BRK.B."""
    return ticker.strip().upper().replace("-", ".").replace(" ", ".").replace("/", ".")


def wanted_tickers(collected, benchmarks=BENCHMARKS):
    """{ticker_key: ApeWisdom spelling} of the collected tickers plus the
    benchmarks, each once; a ticker longer than the Ticker column is skipped."""
    wanted = {}
    for ticker in list(collected) + list(benchmarks):
        if not ticker or len(ticker) > TICKER_MAX:
            log(f"Ticker {ticker!r} longer than {TICKER_MAX} characters skipped")
            continue
        wanted.setdefault(ticker_key(ticker), ticker)
    return wanted


def daterange(first, last):
    day = first
    while day <= last:
        yield day
        day += timedelta(days=1)


def parse_day(text):
    return datetime.strptime(text, "%Y-%m-%d").date()


# --------------------------------------------------------------------------
# Number conversion
# --------------------------------------------------------------------------

def to_decimal(value, places):
    """A JSON number as a Decimal rounded to the column's scale, None for missing."""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"not a number: {value!r}")
    return Decimal(repr(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def to_int(value):
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"not a number: {value!r}")
    return int(round(value))


# --------------------------------------------------------------------------
# Massive client with shared pacing
# --------------------------------------------------------------------------

class MassivePacer:
    """At most one Massive call per `interval` seconds, across processes.

    The time of the last call is kept in a small file; the file lock is held
    while waiting, so concurrent jobs queue up behind each other.
    """

    def __init__(self, path=None, interval=MASSIVE_MIN_INTERVAL, sleep=time.sleep,
                 clock=time.time):
        self.path = path or DEFAULT_PACING_FILE
        self.interval = interval
        self.sleep = sleep
        self.clock = clock

    def wait(self, deadline=None):
        """Wait for the next call slot and claim it.

        deadline: a clock() value; if the slot would start after it, nothing
        is claimed and DeadlineReached is raised.
        """
        with open(self.path, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.seek(0)
            try:
                last = float(handle.read().strip() or 0)
            except ValueError:
                last = 0.0
            now = self.clock()
            # A clock that went backwards cannot make us wait longer than one interval.
            delay = min(max(last + self.interval - now, 0.0), self.interval)
            if deadline is not None and now + delay > deadline:
                raise DeadlineReached()
            if delay > 0:
                self.sleep(delay)
            handle.seek(0)
            handle.truncate()
            handle.write(repr(max(self.clock(), now + delay)))
            handle.flush()


def strip_api_key(url):
    """The URL without an apiKey query parameter (next_url could carry one)."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() != "apikey"]
    return urlunsplit(parts._replace(query=urlencode(query)))


def is_transient_massive_error(exc):
    """Network errors, garbled responses, 429 and 5xx are retried; 401/403
    (key or plan) and other client errors are not."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(exc, (requests.RequestException, ValueError))


class MassiveClient:
    def __init__(self, api_key=None, pacer=None, sleep=time.sleep, deadline=None,
                 session=None):
        api_key = api_key if api_key is not None else os.environ.get("MASSIVE_API_KEY")
        if not api_key:
            raise MissingApiKey("MASSIVE_API_KEY is not set in .env")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self.pacer = pacer or MassivePacer(sleep=sleep)
        self.sleep = sleep
        self.deadline = deadline
        self.session = session or requests
        self.calls = 0

    def _get_once(self, url, params, allow_404):
        self.pacer.wait(self.deadline)
        self.calls += 1
        resp = self.session.get(url, params=params, headers=self._headers, timeout=HTTP_TIMEOUT)
        if allow_404 and resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Massive response is not a JSON object")
        if str(data.get("status", "OK")).upper() == "ERROR":
            raise ValueError(f"Massive error: {str(data.get('error') or data.get('message'))[:200]}")
        return data

    def get(self, path_or_url, params=None, allow_404=False, label="Massive"):
        """The decoded JSON response, retried on transient errors. With
        allow_404, a 404 returns None."""
        url = path_or_url if path_or_url.startswith("http") else MASSIVE_BASE + path_or_url
        url = strip_api_key(url)
        return retry(lambda: self._get_once(url, params, allow_404), MASSIVE_RETRY_DELAYS,
                     is_transient_massive_error, label, self.sleep)

    def get_all(self, path, params, label="Massive"):
        """All results of a paginated endpoint, following next_url."""
        data = self.get(path, params, label=label)
        results = list(data.get("results") or [])
        pages = 1
        while data.get("next_url"):
            if pages >= MAX_NEXT_PAGES:
                raise ValueError(f"{label}: more than {MAX_NEXT_PAGES} pages")
            data = self.get(data["next_url"], label=f"{label} page {pages + 1}")
            results.extend(data.get("results") or [])
            pages += 1
        return results

    def grouped_daily(self, day):
        """All US tickers' unadjusted day aggregates (OTC included); [] when
        there was no trading (weekend, holiday)."""
        data = self.get(GROUPED_DAILY_PATH.format(day=day.isoformat()),
                        {"adjusted": "false", "include_otc": "true"},
                        label=f"Massive grouped daily {day}")
        results = data.get("results") or []
        if not isinstance(results, list):
            raise ValueError("Massive grouped daily: results is not a list")
        return results

    def splits(self, first, last):
        return self.get_all(SPLITS_PATH, {"execution_date.gte": first.isoformat(),
                                          "execution_date.lte": last.isoformat(),
                                          "limit": CORPORATE_ACTION_PAGE_LIMIT,
                                          "sort": "execution_date.asc"},
                            label=f"Massive splits {first}..{last}")

    def dividends(self, first, last):
        return self.get_all(DIVIDENDS_PATH, {"ex_dividend_date.gte": first.isoformat(),
                                             "ex_dividend_date.lte": last.isoformat(),
                                             "limit": CORPORATE_ACTION_PAGE_LIMIT},
                            label=f"Massive dividends {first}..{last}")

    def ticker_overview(self, ticker):
        """The Ticker Overview result object, or None if Massive does not know the ticker."""
        data = self.get(TICKER_OVERVIEW_PATH.format(ticker=quote(ticker.upper(), safe=".")),
                        allow_404=True, label=f"Massive ticker overview {ticker}")
        if data is None:
            return None
        result = data.get("results")
        return result if isinstance(result, dict) else None


# --------------------------------------------------------------------------
# Massive -> rows
# --------------------------------------------------------------------------

def price_rows(results, wanted, day, source, fetched_utc, reconstructed):
    """price_daily rows for the wanted tickers (ApeWisdom spelling);
    returns (rows, wanted tickers without a price that day)."""
    rows, found = [], set()
    for bar in results:
        if not isinstance(bar, dict) or not isinstance(bar.get("T"), str):
            continue
        key = ticker_key(bar["T"])
        if key not in wanted or key in found:
            continue
        found.add(key)
        rows.append((day, wanted[key], source, to_decimal(bar.get("o"), 6),
                     to_decimal(bar.get("h"), 6), to_decimal(bar.get("l"), 6),
                     to_decimal(bar.get("c"), 6), to_decimal(bar.get("v"), 4),
                     to_decimal(bar.get("vw"), 6), to_int(bar.get("n")),
                     fetched_utc, reconstructed))
    missing = [t for k, t in wanted.items() if k not in found]
    return rows, missing


def corporate_action_rows(splits, dividends, wanted, source, fetched_utc, reconstructed):
    """corporate_action rows for the wanted tickers.

    The primary key is (Ticker, kind, effective_date, source): several dividends of a
    ticker with the same ex-date in the same currency are summed (e.g. a
    regular plus a special dividend); a second split on the same day is
    logged and left out.
    """
    out = {}
    for s in splits:
        if not isinstance(s, dict) or not isinstance(s.get("ticker"), str):
            continue
        key = ticker_key(s["ticker"])
        if key not in wanted or not s.get("execution_date"):
            continue
        effective = parse_day(s["execution_date"][:10])
        pk = (key, "split", effective)
        if pk in out:
            log(f"Second split of {wanted[key]} on {effective} left out")
            continue
        out[pk] = [wanted[key], "split", effective, source, to_decimal(s.get("split_from"), 6),
                   to_decimal(s.get("split_to"), 6), None, None, fetched_utc, reconstructed]
    for d in dividends:
        if not isinstance(d, dict) or not isinstance(d.get("ticker"), str):
            continue
        key = ticker_key(d["ticker"])
        if key not in wanted or not d.get("ex_dividend_date"):
            continue
        effective = parse_day(d["ex_dividend_date"][:10])
        amount = to_decimal(d.get("cash_amount"), 6)
        currency = (d.get("currency") or None)
        currency = currency[:3].upper() if isinstance(currency, str) else None
        pk = (key, "dividend", effective)
        if pk in out:
            row = out[pk]
            if row[7] == currency and row[6] is not None and amount is not None:
                row[6] += amount
            else:
                log(f"Second dividend of {wanted[key]} on {effective} in another currency left out")
            continue
        out[pk] = [wanted[key], "dividend", effective, source, None, None, amount, currency,
                   fetched_utc, reconstructed]
    return [tuple(row) for row in out.values()]


# --------------------------------------------------------------------------
# SEC EDGAR
# --------------------------------------------------------------------------

def sec_user_agent():
    return os.environ.get(SEC_USER_AGENT_ENV) or DEFAULT_SEC_USER_AGENT


def is_transient_sec_error(exc):
    return is_transient_massive_error(exc)


def is_s3_access_denied(resp):
    """True for the 403 with an S3 AccessDenied XML body that www.sec.gov
    sends for a missing archive file (holiday, not published yet, quarter
    directory not created yet). A 403 with an HTML page is SEC refusing the
    client (request rate, undeclared user agent) and stays an error."""
    if resp.status_code != 403:
        return False
    content_type = resp.headers.get("content-type", "")
    return "xml" in content_type.lower() and b"<Code>AccessDenied</Code>" in (resp.content or b"")


class SecClient:
    def __init__(self, sleep=time.sleep, session=None):
        self.sleep = sleep
        self.session = session or requests
        self.headers = {"User-Agent": sec_user_agent(), "Accept-Encoding": "gzip, deflate"}
        self.requests = 0

    def _get_once(self, url, allow_404, allow_s3_403):
        self.sleep(SEC_MIN_INTERVAL)
        self.requests += 1
        resp = self.session.get(url, headers=self.headers, timeout=HTTP_TIMEOUT)
        if allow_404 and resp.status_code == 404:
            return None
        if allow_s3_403 and is_s3_access_denied(resp):
            return None
        resp.raise_for_status()
        return resp

    def get(self, url, allow_404=False, allow_s3_403=False, label="SEC"):
        """The response; None for a 404 with allow_404 and for a missing
        archive file with allow_s3_403 (see is_s3_access_denied)."""
        return retry(lambda: self._get_once(url, allow_404, allow_s3_403), SEC_RETRY_DELAYS,
                     is_transient_sec_error, label, self.sleep)

    def ticker_ciks(self):
        """{ticker_key: cik} from SEC's company ticker list (first entry wins)."""
        data = self.get(SEC_TICKERS_URL, label="SEC ticker list").json()
        return parse_sec_tickers(data)

    def daily_index(self, day):
        """[(cik, form)] of the filings in the day's master index, None if the
        day has no index (weekend, holiday, or not published yet)."""
        url = SEC_DAILY_INDEX_URL.format(year=day.year, quarter=(day.month - 1) // 3 + 1,
                                         ymd=day.strftime("%Y%m%d"))
        resp = self.get(url, allow_404=True, allow_s3_403=True,
                        label=f"EDGAR daily index {day}")
        if resp is None:
            return None
        return parse_master_index(resp.content.decode("latin-1"))

    def companyfacts(self, cik):
        """The companyfacts JSON of the CIK, None if SEC has no XBRL data for it."""
        resp = self.get(SEC_COMPANYFACTS_URL.format(cik=cik), allow_404=True,
                        label=f"EDGAR companyfacts {cik}")
        if resp is None:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("companyfacts is not a JSON object")
        return data


def parse_sec_tickers(data):
    if not isinstance(data, dict):
        raise ValueError("SEC ticker list is not a JSON object")
    out = {}
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        ticker, cik = entry.get("ticker"), entry.get("cik_str")
        if isinstance(ticker, str) and isinstance(cik, int) and not isinstance(cik, bool):
            out.setdefault(ticker_key(ticker), cik)
    if not out:
        raise ValueError("SEC ticker list is empty")
    return out


def parse_master_index(text):
    """[(cik, form)] from a master.YYYYMMDD.idx (header, then
    'CIK|Company Name|Form Type|Date Filed|File Name' lines)."""
    rows, in_data = [], False
    for line in text.splitlines():
        if not in_data:
            if line.startswith("-----"):
                in_data = True
            continue
        fields = line.split("|")
        if len(fields) < 5 or not fields[0].strip().isdigit():
            continue
        rows.append((int(fields[0]), fields[2].strip().upper()))
    if not in_data:
        raise ValueError("EDGAR daily index has no data section")
    return rows


def share_facts(companyfacts):
    """edgar_shares values (accn, concept, period_end, shares, filed, form)
    for the share-count concepts.

    Several facts with the same filing, concept and date are the counts of
    several share classes (e.g. GOOGL) and are summed, as in the round-2
    method; the primary key (cik, accn, concept, period_end) holds one row.
    """
    facts = companyfacts.get("facts") or {}
    out = {}
    for concept in SHARE_CONCEPTS:
        taxonomy, name = concept.split(":")
        units = ((facts.get(taxonomy) or {}).get(name) or {}).get("units") or {}
        for x in units.get("shares") or []:
            try:
                accn, end, filed, val = x["accn"], x["end"], x["filed"], x["val"]
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                    continue
                key = (str(accn)[:25], concept, parse_day(end[:10]))
                filed = parse_day(filed[:10])
            except (KeyError, TypeError, ValueError):
                continue
            form = x.get("form")
            form = form[:10] if isinstance(form, str) else None
            if key in out:
                out[key][3] += int(val)
            else:
                out[key] = [key[0], concept, key[2], int(val), filed, form]
    return [tuple(v) for v in out.values()]


def filing_ciks(index_rows, ciks):
    """The CIKs of interest that filed a report with a share count."""
    return sorted({cik for cik, form in index_rows if form in SHARE_FORMS and cik in ciks})


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------

def insert_new(cursor, sql, rows):
    """Plain INSERT of each row; a row whose key is stored already is skipped,
    never updated. Returns (inserted, skipped). A duplicate key only undoes
    its own statement, so the transaction carries on."""
    inserted = skipped = 0
    for row in rows:
        try:
            cursor.execute(sql, row)
        except mysql.connector.errors.IntegrityError as exc:
            if exc.errno != DUPLICATE_KEY_ERRNO:
                raise
            skipped += 1
            continue
        inserted += 1
    return inserted, skipped


def fetch_column(cursor, sql, params=()):
    cursor.execute(sql, params)
    return [row[0] for row in cursor.fetchall()]


def latest_ciks(mapping_rows, day=None):
    """{ticker_key: cik} from ticker_cik rows (Ticker, cik, valid_from): the
    mapping valid on day (latest valid_from <= day), or the earliest known one
    for a day before the first mapping; with day None the latest mapping."""
    by_ticker = {}
    for ticker, cik, valid_from in mapping_rows:
        by_ticker.setdefault(ticker_key(ticker), []).append((valid_from, cik))
    out = {}
    for key, entries in by_ticker.items():
        entries.sort()
        chosen = entries[0][1]
        for valid_from, cik in entries:
            if day is None or valid_from <= day:
                chosen = cik
        out[key] = chosen
    return out


def new_ticker_cik_rows(sec_map, tickers, mapping_rows, day):
    """ticker_cik rows to insert: tickers (ApeWisdom spelling) whose SEC CIK
    is not stored yet or differs from their latest stored mapping."""
    current = latest_ciks(mapping_rows)
    rows, seen = [], set()
    for ticker in tickers:
        key = ticker_key(ticker)
        if key in seen or len(ticker) > TICKER_MAX:
            continue
        seen.add(key)
        cik = sec_map.get(key)
        if cik is not None and current.get(key) != cik:
            rows.append((ticker, cik, day))
    return rows
