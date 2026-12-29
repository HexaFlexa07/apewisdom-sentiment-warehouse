"""Tests for backfill_prices.py and backfill_mcap.py: resumable price backfill,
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

from backfill import backfill_mcap
from backfill import backfill_prices
from collectors import collector_common
from collectors import market_data
from collectors import market_sources
from tests.test_market_data import (ENV, FakeDb, FakeHttp, FakePacer, FakeResponse, bar,
                             companyfacts)

D = date


def rec(asof, filed, val):
    return {"asof": asof, "known": filed, "val": val}


# --------------------------------------------------------------------------
# backfill_mcap: the method
# --------------------------------------------------------------------------

class ShareRecordsTest(unittest.TestCase):
    def test_cover_page_concept_wins_over_balance_sheet(self):
        rows = [("A-1", market_sources.DEI_SHARES, D(2026, 9, 30), 100, D(2026, 11, 5)),
                ("A-1", market_sources.GAAP_SHARES, D(2026, 9, 30), 90, D(2026, 11, 5))]
        self.assertEqual(backfill_mcap.share_records(rows),
                         [rec(D(2026, 9, 30), D(2026, 11, 5), 100)])

    def test_balance_sheet_concept_without_cover_page(self):
        rows = [("A-1", market_sources.GAAP_SHARES, D(2026, 9, 30), 90, D(2026, 11, 5)),
                ("A-0", market_sources.GAAP_SHARES, D(2026, 6, 30), 0, D(2026, 8, 5))]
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
                         ("round2_edgar_v1", 10_000_000, "edgar", D(2026, 11, 6), 0))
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


# --------------------------------------------------------------------------
# backfill_prices
# --------------------------------------------------------------------------

@mock.patch.dict(os.environ, ENV)
@mock.patch.object(backfill_prices, "load_dotenv", lambda: None)
class BackfillPricesTest(unittest.TestCase):
    FIRST = D(2025, 11, 11)          # Tuesday

    def setUp(self):
        self.db = FakeDb(collected={D(2025, 11, 11): ["GME", "BRK.B"],
                                    D(2025, 11, 12): ["GME"],
                                    D(2025, 11, 14): ["AMC"]})
        self.db.handle(backfill_prices.DAY_BACKFILLED_SQL, lambda db, p: [
            (r[1],) for r in db.rows("price_daily") if (r[0], r[2]) == tuple(p)])
        self.http = FakeHttp()
        self.holidays = {D(2025, 11, 13)}
        self.http.route("/v2/aggs/grouped", self.grouped)
        self.http.route("/stocks/v1/splits", lambda u, p: FakeResponse(200, {"results": [
            {"ticker": "AMC", "execution_date": "2025-08-01", "split_from": 10, "split_to": 1}]}))
        self.http.route("/stocks/v1/dividends", lambda u, p: FakeResponse(200, {"results": []}))
        patches = [
            mock.patch.object(collector_common.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(market_sources.requests, "get", side_effect=self.http.get),
            mock.patch.object(collector_common.requests, "post"),
            mock.patch.object(market_sources, "MassivePacer", lambda **kw: FakePacer()),
            mock.patch.object(backfill_prices, "us_market_day", lambda: D(2025, 11, 18)),
        ]
        self.post = [p.start() for p in patches][2]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def grouped(self, url, params):
        day = market_sources.parse_day(url.rsplit("/", 1)[-1])
        if day in self.holidays:
            return FakeResponse(200, {"status": "OK", "resultsCount": 0})
        return FakeResponse(200, {"status": "OK", "results": [
            bar("GME", 20.0), bar("BRK.B", 500.0), bar("AMC", 3.0), bar("SPY", 600.0),
            bar("IWM", 240.0), bar("DELISTED", 1.0)]})

    def run_main(self, *argv):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return backfill_prices.main(list(argv), sleep=lambda s: None)

    def grouped_days(self):
        return [c[0].rsplit("/", 1)[-1] for c in self.http.calls if "/v2/aggs" in c[0]]

    def test_backfills_every_weekday_marked_as_reconstructed(self):
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 0)
        # 11-15/16 are a weekend: no calls
        self.assertEqual(self.grouped_days(), ["2025-11-11", "2025-11-12", "2025-11-13",
                                               "2025-11-14", "2025-11-17"])
        rows = self.db.rows("price_daily")
        self.assertEqual({(r[2], r[11]) for r in rows}, {("massive_backfill", 1)})
        per_day = {}
        for r in rows:
            per_day.setdefault(r[0], set()).add(r[1])
        # Every day lies within 5 trading days before or 20 after a top-100
        # day of each collected ticker, so all three are stored on every day.
        every = {"GME", "BRK.B", "AMC", "SPY", "IWM"}
        self.assertEqual(per_day, {D(2025, 11, 11): every, D(2025, 11, 12): every,
                                   D(2025, 11, 14): every, D(2025, 11, 17): every})
        (split,) = self.db.rows("corporate_action")
        self.assertEqual(split[:4], ("AMC", "split", D(2025, 8, 1), "massive_backfill"))
        self.assertEqual(split[9], 1)
        splits_call = [c for c in self.http.calls if "splits" in c[0]][0]
        self.assertEqual(splits_call[1]["execution_date.gte"],
                         (self.FIRST - timedelta(days=backfill_prices.SPLIT_LOOKBACK_DAYS))
                         .isoformat())
        (run,) = self.db.runs
        self.assertEqual((run["job"], run["status"], run["collection_date"], run["rows_written"]),
                         ("backfill_prices", "ok", D(2025, 11, 17), 21))
        self.assertIn("1 without trading", run["remark"])

    def test_resume_skips_stored_days_and_never_overwrites(self):
        self.http.route("/v2/aggs/grouped", lambda u, p: (_ for _ in ()).throw(KeyboardInterrupt)
                        if u.endswith("2025-11-14") else self.grouped(u, p))
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 1)
        self.assertEqual(self.db.runs[-1]["status"], "failed")
        stored = dict(self.db.tables["price_daily"])
        self.assertEqual({k[0] for k in stored}, {D(2025, 11, 11), D(2025, 11, 12)})
        self.post.assert_not_called()          # interrupted by hand: no alarm
        self.assertIn("to resume, run it again with --from", self.output.getvalue())
        self.http.calls.clear()
        self.http.route("/v2/aggs/grouped", self.grouped)
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 0)
        # days already stored are not fetched again; the holiday is asked again
        self.assertEqual(self.grouped_days(), ["2025-11-13", "2025-11-14", "2025-11-17"])
        for key, row in stored.items():
            self.assertEqual(self.db.tables["price_daily"][key], row)

    def test_resuming_from_the_last_printed_day_asks_no_earlier_day_again(self):
        self.db.collected[D(2025, 11, 11)].append("NOPRICE")     # leaves a gap on every day
        self.http.route("/v2/aggs/grouped", lambda u, p: (_ for _ in ()).throw(KeyboardInterrupt)
                        if u.endswith("2025-11-14") else self.grouped(u, p))
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-17"), 1)
        self.http.calls.clear()
        self.http.route("/v2/aggs/grouped", self.grouped)
        self.assertEqual(self.run_main("--from", "2025-11-13", "--to", "2025-11-17"), 0)
        self.assertEqual(self.grouped_days(), ["2025-11-13", "2025-11-14", "2025-11-17"])
        self.assertEqual({r[0] for r in self.db.rows("price_daily")},
                         {D(2025, 11, 11), D(2025, 11, 12), D(2025, 11, 14), D(2025, 11, 17)})

    def test_top_100_tickers_from_5_trading_days_before_to_20_after(self):
        # GME is in the top 100 only on Wed 2025-12-10; RANKLOW only at rank 101.
        self.db.collected = {D(2025, 12, 10): ["GME"] + [f"T{n}" for n in range(99)] + ["RANKLOW"]}
        db = self.db.connect()
        days = {D(2025, 12, 2): False,    # 6 trading days before
                D(2025, 12, 3): True,     # 5 trading days before
                D(2025, 12, 10): True,
                D(2026, 1, 9): True,      # 20 trading days after (with 12-25 and 1-1 closed)
                D(2026, 1, 12): False}    # 21 trading days after
        for day, inside in days.items():
            tickers = market_data.top_tickers(db.cursor(), day)
            self.assertEqual("GME" in tickers, inside, day)
            self.assertNotIn("RANKLOW", tickers)

    def test_rerun_fills_gaps_of_partly_stored_days(self):
        # An earlier, narrower run stored only GME on 11-11 and every ticker on 11-12.
        old = (D(2025, 11, 11), "GME", "massive_backfill", None, None, None, Decimal("19"),
               None, None, None, "old", 1)
        self.db.tables["price_daily"][(D(2025, 11, 11), "GME", "MASSIVE_BACKFILL")] = old
        for t in ("GME", "BRK.B", "AMC", "SPY", "IWM"):
            self.db.tables["price_daily"][(D(2025, 11, 12), t, "MASSIVE_BACKFILL")] = (
                D(2025, 11, 12), t, "massive_backfill") + (None,) * 9
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-12"), 0)
        self.assertEqual(self.grouped_days(), ["2025-11-11"])       # 11-12 is complete
        self.assertEqual(self.db.tables["price_daily"][(D(2025, 11, 11), "GME",
                                                        "MASSIVE_BACKFILL")], old)
        self.assertEqual(sorted(r[1] for r in self.db.rows("price_daily")
                                if r[0] == D(2025, 11, 11)),
                         ["AMC", "BRK.B", "GME", "IWM", "SPY"])
        self.assertIn("4 new prices for 4 of 5 tickers", self.output.getvalue())
        self.assertIn("1 days stored, 1 already there", self.db.runs[-1]["remark"])

    def test_live_rows_are_kept_next_to_backfilled_ones(self):
        live = (D(2025, 11, 11), "GME", "massive", None, None, None, Decimal("19"), None, None,
                None, "t", 0)
        self.db.tables["price_daily"][(D(2025, 11, 11), "GME", "MASSIVE")] = live
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-11"), 0)
        self.assertEqual(self.db.tables["price_daily"][(D(2025, 11, 11), "GME", "MASSIVE")], live)
        self.assertIn((D(2025, 11, 11), "GME", "MASSIVE_BACKFILL"), self.db.tables["price_daily"])

    def test_massive_error_is_reported(self):
        self.http.route("/stocks/v1/splits", lambda u, p: FakeResponse(403, {}))
        self.assertEqual(self.run_main("--from", "2025-11-11", "--to", "2025-11-12"), 1)
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Price backfill failed", text)
        self.assertEqual(self.db.runs[-1]["status"], "failed")


# --------------------------------------------------------------------------
# backfill_mcap: end to end
# --------------------------------------------------------------------------

def add_mcap_handlers(db):
    bm = backfill_mcap
    db.handle(bm.EDGAR_CIKS_SQL, lambda d, p: [(c,) for c in {r[0] for r in d.rows("edgar_shares")}])
    db.handle(bm.EDGAR_ROWS_SQL, lambda d, p: [r[:6] for r in d.rows("edgar_shares")])
    db.handle(bm.CLOSES_SQL, lambda d, p: [
        (r[0], r[1], r[6]) for r in sorted(d.rows("price_daily"), key=lambda r: (r[0], r[2]))
        if p[0] <= r[0] <= p[1] and r[6] is not None])
    db.handle(bm.MAX_PRICE_DAY_SQL, lambda d, p: [(max((r[0] for r in d.rows("price_daily")),
                                                      default=None),)])
    db.handle(bm.SPLITS_SQL, lambda d, p: [(r[0], r[2], r[4], r[5])
                                           for r in d.rows("corporate_action") if r[1] == "split"])
    db.handle(bm.FOREIGN_CIKS_SQL, lambda d, p: [
        (c,) for c in {r[0] for r in d.rows("edgar_shares") if r[6] in bm.FOREIGN_FORMS}])
    db.handle(bm.EXISTING_SQL, lambda d, p: [
        (r[0], r[1]) for r in d.rows("mcap_reconstructed") if r[2] == p[0] and p[1] <= r[0] <= p[2]])


@mock.patch.dict(os.environ, ENV)
@mock.patch.object(backfill_mcap, "load_dotenv", lambda: None)
class BackfillMcapMainTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb(collected={D(2025, 11, 11): ["GME", "ADR"]})
        add_mcap_handlers(self.db)
        for day, gme, adr in ((D(2025, 11, 11), 20.0, 10.0), (D(2025, 11, 12), 21.0, 10.0),
                              (D(2025, 12, 2), 22.0, 10.0)):
            for ticker, close in (("GME", gme), ("ADR", adr), ("SPY", 600.0)):
                self.db.tables["price_daily"][(day, ticker, "MASSIVE_BACKFILL")] = (
                    day, ticker, "massive_backfill", None, None, None, Decimal(str(close)),
                    None, None, None, "t", 1)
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
            mock.patch.object(collector_common.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(market_sources.requests, "get", side_effect=self.http.get),
            mock.patch.object(collector_common.requests, "post"),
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
        live_before = {t: dict(self.db.tables[t]) for t in ("price_daily", "shares_snapshot")}
        self.assertEqual(self.run_main(), 0)
        rows = {(r[0], r[1]): r for r in self.db.rows("mcap_reconstructed")}
        self.assertEqual(set(rows), {(D(2025, 11, 11), "GME"), (D(2025, 11, 12), "GME"),
                                     (D(2025, 12, 2), "GME")})
        self.assertEqual(rows[(D(2025, 11, 11), "GME")][3:9],
                         (447_000_000, "edgar", D(2025, 9, 11), 0, Decimal("20.000000"),
                          Decimal("8940000000.00")))
        # the count filed on 12-01 is used from 12-02 on
        self.assertEqual(rows[(D(2025, 12, 2), "GME")][3], 448_000_000)
        for t, before in live_before.items():
            self.assertEqual(self.db.tables[t], before)
        self.assertEqual({r[0] for r in self.db.rows("edgar_shares")}, {1326380, 777})
        (run,) = self.db.runs
        self.assertEqual((run["job"], run["status"], run["rows_written"], run["collection_date"]),
                         ("backfill_mcap", "ok", 3, D(2025, 12, 2)))
        # the ADR's count comes from a 20-F: its share basis is unknown, it is skipped
        self.assertIn("1 tickers discarded: ADR: 20-F/40-F (CIK 777)", run["remark"])
        self.post.assert_not_called()

    def test_rerun_adds_nothing_and_fetches_no_known_cik(self):
        self.assertEqual(self.run_main(), 0)
        before = dict(self.db.tables["mcap_reconstructed"])
        calls = sum("companyfacts" in c[0] for c in self.http.calls)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db.tables["mcap_reconstructed"], before)
        self.assertEqual(sum("companyfacts" in c[0] for c in self.http.calls), calls)
        self.assertEqual(self.db.runs[-1]["rows_written"], 0)

    def test_failed_companyfacts_is_partial(self):
        self.http.route("CIK0000000777", lambda u, p: FakeResponse(500))
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db.runs[-1]["status"], "partial")
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Market cap backfill incomplete", text)

    def test_empty_price_table_fails(self):
        self.db.tables["price_daily"].clear()
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.db.runs[-1]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
