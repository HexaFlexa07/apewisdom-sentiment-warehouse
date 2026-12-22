"""Tests for aktien.py: the daily triggers, the every-3rd-day rule, the queue
order, the run-time bound and the never-overwrite snapshot.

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

import aktien
import marktquellen
import sammel_common
from test_marktdaten import ENV, FakeDb, FakeHttp, FakeResponse

DAY = date(2026, 12, 18)
BIG = 50_000_000_000.0


def state(last=DAY - timedelta(days=1), mcap=BIG, listed=date(2000, 1, 1), shares=True, typ="CS"):
    return {"last_fetch": last, "market_cap": mcap, "list_date": listed, "has_shares": shares,
            "typ": typ}


def calendar(n):
    """n consecutive weekdays up to DAY."""
    days, day = [], DAY
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return sorted(days)


def closes_for(key, prices):
    cal = calendar(len(prices))
    return cal, {(d, key): p for d, p in zip(cal, prices)}


class DailyTriggerTest(unittest.TestCase):
    def test_large_calm_ticker_is_not_daily(self):
        self.assertEqual(aktien.daily_reasons(state(), (0.2, 0.03), DAY), [])

    def test_market_cap_below_the_limit(self):
        self.assertEqual(aktien.daily_reasons(state(mcap=9_999_000_000), None, DAY), ["mcap"])
        self.assertEqual(aktien.daily_reasons(state(mcap=10_000_000_000), None, DAY), [])

    def test_high_volatility(self):
        cal, closes = closes_for("BIGV", [100, 106, 100, 107, 100, 108, 101, 107, 100, 106, 100])
        vols = aktien.volatility_flags(cal, closes, {})
        volatility, biggest = vols["BIGV"]
        self.assertGreater(volatility, aktien.VOL_LIMIT)
        self.assertLess(biggest, aktien.BIG_MOVE)
        self.assertEqual(aktien.daily_reasons(state(), vols["BIGV"], DAY), ["vola"])

    def test_single_big_move(self):
        prices = [100 + 0.2 * (i % 2) for i in range(15)] + [111, 111.2, 111, 111.2, 111, 111.2]
        cal, closes = closes_for("JUMP", prices)
        vols = aktien.volatility_flags(cal, closes, {})
        self.assertAlmostEqual(vols["JUMP"][1], 111 / 100 - 1)
        self.assertLess(vols["JUMP"][0], aktien.VOL_LIMIT)
        self.assertEqual(aktien.daily_reasons(state(), vols["JUMP"], DAY), ["sprung"])

    def test_split_is_not_a_move(self):
        cal, closes = closes_for("SPLT", [100, 101, 25.5, 25.4, 25.6, 25.5])
        splits = {"SPLT": [(cal[2], 4.0)]}
        volatility, biggest = aktien.volatility_flags(cal, closes, splits)["SPLT"]
        self.assertLess(biggest, 0.02)
        self.assertLess(volatility, aktien.VOL_LIMIT)

    def test_gaps_in_the_price_history_are_not_counted_as_moves(self):
        cal = calendar(4)
        closes = {(cal[0], "GAP"): 100.0, (cal[3], "GAP"): 150.0}
        self.assertEqual(aktien.volatility_flags(cal, closes, {}), {})

    def test_recent_listing(self):
        recent = state(listed=DAY - timedelta(days=200))
        self.assertEqual(aktien.daily_reasons(recent, None, DAY), ["neu"])
        old = state(listed=DAY - timedelta(days=aktien.NEW_LISTING_DAYS))
        self.assertEqual(aktien.daily_reasons(old, None, DAY), [])

    def test_no_share_count_yet(self):
        self.assertEqual(aktien.daily_reasons(state(shares=False, mcap=None), None, DAY),
                         ["keine_aktien"])
        self.assertEqual(aktien.daily_reasons({}, None, DAY), ["keine_aktien"])

    def test_fund_or_unknown_ticker_without_shares_is_not_daily(self):
        self.assertEqual(aktien.daily_reasons(state(shares=False, mcap=None, typ="ETF"), None,
                                              DAY), [])
        self.assertEqual(aktien.daily_reasons(state(shares=False, mcap=None, typ=None), None,
                                              DAY), [])


class QueueTest(unittest.TestCase):
    def test_other_tickers_every_third_day(self):
        for days_ago, due in ((1, False), (2, False), (3, True), (10, True)):
            states = {"KO": state(last=DAY - timedelta(days=days_ago))}
            queue, _ = aktien.plan_queue(["KO"], states, {}, DAY)
            self.assertEqual(bool(queue), due, days_ago)

    def test_daily_class_is_due_every_day_but_not_twice(self):
        small = state(mcap=1e9)
        self.assertEqual(aktien.plan_queue(["SM"], {"SM": small}, {}, DAY)[0],
                         [("SM", 1, False)])
        today = state(mcap=1e9, last=DAY)
        self.assertEqual(aktien.plan_queue(["SM"], {"SM": today}, {}, DAY)[0], [])

    def test_priority_order(self):
        states = {
            "OLDBIG": state(last=DAY - timedelta(days=9)),
            "SMALL1": state(mcap=1e9, last=DAY - timedelta(days=1)),
            "SMALL2": state(mcap=1e9, last=DAY - timedelta(days=4)),
            "BIGOK": state(last=DAY - timedelta(days=3)),
            "CALM": state(last=DAY - timedelta(days=1)),
        }
        tickers = ["OLDBIG", "SMALL1", "NEW2", "SMALL2", "BIGOK", "CALM", "NEW1"]
        queue, counts = aktien.plan_queue(tickers, states, {}, DAY)
        # never asked first, then by days overdue / class interval, ties daily first
        self.assertEqual(queue, [("NEW2", 0, False), ("NEW1", 0, False), ("SMALL2", 1, True),
                                 ("OLDBIG", 2, True), ("SMALL1", 1, False), ("BIGOK", 2, False)])
        self.assertEqual(counts, {0: 2, 1: 2, 2: 2})

    def test_large_caps_are_not_starved_by_a_daily_class_above_capacity(self):
        daily = [f"D{i}" for i in range(1100)]
        large = [f"L{i}" for i in range(150)]
        start = DAY - timedelta(days=1)
        states = {t: state(mcap=1e9, last=start) for t in daily}
        states.update({t: state(last=start) for t in large})
        fetched = {t: [start] for t in daily + large}
        capacity = 1050
        for n in range(30):
            day = DAY + timedelta(days=n)
            queue, _ = aktien.plan_queue(daily + large, states, {}, day)
            for ticker, _, _ in queue[:capacity]:
                states[ticker]["last_fetch"] = day
                fetched[ticker].append(day)
            self.assertFalse([t for t, _, stale in queue[capacity:] if stale], day)

        def max_gap(ticker):
            days = fetched[ticker]
            return max((b - a).days for a, b in zip(days, days[1:]))

        limit = aktien.STALE_FACTOR
        self.assertLessEqual(max(max_gap(t) for t in large), limit * aktien.OTHER_INTERVAL_DAYS)
        self.assertLessEqual(max(max_gap(t) for t in daily), limit)


class DeadlineTest(unittest.TestCase):
    def test_nightly_run_ends_at_0630_berlin(self):
        start = datetime(2026, 12, 19, 1, 40, tzinfo=timezone.utc)   # 02:40 Berlin (CET)
        self.assertEqual(aktien.run_deadline(start), datetime(2026, 12, 19, 5, 30,
                                                              tzinfo=timezone.utc))
        start = datetime(2026, 7, 1, 0, 40, tzinfo=timezone.utc)     # 02:40 Berlin (CEST)
        self.assertEqual(aktien.run_deadline(start), datetime(2026, 7, 1, 4, 30,
                                                              tzinfo=timezone.utc))

    def test_manual_run_is_capped(self):
        start = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(aktien.run_deadline(start), start + timedelta(hours=aktien.MAX_RUN_HOURS))


def overview(ticker, mcap=None, shares=None, typ="CS", listed="1990-01-01"):
    result = {"ticker": ticker, "type": typ, "list_date": listed, "active": True}
    if shares is not None:
        result.update(share_class_shares_outstanding=shares, weighted_shares_outstanding=shares)
    if mcap is not None:
        result["market_cap"] = mcap
    return result


def add_aktien_handlers(db):
    def snapshots():
        return [r for r in db.rows("aktien_snapshot") if r[2] == "massive"]

    def latest(rows):
        out = {}
        for r in sorted(rows, key=lambda r: r[0]):
            out[r[1].upper()] = r
        return out

    db.handle(aktien.LAST_DAY_SQL, lambda d, p: [(max(
        [day for day in d.collected if day <= p[0]], default=None),)])
    db.handle(aktien.LAST_FETCH_SQL, lambda d, p: [(r[1], r[0], r[7])
                                                   for r in latest(snapshots()).values()])
    db.handle(aktien.LAST_MCAP_SQL, lambda d, p: [
        (r[1], r[5]) for r in latest([s for s in snapshots() if s[5] is not None]).values()])
    db.handle(aktien.LIST_DATE_SQL, lambda d, p: [
        (r[1], r[6]) for r in latest([s for s in snapshots() if s[6] is not None]).values()])
    db.handle(aktien.HAS_SHARES_SQL, lambda d, p: [
        (t,) for t in {r[1] for r in snapshots() if r[3] is not None}])
    db.handle(aktien.CALENDAR_SQL, lambda d, p: [
        (x,) for x in sorted({r[0] for r in d.rows("kurs_taeglich") if r[0] <= p[0]},
                             reverse=True)[:p[1]]])
    db.handle(aktien.CLOSES_SQL, lambda d, p: [
        (r[0], r[1], r[6]) for r in sorted(d.rows("kurs_taeglich"))
        if p[0] <= r[0] <= p[1] and r[6] is not None])
    db.handle(aktien.SPLITS_SQL, lambda d, p: [
        (r[0], r[2], r[4], r[5]) for r in d.rows("kapitalmassnahme")
        if r[1] == "split" and p[0] < r[2] <= p[1]])


@mock.patch.dict(os.environ, ENV)
@mock.patch.object(aktien, "load_dotenv", lambda: None)
class AktienMainTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb(collected={DAY: ["GME", "SPCX", "MSFT", "SPY"]})
        add_aktien_handlers(self.db)
        self.http = FakeHttp()
        self.overviews = {
            "GME": overview("GME", mcap=11e9, shares=447_000_000),
            "SPCX": overview("SPCX", mcap=900e9, shares=4_000_000_000,
                             listed=(DAY - timedelta(days=30)).isoformat()),
            "MSFT": overview("MSFT", mcap=3.5e12, shares=7_400_000_000),
            "SPY": overview("SPY", typ="ETF"),
        }
        self.http.route("/v3/reference/tickers/", self.ticker)
        handle, path = tempfile.mkstemp()
        os.close(handle)
        self.addCleanup(os.remove, path)
        self.now = 1_000_000.0
        self.sleeps = []
        patches = [
            mock.patch.object(marktquellen, "DEFAULT_PACING_FILE", path),
            mock.patch.object(sammel_common.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(marktquellen.requests, "get", side_effect=self.http.get),
            mock.patch.object(sammel_common.requests, "post"),
            mock.patch.object(aktien, "us_market_day", lambda start: self.day),
        ]
        self.post = [p.start() for p in patches][3]
        for p in patches:
            self.addCleanup(p.stop)
        self.day = DAY
        self.output = io.StringIO()

    def ticker(self, url, params):
        name = url.rsplit("/", 1)[-1]
        if name not in self.overviews:
            return FakeResponse(404, {"status": "NOT_FOUND"})
        return FakeResponse(200, {"status": "OK", "results": self.overviews[name]})

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def run_main(self, deadline_seconds=3 * 3600):
        start = datetime.now(timezone.utc)
        with mock.patch.object(aktien, "run_deadline",
                               lambda s: start + timedelta(seconds=deadline_seconds)), \
                contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return aktien.main([], sleep=self.sleep, clock=lambda: self.now)

    def stored(self, day=DAY):
        return {r[1]: r for r in self.db.rows("aktien_snapshot") if r[0] == day}

    def test_first_night_asks_everyone_and_keeps_etfs_without_error(self):
        self.assertEqual(self.run_main(), 0)
        stored = self.stored()
        self.assertEqual(set(stored), {"GME", "SPCX", "MSFT", "SPY"})
        self.assertEqual(stored["GME"][3:6], (447_000_000, 447_000_000, Decimal("11000000000.00")))
        self.assertEqual(stored["SPY"][3:8], (None, None, None, date(1990, 1, 1), "ETF"))
        self.assertEqual(stored["SPCX"][6], DAY - timedelta(days=30))
        (run,) = self.db.runs
        self.assertEqual((run["job"], run["status"], run["zeilen"], run["api_count"]),
                         ("aktien", "ok", 4, 4))
        self.post.assert_not_called()
        # Massive's 5/min pacing: 13 s between the calls
        self.assertEqual(self.sleeps, [13.0] * 3)

    def test_next_night_asks_only_the_daily_class(self):
        self.assertEqual(self.run_main(), 0)
        self.day = DAY + timedelta(days=1)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.assertEqual(self.run_main(), 0)
        # GME is above $10B and calm, MSFT large, SPY an ETF: only the recent listing
        self.assertEqual(set(self.stored(self.day)), {"SPCX"})
        self.day = DAY + timedelta(days=3)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(set(self.stored(self.day)), {"GME", "SPCX", "MSFT", "SPY"})

    def test_volatile_large_company_is_asked_daily(self):
        self.assertEqual(self.run_main(), 0)
        cal = calendar(6)
        for d, price in zip(cal, [400, 401, 402, 450, 449, 451]):
            self.db.tables["kurs_taeglich"][(d, "MSFT", "MASSIVE")] = (
                d, "MSFT", "massive", None, None, None, Decimal(price), None, None, None, "t", 0)
        self.day = DAY + timedelta(days=1)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(set(self.stored(self.day)), {"SPCX", "MSFT"})

    def test_deadline_carries_the_rest_over(self):
        self.db.collected[DAY] = [f"T{i}" for i in range(8)]
        self.assertEqual(self.run_main(deadline_seconds=60), 0)
        self.assertEqual(len(self.stored()), 5)              # calls at 0, 13, 26, 39, 52 s
        (run,) = self.db.runs
        self.assertEqual(run["status"], "teilweise")         # never-asked tickers left
        self.assertIn("Zeitlimit", run["bemerkung"])
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("unvollständig", text)
        # the next night starts with the tickers not reached
        self.day = DAY + timedelta(days=1)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.assertEqual(self.run_main(deadline_seconds=40), 0)
        self.assertEqual(sorted(self.stored(self.day)), ["T5", "T6", "T7"])

    def test_daily_class_carry_over_rotates_without_alert(self):
        self.db.collected[DAY] = [f"T{i}" for i in range(8)]
        self.overviews = {f"T{i}": overview(f"T{i}", mcap=1e9, shares=10_000_000)
                          for i in range(8)}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.stored()), 8)
        # more daily tickers than calls: the rest waits, the run is normal
        for n in (1, 2):
            self.day = DAY + timedelta(days=n)
            self.db.collected[self.day] = list(self.db.collected[DAY])
            self.assertEqual(self.run_main(deadline_seconds=60), 0)  # calls at 13..52 s
        self.assertEqual(sorted(self.stored(DAY + timedelta(days=1))), ["T0", "T1", "T2", "T3"])
        # the longest unasked come first the next night
        self.assertEqual(sorted(self.stored(DAY + timedelta(days=2))), ["T4", "T5", "T6", "T7"])
        run = self.db.runs[-1]
        self.assertEqual(run["status"], "ok")
        self.assertIn("täglich 4/8", run["bemerkung"])
        self.assertIn("4 verschoben auf die nächste Nacht (neu 0, täglich 4, übrige 0)",
                      run["bemerkung"])
        self.post.assert_not_called()

    def test_only_rest_class_left_is_a_normal_carry_over(self):
        self.assertEqual(self.run_main(), 0)
        self.day = DAY + timedelta(days=3)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.post.reset_mock()
        # the pacing slot of the last call is still taken: calls at 13 and 26 s
        self.assertEqual(self.run_main(deadline_seconds=30), 0)
        self.assertEqual(set(self.stored(self.day)), {"SPCX", "GME"})
        self.assertEqual(self.db.runs[-1]["status"], "ok")
        self.post.assert_not_called()

    def test_ticker_unfetched_past_twice_its_interval_alerts(self):
        self.assertEqual(self.run_main(), 0)
        self.post.reset_mock()
        # a week later nothing is reached: the daily SPCX (> 2 days) and the
        # others (> 6 days) are all past the bound
        self.day = DAY + timedelta(days=7)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.assertEqual(self.run_main(deadline_seconds=5), 0)
        run = self.db.runs[-1]
        self.assertEqual(run["status"], "teilweise")
        self.assertIn("4 länger als 2 Intervalle nicht abgerufen", run["bemerkung"])
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("unvollständig", text)

    def test_carry_over_within_the_bound_is_normal(self):
        self.assertEqual(self.run_main(), 0)
        self.post.reset_mock()
        # two days later only the daily SPCX is due and it is not reached
        self.day = DAY + timedelta(days=2)
        self.db.collected[self.day] = list(self.db.collected[DAY])
        self.assertEqual(self.run_main(deadline_seconds=5), 0)
        self.assertEqual(self.stored(self.day), {})
        self.assertEqual(self.db.runs[-1]["status"], "ok")
        self.assertIn("1 verschoben", self.db.runs[-1]["bemerkung"])
        self.post.assert_not_called()

    def test_nothing_due_is_skipped(self):
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual([r["status"] for r in self.db.runs], ["ok", "uebersprungen"])
        self.assertEqual(len(self.stored()), 4)

    def test_failures_are_partial_and_massive_down_stops_the_run(self):
        self.http.route("/v3/reference/tickers/", lambda u, p: FakeResponse(403, {}))
        self.db.collected[DAY] = [f"T{i}" for i in range(8)]
        self.assertEqual(self.run_main(), 0)
        run = self.db.runs[-1]
        self.assertEqual(run["status"], "teilweise")
        self.assertIn(f"{aktien.MAX_FAILURES_IN_A_ROW} Fehler in Folge", run["bemerkung"])
        self.assertEqual(sum("/v3/reference" in c[0] for c in self.http.calls),
                         aktien.MAX_FAILURES_IN_A_ROW)
        self.assertEqual(self.stored(), {})

    def test_database_failure_is_reported(self):
        with mock.patch.object(sammel_common.mysql.connector, "connect",
                               side_effect=sammel_common.mysql.connector.errors.ProgrammingError(
                                   msg="Access denied", errno=1045)):
            self.assertEqual(self.run_main(), 1)
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Aktien-Snapshot 2026-12-18 fehlgeschlagen", text)


if __name__ == "__main__":
    unittest.main()
