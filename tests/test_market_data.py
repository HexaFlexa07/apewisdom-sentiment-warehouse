"""Tests for market_sources.py and market_data.py: trading-day mapping, ticker
spelling, Massive pacing and pagination, the never-overwrite inserts, empty
days and the EDGAR filing index.

Network and database are mocked; run with: python -m unittest
"""

import contextlib
import io
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import mysql.connector
import requests

from collectors import collector_common
from collectors import hype_warning
from collectors import market_data
from collectors import market_sources

ENV = {"DB_PASSWORD": "pw", "TELEGRAM_BOT_TOKEN": "123:secret", "TELEGRAM_CHAT_ID": "42",
       "MASSIVE_API_KEY": "massive-secret-key"}

# Primary key columns of the market-data tables (by position in the INSERT).
PRIMARY_KEYS = {
    "price_daily": (0, 1, 2),
    "corporate_action": (0, 1, 2, 3),
    "shares_snapshot": (0, 1, 2),
    "edgar_shares": (0, 1, 2, 3),
    "ticker_cik": (0, 2),
    "mcap_reconstructed": (0, 1, 2),
    "finra_short_volume": (0, 1),
    "finra_short_interest": (0, 1),
}


def norm(sql):
    return " ".join(sql.split())


def key_part(value):
    # The tables use a _ci collation: tickers compare case-insensitively.
    return value.upper() if isinstance(value, str) else value


class FakeDb:
    """The tables as {name: {primary key: row}}, collector_run as a list, and
    query handlers {normalized SQL: func(db, params) -> rows}."""

    def __init__(self, collected=None):
        self.collected = collected or {}          # {date: [tickers in rank order]}
        self.watched = []                         # tickers of open hype warnings
        self.tables = {name: {} for name in PRIMARY_KEYS}
        self.runs = []
        self.handlers = {}
        self.add_default_handlers()

    def connect(self, **kwargs):
        return FakeConnection(self)

    def rows(self, table):
        return list(self.tables[table].values())

    def handle(self, sql, func):
        self.handlers[norm(sql)] = func

    def add_default_handlers(self):
        mq = market_sources
        self.handle(mq.DAY_TICKERS_SQL, lambda db, p: [(t,) for t in db.collected.get(p[0], [])])
        # Rank = position in the day's list.
        self.handle(mq.TOP_TICKERS_SQL, lambda db, p: [(t,) for t in sorted({
            t for d, ts in db.collected.items() if p[1] <= d <= p[2]
            for rank, t in enumerate(ts, 1) if rank <= p[0]})])
        self.handle(mq.ALL_TICKERS_SQL, lambda db, p: [
            (t,) for t in dict.fromkeys(t for ts in db.collected.values() for t in ts)])
        self.handle(mq.PRICE_DAY_STORED_SQL, lambda db, p: [
            (1,) for r in db.rows("price_daily") if (r[0], r[2]) == tuple(p)][:1])
        self.handle(hype_warning.OPEN_WARNING_TICKERS_SQL, lambda db, p: [
            (t,) for t in db.watched])
        self.handle(mq.TICKER_CIK_SQL, lambda db, p: sorted(
            (r[0], r[1], r[2]) for r in db.rows("ticker_cik")))
        self.handle(market_data.EDGAR_DONE_SQL, lambda db, p: [
            (d,) for d in dict.fromkeys(r["collection_date"] for r in db.runs if r["job"] == "edgar"
                                        and r["status"] in ("ok", "skipped")
                                        and r["collection_date"] >= p[0])])


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.pending = []          # (table, key, row)
        self.pending_runs = []

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        for table, key, row in self.pending:
            self.db.tables[table][key] = row
        self.db.runs.extend(self.pending_runs)
        self.pending, self.pending_runs = [], []

    def rollback(self):
        self.pending, self.pending_runs = [], []

    def close(self):
        pass


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.result = []
        self.rowcount = -1

    def execute(self, sql, params=()):
        db, sql = self.conn.db, norm(sql)
        if sql.startswith("INSERT INTO collector_run"):
            self.conn.pending_runs.append(dict(zip(collector_common.RUN_FIELDS, params)))
        elif sql.startswith("INSERT INTO "):
            table = sql.split()[2]
            key = tuple(key_part(params[i]) for i in PRIMARY_KEYS[table])
            if key in db.tables[table] or any(t == table and k == key
                                              for t, k, _ in self.conn.pending):
                raise mysql.connector.errors.IntegrityError(msg="Duplicate entry", errno=1062)
            self.conn.pending.append((table, key, tuple(params)))
        elif sql in db.handlers:
            self.result = [tuple(r) for r in db.handlers[sql](db, params)]
            return
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        self.rowcount = 1

    def fetchall(self):
        return self.result


class FakeResponse:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code = status
        self.payload = payload
        self.content = content
        self.headers = headers or {}

    def json(self):
        if self.payload is None:
            raise ValueError("no JSON")
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


# What www.sec.gov answers for an archive file that does not exist.
def sec_missing():
    return FakeResponse(403, content=b'<?xml version="1.0" encoding="UTF-8"?>\n<Error>'
                        b'<Code>AccessDenied</Code><Message>Access Denied</Message></Error>',
                        headers={"content-type": "application/xml"})


# What www.sec.gov answers when it refuses the client.
def sec_refused():
    return FakeResponse(403, content=b"<html><body>Your Request Originates from an Undeclared "
                        b"Automated Tool</body></html>", headers={"content-type": "text/html"})


class FakeHttp:
    """requests.get stand-in: routes by URL to a handler func(url, params)."""

    def __init__(self):
        self.routes = []
        self.calls = []

    def route(self, fragment, func):
        self.routes.insert(0, (fragment, func))

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        for fragment, func in self.routes:
            if fragment in url:
                return func(url, params or {})
        return FakeResponse(404)


class FakePacer:
    def __init__(self):
        self.waits = 0

    def wait(self, deadline=None):
        self.waits += 1


def bar(ticker, close=10.0, **extra):
    return {"T": ticker, "o": close - 1, "h": close + 1, "l": close - 2, "c": close,
            "v": 1234.5, "vw": close - 0.5, "n": 77, "t": 1766170800000, **extra}


DAY = date(2026, 12, 18)  # a Friday


class TradingDayTest(unittest.TestCase):
    def test_nightly_run_gets_the_us_day_just_ended(self):
        # 02:30 Berlin (CET) = 20:30 New York (EST) of the previous day
        now = datetime(2026, 12, 19, 1, 30, tzinfo=timezone.utc)
        self.assertEqual(market_sources.us_market_day(now), date(2026, 12, 18))

    def test_offset_weeks_in_march(self):
        # US already on daylight time, Berlin not yet: 02:30 Berlin = 21:30 New York
        now = datetime(2026, 3, 11, 1, 30, tzinfo=timezone.utc)
        self.assertEqual(market_sources.us_market_day(now), date(2026, 3, 10))

    def test_before_the_data_is_published_the_previous_day(self):
        # 20:00 New York: today's data is not out yet
        now = datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(market_sources.us_market_day(now), date(2026, 12, 17))
        # a manual run during the Berlin day (morning in New York)
        now = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
        self.assertEqual(market_sources.us_market_day(now), date(2026, 12, 18))

    def test_weekend(self):
        self.assertFalse(market_sources.is_weekday(date(2026, 12, 19)))
        self.assertTrue(market_sources.is_weekday(DAY))


class TickerFilterTest(unittest.TestCase):
    def test_spellings_map_to_the_apewisdom_spelling(self):
        for spelling in ("BRK.B", "BRK-B", "BRK B", "brk.b", "BRK/B"):
            self.assertEqual(market_sources.ticker_key(spelling), "BRK.B")

    def test_wanted_adds_benchmarks_once_and_skips_long_tickers(self):
        with contextlib.redirect_stdout(io.StringIO()):
            wanted = market_sources.wanted_tickers(["GME", "spy", "BRK.B", "ABCDEFGHIJK"])
        self.assertEqual(wanted, {"GME": "GME", "SPY": "spy", "BRK.B": "BRK.B", "IWM": "IWM"})

    def test_price_rows_filter_and_store_the_apewisdom_spelling(self):
        wanted = market_sources.wanted_tickers(["GME", "BRK.B", "AIRE"])
        results = [bar("GME", 25.5), bar("BRK-B", 480.0), bar("AAPL"), bar("SPY", 600.0),
                   bar("GME", 99.0), {"no": "ticker"}]
        fetched = datetime(2026, 12, 19, 1, 30)
        rows, missing = market_sources.price_rows(results, wanted, DAY, "massive", fetched, 0)
        self.assertEqual([r[1] for r in rows], ["GME", "BRK.B", "SPY"])
        self.assertEqual(sorted(missing), ["AIRE", "IWM"])
        gme = rows[0]
        self.assertEqual(gme, (DAY, "GME", "massive", Decimal("24.500000"), Decimal("26.500000"),
                               Decimal("23.500000"), Decimal("25.500000"), Decimal("1234.5000"),
                               Decimal("25.000000"), 77, fetched, 0))

    def test_corporate_actions(self):
        wanted = market_sources.wanted_tickers(["GME", "BRK.B", "AAA"])
        splits = [{"ticker": "GME", "execution_date": "2026-12-15", "split_from": 1,
                   "split_to": 4},
                  {"ticker": "XYZ", "execution_date": "2026-12-15", "split_from": 1,
                   "split_to": 2}]
        dividends = [{"ticker": "BRK-B", "ex_dividend_date": "2026-12-16", "cash_amount": 0.5,
                      "currency": "USD"},
                     {"ticker": "AAA", "ex_dividend_date": "2026-12-16", "cash_amount": 0.25,
                      "currency": "usd"},
                     {"ticker": "AAA", "ex_dividend_date": "2026-12-16", "cash_amount": 1.0,
                      "currency": "USD"}]
        rows = market_sources.corporate_action_rows(splits, dividends, wanted, "massive", "t", 0)
        by_key = {(r[0], r[1]): r for r in rows}
        self.assertEqual(set(by_key), {("GME", "split"), ("BRK.B", "dividend"),
                                       ("AAA", "dividend")})
        self.assertEqual(by_key[("GME", "split")][4:6], (Decimal("1.000000"), Decimal("4.000000")))
        # regular + special dividend on the same ex-date: summed
        self.assertEqual(by_key[("AAA", "dividend")][6:8], (Decimal("1.250000"), "USD"))


class PacerTest(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp()
        os.close(handle)
        self.addCleanup(os.remove, self.path)
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def pacer(self):
        return market_sources.MassivePacer(self.path, sleep=self.sleep, clock=self.clock)

    def test_calls_are_spaced_across_processes(self):
        first, second = self.pacer(), self.pacer()   # two jobs sharing the file
        first.wait()
        second.wait()
        self.now += 5
        first.wait()
        self.assertEqual(self.sleeps, [13.0, 8.0])

    def test_never_more_than_five_calls_per_minute(self):
        pacer, times = self.pacer(), []
        for _ in range(12):
            pacer.wait()
            times.append(self.now)
        for i in range(len(times) - 5):
            self.assertGreater(times[i + 5] - times[i], 60)

    def test_deadline_stops_before_claiming_a_slot(self):
        pacer = self.pacer()
        pacer.wait()
        with self.assertRaises(market_sources.DeadlineReached):
            pacer.wait(deadline=self.now + 5)
        self.assertEqual(self.sleeps, [])
        pacer.wait(deadline=self.now + 13)
        self.assertEqual(self.sleeps, [13.0])

    def test_clock_going_backwards_waits_at_most_one_interval(self):
        pacer = self.pacer()
        pacer.wait()
        self.now -= 3600
        pacer.wait()
        self.assertEqual(self.sleeps, [13.0])


class MassiveClientTest(unittest.TestCase):
    def setUp(self):
        self.http = FakeHttp()
        self.pacer = FakePacer()
        self.sleeps = []
        self.output = io.StringIO()
        self.client = market_sources.MassiveClient(api_key="massive-secret-key", pacer=self.pacer,
                                                 sleep=self.sleeps.append, session=self.http)

    def test_key_only_in_the_header(self):
        self.http.route("/v2/aggs/grouped", lambda u, p: FakeResponse(
            200, {"status": "OK", "resultsCount": 1, "results": [bar("GME")]}))
        self.assertEqual(len(self.client.grouped_daily(DAY)), 1)
        url, params, headers = self.http.calls[0]
        self.assertEqual(url, "https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/"
                              "2026-12-18")
        self.assertEqual(params, {"adjusted": "false", "include_otc": "true"})
        self.assertEqual(headers["Authorization"], "Bearer massive-secret-key")
        self.assertNotIn("massive-secret-key", url + repr(params))

    def test_pagination_follows_next_url_and_paces_every_page(self):
        pages = {
            "/stocks/v1/splits": {"status": "OK", "results": [{"ticker": "A"}],
                                  "next_url": "https://api.massive.com/stocks/v1/splits?"
                                              "cursor=abc&apiKey=leaked"},
            "cursor=abc": {"status": "OK", "results": [{"ticker": "B"}],
                           "next_url": "https://api.massive.com/stocks/v1/splits?cursor=def"},
            "cursor=def": {"status": "OK", "results": [{"ticker": "C"}]},
        }
        for fragment, payload in pages.items():
            self.http.route(fragment, lambda u, p, payload=payload: FakeResponse(200, payload))
        results = self.client.splits(date(2026, 12, 11), DAY)
        self.assertEqual([r["ticker"] for r in results], ["A", "B", "C"])
        self.assertEqual(self.pacer.waits, 3)
        self.assertEqual(self.http.calls[0][1]["execution_date.gte"], "2026-12-11")
        self.assertNotIn("apiKey", self.http.calls[1][0])

    def test_rate_limit_is_retried_through_the_pacer(self):
        answers = [FakeResponse(429, {"status": "ERROR"}), FakeResponse(
            200, {"status": "OK", "results": []})]
        self.http.route("/v2/aggs/grouped", lambda u, p: answers.pop(0))
        with contextlib.redirect_stdout(self.output):
            self.assertEqual(self.client.grouped_daily(DAY), [])
        self.assertEqual(self.sleeps, [market_sources.MASSIVE_RETRY_DELAYS[0]])
        self.assertEqual(self.pacer.waits, 2)

    def test_forbidden_is_not_retried(self):
        self.http.route("/v2/aggs/grouped", lambda u, p: FakeResponse(403, {"status": "ERROR"}))
        with self.assertRaises(requests.HTTPError):
            self.client.grouped_daily(DAY)
        self.assertEqual(self.sleeps, [])

    def test_unknown_ticker_overview_is_none(self):
        self.assertIsNone(self.client.ticker_overview("NOPE"))

    def test_missing_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(market_sources.MissingApiKey):
                market_sources.MassiveClient(pacer=self.pacer)


INDEX = """Description:           Daily Index of EDGAR Dissemination Feed by Company Name
Last Data Received:    December 17, 2026
Comments:              webmaster@sec.gov
Anonymous FTP:         ftp://ftp.sec.gov/edgar/

CIK|Company Name|Form Type|Date Filed|File Name
--------------------------------------------------------------------------------
1326380|GAMESTOP CORP|10-Q|20261217|edgar/data/1326380/0001326380-26-000099.txt
1067983|BERKSHIRE HATHAWAY INC|4|20261217|edgar/data/1067983/0000000000-26-000001.txt
999999|OTHER CORP|10-K|20261217|edgar/data/999999/0000999999-26-000001.txt
1067983|BERKSHIRE HATHAWAY INC|10-Q/A|20261217|edgar/data/1067983/0001067983-26-000002.txt
"""


def companyfacts(*facts, gaap=()):
    def entries(items):
        return [{"end": end, "val": val, "accn": accn, "fy": 2026, "fp": "Q3", "form": form,
                 "filed": filed} for end, val, accn, filed, form in items]
    out = {"cik": 1326380, "entityName": "X", "facts": {
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": entries(facts)}}}}}
    if gaap:
        out["facts"]["us-gaap"] = {"CommonStockSharesOutstanding": {
            "units": {"shares": entries(gaap)}}}
    return out


class EdgarParsingTest(unittest.TestCase):
    def test_master_index(self):
        rows = market_sources.parse_master_index(INDEX)
        self.assertEqual(rows[0], (1326380, "10-Q"))
        self.assertEqual(len(rows), 4)
        self.assertEqual(market_sources.filing_ciks(rows, {1326380, 1067983}), [1067983, 1326380])
        self.assertEqual(market_sources.filing_ciks(rows, {1326380}), [1326380])

    def test_index_without_data_section_is_rejected(self):
        with self.assertRaises(ValueError):
            market_sources.parse_master_index("<html>busy</html>")

    def test_share_facts_keep_the_filing_date_and_sum_share_classes(self):
        facts = companyfacts(("2026-10-31", 300, "A-1", "2026-12-10", "10-Q"),
                             ("2026-10-31", 700, "A-1", "2026-12-10", "10-Q"),
                             ("2026-07-31", 900, "A-0", "2026-09-09", "10-Q"),
                             ("bad", 1, "A-9", "2026-01-01", "10-Q"),
                             gaap=[("2026-10-31", 1000, "A-1", "2026-12-10", "10-Q")])
        rows = sorted(market_sources.share_facts(facts))
        self.assertIn(("A-1", market_sources.DEI_SHARES, date(2026, 10, 31), 1000,
                       date(2026, 12, 10), "10-Q"), rows)
        self.assertIn(("A-0", market_sources.DEI_SHARES, date(2026, 7, 31), 900,
                       date(2026, 9, 9), "10-Q"), rows)
        self.assertIn(("A-1", market_sources.GAAP_SHARES, date(2026, 10, 31), 1000,
                       date(2026, 12, 10), "10-Q"), rows)
        self.assertEqual(len(rows), 3)

    def test_sec_ticker_list(self):
        data = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"},
                "8": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire"}}
        self.assertEqual(market_sources.parse_sec_tickers(data), {"AAPL": 320193, "BRK.B": 1067983})

    def test_ticker_cik_rows_only_for_new_or_changed_mappings(self):
        mapping = [("GME", 1326380, date(2026, 1, 1)), ("OLD", 5, date(2026, 1, 1))]
        sec = {"GME": 1326380, "OLD": 6, "BRK.B": 1067983}
        rows = market_sources.new_ticker_cik_rows(sec, ["GME", "OLD", "BRK.B", "NOSEC"], mapping, DAY)
        self.assertEqual(rows, [("OLD", 6, DAY), ("BRK.B", 1067983, DAY)])
        self.assertEqual(market_sources.latest_ciks(mapping + rows, date(2026, 6, 1))["OLD"], 5)
        self.assertEqual(market_sources.latest_ciks(mapping + rows)["OLD"], 6)
        # before the first known mapping the earliest one is used
        self.assertEqual(market_sources.latest_ciks(mapping, date(2025, 1, 1))["OLD"], 5)

    def test_sec_user_agent_comes_from_env_with_a_generic_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIn("example.org", market_sources.sec_user_agent())
        with mock.patch.dict(os.environ, {"SEC_USER_AGENT": "me research x@y.z"}):
            self.assertEqual(market_sources.SecClient(sleep=lambda s: None).headers["User-Agent"],
                             "me research x@y.z")


@mock.patch.dict(os.environ, ENV)
@mock.patch.object(market_data, "load_dotenv", lambda: None)
class MarketDataMainTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb(collected={DAY: ["GME", "BRK.B", "AIRE"],
                                    date(2026, 12, 17): ["GME", "KO"]})
        self.http = FakeHttp()
        self.grouped = [bar("GME", 25.0), bar("BRK.B", 480.0), bar("SPY", 600.0),
                        bar("IWM", 220.0), bar("AAPL", 250.0)]
        self.http.route("/v2/aggs/grouped", lambda u, p: FakeResponse(
            200, {"status": "OK", "resultsCount": len(self.grouped), "results": self.grouped}))
        self.http.route("/stocks/v1/splits", lambda u, p: FakeResponse(200, {"status": "OK",
            "results": [{"ticker": "KO", "execution_date": "2026-12-14", "split_from": 1,
                         "split_to": 2}]}))
        self.http.route("/stocks/v1/dividends", lambda u, p: FakeResponse(200, {"status": "OK",
            "results": [{"ticker": "GME", "ex_dividend_date": "2026-12-16", "cash_amount": 0.1,
                         "currency": "USD"}]}))
        self.http.route("company_tickers.json", lambda u, p: FakeResponse(200, {
            "0": {"cik_str": 1326380, "ticker": "GME", "title": "GameStop"},
            "1": {"cik_str": 21344, "ticker": "KO", "title": "Coca-Cola"}}))
        self.http.route("daily-index", self.index)
        self.http.route("companyfacts/CIK0001326380", lambda u, p: FakeResponse(200, companyfacts(
            ("2026-12-05", 447_000_000, "0001326380-26-000099", "2026-12-17", "10-Q"))))
        self.indexed = {date(2026, 12, 17)}
        self.index_missing = lambda: FakeResponse(404)
        self.sleeps = []
        patches = [
            mock.patch.object(collector_common.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(market_sources.requests, "get", side_effect=self.http.get),
            mock.patch.object(collector_common.requests, "post"),
            mock.patch.object(market_sources, "MassivePacer", lambda **kw: FakePacer()),
            mock.patch.object(market_data, "us_market_day", lambda: DAY),
        ]
        started = [p.start() for p in patches]
        self.post = started[2]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def index(self, url, params):
        day = datetime.strptime(url.rsplit(".", 2)[-2], "%Y%m%d").date()
        if day in self.indexed:
            return FakeResponse(200, content=INDEX.encode())
        return self.index_missing()

    def run_main(self, *argv):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return market_data.main(list(argv), sleep=self.sleeps.append)

    def run_prices(self, *argv):
        """A run whose edgar job finds every index day of the last weeks handled."""
        for n in range(21):
            self.db.runs.append({"job": "edgar", "collection_date": DAY - timedelta(days=n), "status": "ok"})
        return self.run_main(*argv)

    def runs(self, job):
        return [r for r in self.db.runs if r["job"] == job]

    def test_stores_filtered_prices_and_corporate_actions(self):
        self.assertEqual(self.run_main(), 0)
        prices = {r[1]: r for r in self.db.rows("price_daily")}
        self.assertEqual(set(prices), {"GME", "BRK.B", "SPY", "IWM"})
        self.assertEqual(prices["GME"][6], Decimal("25.000000"))
        self.assertEqual({(r[2], r[11]) for r in prices.values()}, {("massive", 0)})
        actions = {(r[0], r[1]) for r in self.db.rows("corporate_action")}
        # KO was collected another day: its split is kept too
        self.assertEqual(actions, {("KO", "split"), ("GME", "dividend")})
        (run,) = self.runs("prices")
        self.assertEqual((run["status"], run["collection_date"], run["rows_written"]), ("ok", DAY, 6))
        # KO, in the top 100 the day before, is wanted too (no price in this Grouped Daily)
        self.assertIn("4 of 6 tickers with a price", run["remark"])
        self.post.assert_not_called()      # Telegram only on failure

    def test_stored_day_is_not_fetched_again(self):
        self.assertEqual(self.run_prices(), 0)
        before = dict(self.db.tables["price_daily"])
        calls = len(self.http.calls)
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual(len(self.http.calls), calls)
        self.assertEqual(self.db.tables["price_daily"], before)
        self.assertEqual([r["status"] for r in self.runs("prices")], ["ok", "skipped"])

    def test_existing_corporate_action_is_skipped_not_overwritten(self):
        old = ("GME", "dividend", date(2026, 12, 16), "massive", None, None, Decimal("9"),
               "USD", "old", 0)
        key = ("GME", "DIVIDEND", date(2026, 12, 16), "MASSIVE")
        self.db.tables["corporate_action"][key] = old
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual(self.db.tables["corporate_action"][key], old)
        self.assertEqual(self.runs("prices")[0]["rows_written"], 5)

    def test_empty_weekend_day_is_skipped(self):
        self.grouped = []
        saturday = date(2026, 12, 19)
        self.assertEqual(self.run_prices("--date", "2026-12-19"), 0)
        self.assertEqual(self.sleeps, [])
        (run,) = self.runs("prices")
        self.assertEqual((run["status"], run["collection_date"]), ("skipped", saturday))
        self.assertEqual(self.db.rows("price_daily"), [])
        self.assertFalse(any("splits" in c[0] for c in self.http.calls))
        self.post.assert_not_called()

    def test_empty_weekday_is_asked_again_then_skipped(self):
        self.grouped = []
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual(self.sleeps, list(market_data.EMPTY_RETRY_DELAYS))
        self.assertEqual(self.runs("prices")[0]["status"], "skipped")
        self.post.assert_not_called()

    def test_manual_past_day_is_marked_reconstructed(self):
        self.db.collected[date(2026, 12, 16)] = ["GME"]
        self.assertEqual(self.run_prices("--date", "2026-12-16"), 0)
        self.assertEqual({r[11] for r in self.db.rows("price_daily")}, {1})

    def test_no_collection_stores_only_benchmarks(self):
        self.db.collected = {}
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual({r[1] for r in self.db.rows("price_daily")}, {"SPY", "IWM"})
        self.assertEqual(self.runs("prices")[0]["status"], "skipped")

    def test_tickers_of_open_hype_warnings_get_a_price_without_an_extra_call(self):
        self.db.watched = ["AAPL"]                 # warned earlier, not collected today
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual({r[1] for r in self.db.rows("price_daily")},
                         {"GME", "BRK.B", "SPY", "IWM", "AAPL"})
        grouped_calls = [c for c in self.http.calls if "/v2/aggs/grouped" in c[0]]
        self.assertEqual(len(grouped_calls), 1)
        self.assertIn("1 tickers of open hype warnings", self.runs("prices")[0]["remark"])

    def test_recent_top_100_tickers_get_a_price_without_an_extra_call(self):
        self.db.collected[date(2026, 11, 19)] = ["AAPL"]   # 20 trading days before DAY
        self.db.collected[date(2026, 11, 18)] = ["MSFT"]   # 21 trading days before DAY
        self.grouped.append(bar("MSFT", 480.0))
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual({r[1] for r in self.db.rows("price_daily")},
                         {"GME", "BRK.B", "SPY", "IWM", "AAPL"})
        grouped_calls = [c for c in self.http.calls if "/v2/aggs/grouped" in c[0]]
        self.assertEqual(len(grouped_calls), 1)
        self.assertIn("2 tickers of the recent top 100 not collected today",
                      self.runs("prices")[0]["remark"])

    def test_without_the_hype_warning_tables_prices_still_run(self):
        def missing(db, params):
            raise mysql.connector.errors.ProgrammingError(
                msg="Table 'hype_warning' doesn't exist", errno=1146)
        self.db.handle(hype_warning.OPEN_WARNING_TICKERS_SQL, missing)
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual(self.runs("prices")[0]["status"], "ok")

    def test_failed_corporate_actions_store_prices_as_partial(self):
        self.http.route("/stocks/v1/dividends", lambda u, p: FakeResponse(403, {}))
        self.assertEqual(self.run_prices(), 0)
        self.assertEqual(len(self.db.rows("price_daily")), 4)
        self.assertEqual(self.runs("prices")[0]["status"], "partial")
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Prices 2026-12-18 incomplete", text)

    def test_massive_failure_is_reported_without_the_key(self):
        self.http.route("/v2/aggs/grouped", lambda u, p: FakeResponse(401, {}))
        self.assertEqual(self.run_prices(), 1)
        (run,) = self.runs("prices")
        self.assertEqual(run["status"], "failed")
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Prices 2026-12-18 failed", text)
        self.assertNotIn("massive-secret-key", self.output.getvalue() + text + str(run))

    def test_missing_key_fails_prices_but_edgar_still_runs(self):
        with mock.patch.dict(os.environ, {"MASSIVE_API_KEY": ""}):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.runs("prices")[0]["status"], "failed")
        self.assertEqual(self.runs("edgar")[-1]["status"], "ok")

    def test_edgar_stores_facts_of_collected_filers_with_filing_date(self):
        self.assertEqual(self.run_main(), 0)
        facts = self.db.rows("edgar_shares")
        self.assertEqual([(r[0], r[1], r[3], r[4], r[5]) for r in facts],
                         [(1326380, "0001326380-26-000099", date(2026, 12, 5), 447_000_000,
                           date(2026, 12, 17))])
        mapped = {r[0]: r[1] for r in self.db.rows("ticker_cik")}
        self.assertEqual(mapped, {"GME": 1326380, "KO": 21344})
        edgar_runs = [r for r in self.runs("edgar") if r["status"] == "ok"]
        self.assertEqual([(r["collection_date"], r["rows_written"], r["pages_ok"]) for r in edgar_runs],
                         [(date(2026, 12, 17), 1, 1)])
        # only CIKs of collected tickers are fetched (not 999999 or Berkshire)
        self.assertEqual(sum("companyfacts" in c[0] for c in self.http.calls), 1)
        self.assertTrue(all(c[2]["User-Agent"] for c in self.http.calls if "sec.gov" in c[0]))

    def test_edgar_retries_unpublished_days_and_gives_up_after_the_grace(self):
        self.assertEqual(self.run_main(), 0)
        # 12-11..12-16 are not published: within the grace they get no entry
        handled = {r["collection_date"] for r in self.runs("edgar")}
        self.assertEqual(handled, {date(2026, 12, 17), date(2026, 12, 11), date(2026, 12, 14)})
        statuses = {r["collection_date"]: r["status"] for r in self.runs("edgar")}
        self.assertEqual(statuses[date(2026, 12, 11)], "skipped")
        self.indexed.add(date(2026, 12, 16))
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.runs("edgar")[-1]["collection_date"], date(2026, 12, 16))
        # handled days are not asked again
        index_calls = [c[0] for c in self.http.calls if "daily-index" in c[0]]
        self.assertEqual(sum("20261217" in u for u in index_calls), 1)

    def test_edgar_takes_sec_403_for_a_missing_index_as_no_index(self):
        self.index_missing = sec_missing
        self.assertEqual(self.run_main(), 0)
        statuses = {r["collection_date"]: r["status"] for r in self.runs("edgar")}
        # beyond the grace skipped, within it tried again next run, the good day stored
        self.assertEqual(statuses, {date(2026, 12, 11): "skipped", date(2026, 12, 14): "skipped",
                                    date(2026, 12, 17): "ok"})
        self.post.assert_not_called()
        self.indexed.add(date(2026, 12, 16))
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.runs("edgar")[-1]["collection_date"], date(2026, 12, 16))
        self.assertEqual(self.runs("edgar")[-1]["status"], "ok")

    def test_edgar_html_403_stays_a_failure(self):
        self.index_missing = sec_refused
        self.assertEqual(self.run_main(), 1)
        statuses = {r["collection_date"]: r["status"] for r in self.runs("edgar")}
        self.assertEqual(statuses[date(2026, 12, 16)], "failed")
        self.assertIn("403", [r for r in self.runs("edgar")
                              if r["collection_date"] == date(2026, 12, 16)][0]["remark"])
        # the day with an index is still handled
        self.assertEqual(statuses[date(2026, 12, 17)], "ok")
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("EDGAR 2026-12-18 failed", text)

    def test_edgar_over_the_turn_of_the_year(self):
        # 2027/QTR1 does not exist yet and 2027-01-01 is a holiday: every
        # 2027 index is answered with the S3 403.
        ref = date(2027, 1, 5)
        self.db.collected[ref] = ["GME"]
        self.indexed = {date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31)}
        self.index_missing = sec_missing
        with mock.patch.object(market_data, "us_market_day", lambda: ref):
            self.assertEqual(self.run_main(), 0)
        statuses = {r["collection_date"]: r["status"] for r in self.runs("edgar")}
        self.assertEqual(statuses, {date(2026, 12, 29): "ok", date(2026, 12, 30): "ok",
                                    date(2026, 12, 31): "ok", date(2027, 1, 1): "skipped"})
        index_calls = [c[0] for c in self.http.calls if "daily-index" in c[0]]
        self.assertIn("/2026/QTR4/master.20261231.idx", "".join(index_calls))
        self.assertIn("/2027/QTR1/master.20270104.idx", "".join(index_calls))
        self.post.assert_not_called()

    def test_edgar_partial_when_companyfacts_fail(self):
        self.http.route("companyfacts/CIK0001326380", lambda u, p: FakeResponse(500))
        self.assertEqual(self.run_main(), 0)
        run = [r for r in self.runs("edgar") if r["collection_date"] == date(2026, 12, 17)][0]
        self.assertEqual(run["status"], "partial")
        self.assertIn("1326380", run["remark"])
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("EDGAR 2026-12-18 incomplete", text)

    def test_edgar_partial_when_companyfacts_answer_the_s3_403(self):
        self.http.route("companyfacts/CIK0001326380", lambda u, p: sec_missing())
        self.assertEqual(self.run_main(), 0)
        run = [r for r in self.runs("edgar") if r["collection_date"] == date(2026, 12, 17)][0]
        self.assertEqual(run["status"], "partial")
        self.assertIn("1326380", run["remark"])
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("EDGAR 2026-12-18 incomplete", text)

    def test_edgar_failure_is_logged_with_the_index_day(self):
        real = market_data.write_rows

        def write_rows(batches, run):
            if run["job"] == "edgar":
                raise collector_common.mysql.connector.errors.ProgrammingError(
                    msg="INSERT command denied", errno=1142)
            return real(batches, run)

        with mock.patch.object(market_data, "write_rows", write_rows):
            self.assertEqual(self.run_main(), 1)
        failed = [r for r in self.runs("edgar") if r["status"] == "failed"]
        self.assertEqual([r["collection_date"] for r in failed], [date(2026, 12, 17)])
        self.assertIn("INSERT command denied", failed[0]["remark"])
        self.assertNotIn(DAY, {r["collection_date"] for r in self.runs("edgar")})
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("EDGAR 2026-12-18 failed", text)
        # the day is not done: the next run handles it again
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.runs("edgar")[-1]["collection_date"], date(2026, 12, 17))
        self.assertEqual(self.runs("edgar")[-1]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
