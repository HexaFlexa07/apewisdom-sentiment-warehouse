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
        lists, members = bc.daily_lists(d, close, cal, splits, cik_of, ed, mas)
        self.entries = bc.study_period(bc.new_signals(lists, members, cal), members, cal)
        out = bc.returns(self.entries[self.entries.mcap.notna()], close, cal, splits, divs)
        return lists, members, out

    def delete_closes(self, first, last):
        self.db.db.execute("DELETE FROM price_daily WHERE Ticker = 'ABCD' AND `Date` BETWEEN ? AND ?",
                           (first.isoformat(), last.isoformat()))
        self.db.db.commit()

    def run_main(self):
        out, err = os.path.join(self.tmp.name, 'out'), io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = bc.main(['--sqlite', self.db.path, '--out', out])
        self.assertFalse(os.path.exists(out))
        return code, err.getvalue()

    def test_market_cap_uses_the_close_before_the_day_and_skips_words_and_etfs(self):
        lists, members, _ = self.pipeline()
        mcap = lists[lists.date == self.D].set_index('ticker').mcap
        self.assertEqual(set(mcap.index), {'ABCD', 'XYZQ'})
        self.assertAlmostEqual(mcap['ABCD'], 2_000_000 * 10.0)
        self.assertTrue(np.isnan(mcap['XYZQ']))                # no share count
        self.assertEqual(members[self.D], {'ABCD', 'XYZQ'})    # but it was in the list

    def test_a_listed_ticker_without_a_market_cap_is_not_new_later(self):
        # XYZQ is in the top 100 every day; its share count is known only from day 24 on
        self.db.add('ticker_cik', ('XYZQ', 2, date(2025, 1, 1)))
        self.db.add('edgar_shares', (2, 'b-1', 'dei:EntityCommonStockSharesOutstanding', self.cal[20],
                                     3_000_000, self.cal[23], '10-Q'))
        self.db.add('price_daily', *[(d, 'XYZQ', 'massive', 7.0) for d in self.cal])
        lists, _, out = self.pipeline()
        self.assertEqual(lists[(lists.ticker == 'XYZQ') & lists.mcap.notna()].date.min(), self.cal[24])
        self.assertEqual(list(out.ticker), ['ABCD'])

    def test_foreign_filers_are_left_out_also_with_a_massive_share_count(self):
        self.db.add('edgar_shares', (1, 'a-0', 'dei:EntityCommonStockSharesOutstanding', date(2024, 12, 31),
                                     2_000_000, date(2025, 3, 1), '20-F'))
        self.db.add('shares_snapshot', (self.cal[24], 'ABCD', 2_000_000, 'ADRC'))
        lists, _, out = self.pipeline()
        self.assertNotIn('ABCD', set(lists.ticker))
        self.assertTrue(out.empty)

    def test_total_return_takes_out_the_split_and_adds_the_dividend(self):
        _, _, out = self.pipeline()
        (row,) = out.itertuples()
        # entry 10.0; exit 4.0 is 8.0 before the split; dividend 0.5 per old share
        self.assertAlmostEqual(row.r_stock, (8.0 + 0.5) / 10.0 - 1)
        self.assertAlmostEqual(row.r_spy, 0.0)
        self.assertAlmostEqual(row.excess, -0.15)
        self.assertFalse(row.last_close)
        self.assertEqual(bc.price_gaps(out), (0, 1))

    def test_without_an_exit_close_the_last_close_counts_and_spy_runs_to_the_exit_day(self):
        self.delete_closes(self.cal[33], self.cal[45])         # stops trading before the split
        self.db.db.execute("UPDATE price_daily SET close_ = 110 WHERE Ticker = 'SPY' AND `Date` = ?",
                           (self.cal[45].isoformat(),))
        self.db.add('corporate_action', ('ABCD', 'dividend', self.cal[40], None, None, 0.7, 'USD'))
        _, _, out = self.pipeline()
        (row,) = out.itertuples()
        self.assertAlmostEqual(row.r_stock, (9.0 + 0.5) / 10.0 - 1)      # not the later dividend
        self.assertAlmostEqual(row.r_spy, 0.1)
        self.assertTrue(row.last_close)
        self.assertEqual(bc.price_gaps(out), (0, 1))

    def test_no_close_on_the_signal_day_or_after_it_is_no_usable_price(self):
        for first, last in ((self.D, self.D), (self.cal[26], self.cal[45])):
            with self.subTest(first=first):
                self.setUp()
                self.delete_closes(first, last)
                _, _, out = self.pipeline()
                self.assertEqual(bc.price_gaps(out), (1, 1))
                self.assertFalse(out.last_close.any())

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
        self.delete_closes(self.cal[26], self.cal[-1])
        self.db.add('ticker_cik', ('XYZQ', 2, date(2025, 1, 1)))
        code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('Price coverage too low: 1 of 1 closed 20-day windows have no usable price', err)

    def test_new_entries_without_an_earlier_close_stop_the_run(self):
        # XYZQ is priced on each of its 50 days in the list, but the only new entry is not
        self.db.add('price_daily', *[(d, 'XYZQ', 'massive', 7.0) for d in self.cal])
        self.delete_closes(self.cal[0], self.cal[24])
        code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('Price coverage too low: 1 of 1 new entries lack a close in the 5 trading days before', err)

    def test_only_entries_after_the_warm_up_with_a_closed_window_are_checked(self):
        self.db.add('apewisdom_daily', (self.cal[19], 5, 'WARM', 'Warm Inc'), (self.cal[20], 5, 'FRST', 'First Inc'),
                    (self.cal[29], 5, 'LAST', 'Last Inc'), (self.cal[30], 5, 'OPEN', 'Open Inc'),
                    (self.cal[30], 6, 'OPNX', 'Open Too Inc'))
        self.pipeline()
        self.assertEqual(dict(zip(self.entries.ticker, self.entries.no_close)),
                         {'FRST': True, 'ABCD': False, 'LAST': True})

    def test_no_market_cap_at_all_stops_with_a_message(self):
        self.db.db.execute('DELETE FROM edgar_shares')
        self.db.add('price_daily', *[(d, 'XYZQ', 'massive', 7.0) for d in self.cal])
        code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('No signal with a closed 20-day window', err)

    def test_no_stock_prices_at_all_names_the_price_backfill(self):
        self.db.db.execute("DELETE FROM price_daily WHERE Ticker <> 'SPY'")
        self.db.db.commit()
        code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('rerun the price backfill', err)

    def test_empty_top_100_table_stops_with_a_message(self):
        self.db.db.execute('DELETE FROM apewisdom_daily')
        self.db.db.commit()
        code, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn('No signal with a closed 20-day window', err)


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
    CAL = weekdays(date(2026, 1, 5), 60)

    def signals(self, listed, without_mcap=()):
        """New signals for {ticker: days in the top 100}, as (day index, ticker)."""
        rows = [(self.CAL[i], t, 5e6) for t, days in listed.items() for i in days if (i, t) not in without_mcap]
        members = {}
        for t, days in listed.items():
            for i in days:
                members.setdefault(self.CAL[i], set()).add(t)
        lists = pd.DataFrame(rows, columns=['date', 'ticker', 'mcap'])
        sig = bc.new_signals(lists, members, self.CAL)
        return [(self.CAL.index(d), t) for d, t in zip(sig.date, sig.ticker)]

    def test_every_day_in_the_list_counts_as_seen(self):
        self.assertEqual(self.signals({'AAA': [0, 10, 25]}), [(0, 'AAA')])

    def test_new_again_after_20_trading_days_out_of_the_list(self):
        self.assertEqual(self.signals({'AAA': [0, 20, 41], 'BBB': [5]}), [(0, 'AAA'), (41, 'AAA'), (5, 'BBB')])

    def test_a_day_without_a_market_cap_counts_as_seen(self):
        self.assertEqual(self.signals({'AAA': [0, 10]}, without_mcap={(0, 'AAA')}), [])

    def test_no_list_with_a_market_cap(self):
        self.assertEqual(self.signals({'AAA': [0]}, without_mcap={(0, 'AAA')}), [])


class CoverageTest(unittest.TestCase):
    def test_within_the_limit(self):
        self.assertIsNone(bc.coverage_message(5, 100, 10, 200))

    def test_too_many_windows_without_prices(self):
        text = bc.coverage_message(6, 100, 0, 200)
        self.assertIn('Price coverage too low: 6 of 100 closed 20-day windows', text)
        self.assertIn('rerun the price backfill', text)

    def test_too_many_new_entries_without_a_close_before(self):
        self.assertIn('11 of 200 new entries', bc.coverage_message(0, 100, 11, 200))

    def test_no_window_at_all(self):
        self.assertIn('No signal with a closed 20-day window', bc.coverage_message(0, 0, 0, 0))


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


class TablesTest(unittest.TestCase):
    """Made-up signals: 40 below $50M that lose, 40 above $100M that match the index."""

    def setUp(self):
        days = weekdays(date(2026, 1, 5), 40)
        small = pd.DataFrame({'date': days, 'ticker': [f'S{i % 20}' for i in range(40)], 'mcap': 20e6,
                              'r_stock': np.linspace(-0.4, -0.2, 40)})
        large = pd.DataFrame({'date': days, 'ticker': [f'L{i}' for i in range(40)], 'mcap': 5e9,
                              'r_stock': np.linspace(-0.1, 0.1, 40)})
        self.df = pd.concat([small, large], ignore_index=True)
        self.df['r_spy'], self.df['r_iwm'] = 0.0, 0.05
        self.df['excess'] = self.df.r_stock
        self.df['last_close'] = [True] * 3 + [False] * 77
        self.unpriced = self.df.iloc[:2]
        self.days = days
        self.groups, _, self.checks, _, _ = bc.summarize(self.df, self.unpriced)

    def check(self, name, group):
        (row,) = self.checks[self.checks.check.str.startswith(name) & (self.checks.group == group)].itertuples()
        return row

    def test_groups_count_stocks_days_last_closes_and_signals_without_a_price(self):
        g = self.groups.set_index('group')
        cols = ['n', 'stocks', 'days', 'last_close', 'no_price']
        self.assertEqual(list(g.loc['10-25M', cols]), [40, 20, 40, 3, 2])
        self.assertEqual(list(g.loc['1-10B', cols]), [40, 40, 40, 0, 0])
        self.assertEqual(list(g.loc['all', cols]), [80, 60, 40, 3, 2])

    def test_halves_split_the_period_at_its_middle(self):
        mid = self.days[0] + (self.days[-1] - self.days[0]) // 2
        first, second = self.check('first half', '<50M'), self.check('second half', '<50M')
        self.assertEqual(first.n, sum(d <= mid for d in self.days))
        self.assertEqual(first.n + second.n, 40)
        self.assertLess(first.mean, second.mean)

    def test_iwm_and_trimmed_checks(self):
        self.assertAlmostEqual(self.check('IWM', '<50M').mean, -0.35)
        # the 10 worst are small stocks, the 10 best large ones
        self.assertEqual(self.check('without the 10', '<50M').n, 30)
        self.assertEqual(self.check('without the 10', '>=100M').n, 30)

    def test_kernel_checks_at_the_median_market_cap_of_the_group(self):
        for h in (0.12, 0.2, 0.35):
            row = self.check(f'kernel width {h}', '<50M')
            self.assertEqual(row.at_mcap_usd, 20e6)
            self.assertAlmostEqual(row.mean, -0.3, places=6)
            self.assertAlmostEqual(row.share_worse, 1.0, places=6)


if __name__ == '__main__':
    unittest.main()
