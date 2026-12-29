"""Offline tests for build_capcurve.py with made-up data (no network, no real database).

Needs the project's requirements plus requirements.txt of this folder. From the project root:

    python3 -m unittest discover -s research/market-cap-curve
"""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_capcurve as bc  # noqa: E402

TABLES = {
    'apewisdom_daily': '`Date` TEXT, `Rank` INTEGER, Ticker TEXT, Name TEXT',
    'ticker_cik': 'Ticker TEXT, cik INTEGER, valid_from TEXT',
    'edgar_shares': 'cik INTEGER, accn TEXT, concept TEXT, period_end TEXT, shares INTEGER, filed TEXT, form TEXT',
    'shares_snapshot': '`Date` TEXT, Ticker TEXT, shares INTEGER, ticker_type TEXT',
    'corporate_action': 'Ticker TEXT, kind TEXT, effective_date TEXT, split_from REAL, split_to REAL, '
                        'amount REAL, currency TEXT',
    'price_daily': '`Date` TEXT, Ticker TEXT, source TEXT, close_ REAL',
}


def weekdays(first, n):
    out, day = [], first
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


class MadeUpDb:
    """A SQLite file with the columns the script reads, filled by the tests."""

    def __init__(self, path):
        self.path = path
        self.db = sqlite3.connect(path)
        for table, cols in TABLES.items():
            self.db.execute(f'CREATE TABLE {table} ({cols})')

    def add(self, table, *rows):
        marks = ', '.join('?' * len(rows[0]))
        self.db.executemany(f'INSERT INTO {table} VALUES ({marks})',
                            [tuple(v.isoformat() if isinstance(v, date) else v for v in r) for r in rows])
        self.db.commit()

    def close(self):
        self.db.close()


class StudyDataTest(unittest.TestCase):
    """One stock that newly enters the top 100, with a split and a dividend in its window."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cal = weekdays(date(2026, 1, 5), 50)
        self.db = MadeUpDb(os.path.join(self.tmp.name, 'made_up.sqlite'))
        self.addCleanup(self.db.close)
        self.D = self.cal[25]
        db, cal, D = self.db, self.cal, self.D
        db.add('price_daily', *[(d, 'SPY', 'massive', 100.0) for d in cal])
        # ABCD: 10.0 up to D, 1:2 split after 10 days (price halves), 4.0 at the exit
        abcd = {d: 10.0 for d in cal[:26]}
        abcd.update({d: 9.0 for d in cal[26:35]})
        abcd.update({d: 4.5 for d in cal[35:45]})
        abcd[cal[45]] = 4.0
        db.add('price_daily', *[(d, 'ABCD', 'massive_backfill', c) for d, c in abcd.items()])
        db.add('price_daily', (D, 'ABCD', 'massive', 10.0))          # a live row next to the backfilled one
        db.add('corporate_action', ('ABCD', 'split', cal[35], 1, 2, None, None),
               ('ABCD', 'dividend', cal[30], None, None, 0.5, 'USD'))
        db.add('ticker_cik', ('ABCD', 1, date(2025, 1, 1)))
        db.add('edgar_shares', (1, 'a-1', 'dei:EntityCommonStockSharesOutstanding', date(2025, 12, 31),
                                2_000_000, date(2026, 1, 2), '10-Q'))
        # in the top 100 on D only; ALL (a word) and an ETF are in the list too
        db.add('apewisdom_daily', *[(d, 1, 'XYZQ', 'Other Inc') for d in cal],
               (D, 2, 'ABCD', 'Abcd Inc'), (D, 3, 'ALL', 'Allstate'), (D, 4, 'FUNDX', 'Some ETF Trust'))
        db.add('price_daily', *[(d, t, 'massive', 50.0) for d in cal for t in ('ALL', 'FUNDX')])

    def pipeline(self):
        con = bc.connect(self.db.path)
        try:
            d = bc.load(con)
        finally:
            con.close()
        close, cal, splits, divs, cik_of, ed, mas = bc.prepare(d)
        lists = bc.daily_lists(d, close, cal, splits, cik_of, ed, mas)
        return d, close, cal, splits, divs, lists

    def test_market_cap_uses_the_close_before_the_day_and_skips_words_and_etfs(self):
        _, _, _, _, _, lists = self.pipeline()
        on_d = lists[lists.date == self.D]
        self.assertEqual(list(on_d.ticker), ['ABCD'])          # XYZQ has no share count
        self.assertAlmostEqual(on_d.mcap.iloc[0], 2_000_000 * 10.0)

    def test_total_return_takes_out_the_split_and_adds_the_dividend(self):
        _, close, cal, splits, divs, lists = self.pipeline()
        sig = bc.new_signals(lists, cal)
        out = bc.returns(sig, close, cal, splits, divs)
        (row,) = out.itertuples()
        # entry 10.0; exit 4.0 is 8.0 before the split; dividend 0.5 per old share
        self.assertAlmostEqual(row.r_stock, (8.0 + 0.5) / 10.0 - 1)
        self.assertAlmostEqual(row.r_spy, 0.0)
        self.assertAlmostEqual(row.excess, -0.15)
        self.assertEqual(bc.price_gaps(out), (0, 1))

    def test_missing_exit_close_is_a_gap_not_a_result(self):
        self.db.db.execute("DELETE FROM price_daily WHERE Ticker = 'ABCD' AND `Date` = ?",
                           (self.cal[45].isoformat(),))
        self.db.db.commit()
        _, close, cal, splits, divs, lists = self.pipeline()
        out = bc.returns(bc.new_signals(lists, cal), close, cal, splits, divs)
        self.assertEqual(bc.price_gaps(out), (1, 1))

    def test_database_is_opened_read_only(self):
        con = bc.connect(self.db.path)
        self.addCleanup(con.close)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("INSERT INTO price_daily VALUES ('2026-01-05', 'X', 'massive', 1.0)")

    def test_missing_file_is_not_created(self):
        path = os.path.join(self.tmp.name, 'nothing.sqlite')
        with self.assertRaises(SystemExit):
            bc.connect(path)
        self.assertFalse(os.path.exists(path))

    def test_read_turns_placeholders_into_sqlite_ones(self):
        con = bc.connect(self.db.path)
        self.addCleanup(con.close)
        df = bc.read(con, 'SELECT Ticker FROM apewisdom_daily WHERE `Rank` <= %s AND Ticker <> %s', (2, 'XYZQ'))
        self.assertEqual(list(df.Ticker), ['ABCD'])

    def test_low_coverage_stops_without_writing(self):
        self.db.db.execute("DELETE FROM price_daily WHERE Ticker = 'ABCD' AND `Date` > ?",
                           (self.D.isoformat(),))
        self.db.db.commit()
        out = os.path.join(self.tmp.name, 'out')
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = bc.main(['--sqlite', self.db.path, '--out', out, '--keep-warmup'])
        self.assertEqual(code, 2)
        self.assertIn('Price coverage too low: 1 of 1 closed 20-day windows', err.getvalue())
        self.assertFalse(os.path.exists(out))


class MariaDbTest(unittest.TestCase):
    def test_session_is_read_only_and_placeholders_stay(self):
        executed = []

        class Cursor:
            description = [('Ticker',)]

            def execute(self, sql, params=()):
                executed.append((sql, params))

            def fetchall(self):
                return [('ABCD',)]

        class Connection:
            def cursor(self):
                return Cursor()

        with mock.patch('collectors.collector_common.connect_db', return_value=Connection()), \
                mock.patch('dotenv.load_dotenv'):
            con = bc.connect()
        df = bc.read(con, 'SELECT Ticker FROM apewisdom_daily WHERE `Rank` <= %s', (100,))
        self.assertEqual(executed, [('SET SESSION TRANSACTION READ ONLY', ()),
                                    ('SELECT Ticker FROM apewisdom_daily WHERE `Rank` <= %s', (100,))])
        self.assertEqual(list(df.Ticker), ['ABCD'])


class SignalRuleTest(unittest.TestCase):
    def test_a_ticker_is_new_again_only_after_20_trading_days(self):
        cal = weekdays(date(2026, 1, 5), 60)
        lists = pd.DataFrame([(cal[0], 'AAA', 5e6), (cal[5], 'AAA', 5e6), (cal[5], 'BBB', 5e6),
                              (cal[26], 'AAA', 5e6)], columns=['date', 'ticker', 'mcap'])
        sig = bc.new_signals(lists, cal)
        self.assertEqual(list(zip(sig.date, sig.ticker)),
                         [(cal[0], 'AAA'), (cal[5], 'BBB'), (cal[26], 'AAA')])

    def test_upper_limit_for_the_old_rule(self):
        cal = weekdays(date(2026, 1, 5), 5)
        lists = pd.DataFrame([(cal[0], 'AAA', 5e6), (cal[0], 'BBB', 5e8)], columns=['date', 'ticker', 'mcap'])
        self.assertEqual(list(bc.new_signals(lists, cal, max_mcap=300e6).ticker), ['AAA'])


class CoverageTest(unittest.TestCase):
    def test_within_the_limit(self):
        self.assertIsNone(bc.coverage_message(5, 100, 50, 1000))

    def test_too_many_windows_without_prices(self):
        text = bc.coverage_message(6, 100, 0, 1000)
        self.assertIn('Price coverage too low: 6 of 100 closed 20-day windows', text)
        self.assertIn('rerun the price backfill', text)

    def test_too_many_days_without_a_close_before(self):
        self.assertIn('60 of 1000 top-100 ticker-days', bc.coverage_message(0, 100, 60, 1000))

    def test_no_window_at_all(self):
        self.assertIn('No closed 20-day window', bc.coverage_message(0, 0, 0, 0))


class StatisticsTest(unittest.TestCase):
    def test_point_estimates_and_a_range_around_them(self):
        y = np.array([-0.3, -0.2, -0.1, 0.1, -0.4, -0.25])
        W = bc.boot_weights(pd.Series(range(6)), pd.Series(list('abcdef')), b=500)
        e = bc.stats(y, W)
        self.assertEqual(e['n'], 6)
        self.assertAlmostEqual(e['mean'], y.mean())
        self.assertAlmostEqual(e['share_worse'], 5 / 6)
        self.assertLessEqual(e['mean_lo'], e['mean'])
        self.assertGreaterEqual(e['mean_hi'], e['mean'])

    def test_bootstrap_is_reproducible(self):
        a = bc.boot_weights(pd.Series([1, 1, 2]), pd.Series(['x', 'y', 'x']), b=50)
        b = bc.boot_weights(pd.Series([1, 1, 2]), pd.Series(['x', 'y', 'x']), b=50)
        np.testing.assert_array_equal(a, b)

    def test_wide_kernel_gives_the_plain_mean_and_share(self):
        x = np.array([6.5, 7.0, 9.0, 11.0])
        y = np.array([-0.5, -0.2, 0.1, 0.3])
        est = bc.smooth(x, y, np.array([8.0]), h=1e6)
        self.assertAlmostEqual(est['mean'][0, 0], y.mean())
        self.assertAlmostEqual(est['share'][0, 0], 0.5)
        self.assertAlmostEqual(est['neff'][0], 4.0)


if __name__ == '__main__':
    unittest.main()
