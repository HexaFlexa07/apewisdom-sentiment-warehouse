"""Tests for hype_warning.py: selection like the study (below $50M only),
point-in-time market cap, the messages, the check against SPY after 20 trading
days (squeezes, missing splits, delistings) and the never-twice sending.

Database and Telegram are mocked; run with: python -m unittest
"""

import contextlib
import io
import os
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import mysql.connector

from collectors import collector_common
from collectors import hype_warning as hw
from collectors.market_sources import TICKER_CIK_SQL

ENV = {"DB_PASSWORD": "pw", "TELEGRAM_BOT_TOKEN": "123:secret", "TELEGRAM_CHAT_ID": "42"}

TODAY = date(2026, 12, 28)            # Monday; Friday 25 December was a holiday
PREV = date(2026, 12, 24)             # the trading day before
CREATED = datetime(2026, 12, 28, 15, 20)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def norm(sql):
    return " ".join(sql.split())


# --------------------------------------------------------------------------
# Fake database
# --------------------------------------------------------------------------

IN_RE = re.compile(r"IN \((%s(?:, %s)*)\)")

WARNING_FIELDS = ("Date", "Ticker", "Name", "Rank", "Mentions", "market_cap", "shares",
                  "shares_source", "shares_asof", "close_price", "close_date", "is_new",
                  "borrow_known", "borrow_in_file", "borrow_available",
                  "borrow_available_capped", "borrow_fee_pct", "created_utc")
EVAL_FIELDS = ("Date", "Ticker", "exit_date", "outcome", "entry_close", "exit_close",
               "split_factor", "last_close_date", "ret_pct", "spy_ret_pct", "excess_pct",
               "remark", "evaluated_utc")
MESSAGE_FIELDS = ("kind", "ref_date", "sent_utc", "text")


class FakeDb:
    def __init__(self):
        self.daily = []        # (Date, Rank, Ticker, Name, Mentions)
        self.runs = []
        self.prices = []       # (Ticker, Date, source, close[, volume])
        self.shares = []       # (Ticker, Date, shares, ticker_type)
        self.ciks = []         # (Ticker, cik, valid_from)
        self.edgar = []        # (cik, accn, concept, period_end, shares, filed, form)
        self.splits = []       # (Ticker, effective_date, split_from, split_to), of any source
        self.borrow = []       # (Date, Ticker, in_file, available, capped, fee)
        self.tables = {"hype_warning": {}, "hype_warning_eval": {}, "hype_warning_message": {}}
        self.unrecordable = set()     # message kinds whose INSERT loses the connection
        self.handlers = {}
        h = self.handlers
        h[norm(hw.TOP_SQL)] = lambda p, ins: sorted(
            [(r[2], r[3], r[1], r[4]) for r in self.daily if r[0] == p[0] and r[1] <= p[1]],
            key=lambda r: (r[2], r[0]))
        h[norm(hw.COLLECTED_SQL)] = lambda p, ins: [(1,) for r in self.daily if r[0] == p[0]][:1]
        h[norm(hw.RUN_LOGGED_SQL)] = lambda p, ins: [
            (1,) for r in self.runs if (r["job"], r["collection_date"]) == (p[0], p[1])
            and r["start_utc"] >= p[2]][:1]
        h[norm(hw.CLOSES_SQL)] = lambda p, ins: [
            r[:4] for r in self.prices if r[0] in ins and p[0] <= r[1] <= p[1] and r[3] is not None]
        h[norm(hw.PRICES_SQL)] = lambda p, ins: [
            (*r, None) if len(r) == 4 else r for r in self.prices
            if r[0] in ins and p[0] <= r[1] <= p[1] and r[3] is not None]
        h[norm(hw.SHARES_SQL)] = lambda p, ins: [
            r for r in self.shares if r[0] in ins and p[0] <= r[1] < p[1]]
        h[norm(TICKER_CIK_SQL)] = lambda p, ins: sorted(self.ciks)
        h[norm(hw.EDGAR_SQL)] = lambda p, ins: [
            r for r in self.edgar if r[0] in ins and r[5] < p[0]]
        h[norm(hw.SPLITS_SQL)] = lambda p, ins: [r for r in self.splits if r[0] in ins]
        h[norm(hw.BORROW_SQL)] = lambda p, ins: [
            (r[1], r[2], r[3], r[4], r[5]) for r in self.borrow if r[0] == p[0] and r[1] in ins]
        h[norm(hw.RECENT_WARNED_SQL)] = lambda p, ins: sorted(
            {(w["Ticker"],) for w in self.warnings()
             if p[0] <= w["Date"] < p[1] and self.was_sent(w["Date"])})
        h[norm(hw.WARNINGS_SQL)] = lambda p, ins: [
            tuple(w[k] for k in ("Date", "Ticker", "Name", "market_cap", "is_new",
                                 "borrow_known", "borrow_in_file", "borrow_available",
                                 "borrow_available_capped", "borrow_fee_pct"))
            for w in sorted(self.warnings(), key=lambda w: (w["market_cap"], w["Ticker"]))
            if w["Date"] == p[0]]
        h[norm(hw.OPEN_WARNINGS_SQL)] = lambda p, ins: [
            (w["Date"], w["Ticker"])
            for w in sorted(self.warnings(), key=lambda w: (w["Date"], w["Ticker"]))
            if w["is_new"] and (w["Date"], w["Ticker"]) not in self.tables["hype_warning_eval"]
            and w["Date"] < p[0] and self.was_sent(w["Date"])]
        h[norm(hw.EVALS_SQL)] = lambda p, ins: [
            tuple(e[k] for k in ("Date", "Ticker", "exit_date", "outcome", "excess_pct",
                                 "last_close_date", "remark", "evaluated_utc"))
            for e in sorted(self.evals(), key=lambda e: (e["exit_date"], e["Ticker"]))]
        h[norm(hw.MESSAGES_SQL)] = lambda p, ins: [
            (m["ref_date"], m["sent_utc"]) for m in self.messages() if m["kind"] == p[0]]

    def was_sent(self, day):
        return ("daily", day) in self.tables["hype_warning_message"]

    def warnings(self):
        return [dict(zip(WARNING_FIELDS, r)) for r in self.tables["hype_warning"].values()]

    def evals(self):
        return [dict(zip(EVAL_FIELDS, r)) for r in self.tables["hype_warning_eval"].values()]

    def messages(self):
        return [dict(zip(MESSAGE_FIELDS, r)) for r in self.tables["hype_warning_message"].values()]

    def add_message(self, kind, ref_date, sent_utc=CREATED):
        self.tables["hype_warning_message"][(kind, ref_date)] = (kind, ref_date, sent_utc, "text")

    def add_warning(self, day, ticker, mcap=20e6, is_new=1, borrow=None, sent=True):
        if sent:
            self.add_message("daily", day)
        in_file, available, fee = borrow or (None, None, None)
        row = (day, ticker, f"{ticker} Inc", 5, 100, Decimal(str(mcap)), 1, "massive",
               day, Decimal("1"), day, is_new, int(borrow is not None), in_file, available,
               0 if borrow else None, fee, CREATED)
        self.tables["hype_warning"][(day, ticker)] = row

    def connect(self, **kwargs):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.pending = []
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
    KEYS = {"hype_warning": (0, 1), "hype_warning_eval": (0, 1), "hype_warning_message": (0, 1)}

    def __init__(self, conn):
        self.conn = conn
        self.result = []

    def execute(self, sql, params=()):
        db, sql = self.conn.db, norm(sql)
        if sql.startswith("INSERT INTO collector_run"):
            self.conn.pending_runs.append(dict(zip(collector_common.RUN_FIELDS, params)))
            return
        if sql.startswith("INSERT INTO "):
            table = sql.split()[2]
            if table == "hype_warning_message" and params[0] in db.unrecordable:
                raise mysql.connector.errors.OperationalError(msg="Lost connection", errno=2013)
            key = tuple(params[i] for i in self.KEYS[table])
            if key in db.tables[table] or any(t == table and k == key
                                              for t, k, _ in self.conn.pending):
                raise mysql.connector.errors.IntegrityError(msg="Duplicate entry", errno=1062)
            self.conn.pending.append((table, key, tuple(params)))
            return
        ins = ()
        match = IN_RE.search(sql)
        if match:
            n = match.group(1).count("%s")
            before = sql[:match.start()].count("%s")
            ins = set(params[before:before + n])
            params = (*params[:before], *params[before + n:])
            sql = IN_RE.sub("IN ({})", sql)
        if sql not in db.handlers:
            raise AssertionError(f"unexpected SQL: {sql}")
        # as in InnoDB, a transaction sees its own uncommitted rows
        own = {table: {k: r for t, k, r in self.conn.pending if t == table} for table in db.tables}
        committed = db.tables
        db.tables = {table: {**rows, **own[table]} for table, rows in committed.items()}
        try:
            self.result = [tuple(r) for r in db.handlers[sql](tuple(params), ins)]
        finally:
            db.tables = committed

    def fetchall(self):
        return self.result


# --------------------------------------------------------------------------
# Selection
# --------------------------------------------------------------------------

class SelectionRulesTest(unittest.TestCase):
    def test_ambiguous_tickers_as_in_the_study(self):
        for ticker in ("DD", "A", "GOLD", "YOLO", "moon"):
            with self.subTest(ticker=ticker):
                self.assertTrue(hw.is_ambiguous(ticker))
        for ticker in ("MU", "BB", "GPRO", "POET", "TINY"):
            with self.subTest(ticker=ticker):
                self.assertFalse(hw.is_ambiguous(ticker))

    def test_etfs_by_name_ticker_and_type(self):
        self.assertTrue(hw.is_etf("XYZ", "iShares Russell 2000"))
        self.assertTrue(hw.is_etf("XYZ", "Some Income Fund"))
        self.assertTrue(hw.is_etf("QQQ", "Invesco QQQ"))
        self.assertTrue(hw.is_etf("XYZ", "Leveraged thing", "ETN"))
        self.assertFalse(hw.is_etf("GPRO", "GoPro, Inc.", "CS"))
        self.assertEqual(hw.clean_name("AT&amp;T Inc"), "AT&T Inc")

    def test_split_factor_both_directions(self):
        splits = [(date(2026, 12, 23), 0.1)]          # 1-for-10 reverse split
        self.assertAlmostEqual(hw.split_factor(splits, date(2026, 11, 30), PREV), 0.1)
        self.assertAlmostEqual(hw.split_factor(splits, PREV, date(2026, 11, 30)), 10.0)
        # executed on the as-of day: already in the count
        self.assertEqual(hw.split_factor(splits, date(2026, 12, 23), PREV), 1.0)

    def test_shares_newer_count_wins_and_is_split_corrected(self):
        splits = [(date(2026, 12, 23), 0.1)]
        massive = {"asof": date(2026, 10, 1), "shares": 40_000_000, "source": "massive"}
        edgar = {"asof": date(2026, 11, 30), "shares": 50_000_000, "source": "edgar"}
        record, shares = hw.pick_shares(massive, edgar, splits, PREV)
        self.assertEqual(record["source"], "edgar")
        self.assertAlmostEqual(shares, 5_000_000)

    def test_edgar_far_off_massive_is_not_used(self):
        # ADR: EDGAR counts ordinary shares, not ADS
        massive = {"asof": date(2026, 12, 1), "shares": 10_000_000, "source": "massive"}
        edgar = {"asof": date(2026, 12, 20), "shares": 100_000_000, "source": "edgar"}
        record, shares = hw.pick_shares(massive, edgar, [], PREV)
        self.assertEqual((record["source"], shares), ("massive", 10_000_000))

    def test_stale_or_missing_count_gives_no_market_cap(self):
        old = {"asof": date(2025, 10, 1), "shares": 1, "source": "massive"}
        self.assertIsNone(hw.pick_shares(old, None, [], PREV))
        self.assertIsNone(hw.pick_shares(None, None, [], PREV))

    def test_edgar_record_is_point_in_time_and_skips_foreign_filers(self):
        rows = [("a1", "dei:EntityCommonStockSharesOutstanding", date(2026, 10, 31), 9, date(2026, 11, 5), "10-Q"),
                ("a2", "dei:EntityCommonStockSharesOutstanding", date(2026, 12, 20), 7, TODAY, "10-Q"),
                ("a3", "us-gaap:CommonStockSharesOutstanding", date(2026, 11, 30), 8, date(2026, 12, 1), "10-Q")]
        # filed today: not known yet; the balance-sheet concept is ignored next to the cover page
        self.assertEqual(hw.edgar_record(rows, TODAY)["shares"], 9)
        foreign = rows + [("a4", "dei:EntityCommonStockSharesOutstanding", date(2026, 6, 30), 5,
                           date(2026, 7, 1), "20-F")]
        self.assertIsNone(hw.edgar_record(foreign, TODAY))

    def test_only_below_fifty_million(self):
        self.assertEqual(hw.MCAP_LIMIT, 50_000_000)
        self.assertTrue(hw.is_listed(20e6))
        self.assertTrue(hw.is_listed(49_999_999))
        self.assertFalse(hw.is_listed(50e6))
        self.assertFalse(hw.is_listed(120e6))           # $50M to $300M: not listed any more
        self.assertFalse(hw.is_listed(0.5e6))           # a measurement error

    def test_new_means_not_listed_on_the_twenty_trading_days_before(self):
        first = hw.subtract_trading_days(TODAY, 20)
        self.assertEqual(len(hw.trading_days(first, TODAY)) - 1, 20)
        self.assertEqual(hw.subtract_trading_days(TODAY, 1), PREV)


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------

def warning(ticker, mcap=20e6, is_new=1, known=1, in_file=1, available=5000,
            fee="12.8", name=None):
    return {"date": TODAY, "ticker": ticker, "name": name or f"{ticker} Corp",
            "market_cap": Decimal(str(mcap)), "is_new": is_new, "borrow_known": known,
            "borrow_in_file": in_file if known else None,
            "borrow_available": available if known else None,
            "borrow_available_capped": 0, "borrow_fee_pct": Decimal(fee) if fee else None}


class DailyMessageTest(unittest.TestCase):
    def test_list_new_marks_borrow_look_back_and_shortable_line(self):
        text = hw.daily_message(TODAY, [
            warning("TINY"),
            warning("MIDC", 40e6, is_new=0, in_file=0, available=None, fee=None,
                    name="Mid & Co <Holdings>")])
        self.assertIn("with a market cap below $50M are statistically likely to "
                      "underperform over the next 20 trading days", text)
        self.assertNotIn("$300M", text)
        self.assertNotIn("similar stocks without Reddit hype", text)
        self.assertIn("\U0001f195 <b>TINY</b> TINY Corp ($20M) \u00b7 borrowable, 12.8 % p.a.", text)
        self.assertIn("<b>MIDC</b> Mid &amp; Co &lt;Holdings&gt; ($40M) \u00b7 not borrowable", text)
        self.assertNotIn("\U0001f195 <b>MIDC", text)
        self.assertIn("Shortable at IBKR now: TINY (12.8 % p.a.)", text)
        # the look back, HTML-escaped for Telegram's parse mode
        self.assertIn("Of 92 new entries (signals) below $50M market cap into the Reddit top 100 "
                      "from Dec 2025 to Nov 2026, 82 % did worse than the S&amp;P 500 over the "
                      "next 20 trading days (median: 30 points worse). A look back, not a "
                      "forecast for a single stock.", text)
        self.assertNotIn("S&P", text)
        self.assertIn("Single stocks can still rise sharply", text)
        self.assertIn("not a recommendation", text)

    def test_shortable_none(self):
        text = hw.daily_message(TODAY, [warning("TINY", in_file=0, available=None, fee=None)])
        self.assertIn("Shortable at IBKR now: none", text)

    def test_in_file_without_shares_available_is_not_shortable(self):
        text = hw.daily_message(TODAY, [warning("TINY", available=0)])
        self.assertIn("not borrowable", text)
        self.assertIn("Shortable at IBKR now: none", text)

    def test_borrow_snapshot_missing(self):
        text = hw.daily_message(TODAY, [warning("TINY", known=0)])
        self.assertIn("no borrow data", text)
        self.assertIn("Shortable at IBKR now: borrow data not available today", text)
        self.assertNotIn("now: none", text)

    def test_borrow_row_missing_for_some(self):
        text = hw.daily_message(TODAY, [warning("TINY"), warning("LATE", known=0)])
        self.assertIn("Shortable at IBKR now: TINY (12.8 % p.a.) (no borrow data for LATE)", text)

    def test_availability_not_given_is_unknown_not_unborrowable(self):
        text = hw.daily_message(TODAY, [warning("TINY", available=None)])
        self.assertIn("no borrow data", text)
        self.assertNotIn("not borrowable", text)
        self.assertIn("Shortable at IBKR now: borrow data not available today", text)

        text = hw.daily_message(TODAY, [warning("TINY", available=None),
                                        warning("MIDC", available=0)])
        self.assertIn("Shortable at IBKR now: none (no borrow data for TINY)", text)

    def test_long_list_stays_within_telegram_limit(self):
        many = [warning(f"T{i:03d}", name="X" * 80) for i in range(100)]
        text = hw.daily_message(TODAY, many)
        self.assertLessEqual(len(text), hw.MESSAGE_LIMIT)
        self.assertIn("more (see hype_warning)", text)
        self.assertIn("Shortable at IBKR now:", text)
        self.assertIn("A look back", text)


class MonthlyMessageTest(unittest.TestCase):
    def ev(self, excess, outcome="ok", ticker="TINY", exit_date=date(2026, 12, 15),
           last_close=None, remark=None):
        return {"ticker": ticker, "exit_date": exit_date, "outcome": outcome,
                "excess_pct": None if excess is None else Decimal(str(excess)),
                "last_close_date": last_close, "remark": remark}

    def test_no_finished_warning_no_message(self):
        self.assertIsNone(hw.monthly_message(date(2026, 12, 1), [], [], 0))

    def test_figures_against_the_s_and_p_500_and_small_sample(self):
        evals = [self.ev(-20, ticker="AAA"), self.ev(-5, ticker="BBB"), self.ev(10, ticker="CCC"),
                 self.ev(-60, "last_close", "GONE", last_close=date(2026, 12, 3),
                         remark="no close on the exit day; last close 2026-12-03 used "
                                "(stopped trading or delisted)"),
                 self.ev(None, "missing_split", "SPLT"),
                 self.ev(None, "no_price", "NOPR", remark="no close after the warning day"),
                 self.ev(None, "no_price", "NOEN", remark="no close on the warning day 2026-11-13")]
        text = hw.monthly_message(date(2026, 12, 1), evals, evals, 1)
        self.assertIn("check of December 2026", text)
        self.assertIn("Warnings finished (20 trading days after the warning): 7, counted: 4", text)
        self.assertIn("Did worse than the S&amp;P 500: 3 of 4 (75 %)", text)
        self.assertIn("Difference to the S&amp;P 500: median \u221212.5 points, "
                      "mean \u221218.8 points", text)
        self.assertIn("Counted with their last close before the exit day: "
                      "GONE (stopped trading or delisted, last close 2026-12-03)", text)
        self.assertIn("Not counted: SPLT (looks like a reverse split missing in the data), "
                      "NOPR (no close after the warning day), "
                      "NOEN (no close on the warning day)", text)
        self.assertIn("SPY from the warning day to the exit day, "
                      "a stock counted with its last close only to that close.", text)
        self.assertIn("Still waiting for late prices or splits: 1", text)
        self.assertIn("Too few to conclude anything (fewer than 20 counted).", text)
        self.assertNotIn("IWM", text)
        self.assertNotIn("short", text.lower())
        self.assertNotIn("orrow", text)
        self.assertNotIn("earlier months", text)

    def test_missing_exit_close_of_a_stock_that_traded_again_is_not_called_delisted(self):
        evals = [self.ev(-3, "last_close", "GAP", last_close=date(2026, 12, 14),
                         remark="no close on the exit day; last close 2026-12-14 used "
                                "(traded again later)")]
        text = hw.monthly_message(date(2026, 12, 1), evals, evals, 0)
        self.assertIn("GAP (no close on the exit day, last close 2026-12-14)", text)
        self.assertNotIn("delisted", text)

    def test_since_the_start(self):
        evals = [self.ev(-20), self.ev(5), self.ev(None, "missing_split")]
        text = hw.monthly_message(date(2026, 12, 1), evals[:1], evals, 0)
        self.assertIn("Since the start: 3 finished, 2 counted; 50 % did worse than the "
                      "S&amp;P 500, median \u22127.5 points", text)

    def test_results_of_earlier_months_are_named(self):
        evals = [self.ev(-20), self.ev(None, "no_price", exit_date=date(2026, 11, 27))]
        text = hw.monthly_message(date(2026, 12, 1), evals, evals, 0)
        self.assertIn("Included from earlier months (not reported before): 1", text)

    def test_only_not_counted_is_still_reported(self):
        evals = [self.ev(None, "no_benchmark", "NOBM")]
        text = hw.monthly_message(date(2026, 12, 1), evals, evals, 0)
        self.assertIn("Warnings finished (20 trading days after the warning): 1, counted: 0", text)
        self.assertIn("Not counted: NOBM (no S&amp;P 500 (SPY) close)", text)
        self.assertNotIn("Did worse", text)


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------

ENTRY = date(2026, 11, 2)
EXIT = hw.add_trading_days(ENTRY, 20)


def series(first, last, close, volume=100_000):
    """{date: (close, volume)} on the trading days first..last."""
    return {d: (Decimal(str(close)), Decimal(str(volume))) for d in hw.trading_days(first, last)}


def set_from(prices, day, close, volume=None):
    for d in list(prices):
        if d >= day:
            prices[d] = (Decimal(str(close)),
                         prices[d][1] if volume is None else Decimal(str(volume)))


class EvaluateTest(unittest.TestCase):
    def setUp(self):
        self.spy = {d: c for d, (c, _) in series(ENTRY, EXIT + timedelta(days=20), 600).items()}
        self.spy[EXIT] = Decimal("630")                 # +5 %
        self.w = {"date": ENTRY, "ticker": "TINY"}
        self.late = hw.add_trading_days(EXIT, hw.PRICE_GRACE_TRADING_DAYS + 1)
        # closes of the days before the warning, for the volume comparison
        self.before = series(hw.subtract_trading_days(ENTRY, 10),
                             hw.subtract_trading_days(ENTRY, 1), 2)

    def evaluate(self, prices, today=None, splits=()):
        row = hw.evaluate(self.w, today or EXIT + timedelta(days=1), {**self.before, **prices},
                          self.spy, list(splits), CREATED)
        return None if row is None else dict(zip(EVAL_FIELDS, row))

    def test_not_due_before_the_exit_close(self):
        self.assertEqual(EXIT, date(2026, 12, 1))      # Thanksgiving is skipped
        self.assertIsNone(self.evaluate(series(ENTRY, EXIT, 2), today=EXIT))

    def test_return_against_spy_with_a_known_reverse_split(self):
        prices = series(ENTRY, EXIT, 2)
        split_day = date(2026, 11, 16)
        set_from(prices, split_day, 15, 10_000)         # 1-for-10: 1.50 before the split
        row = self.evaluate(prices, splits=[(split_day, 0.1)])
        self.assertEqual(row["outcome"], "ok")
        self.assertEqual(row["exit_date"], EXIT)
        self.assertEqual((row["entry_close"], row["exit_close"]), (Decimal("2"), Decimal("15")))
        self.assertEqual(row["ret_pct"], Decimal("-25.0"))
        self.assertEqual(row["spy_ret_pct"], Decimal("5.0"))
        self.assertEqual(row["excess_pct"], Decimal("-30.0"))
        self.assertEqual(row["split_factor"], Decimal("0.1"))

    def test_real_squeeze_counts(self):
        # +417 % in a day on 500x the usual volume (like a real squeeze): a real move
        prices = series(ENTRY, EXIT, 7.02, 100_000)
        set_from(prices, date(2026, 11, 16), 36.29, 78_000_000)
        set_from(prices, date(2026, 11, 17), 30, 5_000_000)
        row = self.evaluate(prices)
        self.assertEqual(row["outcome"], "ok")
        self.assertEqual(row["exit_close"], Decimal("30"))
        self.assertAlmostEqual(float(row["excess_pct"]), (30 / 7.02 - 1.05) * 100, places=3)

    def test_squeeze_on_less_than_three_times_the_dollar_volume_counts(self):
        # $20M a day, then +85 % on $50M: 2.5x, more shares traded than before
        self.before = series(hw.subtract_trading_days(ENTRY, 10),
                             hw.subtract_trading_days(ENTRY, 1), 2, 10_000_000)
        prices = series(ENTRY, EXIT, 2, 10_000_000)
        set_from(prices, date(2026, 11, 16), 3.7, 50_000_000 / 3.7)
        row = self.evaluate(prices)
        self.assertEqual((row["outcome"], row["ret_pct"]), ("ok", Decimal("85.0")))

    def test_squeeze_of_a_new_entrant_with_one_earlier_close_counts(self):
        # $1M the day before, $50M on the warning day, then +93 % on $70M
        day_before = hw.subtract_trading_days(ENTRY, 1)
        self.before = series(day_before, day_before, 1, 1_000_000)
        prices = series(ENTRY, EXIT, 1, 50_000_000)
        set_from(prices, hw.add_trading_days(ENTRY, 1), 1.93, 70_000_000 / 1.93)
        row = self.evaluate(prices)
        self.assertEqual((row["outcome"], row["ret_pct"]), ("ok", Decimal("93.0")))

    def test_missing_reverse_split_on_a_busy_day_is_not_counted(self):
        # 1-for-10 missing in corporate_action, on 3.5x the usual dollar volume
        prices = series(ENTRY, EXIT, 2, 100_000)
        set_from(prices, date(2026, 11, 16), 20, 35_000)
        row = self.evaluate(prices, today=self.late)
        self.assertEqual((row["outcome"], row["excess_pct"]), ("missing_split", None))

    def test_jump_with_unknown_volume_is_not_counted(self):
        prices = series(ENTRY, EXIT, 2, 100_000)
        set_from(prices, date(2026, 11, 16), 20)
        prices[date(2026, 11, 16)] = (Decimal("20"), None)
        row = self.evaluate(prices, today=self.late)
        self.assertEqual(row["outcome"], "missing_split")

    def test_possible_missing_split_waits_for_a_late_split(self):
        # 1-for-10 on the exit day, and that night's splits call failed
        prices = series(ENTRY, EXIT, 2, 100_000)
        set_from(prices, EXIT, 20, 10_000)
        last_wait_day = hw.add_trading_days(EXIT, hw.PRICE_GRACE_TRADING_DAYS)
        self.assertIsNone(self.evaluate(prices))
        self.assertIsNone(self.evaluate(prices, today=last_wait_day))
        known = self.evaluate(prices, today=last_wait_day, splits=[(EXIT, 0.1)])
        self.assertEqual((known["outcome"], known["ret_pct"]), ("ok", Decimal("0.0")))
        self.assertEqual(self.evaluate(prices, today=self.late)["outcome"], "missing_split")

    def test_missing_reverse_split_is_not_counted(self):
        # x10 in a day while the dollar volume stays the same: a 1-for-10 split
        # that corporate_action does not have
        prices = series(ENTRY, EXIT, 0.2, 1_000_000)
        set_from(prices, date(2026, 11, 16), 2.0, 100_000)
        row = self.evaluate(prices, today=self.late)
        self.assertEqual(row["outcome"], "missing_split")
        self.assertIsNone(row["excess_pct"])
        self.assertIn("2026-11-13..2026-11-16: x10 without a known split", row["remark"])
        # the same jump with the split known is an ordinary result
        known = self.evaluate(prices, splits=[(date(2026, 11, 16), 0.1)])
        self.assertEqual((known["outcome"], known["ret_pct"]), ("ok", Decimal("0.0")))

    def test_falls_always_count_also_without_a_volume_jump(self):
        # the traced cases: $4 on 5M shares, then $2 on 12M or $1 on 50M shares
        for close, volume, ret in ((2.0, 12_000_000, "-50.0"), (1.0, 50_000_000, "-75.0"),
                                   (2.0, 100, "-50.0"), (0.4, 100, "-90.0")):
            with self.subTest(close=close, volume=volume):
                self.before = series(hw.subtract_trading_days(ENTRY, 10),
                                     hw.subtract_trading_days(ENTRY, 1), 4, 5_000_000)
                prices = series(ENTRY, EXIT, 4, 5_000_000)
                set_from(prices, date(2026, 11, 16), close, volume)
                row = self.evaluate(prices)
                self.assertEqual(row["outcome"], "ok")
                self.assertEqual(row["ret_pct"], Decimal(ret))

    def test_missing_reverse_split_on_a_falling_day_is_not_counted(self):
        # 1-for-10 reverse split missing in corporate_action, and the stock also
        # fell 28 % that day: x7.2, dollar volume about the same
        prices = series(ENTRY, EXIT, 1.0, 1_000_000)
        set_from(prices, date(2026, 11, 16), 7.2, 100_000)
        row = self.evaluate(prices, today=self.late)
        self.assertEqual((row["outcome"], row["excess_pct"]), ("missing_split", None))
        self.assertIn("x7.2 without a known split", row["remark"])

    def test_jump_across_days_without_a_close_is_checked_with_the_splits_in_between(self):
        prices = series(ENTRY, EXIT, 2, 100_000)
        set_from(prices, date(2026, 11, 18), 40, 5_000)        # 1-for-20 during a halt
        del prices[date(2026, 11, 16)], prices[date(2026, 11, 17)]
        row = self.evaluate(prices, today=self.late)
        self.assertEqual((row["outcome"], row["excess_pct"]), ("missing_split", None))
        self.assertIn("2026-11-13..2026-11-18", row["remark"])
        known = self.evaluate(prices, splits=[(date(2026, 11, 17), 0.05)])
        self.assertEqual((known["outcome"], known["ret_pct"]), ("ok", Decimal("0.0")))

    def test_delisted_stock_counts_with_its_last_close(self):
        prices = series(ENTRY, date(2026, 11, 20), 2)          # nothing after 20 November
        set_from(prices, date(2026, 11, 19), 1.2)
        set_from(prices, date(2026, 11, 20), 0.5)
        self.assertIsNone(self.evaluate(prices))               # waits for a late price
        row = self.evaluate(prices, today=self.late)
        self.assertEqual(row["outcome"], "last_close")
        self.assertEqual((row["last_close_date"], row["exit_close"]),
                         (date(2026, 11, 20), Decimal("0.5")))
        self.assertEqual(row["ret_pct"], Decimal("-75.0"))
        self.assertEqual(row["excess_pct"], Decimal("-80.0"))   # SPY to the exit day
        self.assertIn("last close 2026-11-20 used (stopped trading or delisted)", row["remark"])

    def test_exit_close_missing_with_later_prices_uses_the_last_close_before(self):
        prices = series(ENTRY, EXIT + timedelta(days=10), 2)
        del prices[EXIT]
        row = self.evaluate(prices, today=self.late)
        self.assertEqual((row["outcome"], row["last_close_date"]),
                         ("last_close", date(2026, 11, 30)))
        self.assertIn("(traded again later)", row["remark"])
        self.assertNotIn("delisted", row["remark"])

    def test_no_close_after_the_warning_day_is_not_counted(self):
        prices = series(ENTRY, ENTRY, 2)
        row = self.evaluate(prices, today=self.late)
        self.assertEqual((row["outcome"], row["excess_pct"]), ("no_price", None))

    def test_missing_entry_close(self):
        prices = series(ENTRY, EXIT, 2)
        del prices[ENTRY]
        row = self.evaluate(prices, today=self.late)
        self.assertEqual(row["outcome"], "no_price")
        self.assertTrue(row["remark"].startswith("no close on the warning day"))

    def test_missing_benchmark(self):
        del self.spy[EXIT]
        self.assertIsNone(self.evaluate(series(ENTRY, EXIT, 2)))
        self.assertEqual(self.evaluate(series(ENTRY, EXIT, 2), today=self.late)["outcome"],
                         "no_benchmark")


# --------------------------------------------------------------------------
# Whole runs
# --------------------------------------------------------------------------

class RunTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.post = mock.MagicMock()
        patches = [
            mock.patch.object(collector_common.mysql.connector, "connect",
                              side_effect=self.db.connect),
            mock.patch.object(collector_common.requests, "post", self.post),
            mock.patch.object(hw, "LOCK_FILE", os.path.join(tmp.name, "lock")),
            mock.patch.dict(os.environ, ENV),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.sleeps = []
        self.output = io.StringIO()
        self.seed(TODAY)

    def seed(self, day):
        prev = hw.subtract_trading_days(day, 1)
        db = self.db
        db.daily += [
            (day, 1, "BIGG", "Big Company", 900),
            (day, 2, "TINY", "Tiny Corp", 500),
            (day, 3, "MIDC", "Mid &amp; Co", 400),
            (day, 4, "DD", "DuPont", 300),
            (day, 5, "SPYX", "Some Index ETF Trust", 200),
            (day, 6, "NEWT", "Newly Listed", 150),
            (day, 7, "RSPL", "Reverse Split Ltd", 120),
            (day, 8, "MCRO", "Micro Cap Inc", 110),
            (day, 101, "DEEP", "Rank 101 Inc", 5),
        ]
        db.prices += [(t, prev, "massive", Decimal(c)) for t, c in (
            ("BIGG", "10"), ("TINY", "2"), ("MIDC", "5"), ("DD", "1"), ("SPYX", "1"),
            ("RSPL", "3"), ("MCRO", "5"), ("DEEP", "1"), ("SPY", "600"))]
        db.shares += [("BIGG", prev, 1_000_000_000, "CS"), ("TINY", prev, 10_000_000, "CS"),
                      ("MIDC", prev, 8_000_000, "CS"), ("DD", prev, 1_000_000, "CS"),
                      ("MCRO", prev, 20_000_000, "CS"),
                      ("SPYX", prev, None, "ETF"), ("DEEP", prev, 1_000_000, "CS")]
        db.ciks += [("RSPL", 777, date(2026, 1, 1))]
        db.edgar += [(777, "a1", "dei:EntityCommonStockSharesOutstanding", date(2026, 11, 30),
                      50_000_000, date(2026, 12, 5), "10-Q")]
        db.splits += [("RSPL", date(2026, 12, 23), Decimal("10"), Decimal("1"))]
        db.borrow += [(day, "TINY", 1, 5000, 0, Decimal("12.8")),
                      (day, "MIDC", 0, None, 0, None),
                      (day, "RSPL", 1, 200000, 0, Decimal("0.8"))]
        self.add_run("apewisdom", day, 15, 0)
        self.add_run("borrow_1605", day, 15, 5)

    def add_run(self, job, day, hour_utc, minute, status="ok"):
        self.db.runs.append({"job": job, "collection_date": day, "status": status,
                             "start_utc": datetime(day.year, day.month, day.day, hour_utc, minute)})

    def run_main(self, now=utc(2026, 12, 28, 15, 15), sleep=None):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return hw.main([], sleep=sleep or self.sleeps.append, now=now)

    def runs(self):
        return [r for r in self.db.runs if r["job"] == hw.JOB]

    def sent_texts(self):
        return [c.kwargs["data"]["text"] for c in self.post.call_args_list]

    def test_builds_the_list_and_sends_it_once_with_sound(self):
        self.assertEqual(self.run_main(), 0)
        listed = {w["Ticker"]: w for w in self.db.warnings()}
        # BIGG too big, MCRO $100M (not below $50M), DD ambiguous, SPYX an ETF,
        # NEWT without share count, DEEP not top 100
        self.assertEqual(set(listed), {"TINY", "MIDC", "RSPL"})
        self.assertEqual(listed["TINY"]["market_cap"], Decimal("20000000.0"))
        self.assertEqual(listed["MIDC"]["market_cap"], Decimal("40000000.0"))
        # the EDGAR count from before the 1-for-10 split, carried across it
        self.assertEqual((listed["RSPL"]["shares"], listed["RSPL"]["shares_source"],
                          listed["RSPL"]["market_cap"]), (5_000_000, "edgar", Decimal("15000000.0")))
        self.assertEqual(listed["TINY"]["close_date"], PREV)
        self.assertEqual({w["is_new"] for w in listed.values()}, {1})
        self.assertEqual((listed["TINY"]["borrow_known"], listed["TINY"]["borrow_fee_pct"]),
                         (1, Decimal("12.8")))
        self.assertEqual(listed["MIDC"]["Name"], "Mid & Co")

        self.post.assert_called_once()
        data = self.post.call_args.kwargs["data"]
        self.assertNotIn("disable_notification", data)        # the warning makes a sound
        self.assertEqual(data["parse_mode"], "HTML")
        text = data["text"]
        self.assertIn("Mid &amp; Co", text)
        self.assertIn("Shortable at IBKR now: RSPL (0.8 % p.a.), TINY (12.8 % p.a.)", text)
        self.assertIn("82 % did worse than the S&amp;P 500", text)
        self.assertNotIn("MCRO", text)
        (message,) = self.db.messages()
        self.assertEqual((message["kind"], message["ref_date"]), ("daily", TODAY))
        (run,) = self.runs()
        self.assertEqual((run["status"], run["collection_date"], run["rows_written"]),
                         ("ok", TODAY, 3))
        self.assertIn("NEWT", run["remark"])

        # a second run the same day sends nothing and changes nothing
        before = dict(self.db.tables["hype_warning"])
        self.assertEqual(self.run_main(utc(2026, 12, 28, 17, 15)), 0)
        self.post.assert_called_once()
        self.assertEqual(self.db.tables["hype_warning"], before)
        self.assertEqual([r["status"] for r in self.runs()], ["ok", "skipped"])

    def test_no_message_when_nothing_is_new(self):
        for ticker in ("TINY", "MIDC", "RSPL"):
            self.db.add_warning(date(2026, 12, 1), ticker)    # within 20 trading days
        self.assertEqual(self.run_main(), 0)
        self.post.assert_not_called()
        self.assertEqual({w["is_new"] for w in self.db.warnings() if w["Date"] == TODAY}, {0})

    def test_listed_more_than_twenty_trading_days_ago_is_new_again(self):
        self.db.add_warning(date(2026, 11, 25), "TINY")       # 21 trading days before
        self.db.add_warning(date(2026, 11, 27), "MIDC")       # 20 trading days before
        self.assertEqual(self.run_main(), 0)
        today = {w["Ticker"]: w["is_new"] for w in self.db.warnings() if w["Date"] == TODAY}
        self.assertEqual(today, {"TINY": 1, "MIDC": 0, "RSPL": 1})
        text = self.sent_texts()[-1]
        self.assertIn("\U0001f195 <b>TINY</b>", text)
        self.assertNotIn("\U0001f195 <b>MIDC</b>", text)

    def test_failed_send_is_partial_and_the_next_run_sends(self):
        self.post.side_effect = collector_common.requests.ConnectionError("down")
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.db.messages(), [])
        self.assertEqual(self.runs()[-1]["status"], "partial")
        self.assertIn("not sent", self.runs()[-1]["remark"])
        self.post.side_effect = None
        self.post.reset_mock()
        self.assertEqual(self.run_main(utc(2026, 12, 28, 17, 15)), 0)
        self.post.assert_called_once()
        self.assertEqual(len(self.db.messages()), 1)

    def test_daily_message_sent_but_not_recorded_is_partial(self):
        self.db.unrecordable = {"daily"}
        self.assertEqual(self.run_main(), 1)
        self.post.assert_called_once()
        self.assertEqual(self.db.messages(), [])
        self.assertEqual(self.runs()[-1]["status"], "partial")
        self.assertIn("list of 2026-12-28 sent but not recorded", self.runs()[-1]["remark"])

    def test_monthly_message_sent_but_not_recorded_is_partial(self):
        jan4 = date(2027, 1, 4)
        entry = date(2026, 11, 30)
        self.db.add_warning(entry, "OLDA")
        for d in hw.trading_days(entry, date(2026, 12, 31)):
            self.db.prices += [("SPY", d, "massive_backfill", Decimal("600")),
                               ("OLDA", d, "massive", Decimal("10"))]
        self.seed(jan4)
        self.db.unrecordable = {"monthly"}
        self.assertEqual(self.run_main(utc(2027, 1, 4, 15, 15)), 1)
        self.assertEqual(len(self.monthly_texts()), 1)
        self.assertEqual({(m["kind"], m["ref_date"]) for m in self.db.messages()},
                         {("daily", entry), ("daily", jan4)})
        self.assertEqual(self.runs()[-1]["status"], "partial")
        self.assertIn("check of 2026-12 sent but not recorded", self.runs()[-1]["remark"])

    def test_unsent_list_of_an_earlier_day_is_not_sent_and_its_stocks_stay_new(self):
        self.db.add_warning(PREV, "OLDX", sent=False)
        for ticker in ("TINY", "MIDC", "RSPL"):
            self.db.add_warning(PREV, ticker, sent=False)
        self.assertEqual(self.run_main(), 0)
        (text,) = self.sent_texts()
        self.assertIn("Reddit hype warning 2026-12-28", text)
        self.assertNotIn("OLDX", text)
        self.assertIn("\U0001f195 <b>TINY</b>", text)
        self.assertEqual([m["ref_date"] for m in self.db.messages()], [TODAY])

    def test_split_stored_by_two_sources_counts_once(self):
        # the nightly job and the backfill both stored the 1-for-10 split
        self.db.splits.append(("RSPL", date(2026, 12, 23), Decimal("10"), Decimal("1")))
        self.assertEqual(self.run_main(), 0)
        listed = {w["Ticker"]: w for w in self.db.warnings()}
        self.assertEqual((listed["RSPL"]["shares"], listed["RSPL"]["market_cap"]),
                         (5_000_000, Decimal("15000000.0")))

    def test_split_stored_by_two_sources_counts_once_in_the_check(self):
        entry = date(2026, 11, 23)
        exit_ = hw.add_trading_days(entry, 20)
        split_day = date(2026, 12, 7)
        self.db.add_warning(entry, "OLDA")
        self.db.splits += [("OLDA", split_day, Decimal("10"), Decimal("1"))] * 2
        for d in hw.trading_days(entry, exit_):
            self.db.prices += [("SPY", d, "massive_backfill", Decimal("600")),
                               ("OLDA", d, "massive", Decimal("20" if d >= split_day else "2"))]
        self.assertEqual(self.run_main(), 0)
        (row,) = self.db.evals()
        self.assertEqual((row["outcome"], row["split_factor"], row["ret_pct"]),
                         ("ok", Decimal("0.1"), Decimal("0.0")))

    def test_warnings_of_an_unsent_list_are_not_evaluated(self):
        self.db.add_warning(date(2026, 11, 2), "OLDX", sent=False)
        self.db.add_warning(date(2026, 11, 3), "OLDY")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual({e["Ticker"] for e in self.db.evals()}, {"OLDY"})

    def test_not_a_trading_day(self):
        self.assertEqual(self.run_main(utc(2026, 12, 25, 15, 15)), 0)
        self.post.assert_not_called()
        self.assertEqual(self.runs()[-1]["status"], "skipped")
        self.assertEqual(self.db.warnings(), [])

    def test_missing_borrow_snapshot_is_waited_for_then_tolerated(self):
        self.db.borrow = []
        self.db.runs = [r for r in self.db.runs if r["job"] != "borrow_1605"]
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.sleeps), len(hw.INPUT_WAIT_DELAYS))
        self.assertEqual({w["borrow_known"] for w in self.db.warnings()}, {0})
        self.assertIn("Shortable at IBKR now: borrow data not available today",
                      self.sent_texts()[0])

    def test_failed_collection_builds_no_list(self):
        self.db.daily = [r for r in self.db.daily if r[0] != TODAY]
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.sleeps, [])                 # the collector logged its failure
        self.assertEqual(self.db.warnings(), [])
        self.assertEqual(self.runs()[-1]["status"], "partial")
        self.assertIn("list not built", self.runs()[-1]["remark"])
        self.post.assert_not_called()

    def test_fallback_collection_still_running_is_waited_for(self):
        stored = self.db.daily
        self.db.daily = []
        self.db.runs = []
        self.add_run("apewisdom", TODAY, 15, 0, "failed")
        self.add_run("borrow_1605", TODAY, 15, 5, "failed")

        def sleep(delay):
            self.sleeps.append(delay)
            if len(self.sleeps) == 3:
                self.db.daily = stored
                self.add_run("apewisdom", TODAY, 17, 0)

        self.assertEqual(self.run_main(utc(2026, 12, 28, 17, 15), sleep), 0)
        self.assertEqual(len(self.sleeps), 3)
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertEqual(self.runs()[-1]["status"], "ok")

    def test_failed_fallback_collection_ends_the_waiting(self):
        self.db.daily = []
        self.add_run("apewisdom", TODAY, 17, 0, "failed")
        self.assertEqual(self.run_main(utc(2026, 12, 28, 17, 15)), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.runs()[-1]["status"], "partial")

    def test_borrow_run_from_before_its_scheduled_time_does_not_end_the_waiting(self):
        self.db.runs = []
        self.add_run("apewisdom", TODAY, 15, 0)
        self.add_run("borrow_1605", TODAY, 9, 0, "failed")
        borrow, self.db.borrow = self.db.borrow, []

        def sleep(delay):
            self.sleeps.append(delay)
            self.db.borrow = borrow
            self.add_run("borrow_1605", TODAY, 15, 5)

        self.assertEqual(self.run_main(sleep=sleep), 0)
        self.assertEqual(len(self.sleeps), 1)
        self.assertEqual({w["borrow_known"] for w in self.db.warnings()}, {1})

    def test_run_before_the_collection_does_not_wait(self):
        self.db.daily = [r for r in self.db.daily if r[0] != TODAY]
        self.db.runs = []
        self.assertEqual(self.run_main(utc(2026, 12, 28, 9, 0)), 0)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.runs()[-1]["status"], "skipped")

    def test_failure_is_reported_with_sound(self):
        with mock.patch.object(hw, "evaluate_due", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_main(), 1)
        self.assertIn("Hype warning 2026-12-28 failed!", self.sent_texts()[0])
        self.assertEqual(self.runs()[-1]["status"], "failed")

    def test_concurrent_run_is_skipped(self):
        lock = hw.acquire_lock()
        try:
            self.assertEqual(self.run_main(), 0)
        finally:
            lock.close()
        self.post.assert_not_called()
        self.assertEqual(self.runs()[-1]["remark"], "another hype warning run is active")

    def test_evaluation_and_monthly_check_on_the_first_trading_day(self):
        jan4 = date(2027, 1, 4)                          # 1 January is a holiday
        entry = date(2026, 11, 30)
        exit_ = hw.add_trading_days(entry, 20)
        self.assertEqual(exit_, date(2026, 12, 29))
        self.db.add_warning(entry, "OLDA", borrow=(1, 1000, Decimal("36")))
        self.db.add_warning(entry, "OLDB")
        self.db.add_warning(entry, "GONE")               # stops trading on 11 December:
        # its last close is used only after the grace for a late exit price
        self.db.add_warning(entry, "OLDC", is_new=0)     # only new warnings are checked
        for d in hw.trading_days(entry, jan4 - timedelta(days=1)):
            self.db.prices += [("SPY", d, "massive", Decimal("600")),
                               ("OLDA", d, "massive", Decimal("10")),
                               ("OLDB", d, "massive", Decimal("10"))]
            if d <= date(2026, 12, 11):
                self.db.prices.append(("GONE", d, "massive", Decimal("4" if d == date(2026, 12, 11)
                                                                  else "10")))
        self.db.prices += [("SPY", exit_, "massive_backfill", Decimal("1"))]   # live row wins
        self.db.prices = [p for p in self.db.prices
                          if not (p[0] in ("OLDA", "OLDB") and p[1] == exit_)]
        self.db.prices += [("OLDA", exit_, "massive", Decimal("8")),
                           ("OLDB", exit_, "massive", Decimal("11"))]
        self.seed(jan4)
        self.assertEqual(self.run_main(utc(2027, 1, 4, 15, 15)), 0)
        evals = {e["Ticker"]: e for e in self.db.evals()}
        self.assertEqual(set(evals), {"OLDA", "OLDB"})
        self.assertEqual((evals["OLDA"]["excess_pct"], evals["OLDA"]["spy_ret_pct"]),
                         (Decimal("-20.0"), Decimal("0.0")))
        self.assertEqual(evals["OLDB"]["excess_pct"], Decimal("10.0"))
        monthly = [t for t in self.sent_texts() if "check of December 2026" in t]
        self.assertEqual(len(monthly), 1)
        self.assertIn("Warnings finished (20 trading days after the warning): 2, counted: 2",
                      monthly[0])
        self.assertIn("Did worse than the S&amp;P 500: 1 of 2 (50 %)", monthly[0])
        self.assertIn("Still waiting for late prices or splits: 1", monthly[0])
        self.assertNotIn("orrow", monthly[0])
        self.assertIn(("monthly", jan4), {(m["kind"], m["ref_date"]) for m in self.db.messages()})
        # the next run that day sends neither again
        calls = self.post.call_count
        self.assertEqual(self.run_main(utc(2027, 1, 4, 17, 15)), 0)
        self.assertEqual(self.post.call_count, calls)

    def monthly_texts(self):
        return [t for t in self.sent_texts() if "Reddit hype warning: check of" in t]

    def run_at(self, *args):
        now = utc(*args)
        with mock.patch.object(hw, "utc_now", return_value=now.replace(tzinfo=None)):
            return self.run_main(now)

    def test_result_known_after_the_monthly_message_is_in_the_next_one_only(self):
        entry = date(2026, 11, 30)                        # exit day 29 December
        self.db.add_warning(entry, "OLDA")
        self.db.add_warning(entry, "GONE")                # delisted: no exit price
        for d in hw.trading_days(entry, date(2027, 1, 29)):
            self.db.prices.append(("SPY", d, "massive_backfill", Decimal("600")))
            if d <= date(2026, 12, 29):
                self.db.prices.append(("OLDA", d, "massive", Decimal("10")))
            if d <= date(2026, 12, 11):
                self.db.prices.append(("GONE", d, "massive", Decimal("10")))
        self.db.shares = []                               # no new daily warnings
        self.db.ciks = []
        for day in (date(2027, 1, 4), date(2027, 1, 7), date(2027, 2, 1), date(2027, 3, 1)):
            self.db.daily.append((day, 1, "NEWT", "Newly Listed", 150))
            self.add_run("apewisdom", day, 15, 0)
            self.add_run("borrow_1605", day, 15, 5)
        self.assertEqual(self.run_at(2027, 1, 4, 15, 15), 0)
        (january,) = self.monthly_texts()
        self.assertIn("Still waiting for late prices or splits: 1", january)
        self.assertNotIn("Not counted", january)

        self.assertEqual(self.run_at(2027, 1, 7, 15, 15), 0)
        self.assertEqual({e["Ticker"]: e["outcome"] for e in self.db.evals()},
                         {"OLDA": "ok", "GONE": "last_close"})
        self.assertEqual(len(self.monthly_texts()), 1)

        self.assertEqual(self.run_at(2027, 2, 1, 15, 15), 0)
        (_, february) = self.monthly_texts()
        self.assertIn("check of January 2027", february)
        self.assertIn("Warnings finished (20 trading days after the warning): 1, counted: 1", february)
        self.assertIn("Counted with their last close before the exit day: "
                      "GONE (stopped trading or delisted, last close 2026-12-11)", february)
        self.assertIn("Included from earlier months (not reported before): 1", february)

        self.assertEqual(self.run_at(2027, 3, 1, 15, 15), 0)
        self.assertEqual(len(self.monthly_texts()), 2)

    def test_results_of_a_month_without_a_message_are_in_the_next_one(self):
        # The January message covered December; the February one was never sent.
        self.db.add_message("monthly", date(2027, 1, 4), datetime(2027, 1, 6, 15, 15))
        ok = ("ok", None, None, Decimal("1"), None, Decimal("-9"), Decimal("1"), Decimal("-10"),
              None)
        for entry, ticker, exit_, evaluated in (
                (date(2026, 11, 30), "SEEN", date(2026, 12, 29), datetime(2026, 12, 30, 15, 15)),
                (date(2026, 12, 3), "LOST", date(2027, 1, 4), datetime(2027, 1, 5, 15, 15))):
            self.db.add_warning(entry, ticker)
            self.db.tables["hype_warning_eval"][(entry, ticker)] = (
                entry, ticker, exit_, *ok, evaluated)
        self.assertEqual(self.run_at(2027, 3, 1, 15, 15), 1)      # no collection that day
        (march,) = self.monthly_texts()
        self.assertIn("Warnings finished (20 trading days after the warning): 1, counted: 1", march)
        self.assertIn("Included from earlier months (not reported before): 1", march)


class OpenWarningTickersTest(unittest.TestCase):
    def test_missing_table_means_none(self):
        cursor = mock.MagicMock()
        cursor.execute.side_effect = mysql.connector.errors.ProgrammingError(
            msg="Table doesn't exist", errno=1146)
        self.assertEqual(hw.open_warning_tickers(cursor, TODAY), [])

    def test_other_errors_are_raised(self):
        cursor = mock.MagicMock()
        cursor.execute.side_effect = mysql.connector.errors.ProgrammingError(msg="x", errno=1064)
        with self.assertRaises(mysql.connector.Error):
            hw.open_warning_tickers(cursor, TODAY)


if __name__ == "__main__":
    unittest.main()
