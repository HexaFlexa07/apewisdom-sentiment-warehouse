"""Tests for borrow.py: IBKR file parsing, download fallback and the no-overwrite snapshot.

Network and database are mocked; run with: python -m unittest
"""

import contextlib
import ftplib
import io
import os
import unittest
from datetime import date, datetime
from decimal import Decimal
from unittest import mock

import mysql.connector
import requests

from collectors import borrow
from collectors import collector_common

ENV = {"DB_PASSWORD": "pw", "TELEGRAM_BOT_TOKEN": "123:secret", "TELEGRAM_CHAT_ID": "42"}

HEADER = "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|"
LINES = [
    "GME|USD|GAMESTOP CORP-CLASS A|36285627|XXXXXXXW1099|3.7489|0.3911|>10000000|BBG000BB5BF6|",
    "BYND|USD|BEYOND MEAT INC|910444967|XXXXXXXE3071|-58.1436|62.2836|200000|BBG003CVJP50|",
    "NAFEE|USD|NO FEE CORP|123|XXXXXXXXXXXX|NA|NA|NA|BBG000000001|",
    "4OS|EUR|SOME EUR LISTING|456|DE0000000000|1.0000|2.0000|1000|BBG000000002|",
    "BRK B|USD|BERKSHIRE HATHAWAY INC-CL B|72063691|XXXXXXX07026|3.8900|0.2500|>10000000|BBG000DWG505|",
    "SPY|USD|SPDR S&P 500 ETF TRUST|756733|XXXXXXX0000|3.8437|0.2963|4500000|BBG000BDTBL9|",
    "IWM|USD|ISHARES RUSSELL 2000 ETF|9579970|XXXXXXX0000|3.0133|1.1267|1200000|BBG000CGC1X8|",
]


def ibkr_text(lines=LINES, eof=None, bof="#BOF|2026.12.21|10:10:34"):
    eof = len(lines) if eof is None else eof
    return "\n".join([bof, HEADER, *lines, f"#EOF|{eof}"]) + "\n"


class ParseFileTest(unittest.TestCase):
    def test_parses_values_and_formats(self):
        parsed = borrow.parse_file(ibkr_text())
        self.assertEqual(parsed["file_time"], datetime(2026, 12, 21, 10, 10, 34))
        self.assertEqual(parsed["bof"], "#BOF|2026.12.21|10:10:34")
        rows = parsed["rows"]
        self.assertEqual(rows["GME"], {"available": 10000000, "available_capped": 1,
                                       "fee_pct": Decimal("0.3911"),
                                       "rebate_pct": Decimal("3.7489"), "ibkr_conid": 36285627})
        self.assertEqual(rows["BYND"]["rebate_pct"], Decimal("-58.1436"))
        self.assertEqual((rows["BYND"]["available"], rows["BYND"]["available_capped"]), (200000, 0))
        self.assertEqual((rows["NAFEE"]["fee_pct"], rows["NAFEE"]["rebate_pct"],
                          rows["NAFEE"]["available"]), (None, None, None))

    def test_only_usd_rows_and_class_symbols_with_dot(self):
        rows = borrow.parse_file(ibkr_text())["rows"]
        self.assertNotIn("4OS", rows)
        self.assertIn("BRK.B", rows)
        self.assertNotIn("BRK B", rows)

    def test_first_line_of_a_symbol_wins(self):
        lines = LINES + ["GME|USD|GAMESTOP DUPLICATE|999|X|1.0|9.9|5|B|"]
        self.assertEqual(borrow.parse_file(ibkr_text(lines))["rows"]["GME"]["ibkr_conid"], 36285627)

    def test_eof_count_mismatch_is_incomplete(self):
        with self.assertRaisesRegex(borrow.IncompleteFile, "#EOF says 9"):
            borrow.parse_file(ibkr_text(eof=9))

    def test_truncated_file_is_incomplete(self):
        truncated = ibkr_text().rsplit("#EOF", 1)[0]
        with self.assertRaisesRegex(borrow.IncompleteFile, "truncated"):
            borrow.parse_file(truncated)

    def test_missing_header_is_incomplete(self):
        with self.assertRaisesRegex(borrow.IncompleteFile, "#BOF"):
            borrow.parse_file("<html>maintenance</html>\n")

    def test_bad_number_is_rejected(self):
        lines = ["BAD|USD|BAD CORP|1|X|1.0|oops|5|B|"]
        with self.assertRaises(ValueError):
            borrow.parse_file(ibkr_text(lines))


class SnapshotRowsTest(unittest.TestCase):
    def test_missing_ticker_is_stored_with_in_file_zero(self):
        parsed = borrow.parse_file(ibkr_text())
        fetched = datetime(2026, 12, 21, 15, 5, 3)
        rows = borrow.snapshot_rows(["GME", "brk.b", "AIRE"], parsed, date(2026, 12, 21), "1605",
                                   fetched)
        gme, brk, aire = rows
        self.assertEqual(gme, (date(2026, 12, 21), "GME", "1605", parsed["file_time"], 1, 10000000, 1,
                               Decimal("0.3911"), Decimal("3.7489"), 36285627, fetched))
        self.assertEqual(brk[1], "brk.b")  # stored in the ApeWisdom spelling
        self.assertEqual(brk[4], 1)
        self.assertEqual(aire, (date(2026, 12, 21), "AIRE", "1605", parsed["file_time"], 0, None, 0,
                                None, None, None, fetched))

    def test_benchmarks_are_added_once(self):
        self.assertEqual(borrow.wanted_tickers(["spy", "GME"]), ["spy", "GME", "IWM"])


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()

    def download(self, https, ftp):
        with mock.patch.object(borrow, "download_https", side_effect=https), \
                mock.patch.object(borrow, "download_ftp", side_effect=ftp), \
                contextlib.redirect_stdout(self.output):
            return borrow.download_file()

    def test_https_is_used_first(self):
        ftp = mock.Mock()
        parsed = self.download([ibkr_text().encode()], ftp)
        self.assertIn("GME", parsed["rows"])
        ftp.assert_not_called()

    def test_ftp_fallback_on_https_error(self):
        parsed = self.download(requests.ConnectionError("down"), [ibkr_text().encode()])
        self.assertIn("GME", parsed["rows"])
        self.assertIn("via HTTPS failed", self.output.getvalue())

    def test_ftp_fallback_on_truncated_https_file(self):
        truncated = ibkr_text().rsplit("#EOF", 1)[0].encode()
        parsed = self.download([truncated], [ibkr_text().encode()])
        self.assertIn("GME", parsed["rows"])

    def test_both_sources_failing_raises_last_error(self):
        with self.assertRaises(ftplib.error_perm):
            self.download(requests.ConnectionError("down"), ftplib.error_perm("530 Login incorrect"))

    def test_ftp_errors_are_retried(self):
        self.assertTrue(borrow.is_transient_download_error(ftplib.error_temp("421")))
        self.assertTrue(borrow.is_transient_download_error(borrow.IncompleteFile("short")))
        self.assertFalse(borrow.is_transient_download_error(KeyError("x")))


class FakeDb:
    """apewisdom_daily (tickers per day), borrow_snapshot with its PRIMARY KEY
    (Date, Ticker, slot) under a _ci collation, and the collector_run run log.
    watched: tickers of open hype warning checks; None = the hype warning
    tables do not exist yet (as on a system without the new schema)."""

    def __init__(self, collected=()):
        self.collected = {date.today(): list(collected)}
        self.snapshot = {}
        self.runs = []
        self.watched = None

    def connect(self, **kwargs):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.pending = {}
        self.pending_runs = []

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.db.snapshot.update(self.pending)
        self.db.runs.extend(self.pending_runs)
        self.pending, self.pending_runs = {}, []

    def rollback(self):
        self.pending, self.pending_runs = {}, []

    def close(self):
        pass


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = -1
        self.result = []

    def execute(self, sql, values):
        db = self.conn.db
        if sql.startswith("SELECT Ticker FROM apewisdom_daily"):
            self.result = [(t,) for t in db.collected.get(values[0], [])]
        elif sql.startswith("SELECT 1 FROM borrow_snapshot"):
            self.result = [(1,)] if any((day, slot) == values
                                        for (day, t, slot) in db.snapshot) else []
        elif sql.startswith("SELECT 1 FROM collector_run"):
            self.result = [(1,)] if any(r["job"] == "apewisdom" and r["collection_date"] == values[0]
                                        for r in db.runs) else []
        elif sql.startswith("SELECT DISTINCT w.Ticker FROM hype_warning"):
            if db.watched is None:
                raise mysql.connector.errors.ProgrammingError(
                    msg="Table 'apewisdom_database.hype_warning' doesn't exist", errno=1146)
            if isinstance(db.watched, Exception):
                raise db.watched
            self.result = [(t,) for t in db.watched]
        elif sql.startswith("INSERT INTO borrow_snapshot"):
            if len(values[1]) > 10:
                raise mysql.connector.errors.DataError(msg="Data too long", errno=1406)
            key = (values[0], values[1].upper(), values[2])
            if key in db.snapshot or key in self.conn.pending:
                raise mysql.connector.errors.IntegrityError(msg="Duplicate entry", errno=1062)
            self.conn.pending[key] = values
            self.rowcount = 1
        elif sql.startswith("INSERT INTO collector_run"):
            self.conn.pending_runs.append(dict(zip(collector_common.RUN_FIELDS, values)))
            self.rowcount = 1
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self):
        return self.result


@mock.patch.dict(os.environ, ENV)
@mock.patch.object(borrow, "load_dotenv", lambda: None)
class MainTest(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self.db = FakeDb(collected=["GME", "BRK.B", "AIRE", "SPY"])
        patches = [
            mock.patch.object(borrow.mysql.connector, "connect", side_effect=self.db.connect),
            mock.patch.object(borrow.requests, "post"),
            mock.patch.object(borrow, "download_https", return_value=ibkr_text().encode()),
            mock.patch.object(borrow, "download_ftp", return_value=ibkr_text().encode()),
        ]
        self.connect, self.post, self.https, self.ftp = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def run_main(self, slot="1605"):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return borrow.main(["--slot", slot], sleep=self.sleeps.append)

    def stored(self, slot="1605"):
        return {t: v for (day, t, s), v in self.db.snapshot.items() if s == slot}

    def test_stores_collected_tickers_and_benchmarks(self):
        self.assertEqual(self.run_main(), 0)
        stored = self.stored()
        self.assertEqual(set(stored), {"GME", "BRK.B", "AIRE", "SPY", "IWM"})
        self.assertEqual({t: v[4] for t, v in stored.items()},
                         {"GME": 1, "BRK.B": 1, "AIRE": 0, "SPY": 1, "IWM": 1})
        self.assertEqual(stored["GME"][3], datetime(2026, 12, 21, 10, 10, 34))
        (run,) = self.db.runs
        self.assertEqual((run["job"], run["status"], run["rows_written"]), ("borrow_1605", "ok", 5))
        self.assertEqual(run["source_timestamp"], "#BOF|2026.12.21|10:10:34")
        self.assertIn("4 of 5 in file", run["remark"])
        self.post.assert_not_called()  # Telegram only on failure
        self.ftp.assert_not_called()

    def test_open_hype_warning_checks_are_stored_from_the_same_file(self):
        # BYND left the Reddit list but its check is still open; GME is both.
        self.db.watched = ["BYND", "GME"]
        for slot in ("1605", "2145"):
            self.assertEqual(self.run_main(slot), 0)
            stored = self.stored(slot)
            self.assertEqual(set(stored), {"GME", "BRK.B", "AIRE", "SPY", "IWM", "BYND"})
            self.assertEqual((stored["BYND"][4], stored["BYND"][7]), (1, Decimal("62.2836")))
        self.assertEqual(self.https.call_count, 2)          # one download per slot
        self.assertIn("2 tickers of open hype warning checks", self.db.runs[-1]["remark"])

    def test_without_the_hype_warning_tables_it_is_a_normal_run(self):
        self.assertIsNone(self.db.watched)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(set(self.stored()), {"GME", "BRK.B", "AIRE", "SPY", "IWM"})
        self.assertEqual(self.db.runs[-1]["status"], "ok")
        self.assertNotIn("hype warning", self.db.runs[-1]["remark"])

    def test_any_error_of_the_open_check_lookup_never_stops_the_snapshot(self):
        for error in (mysql.connector.errors.OperationalError(msg="Lost connection", errno=2013),
                      mysql.connector.errors.ProgrammingError(msg="Unknown column", errno=1054),
                      RuntimeError("unexpected")):
            with self.subTest(error=type(error).__name__):
                self.db.snapshot, self.db.runs, self.sleeps[:] = {}, [], []
                self.db.watched = error
                self.assertEqual(self.run_main(), 0)
                self.assertEqual(set(self.stored()), {"GME", "BRK.B", "AIRE", "SPY", "IWM"})
                (run,) = self.db.runs
                self.assertEqual(run["status"], "ok")
                self.assertIn("open hype warning checks not read", run["remark"])
                self.assertEqual(self.sleeps, [])            # not retried, nothing waited for
                self.post.assert_not_called()

    def test_stored_slot_is_not_downloaded_again(self):
        self.assertEqual(self.run_main(), 0)
        before = dict(self.db.snapshot)
        self.https.reset_mock()
        self.assertEqual(self.run_main(), 0)
        self.https.assert_not_called()
        self.assertEqual(self.db.snapshot, before)
        self.assertEqual([r["status"] for r in self.db.runs], ["ok", "skipped"])
        self.assertIn("already stored", self.output.getvalue())

    def test_slots_are_independent(self):
        self.assertEqual(self.run_main("1605"), 0)
        self.assertEqual(self.run_main("2145"), 0)
        self.assertEqual(len(self.stored("1605")), 5)
        self.assertEqual(len(self.stored("2145")), 5)
        self.assertEqual([r["job"] for r in self.db.runs], ["borrow_1605", "borrow_2145"])

    def collector_failed(self):
        self.db.collected = {}
        self.db.runs.append({"job": "apewisdom", "collection_date": date.today(), "status": "failed"})

    def test_after_failed_collection_only_benchmarks_are_stored(self):
        self.collector_failed()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.sleeps, [])  # the collector run is over: no waiting
        self.assertEqual(set(self.stored()), {"SPY", "IWM"})
        self.assertEqual(self.db.runs[-1]["status"], "skipped")
        self.post.assert_not_called()

    def test_waits_while_the_collector_is_still_running(self):
        self.db.collected = {}

        def collector_finishes(delay):
            self.sleeps.append(delay)
            if len(self.sleeps) == 2:
                self.db.collected = {date.today(): ["GME"]}
                self.db.runs.append({"job": "apewisdom", "collection_date": date.today(), "status": "ok"})

        with contextlib.redirect_stdout(self.output):
            self.assertEqual(borrow.main(["--slot", "1605"], sleep=collector_finishes), 0)
        self.assertEqual(self.sleeps, list(borrow.COLLECTOR_WAIT_DELAYS[:2]))
        self.assertEqual(set(self.stored()), {"GME", "SPY", "IWM"})
        self.assertEqual(self.db.runs[-1]["status"], "ok")

    def test_waiting_for_the_collector_is_bounded(self):
        self.db.collected = {}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.sleeps, list(borrow.COLLECTOR_WAIT_DELAYS))
        self.assertLessEqual(sum(self.sleeps), 30 * 60)
        self.assertEqual(set(self.stored()), {"SPY", "IWM"})

    def test_slot_with_only_benchmarks_is_not_topped_up_after_a_later_collection(self):
        self.collector_failed()
        self.assertEqual(self.run_main(), 0)
        before = dict(self.db.snapshot)
        self.https.reset_mock()
        self.db.collected = {date.today(): ["GME", "SPY"]}
        self.assertEqual(self.run_main(), 0)
        self.https.assert_not_called()
        self.assertEqual(self.db.snapshot, before)
        self.assertEqual(self.db.runs[-1]["status"], "skipped")
        self.assertEqual(self.sleeps, [])
        # The later slot covers the tickers of the fallback collection.
        self.assertEqual(self.run_main("2145"), 0)
        self.assertEqual(set(self.stored("2145")), {"GME", "SPY", "IWM"})

    def test_ticker_longer_than_the_column_is_skipped(self):
        self.db.collected = {date.today(): ["GME", "ABCDEFGHIJK"]}
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(set(self.stored()), {"GME", "SPY", "IWM"})
        self.assertEqual(self.db.runs[-1]["status"], "ok")
        self.post.assert_not_called()

    def test_download_failure_is_retried_then_reported(self):
        self.https.side_effect = requests.ConnectionError("down")
        self.ftp.side_effect = ftplib.error_temp("421 Service not available")
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.sleeps, list(borrow.DOWNLOAD_RETRY_DELAYS))
        self.assertEqual(self.https.call_count, len(borrow.DOWNLOAD_RETRY_DELAYS) + 1)
        self.assertEqual(self.db.snapshot, {})
        (text,) = [c.kwargs["data"]["text"] for c in self.post.call_args_list]
        self.assertIn("Borrow snapshot 1605 failed", text)
        self.assertEqual([r["status"] for r in self.db.runs], ["failed"])

    def test_incomplete_file_is_retried(self):
        self.https.return_value = ibkr_text(eof=99).encode()
        self.ftp.side_effect = [ibkr_text(eof=99).encode(), ibkr_text().encode()]
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.sleeps, [borrow.DOWNLOAD_RETRY_DELAYS[0]])
        self.assertEqual(len(self.stored()), 5)

    def test_row_stored_meanwhile_leaves_data_untouched(self):
        real_execute = FakeCursor.execute
        other = (date.today(), "GME", "1605")

        def other_run_commits_first(cursor, sql, values):
            if sql.startswith("INSERT INTO borrow_snapshot") and other not in self.db.snapshot:
                self.db.snapshot[other] = "other run"
            real_execute(cursor, sql, values)

        with mock.patch.object(FakeCursor, "execute", other_run_commits_first):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db.snapshot, {other: "other run"})
        self.assertEqual(self.db.runs[-1]["status"], "skipped")
        self.post.assert_not_called()

    def test_unknown_slot_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            borrow.main(["--slot", "1200"])


if __name__ == "__main__":
    unittest.main()
