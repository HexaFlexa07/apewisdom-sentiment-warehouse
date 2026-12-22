"""Tests for backfill_kurse.py and backfill_mcap.py: resumable price backfill,
point-in-time share counts (known from the day after filing), splits, the
split-basis correction and its flag, and the separation from live tables.

Network and database are mocked; run with: python -m unittest
"""

import contextlib
import io
import math
import os
import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

import backfill_kurse
import backfill_mcap
import marktquellen
import sammel_common
from test_marktdaten import (ENV, FakeDb, FakeHttp, FakePacer, FakeResponse, bar,
                             companyfacts)

D = date


def rec(asof, filed, val):
    return {"asof": asof, "known": filed, "val": val}


# --------------------------------------------------------------------------
# backfill_mcap: the method
# --------------------------------------------------------------------------

class ShareRecordsTest(unittest.TestCase):
    def test_cover_page_concept_wins_over_balance_sheet(self):
        rows = [("A-1", marktquellen.DEI_SHARES, D(2026, 9, 30), 100, D(2026, 11, 5)),
                ("A-1", marktquellen.GAAP_SHARES, D(2026, 9, 30), 90, D(2026, 11, 5))]
        self.assertEqual(backfill_mcap.share_records(rows),
                         [rec(D(2026, 9, 30), D(2026, 11, 5), 100)])

    def test_balance_sheet_concept_without_cover_page(self):
        rows = [("A-1", marktquellen.GAAP_SHARES, D(2026, 9, 30), 90, D(2026, 11, 5)),
                ("A-0", marktquellen.GAAP_SHARES, D(2026, 6, 30), 0, D(2026, 8, 5))]
        self.assertEqual(backfill_mcap.share_records(rows),
                         [rec(D(2026, 9, 30), D(2026, 11, 5), 90)])


class PointInTimeTest(unittest.TestCase):
    def test_known_only_from_the_day_after_filing(self):
        records = backfill_mcap.to_today([rec(D(2026, 9, 30), D(2026, 11, 5), 100_000_000)], [])
        days = [D(2026, 11, 4), D(2026, 11, 5), D(2026, 11, 6)]
        self.assertEqual(list(backfill_mcap.pit_counts(records, days)), [D(2026, 11, 6)])

    def test_newest_as_of_date_wins_but_late_old_filings_do_not(self):
        records = backfill_mcap.to_today([
            rec(D(2026, 6, 30), D(2026, 8, 5), 100_000_000),
            rec(D(2026, 9, 30), D(2026, 11, 5), 120_000_000),
            rec(D(2026, 6, 30), D(2026, 11, 20), 101_000_000),   # amendment of an older period
        ], [])
        got = backfill_mcap.pit_counts(records, [D(2026, 11, 1), D(2026, 11, 10), D(2026, 12, 1)])
        self.assertEqual({d: round(math.exp(r["lv"])) for d, r in got.items()},
                         {D(2026, 11, 1): 100_000_000, D(2026, 11, 10): 120_000_000,
                          D(2026, 12, 1): 120_000_000})

    def test_stale_counts_are_not_used(self):
        records = backfill_mcap.to_today([rec(D(2025, 6, 30), D(2025, 8, 1), 5_000_000)], [])
        got = backfill_mcap.pit_counts(records, [D(2026, 7, 1), D(2026, 8, 10)])
        self.assertEqual(list(got), [D(2026, 7, 1)])


class ReconstructTest(unittest.TestCase):
    def test_count_is_carried_across_a_later_split(self):
        records = [rec(D(2026, 9, 30), D(2026, 11, 5), 100_000_000)]
        splits = [(D(2026, 11, 20), 0.1)]          # 1-for-10 reverse split
        closes = {D(2026, 11, 19): 2.0, D(2026, 11, 20): 21.0}
        rows = backfill_mcap.reconstruct("XYZ", closes, records, splits, "now")
        by_day = {r[0]: r for r in rows}
        self.assertEqual(by_day[D(2026, 11, 19)][3], 100_000_000)
        self.assertEqual(by_day[D(2026, 11, 20)][3], 10_000_000)
        self.assertEqual(by_day[D(2026, 11, 20)][8], Decimal("210000000.00"))
        self.assertEqual(by_day[D(2026, 11, 20)][2:7],
                         ("runde2_edgar_v1", 10_000_000, "edgar", D(2026, 11, 6), 0))
        self.assertEqual(by_day[D(2026, 11, 20)][7], Decimal("21.000000"))

    def test_count_dated_on_the_wrong_side_of_a_split_is_corrected_and_flagged(self):
        splits = [(D(2026, 6, 15), 0.1)]          # 1-for-10 reverse split on 2026-06-15
        records = [
            rec(D(2026, 3, 31), D(2026, 5, 1), 1_000_000_000),   # before the split
            rec(D(2026, 6, 10), D(2026, 6, 20), 100_000_000),    # dated before, counted after
            rec(D(2026, 6, 30), D(2026, 8, 10), 100_000_000),
            rec(D(2026, 9, 30), D(2026, 11, 5), 100_000_000),
        ]
        closes = {D(2026, 5, 5): 1.0, D(2026, 7, 1): 10.0, D(2026, 8, 20): 10.0}
        rows = {r[0]: r for r in backfill_mcap.reconstruct("XYZ", closes, records, splits, "t")}
        self.assertEqual(rows[D(2026, 5, 5)][3], 1_000_000_000)
        self.assertEqual(rows[D(2026, 5, 5)][6], 0)
        # without the correction the count would be 10M (one split factor off)
        self.assertEqual(rows[D(2026, 7, 1)][3], 100_000_000)
        self.assertEqual(rows[D(2026, 7, 1)][6], 1)
        self.assertEqual(rows[D(2026, 7, 1)][5], D(2026, 6, 21))
        self.assertEqual(rows[D(2026, 8, 20)][6], 0)

    def test_isolated_outlier_is_dropped(self):
        records = [rec(D(2026, 3, 31), D(2026, 5, 1), 100_000_000),
                   rec(D(2026, 6, 30), D(2026, 8, 1), 300_000_000),
                   rec(D(2026, 9, 30), D(2026, 11, 1), 101_000_000)]
        kept = backfill_mcap.to_today(records, [])
        self.assertEqual([r["val"] for r in kept], [100_000_000, 101_000_000])

    def test_below_one_million_is_a_measurement_error(self):
        rows = backfill_mcap.reconstruct("TINY", {D(2026, 12, 1): 0.01},
                                         [rec(D(2026, 9, 30), D(2026, 11, 5), 50_000_000)], [], "t")
        self.assertEqual(rows, [])

    def test_implausible_against_the_vendor_market_cap(self):
        rows = backfill_mcap.reconstruct("ADR", {D(2026, 12, 1): 10.0, D(2026, 12, 2): 10.0},
                                         [rec(D(2026, 9, 30), D(2026, 11, 5), 700_000_000)], [],
                                         "t")
        self.assertIsNone(backfill_mcap.implausible(rows, (D(2026, 12, 2), 6e9)))
        self.assertEqual(backfill_mcap.implausible(rows, (D(2026, 12, 2), 1e9)),
                         "edgar_vs_massive_7.00")
        self.assertIsNone(backfill_mcap.implausible(rows, None))


# --------------------------------------------------------------------------
# backfill_kurse
# --------------------------------------------------------------------------

@mock.patch.dict(os.environ, ENV)
@mock.patch.object(backfill_kurse, "load_dotenv", lambda: None)
class BackfillKurseTest(unittest.TestCase):
    FIRST = D(2025, 11, 11)          # Tuesday

    def setUp(self):
        self.db = FakeDb(collected={D(2025, 11, 11): ["GME", "BRK.B"],
                                    D(2025, 11, 12): ["GME"],
                                    D(2025, 11, 14): ["AMC"]})
        self.http = FakeHttp()
        self.holidays = {D(2025, 11, 13)}
        self.http.route("/v2/aggs/grouped", self.grouped)
        self.http.route("/stocks/v1/splits", lambda u, p: FakeResponse(200, {"results": [
            {"ticker": "AMC", "execution_date": "2025-08-01", "split_from": 10, "split_to": 1}]}))
        self.http.route("/stocks/v1/dividends", lambda u, p: FakeResponse(200, {"results": []}))
        patches = [
            mock.patch.object(sammel_common.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(marktquellen.requests, "get", side_effect=self.http.get),
            mock.patch.object(sammel_common.requests, "post"),
            mock.patch.object(marktquellen, "MassivePacer", lambda **kw: FakePacer()),
            mock.patch.object(backfill_kurse, "us_market_day", lambda: D(2025, 11, 18)),
        ]
        self.post = [p.start() for p in patches][2]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def grouped(self, url, params):
        day = marktquellen.parse_day(url.rsplit("/", 1)[-1])
        if day in self.holidays:
            return FakeResponse(200, {"status": "OK", "resultsCount": 0})
        return FakeResponse(200, {"status": "OK", "results": [
            bar("GME", 20.0), bar("BRK.B", 500.0), bar("AMC", 3.0), bar("SPY", 600.0),
            bar("IWM", 240.0), bar("DELISTED", 1.0)]})

    def run_main(self, *argv):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return backfill_kurse.main(list(argv), sleep=lambda s: None)

    def grouped_days(self):
        return [c[0].rsplit("/", 1)[-1] for c in self.http.calls if "/v2/aggs" in c[0]]

    def test_backfills_every_weekday_marked_as_reconstructed(self):
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 0)
        # 11-15/16 are a weekend: no calls
        self.assertEqual(self.grouped_days(), ["2025-11-11", "2025-11-12", "2025-11-13",
                                               "2025-11-14", "2025-11-17"])
        rows = self.db.rows("kurs_taeglich")
        self.assertEqual({(r[2], r[11]) for r in rows}, {("massive_backfill", 1)})
        per_day = {}
        for r in rows:
            per_day.setdefault(r[0], set()).add(r[1])
        self.assertEqual(per_day, {D(2025, 11, 11): {"GME", "BRK.B", "SPY", "IWM"},
                                   D(2025, 11, 12): {"GME", "SPY", "IWM"},
                                   D(2025, 11, 14): {"AMC", "SPY", "IWM"},
                                   D(2025, 11, 17): {"SPY", "IWM"}})
        (split,) = self.db.rows("kapitalmassnahme")
        self.assertEqual(split[:4], ("AMC", "split", D(2025, 8, 1), "massive_backfill"))
        self.assertEqual(split[9], 1)
        splits_call = [c for c in self.http.calls if "splits" in c[0]][0]
        self.assertEqual(splits_call[1]["execution_date.gte"],
                         (self.FIRST - timedelta(days=backfill_kurse.SPLIT_LOOKBACK_DAYS))
                         .isoformat())
        (run,) = self.db.runs
        self.assertEqual((run["job"], run["status"], run["datum"], run["zeilen"]),
                         ("backfill_kurse", "ok", D(2025, 11, 17), 13))
        self.assertIn("1 ohne Handel", run["bemerkung"])

    def test_resume_skips_stored_days_and_never_overwrites(self):
        self.http.route("/v2/aggs/grouped", lambda u, p: (_ for _ in ()).throw(KeyboardInterrupt)
                        if u.endswith("2025-11-14") else self.grouped(u, p))
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 1)
        self.assertEqual(self.db.runs[-1]["status"], "fehler")
        stored = dict(self.db.tables["kurs_taeglich"])
        self.assertEqual({k[0] for k in stored}, {D(2025, 11, 11), D(2025, 11, 12)})
        self.post.assert_not_called()          # interrupted by hand: no alarm
        self.http.calls.clear()
        self.http.route("/v2/aggs/grouped", self.grouped)
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 0)
        # days already stored are not fetched again; the holiday is asked again
        self.assertEqual(self.grouped_days(), ["2025-11-13", "2025-11-14", "2025-11-17"])
        for key, row in stored.items():
            self.assertEqual(self.db.tables["kurs_taeglich"][key], row)

    def test_live_rows_are_kept_next_to_backfilled_ones(self):
        live = (D(2025, 11, 11), "GME", "massive", None, None, None, Decimal("19"), None, None,
                None, "t", 0)
        self.db.tables["kurs_taeglich"][(D(2025, 11, 11), "GME", "MASSIVE")] = live
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-11"), 0)
        self.assertEqual(self.db.tables["kurs_taeglich"][(D(2025, 11, 11), "GME", "MASSIVE")], live)
        self.assertIn((D(2025, 11, 11), "GME", "MASSIVE_BACKFILL"), self.db.tables["kurs_taeglich"])

    def test_massive_error_is_reported(self):
        self.http.route("/stocks/v1/splits", lambda u, p: FakeResponse(403, {}))
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-12"), 1)
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Kurs-Backfill fehlgeschlagen", text)
        self.assertEqual(self.db.runs[-1]["status"], "fehler")


# --------------------------------------------------------------------------
# backfill_mcap: end to end
# --------------------------------------------------------------------------

def add_mcap_handlers(db):
    bm = backfill_mcap
    db.handle(bm.EDGAR_CIKS_SQL, lambda d, p: [(c,) for c in {r[0] for r in d.rows("edgar_aktien")}])
    db.handle(bm.EDGAR_ROWS_SQL, lambda d, p: [r[:6] for r in d.rows("edgar_aktien")])
    db.handle(bm.CLOSES_SQL, lambda d, p: [
        (r[0], r[1], r[6]) for r in sorted(d.rows("kurs_taeglich"), key=lambda r: (r[0], r[2]))
        if p[0] <= r[0] <= p[1] and r[6] is not None])
    db.handle(bm.MAX_KURS_DAY_SQL, lambda d, p: [(max((r[0] for r in d.rows("kurs_taeglich")),
                                                      default=None),)])
    db.handle(bm.SPLITS_SQL, lambda d, p: [(r[0], r[2], r[4], r[5])
                                           for r in d.rows("kapitalmassnahme") if r[1] == "split"])
    db.handle(bm.VENDOR_SQL, lambda d, p: [
        (r[1], r[0], r[5]) for r in d.rows("aktien_snapshot") if r[5]])
    db.handle(bm.EXISTING_SQL, lambda d, p: [
        (r[0], r[1]) for r in d.rows("mcap_rekonstruiert") if r[2] == p[0] and p[1] <= r[0] <= p[2]])


@mock.patch.dict(os.environ, ENV)
@mock.patch.object(backfill_mcap, "load_dotenv", lambda: None)
class BackfillMcapMainTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb(collected={D(2025, 11, 11): ["GME", "ADR"]})
        add_mcap_handlers(self.db)
        for day, gme, adr in ((D(2025, 11, 11), 20.0, 10.0), (D(2025, 11, 12), 21.0, 10.0),
                              (D(2025, 12, 2), 22.0, 10.0)):
            for ticker, close in (("GME", gme), ("ADR", adr), ("SPY", 600.0)):
                self.db.tables["kurs_taeglich"][(day, ticker, "MASSIVE_BACKFILL")] = (
                    day, ticker, "massive_backfill", None, None, None, Decimal(str(close)),
                    None, None, None, "t", 1)
        # Massive's market cap for the ADR is 7x below EDGAR x price: discarded
        self.db.tables["aktien_snapshot"][(D(2025, 12, 2), "ADR", "MASSIVE")] = (
            D(2025, 12, 2), "ADR", "massive", None, None, Decimal("1000000000"), None, "ADRC",
            "t", 0)
        self.http = FakeHttp()
        self.http.route("company_tickers.json", lambda u, p: FakeResponse(200, {
            "0": {"cik_str": 1326380, "ticker": "GME", "title": "GameStop"},
            "1": {"cik_str": 777, "ticker": "ADR", "title": "Some ADR"}}))
        self.http.route("CIK0001326380", lambda u, p: FakeResponse(200, companyfacts(
            ("2025-09-05", 447_000_000, "acc-1", "2025-09-10", "10-Q"),
            ("2025-11-28", 448_000_000, "acc-2", "2025-12-01", "10-Q"))))
        self.http.route("CIK0000000777", lambda u, p: FakeResponse(200, companyfacts(
            ("2025-06-30", 700_000_000, "acc-9", "2025-07-30", "20-F"))))
        patches = [
            mock.patch.object(sammel_common.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(marktquellen.requests, "get", side_effect=self.http.get),
            mock.patch.object(sammel_common.requests, "post"),
            mock.patch.object(backfill_mcap, "us_market_day", lambda: D(2025, 12, 3)),
        ]
        self.post = [p.start() for p in patches][2]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def run_main(self, *argv):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return backfill_mcap.main(list(argv), sleep=lambda s: None)

    def test_reconstructs_only_into_its_own_table(self):
        live_before = {t: dict(self.db.tables[t]) for t in ("kurs_taeglich", "aktien_snapshot")}
        self.assertEqual(self.run_main(), 0)
        rows = {(r[0], r[1]): r for r in self.db.rows("mcap_rekonstruiert")}
        self.assertEqual(set(rows), {(D(2025, 11, 11), "GME"), (D(2025, 11, 12), "GME"),
                                     (D(2025, 12, 2), "GME")})
        self.assertEqual(rows[(D(2025, 11, 11), "GME")][3:9],
                         (447_000_000, "edgar", D(2025, 9, 11), 0, Decimal("20.000000"),
                          Decimal("8940000000.00")))
        # the count filed on 12-01 is used from 12-02 on
        self.assertEqual(rows[(D(2025, 12, 2), "GME")][3], 448_000_000)
        for t, before in live_before.items():
            self.assertEqual(self.db.tables[t], before)
        self.assertEqual({r[0] for r in self.db.rows("edgar_aktien")}, {1326380, 777})
        (run,) = self.db.runs
        self.assertEqual((run["job"], run["status"], run["zeilen"], run["datum"]),
                         ("backfill_mcap", "ok", 3, D(2025, 12, 2)))
        self.assertIn("1 Ticker verworfen: ADR: edgar_vs_massive_7.00", run["bemerkung"])
        self.post.assert_not_called()

    def test_rerun_adds_nothing_and_fetches_no_known_cik(self):
        self.assertEqual(self.run_main(), 0)
        before = dict(self.db.tables["mcap_rekonstruiert"])
        calls = sum("companyfacts" in c[0] for c in self.http.calls)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db.tables["mcap_rekonstruiert"], before)
        self.assertEqual(sum("companyfacts" in c[0] for c in self.http.calls), calls)
        self.assertEqual(self.db.runs[-1]["zeilen"], 0)

    def test_failed_companyfacts_is_partial(self):
        self.http.route("CIK0000000777", lambda u, p: FakeResponse(500))
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db.runs[-1]["status"], "teilweise")
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Mcap-Backfill unvollständig", text)

    def test_empty_price_table_fails(self):
        self.db.tables["kurs_taeglich"].clear()
        self.assertEqual(self.run_main("--skip-edgar"), 1)
        self.assertEqual(self.db.runs[-1]["status"], "fehler")


if __name__ == "__main__":
    unittest.main()
