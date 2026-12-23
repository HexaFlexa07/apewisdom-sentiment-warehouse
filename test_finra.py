"""Tests for finra.py and backfill_finra.py: the US trading calendar, settlement
and publication dates, file parsing (header, trailer, both short interest
formats, symbol spelling), the never-overwrite inserts, skipped and empty
days, and the resumable backfill.

Network and database are mocked; run with: python -m unittest
"""

import contextlib
import io
import os
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest import mock

import requests

import backfill_finra
import finra
import sammel_common
from test_marktdaten import ENV, FakeDb, FakeHttp

D = date
DAY = D(2026, 12, 22)       # a Tuesday: the last finished trading day of the run
TODAY = D(2026, 12, 23)     # New York date of the run (02:20 Berlin on Wednesday 24th)
SETTLEMENT = D(2026, 11, 30)  # published 2026-12-09, due in the run of TODAY

SI_HEADER = ["accountingYearMonthNumber", "symbolCode", "issueName",
             "issuerServicesGroupExchangeCode", "marketClassCode",
             "currentShortPositionQuantity", "previousShortPositionQuantity", "stockSplitFlag",
             "averageDailyVolumeQuantity", "daysToCoverQuantity", "revisionFlag",
             "changePercent", "changePreviousNumber", "settlementDate"]


def sv_file(day, rows, trailer=None):
    """A Reg SHO daily file: rows are (symbol, short, exempt, total, market)."""
    ymd = day.strftime("%Y%m%d")
    lines = ["Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market"]
    lines += [f"{ymd}|{s}|{short}|{exempt}|{total}|{market}"
              for s, short, exempt, total, market in rows]
    lines.append(str(len(rows) if trailer is None else trailer))
    return "\r\n".join(lines) + "\r\n"


def si_record(settlement, symbol, current, previous=0, market="NYSE", adv=1000, dtc="1.50",
              revision="", split="", name="Some Corp"):
    return [settlement.strftime("%Y%m%d"), symbol, name, "A", market, str(current),
            str(previous), split, str(adv), dtc, revision, "0.00", "0", settlement.isoformat()]


def si_file(records, quoted=True):
    if quoted:
        return "\n".join("|".join(f'"{v}"' if v != "" else "" for v in rec)
                         for rec in [SI_HEADER] + records) + "\n"
    return "\n".join("|".join(rec) for rec in [SI_HEADER] + records) + "\n"


class Response:
    def __init__(self, status=200, text="", last_modified=None):
        self.status_code = status
        self.content = text.encode()
        self.headers = {"Last-Modified": last_modified} if last_modified else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


# --------------------------------------------------------------------------
# Calendar
# --------------------------------------------------------------------------

class CalendarTest(unittest.TestCase):
    def test_market_holidays(self):
        self.assertEqual(sorted(finra.market_holidays(2026)), [
            D(2026, 1, 1), D(2026, 1, 19), D(2026, 2, 16), D(2026, 4, 3), D(2026, 5, 25),
            D(2026, 6, 19), D(2026, 7, 3), D(2026, 9, 7), D(2026, 11, 26), D(2026, 12, 25)])

    def test_new_year_on_a_saturday_is_not_observed(self):
        self.assertTrue(finra.is_trading_day(D(2027, 12, 31)))
        self.assertNotIn(D(2027, 12, 31), finra.market_holidays(2028))
        self.assertIn(D(2027, 12, 24), finra.market_holidays(2027))   # Christmas on a Saturday

    def test_settlement_dates_are_the_15th_and_month_end_or_the_trading_day_before(self):
        # FINRA's list of published settlement dates for 2026 (api.finra.org partitions)
        published = [D(2026, 1, 15), D(2026, 1, 30), D(2026, 2, 13), D(2026, 2, 27),
                     D(2026, 3, 13), D(2026, 3, 31), D(2026, 4, 15), D(2026, 4, 30),
                     D(2026, 5, 15), D(2026, 5, 29), D(2026, 6, 15), D(2026, 6, 30),
                     D(2026, 7, 15), D(2026, 7, 31), D(2026, 8, 14), D(2026, 8, 31),
                     D(2026, 9, 15), D(2026, 9, 30), D(2026, 10, 15), D(2026, 10, 30),
                     D(2026, 11, 13), D(2026, 11, 30), D(2026, 12, 15), D(2026, 12, 31)]
        self.assertEqual(finra.settlement_dates(D(2026, 1, 1), D(2026, 12, 31)), published)
        self.assertEqual(finra.settlement_dates(D(2025, 11, 1), D(2025, 11, 30)),
                         [D(2025, 11, 14), D(2025, 11, 28)])

    def test_publication_date_matches_finras_schedule(self):
        # (settlement date, publication date) from FINRA's published schedules,
        # including weeks with Thanksgiving, Christmas, New Year, Memorial Day,
        # Juneteenth and Independence Day.
        schedule = [
            (D(2025, 5, 15), D(2025, 5, 27)), (D(2025, 6, 13), D(2025, 6, 25)),
            (D(2025, 6, 30), D(2025, 7, 10)), (D(2025, 10, 31), D(2025, 11, 11)),
            (D(2025, 11, 14), D(2025, 11, 25)), (D(2025, 11, 28), D(2025, 12, 9)),
            (D(2025, 12, 15), D(2025, 12, 24)), (D(2025, 12, 31), D(2026, 1, 12)),
            (D(2026, 11, 13), D(2026, 11, 24)), (D(2026, 11, 30), D(2026, 12, 9)),
            (D(2026, 12, 15), D(2026, 12, 24)), (D(2026, 12, 31), D(2027, 1, 12)),
            (D(2027, 6, 15), D(2027, 6, 25)), (D(2027, 6, 30), D(2027, 7, 12)),
            (D(2027, 12, 15), D(2027, 12, 27)), (D(2027, 12, 31), D(2028, 1, 11)),
        ]
        for settlement, published in schedule:
            self.assertEqual(finra.publication_date(settlement), published, settlement)


class TradingDayTest(unittest.TestCase):
    def day_at(self, utc):
        return finra.last_finished_trading_day(utc.replace(tzinfo=timezone.utc))

    def test_nightly_run_gets_the_new_york_day_just_ended(self):
        # 02:20 Berlin on Wednesday = 20:20 New York on Tuesday
        self.assertEqual(self.day_at(datetime(2026, 12, 23, 1, 20)), D(2026, 12, 22))

    def test_before_the_files_are_out_the_trading_day_before(self):
        # 17:00 New York on Tuesday
        self.assertEqual(self.day_at(datetime(2026, 12, 22, 22, 0)), D(2026, 12, 21))

    def test_weekend_and_holiday_map_to_the_last_trading_day(self):
        # Sunday 02:20 Berlin = Saturday evening New York -> Friday
        self.assertEqual(self.day_at(datetime(2026, 12, 20, 1, 20)), D(2026, 12, 18))
        # Christmas (Friday) evening -> Thursday
        self.assertEqual(self.day_at(datetime(2026, 12, 26, 1, 20)), D(2026, 12, 24))

    def test_due_short_volume_days_skip_weekends_holidays_and_stored_days(self):
        days = finra.due_volume_days(D(2026, 12, 29), {D(2026, 12, 22), D(2026, 12, 23)})
        self.assertEqual(days, [D(2026, 12, 21), D(2026, 12, 24), D(2026, 12, 28),
                                D(2026, 12, 29)])

    def test_due_settlements_are_published_recently_and_not_stored(self):
        self.assertEqual(finra.due_settlements(TODAY, set()), [D(2026, 11, 13), SETTLEMENT])
        self.assertEqual(finra.due_settlements(TODAY, {D(2026, 11, 13), SETTLEMENT}), [])
        # 2026-12-15 is published on 2026-12-24, not before
        self.assertEqual(finra.due_settlements(D(2026, 12, 23), {D(2026, 11, 13), SETTLEMENT}),
                         [])
        self.assertEqual(finra.due_settlements(D(2026, 12, 24), {D(2026, 11, 13), SETTLEMENT}),
                         [D(2026, 12, 15)])
        # more than SI_LOOKBACK_DAYS after its publication a date is the backfill's job
        self.assertEqual(finra.due_settlements(D(2026, 12, 26), {SETTLEMENT}), [D(2026, 12, 15)])


# --------------------------------------------------------------------------
# Parsing and matching
# --------------------------------------------------------------------------

class ShortVolumeParsingTest(unittest.TestCase):
    def test_parses_rows_with_fractional_volume_and_class_spelling(self):
        text = sv_file(DAY, [("GME", "312809.417045", "0", "510806.9022", "B,Q,N"),
                             ("BRK/B", "100", "5", "300", "B,Q,N"),
                             ("BFHpA", "1", "0", "2", "Q")])
        rows = finra.parse_short_volume(text, DAY)
        self.assertEqual(rows["GME"], (Decimal("312809.417045"), Decimal("0"),
                                       Decimal("510806.902200"), "B,Q,N"))
        self.assertIn("BRK.B", rows)
        self.assertIn("BFHpA", rows)          # case kept: never matches ticker BFHPA

    def test_header_and_trailer_are_required(self):
        good = sv_file(DAY, [("GME", "1", "0", "2", "Q")])
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_volume(good.split("\r\n", 1)[1], DAY)        # no header
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_volume(good.rsplit("1\r\n", 1)[0], DAY)      # no trailer
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_volume(sv_file(DAY, [("GME", "1", "0", "2", "Q")], trailer=5),
                                     DAY)
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_volume("", DAY)

    def test_line_of_another_day_or_garbage_is_rejected(self):
        with self.assertRaises(ValueError):
            finra.parse_short_volume(sv_file(D(2026, 12, 21), [("GME", "1", "0", "2", "Q")]),
                                     DAY)
        with self.assertRaises(ValueError):
            finra.parse_short_volume(sv_file(DAY, [("GME", "x", "0", "2", "Q")]), DAY)
        with self.assertRaises(ValueError):
            finra.parse_short_volume(sv_file(DAY, [("GME", "-1", "0", "2", "Q")]), DAY)

    def test_empty_day(self):
        self.assertEqual(finra.parse_short_volume(sv_file(DAY, []), DAY), {})

    def test_rows_store_the_apewisdom_spelling(self):
        rows = finra.parse_short_volume(sv_file(DAY, [("BRK/B", "100", "5", "300", "N"),
                                                      ("SPY", "9", "0", "10", "N")]), DAY)
        wanted = finra.wanted_tickers(["BRK.B", "BFHPA", "AIRE"])
        stored, missing = finra.short_volume_rows(rows, wanted, DAY, "now", 0)
        self.assertEqual({r[1] for r in stored}, {"BRK.B", "SPY"})
        self.assertEqual(missing, ["BFHPA", "AIRE", "IWM"])


class ShortInterestParsingTest(unittest.TestCase):
    def test_quoted_file(self):
        text = si_file([si_record(SETTLEMENT, "GME", 50_000_000, 48_000_000, dtc="999.99",
                                  revision="R", split="S")])
        self.assertEqual(finra.parse_short_interest(text, SETTLEMENT)["GME"], {
            "short_interest": 50_000_000, "vorher": 48_000_000, "avg_volumen": 1000,
            "days_to_cover": Decimal("999.99"), "markt": "NYSE", "revidiert": 1, "split": 1})

    def test_unquoted_older_file_with_a_quote_in_a_name(self):
        text = si_file([si_record(SETTLEMENT, "GME", 7, name='"Game" Stop Inc')], quoted=False)
        record = finra.parse_short_interest(text, SETTLEMENT)["GME"]
        self.assertEqual((record["short_interest"], record["revidiert"]), (7, 0))

    def test_missing_field_short_line_wrong_date_or_no_rows(self):
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_interest("settlementDate|symbolCode\n2026-11-30|GME\n", SETTLEMENT)
        text = si_file([si_record(SETTLEMENT, "GME", 7)])
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_interest(text.rsplit("|", 3)[0], SETTLEMENT)
        with self.assertRaises(ValueError):
            finra.parse_short_interest(si_file([si_record(D(2026, 11, 13), "GME", 7)]),
                                       SETTLEMENT)
        with self.assertRaises(finra.IncompleteFile):
            finra.parse_short_interest(si_file([]), SETTLEMENT)

    def test_share_class_without_separator_is_matched_on_its_listing_market_only(self):
        rows = finra.parse_short_interest(si_file([
            si_record(SETTLEMENT, "BRKB", 16_000_000, market="NYSE"),
            si_record(SETTLEMENT, "ABCB", 5, market="NNM"),      # another company on Nasdaq
            si_record(SETTLEMENT, "BRKC", 7, market="ARCA"),     # an ETF, not a BRK class
            si_record(SETTLEMENT, "XYZD", 8, market="BZX"),      # an ETF
            si_record(SETTLEMENT, "MOGA", 3, market="AMEX"),
            si_record(SETTLEMENT, "LENB", 9, market="NYSE"),
            si_record(SETTLEMENT, "SPY", 1, market="ARCA")]), SETTLEMENT)
        wanted = finra.wanted_tickers(["BRK.B", "ABC.B", "BRK.C", "XYZ.D", "MOG.A", "LEN.B",
                                       "LENB"])
        stored, missing = finra.short_interest_rows(rows, wanted, SETTLEMENT, None, "now", 0)
        by_ticker = {r[1]: r for r in stored}
        self.assertEqual(by_ticker["BRK.B"][2], 16_000_000)
        self.assertEqual(by_ticker["MOG.A"][2], 3)
        self.assertEqual(by_ticker["LENB"][2], 9)
        self.assertNotIn("LEN.B", by_ticker)   # LENB is a wanted ticker of its own
        self.assertEqual(missing, ["ABC.B", "BRK.C", "XYZ.D", "LEN.B", "IWM"])
        self.assertEqual(by_ticker["SPY"][9], D(2026, 12, 9))      # veroeffentlicht


class FinraClientTest(unittest.TestCase):
    def setUp(self):
        self.http = FakeHttp()
        self.sleeps = []
        self.output = io.StringIO()
        self.client = finra.FinraClient(sleep=self.sleeps.append, session=self.http)

    def test_missing_file_is_none_not_an_error(self):
        self.http.route("CNMSshvol", lambda u, p: Response(403, "AccessDenied"))
        self.assertIsNone(self.client.short_volume(DAY))
        self.assertEqual(len(self.http.calls), 1)

    def test_both_files_generic_user_agent_and_pacing(self):
        self.http.route("CNMSshvol20261222.txt", lambda u, p: Response(
            200, sv_file(DAY, [("GME", "1", "0", "2", "Q")]), "Tue, 22 Dec 2026 22:17:59 GMT"))
        self.http.route("FORFshvol20261222.txt", lambda u, p: Response(
            200, sv_file(DAY, [("AABB", "3", "0", "4", "O")]), "Tue, 22 Dec 2026 22:18:03 GMT"))
        rows, stand = self.client.short_volume(DAY)
        self.assertEqual(set(rows), {"GME", "AABB"})
        self.assertEqual(stand, datetime(2026, 12, 22, 22, 18, 3))
        self.assertEqual([c[0] for c in self.http.calls], [
            "https://cdn.finra.org/equity/regsho/daily/CNMSshvol20261222.txt",
            "https://cdn.finra.org/equity/regsho/daily/FORFshvol20261222.txt"])
        self.assertEqual(self.http.calls[0][2]["User-Agent"], sammel_common.USER_AGENT)
        self.assertEqual(self.sleeps, [finra.REQUEST_INTERVAL] * 2)

    def test_truncated_file_and_server_error_are_downloaded_again(self):
        answers = [Response(503), Response(200, "Date|Symbol|ShortVolume|ShortExemptVolume|"
                                                "TotalVolume|Market\n20261130|GME|1|0"),
                   Response(200, si_file([si_record(SETTLEMENT, "GME", 7)]))]
        self.http.route("shrt20261130.csv", lambda u, p: answers.pop(0))
        with contextlib.redirect_stdout(self.output):
            rows, stand = self.client.short_interest(SETTLEMENT)
        self.assertEqual(rows["GME"]["short_interest"], 7)
        self.assertIsNone(stand)
        self.assertEqual([s for s in self.sleeps if s != finra.REQUEST_INTERVAL],
                         list(finra.FETCH_RETRY_DELAYS[:2]))

    def test_client_error_is_not_retried(self):
        self.http.route("shrt", lambda u, p: Response(400))
        with self.assertRaises(requests.HTTPError):
            self.client.short_interest(SETTLEMENT)
        self.assertEqual(len(self.http.calls), 1)


# --------------------------------------------------------------------------
# The nightly run
# --------------------------------------------------------------------------

class FinraDb(FakeDb):
    def add_default_handlers(self):
        super().add_default_handlers()
        self.handle(finra.SV_DAYS_STORED_SQL, lambda db, p: [
            (d,) for d in dict.fromkeys(r[0] for r in db.rows("finra_short_volumen")
                                        if r[0] >= p[0])])
        self.handle(finra.SI_STORED_SQL, lambda db, p: [
            (d,) for d in dict.fromkeys(r[0] for r in db.rows("finra_short_interest")
                                        if r[0] >= p[0])])
        self.handle(backfill_finra.SV_DAY_STORED_SQL, lambda db, p: [
            (1,) for r in db.rows("finra_short_volumen") if r[0] == p[0]][:1])
        self.handle(finra.SI_TICKERS_SQL, lambda db, p: [
            (r[1],) for r in db.rows("finra_short_interest") if r[0] == p[0]])


class FinraCdn:
    """FINRA's CDN: short volume files per day, short interest files per settlement date."""

    def __init__(self, http):
        self.volume = {}       # day: [(symbol, short, exempt, total, market)]
        self.interest = {}     # settlement: [records]
        http.route("shvol", self.short_volume)
        http.route("/biweekly/shrt", self.short_interest)

    def short_volume(self, url, params):
        name = url.rsplit("/", 1)[1]
        day = datetime.strptime(name[9:17], "%Y%m%d").date()
        if day not in self.volume:
            return Response(403, "AccessDenied")
        rows = self.volume[day] if name.startswith("CNMS") else []
        return Response(200, sv_file(day, rows), "Tue, 22 Dec 2026 22:17:59 GMT")

    def short_interest(self, url, params):
        settlement = datetime.strptime(url[-12:-4], "%Y%m%d").date()
        if settlement not in self.interest:
            return Response(403, "AccessDenied")
        return Response(200, si_file(self.interest[settlement]), "Mon, 14 Dec 2026 11:00:12 GMT")


def volume_rows(*symbols):
    return [(s, "100", "0", "250.5", "B,Q,N") for s in symbols]


class RunTestCase(unittest.TestCase):
    collected = {DAY: ["GME", "BRK.B", "AIRE"], D(2026, 12, 21): ["GME"],
                 D(2026, 11, 3): ["KO"]}

    def setUp(self):
        self.db = FinraDb(collected={k: list(v) for k, v in self.collected.items()})
        self.http = FakeHttp()
        self.cdn = FinraCdn(self.http)
        self.sleeps = []
        patches = [
            mock.patch.dict(os.environ, ENV),
            mock.patch.object(sammel_common.mysql.connector, "connect",
                              side_effect=self.db.connect),
            mock.patch.object(finra.requests, "get", side_effect=self.http.get),
            mock.patch.object(sammel_common.requests, "post"),
        ]
        started = [p.start() for p in patches]
        self.post = started[3]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def runs(self, job):
        return [r for r in self.db.runs if r["job"] == job]

    def telegram_texts(self):
        return [c.kwargs["data"]["text"] for c in self.post.call_args_list]


@mock.patch.object(finra, "load_dotenv", lambda: None)
@mock.patch.object(finra, "new_york_today", lambda: TODAY)
@mock.patch.object(finra, "last_finished_trading_day", lambda: DAY)
class FinraMainTest(RunTestCase):
    def setUp(self):
        super().setUp()
        for day in finra.trading_days(D(2026, 12, 12), D(2026, 12, 21)):
            self.cdn.volume[day] = volume_rows("GME", "SPY")
        self.cdn.volume[DAY] = volume_rows("GME", "BRK/B", "SPY", "IWM", "AAPL")
        self.cdn.interest[SETTLEMENT] = [si_record(SETTLEMENT, s, 1000 + n) for n, s in
                                         enumerate(["GME", "BRKB", "KO", "SPY", "AAPL"])]
        # the settlement date before, published 2026-11-24, is stored already
        self.db.tables["finra_short_interest"][(D(2026, 11, 13), "OLD")] = (D(2026, 11, 13),)

    def run_main(self, *argv):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return finra.main(list(argv), sleep=self.sleeps.append)

    def store_lookback_days(self):
        for day in finra.trading_days(D(2026, 12, 1), D(2026, 12, 21)):
            self.db.tables["finra_short_volumen"][(day, "SPY")] = (day, "SPY")

    def store_short_interest(self):
        for ticker in ("GME", "BRK.B", "AIRE", "KO", "SPY", "IWM"):
            self.db.tables["finra_short_interest"][(SETTLEMENT, ticker)] = (SETTLEMENT, ticker)

    def test_stores_the_day_and_the_new_short_interest(self):
        self.store_lookback_days()
        self.assertEqual(self.run_main(), 0)
        volume = {r[1]: r for r in self.db.rows("finra_short_volumen") if r[0] == DAY}
        self.assertEqual(set(volume), {"GME", "BRK.B", "SPY", "IWM"})
        self.assertEqual(volume["GME"][2:6], (Decimal("100"), Decimal("0"), Decimal("250.5"),
                                              "B,Q,N"))
        self.assertEqual(volume["GME"][7], 0)                       # rekonstruiert
        interest = {r[1]: r for r in self.db.rows("finra_short_interest") if r[0] == SETTLEMENT}
        # every ticker ever collected (KO only on another day) plus the benchmarks
        self.assertEqual(set(interest), {"GME", "BRK.B", "KO", "SPY"})
        gme = interest["GME"]
        self.assertEqual((gme[0], gme[2], gme[9], gme[10], gme[12]),
                         (SETTLEMENT, 1000, D(2026, 12, 9), datetime(2026, 12, 14, 11, 0, 12), 0))
        (run,) = self.runs("finra")
        self.assertEqual((run["status"], run["datum"], run["zeilen"]), ("ok", DAY, 8))
        self.assertIn("Short-Volumen 2026-12-22: 4 von 5 Tickern", run["bemerkung"])
        self.assertIn("Short Interest 2026-11-30: 4 von 6 Tickern", run["bemerkung"])
        self.assertEqual(run["quelle_stand"], "2026-12-22 22:17:59 UTC")
        self.post.assert_not_called()

    def test_missed_days_are_caught_up_as_reconstructed(self):
        self.assertEqual(self.run_main(), 0)
        days = {r[0]: r[7] for r in self.db.rows("finra_short_volumen")}
        self.assertEqual(days[DAY], 0)
        self.assertEqual(days[D(2026, 12, 21)], 1)
        self.assertEqual(min(days), D(2026, 12, 14))

    def test_second_run_downloads_nothing_and_overwrites_nothing(self):
        self.store_lookback_days()
        self.cdn.interest[SETTLEMENT] += [si_record(SETTLEMENT, s, 1) for s in ("AIRE", "IWM")]
        self.assertEqual(self.run_main(), 0)
        before = {t: dict(rows) for t, rows in self.db.tables.items()}
        calls = len(self.http.calls)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.http.calls), calls)
        self.assertEqual(self.db.tables, before)
        self.assertEqual([r["status"] for r in self.runs("finra")], ["ok", "uebersprungen"])

    def test_ticker_collected_later_gets_the_newest_short_interest(self):
        self.store_lookback_days()
        self.assertEqual(self.run_main(), 0)
        before = dict(self.db.tables["finra_short_interest"])
        self.db.collected[TODAY] = ["AAPL"]
        calls = len(self.http.calls)
        self.assertEqual(self.run_main(), 0)
        fetched = [c[0] for c in self.http.calls[calls:]]
        self.assertEqual(len(fetched), 1)
        self.assertIn("/biweekly/shrt20261130", fetched[0])
        interest = self.db.tables["finra_short_interest"]
        self.assertEqual({k: v for k, v in interest.items() if k in before}, before)
        self.assertEqual(set(interest) - set(before), {(SETTLEMENT, "AAPL")})
        aapl = interest[(SETTLEMENT, "AAPL")]
        self.assertEqual((aapl[2], aapl[9], aapl[12]), (1004, D(2026, 12, 9), 1))
        run = self.runs("finra")[-1]
        self.assertEqual((run["status"], run["zeilen"]), ("ok", 1))
        self.assertIn("Short Interest 2026-11-30 nachgeladen: 1 von 3 fehlenden Tickern",
                      run["bemerkung"])

    def test_ticker_not_in_finras_file_costs_one_download_and_stores_nothing(self):
        self.store_lookback_days()
        self.assertEqual(self.run_main(), 0)
        before = {t: dict(rows) for t, rows in self.db.tables.items()}
        calls = len(self.http.calls)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.http.calls), calls + 1)
        self.assertEqual(self.db.tables, before)
        run = self.runs("finra")[-1]
        self.assertEqual(run["status"], "uebersprungen")
        self.assertIn("nachgeladen: 0 von 2 fehlenden Tickern", run["bemerkung"])

    def test_stored_key_is_skipped_not_overwritten(self):
        self.store_lookback_days()
        old = (SETTLEMENT, "GME", 1, None, None, None, None, 0, 0, D(2026, 12, 9), None, "old", 1)
        self.db.tables["finra_short_interest"][(SETTLEMENT, "GME")] = old
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db.tables["finra_short_interest"][(SETTLEMENT, "GME")], old)

    def test_weekend_run_is_skipped_without_download(self):
        self.store_lookback_days()
        self.store_short_interest()
        self.assertEqual(self.run_main(), 0)
        calls = len(self.http.calls)
        # Sunday 02:20 Berlin: Saturday in New York, the last trading day is Friday
        with mock.patch.object(finra, "last_finished_trading_day", lambda: D(2026, 12, 18)), \
                mock.patch.object(finra, "new_york_today", lambda: D(2026, 12, 19)):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.http.calls), calls)
        self.assertEqual(self.runs("finra")[-1]["status"], "uebersprungen")
        self.post.assert_not_called()

    def test_day_not_yet_published_is_skipped_not_an_error(self):
        self.store_lookback_days()
        del self.cdn.volume[DAY]
        self.store_short_interest()
        self.assertEqual(self.run_main(), 0)
        (run,) = self.runs("finra")
        self.assertEqual(run["status"], "uebersprungen")
        self.assertIn("Short-Volumen 2026-12-22 noch nicht veröffentlicht", run["bemerkung"])
        self.post.assert_not_called()

    def test_short_interest_not_yet_on_the_cdn_is_tried_again(self):
        self.store_lookback_days()
        del self.cdn.interest[SETTLEMENT]
        with mock.patch.object(finra, "new_york_today", lambda: D(2026, 12, 15)):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.runs("finra")[0]["status"], "ok")
        self.assertIn("Short Interest 2026-11-30 noch nicht auf dem CDN",
                      self.runs("finra")[0]["bemerkung"])
        self.cdn.interest[SETTLEMENT] = [si_record(SETTLEMENT, "GME", 5)]
        self.assertEqual(self.run_main(), 0)
        self.assertEqual({r[1] for r in self.db.rows("finra_short_interest")
                          if r[0] == SETTLEMENT}, {"GME"})

    def test_overdue_file_is_reported(self):
        self.store_lookback_days()
        del self.cdn.interest[SETTLEMENT]
        # published 2026-12-09, still missing 14+ days later
        with mock.patch.object(finra, "new_york_today", lambda: D(2026, 12, 24)):
            self.assertEqual(self.run_main(), 0)
        (run,) = self.runs("finra")
        self.assertEqual(run["status"], "teilweise")
        self.assertIn("fehlt noch auf dem FINRA-CDN", run["bemerkung"])
        self.assertIn("unvollständig", self.telegram_texts()[0])

    def test_day_without_collected_tickers_stores_the_benchmarks(self):
        self.store_lookback_days()
        self.db.collected[DAY] = []
        self.assertEqual(self.run_main(), 0)
        volume = {r[1] for r in self.db.rows("finra_short_volumen") if r[0] == DAY}
        self.assertEqual(volume, {"SPY", "IWM"})
        self.assertIn("nur Benchmarks", self.runs("finra")[0]["bemerkung"])

    def test_empty_file_stores_nothing(self):
        self.store_lookback_days()
        self.cdn.volume[DAY] = []
        self.store_short_interest()
        self.assertEqual(self.run_main(), 0)
        (run,) = self.runs("finra")
        self.assertEqual((run["status"], run["zeilen"]), ("uebersprungen", 0))

    def test_part_failing_stores_the_other_part_and_alerts(self):
        self.store_lookback_days()
        self.http.route("/biweekly/shrt", lambda u, p: Response(400))
        self.assertEqual(self.run_main(), 0)
        (run,) = self.runs("finra")
        self.assertEqual(run["status"], "teilweise")
        self.assertIn("Short Interest fehlgeschlagen", run["bemerkung"])
        self.assertTrue(self.db.rows("finra_short_volumen"))
        self.assertIn("unvollständig", self.telegram_texts()[0])

    def test_failure_is_logged_and_reported(self):
        self.store_lookback_days()
        self.http.route("shvol", lambda u, p: Response(400))
        self.http.route("/biweekly/shrt", lambda u, p: Response(400))
        self.assertEqual(self.run_main(), 1)
        (run,) = self.runs("finra")
        self.assertEqual((run["status"], run["zeilen"]), ("fehler", 0))
        self.assertIn("fehlgeschlagen", self.telegram_texts()[0])


# --------------------------------------------------------------------------
# Backfill
# --------------------------------------------------------------------------

@mock.patch.object(backfill_finra, "load_dotenv", lambda: None)
@mock.patch.object(backfill_finra, "new_york_today", lambda: D(2025, 12, 2))
@mock.patch.object(backfill_finra, "last_finished_trading_day", lambda: D(2025, 11, 19))
class BackfillFinraTest(RunTestCase):
    collected = {D(2025, 11, 11): ["GME"], D(2025, 11, 12): ["GME", "AMC"],
                 D(2025, 11, 17): ["KO"]}

    def setUp(self):
        super().setUp()
        for day in finra.trading_days(D(2025, 11, 11), D(2025, 11, 18)):
            self.cdn.volume[day] = volume_rows("GME", "AMC", "KO", "SPY")
        for settlement in (D(2025, 10, 15), D(2025, 10, 31), D(2025, 11, 14)):
            self.cdn.interest[settlement] = [si_record(settlement, s, 10)
                                             for s in ("GME", "AMC", "KO", "IWM")]

    def run_backfill(self, *argv):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return backfill_finra.main(list(argv), sleep=self.sleeps.append)

    def test_backfills_both_datasets_as_reconstructed(self):
        self.assertEqual(self.run_backfill(), 0)
        volume = self.db.rows("finra_short_volumen")
        self.assertEqual({r[0] for r in volume}, set(finra.trading_days(D(2025, 11, 11),
                                                                         D(2025, 11, 18))))
        self.assertEqual({r[1] for r in volume if r[0] == D(2025, 11, 12)}, {"GME", "AMC", "SPY"})
        self.assertEqual({r[7] for r in volume}, {1})
        interest = self.db.rows("finra_short_interest")
        # the last date published before --from (2025-10-15), then every one since
        self.assertEqual(sorted({r[0] for r in interest}),
                         [D(2025, 10, 15), D(2025, 10, 31), D(2025, 11, 14)])
        self.assertEqual({r[1] for r in interest}, {"GME", "AMC", "KO", "IWM"})
        self.assertEqual({(r[0], r[9]) for r in interest},
                         {(D(2025, 10, 15), D(2025, 10, 24)), (D(2025, 10, 31), D(2025, 11, 11)),
                          (D(2025, 11, 14), D(2025, 11, 25))})
        self.assertEqual({r[12] for r in interest}, {1})
        (run,) = self.runs("backfill_finra")
        self.assertEqual((run["status"], run["datum"]), ("ok", D(2025, 11, 18)))
        self.assertIn("Short Interest: 3 Stichtage gespeichert, 0 ohne neue Zeilen, "
                      "0 schon vollständig", run["bemerkung"])
        self.post.assert_not_called()

    def test_rerun_without_new_rows_counts_dates_as_unchanged(self):
        self.assertEqual(self.run_backfill(), 0)
        self.assertEqual(self.run_backfill(), 0)
        second = self.runs("backfill_finra")[-1]
        # SPY is not in the files, so every date is downloaded again
        self.assertEqual(second["zeilen"], 0)
        self.assertIn("Short Interest: 0 Stichtage gespeichert, 3 ohne neue Zeilen, "
                      "0 schon vollständig", second["bemerkung"])

    def test_resumes_without_downloading_stored_days_again(self):
        self.http.route("CNMSshvol20251114", lambda u, p: (_ for _ in ()).throw(
            KeyboardInterrupt()))
        self.assertEqual(self.run_backfill(), 1)
        self.assertEqual({r[0] for r in self.db.rows("finra_short_volumen")},
                         {D(2025, 11, 11), D(2025, 11, 12), D(2025, 11, 13)})
        self.assertEqual(self.runs("backfill_finra")[0]["status"], "fehler")
        self.post.assert_not_called()               # Ctrl-C is not reported
        self.http.routes.pop(0)
        calls = len(self.http.calls)
        self.assertEqual(self.run_backfill(), 0)
        fetched = [c[0] for c in self.http.calls[calls:]]
        self.assertFalse(any("20251111" in url or "20251113" in url for url in fetched))
        self.assertEqual(len({r[0] for r in self.db.rows("finra_short_volumen")}), 6)

    def test_rerun_adds_tickers_collected_later_and_skips_complete_dates(self):
        for settlement, records in self.cdn.interest.items():
            records += [si_record(settlement, s, 20) for s in ("SPY", "XYZ")]
        self.assertEqual(self.run_backfill(), 0)
        calls = len(self.http.calls)
        self.assertEqual(self.run_backfill(), 0)
        self.assertEqual(len(self.http.calls), calls)        # nothing missing, no download
        before = dict(self.db.tables["finra_short_interest"])
        self.db.collected[D(2025, 11, 18)] = ["XYZ"]
        self.assertEqual(self.run_backfill(), 0)
        fetched = [c[0] for c in self.http.calls[calls:]]
        self.assertEqual(len(fetched), 3)
        self.assertTrue(all("/biweekly/shrt" in url for url in fetched))
        interest = self.db.tables["finra_short_interest"]
        self.assertEqual({k: v for k, v in interest.items() if k in before}, before)
        self.assertEqual(set(interest) - set(before),
                         {(s, "XYZ") for s in (D(2025, 10, 15), D(2025, 10, 31),
                                               D(2025, 11, 14))})

    def test_live_rows_are_kept(self):
        live = (D(2025, 11, 12), "GME", Decimal("1"), Decimal("0"), Decimal("2"), "Q", "live", 0)
        self.db.tables["finra_short_volumen"][(D(2025, 11, 12), "GME")] = live
        self.assertEqual(self.run_backfill(), 0)
        self.assertEqual(self.db.tables["finra_short_volumen"][(D(2025, 11, 12), "GME")], live)
        self.assertNotIn((D(2025, 11, 12), "AMC"), self.db.tables["finra_short_volumen"])

    def test_missing_day_makes_the_run_partial(self):
        del self.cdn.volume[D(2025, 11, 13)]
        self.assertEqual(self.run_backfill(), 0)
        (run,) = self.runs("backfill_finra")
        self.assertEqual(run["status"], "teilweise")
        self.assertIn("2025-11-13", run["bemerkung"])
        self.assertIn("unvollständig", self.telegram_texts()[0])

    def test_from_after_to_is_rejected(self):
        with self.assertRaises(SystemExit):
            self.run_backfill("--from", "2025-11-20", "--to", "2025-11-12")


if __name__ == "__main__":
    unittest.main()
