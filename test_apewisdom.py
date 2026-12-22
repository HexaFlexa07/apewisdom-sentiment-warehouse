"""Tests for the paging, retry, notification and no-overwrite insert logic of ApeWisdom.py.

Network and database are mocked; run with: python -m unittest
"""

import contextlib
import io
import os
import unittest
from datetime import date
from unittest import mock

import mysql.connector
import requests

import ApeWisdom
import sammel_common

TOKEN = "123:secret-token"
ENV = {"DB_PASSWORD": "pw", "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "42"}


def api_result(ticker, rank, mentions=10):
    return {"rank": rank, "ticker": ticker, "name": f"{ticker} Inc.", "mentions": mentions,
            "upvotes": 5, "rank_24h_ago": rank + 1, "mentions_24h_ago": mentions - 1}


def api_response(results, count=None, pages=1):
    resp = mock.Mock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"count": len(results) if count is None else count,
                              "pages": pages, "results": results}
    return resp


class FakeTable:
    """daten_sammlung with its PRIMARY KEY (Date, Ticker) under a _ci collation,
    plus the sammel_lauf run log (one dict per run)."""

    def __init__(self):
        self.rows = {}
        self.runs = []

    def connect(self, **kwargs):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, table):
        self.table = table
        self.pending = {}
        self.pending_runs = []
        self.commits = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.table.rows.update(self.pending)
        self.table.runs.extend(self.pending_runs)
        self.pending = {}
        self.pending_runs = []
        self.commits += 1

    def rollback(self):
        self.pending = {}
        self.pending_runs = []

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = -1
        self.result = []

    def execute(self, sql, values):
        if sql.startswith("INSERT INTO sammel_lauf"):
            self.conn.pending_runs.append(dict(zip(sammel_common.RUN_FIELDS, values)))
            self.rowcount = 1
            return
        visible = {**self.conn.table.rows, **self.conn.pending}
        if sql.startswith("SELECT"):
            self.result = [(1,)] if any(day == values[0] for day, _ in visible) else []
            return
        if len(values[2]) > 10 or (values[3] is not None and len(values[3]) > 100):
            raise mysql.connector.errors.DataError(msg="Data too long", errno=1406)
        key = (values[0], values[2].casefold())
        if key in visible:
            raise mysql.connector.errors.IntegrityError(msg="Duplicate entry", errno=1062)
        self.conn.pending[key] = values
        self.rowcount = 1

    def fetchall(self):
        return self.result


@mock.patch.dict(os.environ, ENV)
@mock.patch.object(ApeWisdom, "load_dotenv", lambda: None)
class MainTest(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self.table = FakeTable()
        patches = [
            mock.patch.object(ApeWisdom.mysql.connector, "connect", side_effect=self.table.connect),
            mock.patch.object(ApeWisdom.requests, "post"),
            mock.patch.object(ApeWisdom.requests, "get"),
        ]
        self.connect, self.post, self.get = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def run_main(self):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            return ApeWisdom.main(sleep=self.sleeps.append)

    def telegram_texts(self):
        return [c.kwargs["data"]["text"] for c in self.post.call_args_list]

    def test_fetch_retries_through_dns_outage_then_succeeds(self):
        self.get.side_effect = [
            requests.ConnectionError("Temporary failure in name resolution"),
            requests.Timeout("read timed out"),
            api_response([api_result("AAPL", 1), api_result("MSFT", 2)]),
        ]
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.sleeps, list(ApeWisdom.FETCH_RETRY_DELAYS[:2]))
        self.assertEqual(len(self.table.rows), 2)
        for c in self.get.call_args_list:
            self.assertEqual(c.kwargs["timeout"], ApeWisdom.HTTP_TIMEOUT)
        self.assertEqual(len(self.telegram_texts()), 1)
        self.assertIn("2 Datensätze", self.telegram_texts()[0])

    def test_exhausted_fetch_retries_notify_and_exit_nonzero(self):
        self.get.side_effect = requests.ConnectionError(
            "Max retries exceeded (Caused by <urllib3.connection.HTTPSConnection object>)")
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.get.call_count, len(ApeWisdom.FETCH_RETRY_DELAYS) + 1)
        self.assertEqual(self.sleeps, list(ApeWisdom.FETCH_RETRY_DELAYS))
        self.assertTrue(10 * 60 <= sum(self.sleeps) <= 30 * 60)
        # Without page 1 no further page is requested.
        self.assertTrue(all(c.args[0].endswith("/page/1") for c in self.get.call_args_list))
        # The startup check, then the failed run is logged to sammel_lauf.
        self.assertEqual(self.connect.call_count, 2)
        self.assertEqual([r["status"] for r in self.table.runs], ["fehler"])
        self.assertEqual(self.table.rows, {})
        (text,) = self.telegram_texts()
        self.assertIn("fehlgeschlagen", text)
        self.assertIn("ConnectionError", text)
        # The reason is HTML-escaped, since the message is sent with parse_mode HTML.
        self.assertIn("&lt;urllib3", text)
        self.assertNotIn("<urllib3", text)

    def test_empty_api_response_is_retried(self):
        self.get.side_effect = [api_response([]), api_response([api_result("AAPL", 1)])]
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.table.rows), 1)

    def test_db_not_reachable_at_startup_is_retried(self):
        # The C extension reports a refused connection as a plain DatabaseError.
        refused = mysql.connector.errors.DatabaseError(msg="Can't connect", errno=2003)
        self.connect.side_effect = [refused, refused, self.table.connect(), self.table.connect()]
        self.get.return_value = api_response([api_result("AAPL", 1)])
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.sleeps, list(ApeWisdom.DB_RETRY_DELAYS[:2]))
        self.assertEqual(len(self.table.rows), 1)

    def test_db_access_denied_is_not_retried(self):
        self.connect.side_effect = mysql.connector.errors.ProgrammingError(
            msg="Access denied", errno=1045)
        self.get.return_value = api_response([api_result("AAPL", 1)])
        self.assertEqual(self.run_main(), 1)
        # One check attempt, then one best-effort attempt to log the failed run.
        self.assertEqual(self.connect.call_count, 2)
        self.get.assert_not_called()
        self.assertIn("Access denied", self.telegram_texts()[0])

    def test_second_run_same_day_keeps_data_and_skips_api(self):
        self.get.return_value = api_response([api_result("AAPL", 1, mentions=10),
                                              api_result("MSFT", 2)])
        self.assertEqual(self.run_main(), 0)
        stored = dict(self.table.rows)
        self.get.reset_mock()
        self.post.reset_mock()
        self.assertEqual(self.run_main(), 0)
        self.get.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.table.rows, stored)
        self.assertIn("already stored", self.output.getvalue())
        self.assertEqual([r["status"] for r in self.table.runs], ["ok", "uebersprungen"])

    def test_rerun_after_failed_run_fetches(self):
        self.get.side_effect = requests.ConnectionError("down")
        self.assertEqual(self.run_main(), 1)
        self.get.side_effect = None
        self.get.return_value = api_response([api_result("AAPL", 1)])
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.table.rows), 1)

    def test_data_stored_meantime_is_left_untouched(self):
        # Another run stores today's data while this one is fetching.
        stored = (date.today(), 1, "AAPL", "Apple", 10, 5, 2, 9)

        def fetch_while_other_run_writes(*args, **kwargs):
            self.table.rows[(stored[0], "aapl")] = stored
            return api_response([api_result("AAPL", 1, mentions=99), api_result("TSLA", 2)])

        self.get.side_effect = fetch_while_other_run_writes
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.table.rows, {(stored[0], "aapl"): stored})
        self.post.assert_not_called()

    def test_data_stored_during_insert_is_left_untouched(self):
        # Another run commits today's data after this run's check in the write
        # transaction, but before its insert reaches the same key.
        stored = (date.today(), 1, "AAPL", "Apple", 10, 5, 2, 9)
        self.get.return_value = api_response([api_result("TSLA", 1),
                                              api_result("aapl", 2, mentions=99)])
        real_execute = FakeCursor.execute

        def other_run_commits_first(cursor, sql, values):
            if sql.startswith("INSERT") and not self.table.rows:
                self.table.rows[(stored[0], "aapl")] = stored
            real_execute(cursor, sql, values)

        with mock.patch.object(FakeCursor, "execute", other_run_commits_first):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.table.rows, {(stored[0], "aapl"): stored})
        self.post.assert_not_called()
        self.assertIn("stored by another run meanwhile", self.output.getvalue())

    def test_duplicate_key_without_stored_day_fails_run(self):
        self.get.return_value = api_response([api_result("AAPL", 1), api_result("MSFT", 2)])
        real_execute = FakeCursor.execute

        def collide_on_second_row(cursor, sql, values):
            if sql.startswith("INSERT") and values[2] == "MSFT":
                raise mysql.connector.errors.IntegrityError(msg="Duplicate entry", errno=1062)
            real_execute(cursor, sql, values)

        with mock.patch.object(FakeCursor, "execute", collide_on_second_row):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.table.rows, {})
        self.assertIn("Duplicate entry", self.telegram_texts()[0])

    def test_duplicate_ticker_in_one_response_writes_one_row(self):
        self.get.return_value = api_response([api_result("AAPL", 1, mentions=50),
                                              api_result("aapl", 7, mentions=3)])
        self.assertEqual(self.run_main(), 0)
        (row,) = self.table.rows.values()
        self.assertEqual((row[1], row[2], row[4]), (1, "AAPL", 50))
        self.assertIn("1 Datensätze", self.telegram_texts()[0])

    def test_insert_error_rolls_back_whole_batch(self):
        conn = FakeConnection(self.table)
        self.connect.side_effect = None
        self.connect.return_value = conn
        self.get.return_value = api_response([api_result("AAPL", 1), api_result("MSFT", 2)])
        real_execute = FakeCursor.execute

        def fail_on_second_row(cursor, sql, values):
            if sql.startswith("INSERT") and values[2] == "MSFT":
                raise mysql.connector.errors.DataError(msg="Data too long", errno=1406)
            real_execute(cursor, sql, values)

        with mock.patch.object(FakeCursor, "execute", fail_on_second_row):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.table.rows, {})
        # The only commit is the separate log entry of the failed run.
        self.assertEqual(conn.commits, 1)
        self.assertEqual([r["status"] for r in self.table.runs], ["fehler"])
        self.assertTrue(conn.closed)
        self.assertIn("Data too long", self.telegram_texts()[0])

    def test_telegram_failure_does_not_mask_outcome(self):
        self.post.side_effect = requests.ConnectionError(
            f"Max retries exceeded with url: /bot{TOKEN}/sendMessage")
        self.get.return_value = api_response([api_result("AAPL", 1)])
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.table.rows), 1)
        self.table.rows.clear()
        self.get.side_effect = requests.ConnectionError("down")
        self.assertEqual(self.run_main(), 1)
        # requests error messages contain the bot token; it must not be logged.
        self.assertNotIn(TOKEN, self.output.getvalue())

    def test_missing_telegram_config_does_not_fail_run(self):
        self.get.return_value = api_response([api_result("AAPL", 1)])
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            self.assertEqual(self.run_main(), 0)
        self.post.assert_not_called()

    def serve_pages(self, pages, count, total_pages):
        """Answer requests.get per page number. pages[n] is a list of outcomes
        (a results list or an exception), used in turn; the last one repeats."""
        def get(url, **kwargs):
            n = int(url.rsplit("/", 1)[1])
            outcomes = pages.get(n, [[]])
            outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
            if isinstance(outcome, Exception):
                raise outcome
            return api_response(outcome, count, total_pages)
        self.get.side_effect = get

    def requested_pages(self):
        return [int(c.args[0].rsplit("/", 1)[1]) for c in self.get.call_args_list]

    def test_all_pages_are_stored_and_run_logged(self):
        self.serve_pages({1: [[api_result("AAPL", 1), api_result("MSFT", 2)]],
                          2: [[api_result("TSLA", 3), api_result("GME", 4)]],
                          3: [[api_result("AMC", 5)]]}, count=5, total_pages=3)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.requested_pages(), [1, 2, 3])
        self.assertEqual(self.sleeps, [ApeWisdom.PAGE_PAUSE] * 2)
        self.assertEqual(sorted(row[1] for row in self.table.rows.values()), [1, 2, 3, 4, 5])
        for c in self.get.call_args_list:
            self.assertEqual(c.kwargs["timeout"], ApeWisdom.HTTP_TIMEOUT)
            self.assertEqual(c.kwargs["headers"]["User-Agent"], sammel_common.USER_AGENT)
        (run,) = self.table.runs
        self.assertEqual((run["job"], run["datum"], run["status"]), ("apewisdom", date.today(), "ok"))
        self.assertEqual((run["api_count"], run["api_pages"], run["seiten_ok"], run["zeilen"]),
                         (5, 3, 3, 5))
        self.assertIsNone(run["bemerkung"])
        self.assertLessEqual(run["start_utc"], run["ende_utc"])
        (text,) = self.telegram_texts()
        self.assertIn("Update durchgeführt: 5 Datensätze", text)
        self.assertIn("3/3 Seiten, count 5", text)

    def test_empty_following_page_ends_the_crawl(self):
        # The list shrank during the crawl: page 2 is empty, page 3 is not requested.
        self.serve_pages({1: [[api_result("AAPL", 1)]], 2: [[]]}, count=201, total_pages=3)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.requested_pages(), [1, 2])
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["seiten_ok"], run["zeilen"]), ("ok", 1, 1))
        self.assertIn("Seite 2 leer", run["bemerkung"])
        self.assertIn("count 201, gespeichert 1", run["bemerkung"])

    def test_failed_later_page_stores_the_rest_marks_partial_and_warns(self):
        self.serve_pages({1: [[api_result("AAPL", 1)]],
                          2: [requests.ConnectionError("reset")],
                          3: [[api_result("AMC", 201)]]}, count=201, total_pages=3)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.requested_pages(),
                         [1] + [2] * (len(ApeWisdom.PAGE_RETRY_DELAYS) + 1) + [3])
        self.assertEqual(self.sleeps, [ApeWisdom.PAGE_PAUSE, *ApeWisdom.PAGE_RETRY_DELAYS,
                                       ApeWisdom.PAGE_PAUSE])
        self.assertEqual(sorted(row[2] for row in self.table.rows.values()), ["AAPL", "AMC"])
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["seiten_ok"], run["api_pages"], run["zeilen"]),
                         ("teilweise", 2, 3, 2))
        self.assertIn("Seiten fehlen: 2", run["bemerkung"])
        (text,) = self.telegram_texts()
        self.assertIn("unvollständig", text)
        self.assertIn("Seiten fehlen: 2", text)
        self.assertIn("2/3 Seiten, count 201", text)

    def test_later_page_recovers_within_its_retry(self):
        self.serve_pages({1: [[api_result("AAPL", 1)]],
                          2: [requests.Timeout("slow"), [api_result("AMC", 101)]]},
                         count=2, total_pages=2)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.sleeps, [ApeWisdom.PAGE_PAUSE, ApeWisdom.PAGE_RETRY_DELAYS[0]])
        self.assertEqual(self.table.runs[0]["status"], "ok")
        self.assertEqual(len(self.table.rows), 2)

    def test_garbled_later_page_counts_as_missing(self):
        incomplete = {"rank": 101, "ticker": "AMC"}
        self.serve_pages({1: [[api_result("AAPL", 1)]], 2: [[incomplete]]},
                         count=2, total_pages=2)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.table.rows), 1)
        self.assertEqual(self.table.runs[0]["status"], "teilweise")

    def test_duplicate_across_page_boundary_keeps_first(self):
        # Ranks shifted between two requests: MSFT appears on both pages.
        self.serve_pages({1: [[api_result("AAPL", 1), api_result("MSFT", 2, mentions=50)]],
                          2: [[api_result("MSFT", 3, mentions=40), api_result("TSLA", 4)]]},
                         count=4, total_pages=2)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.table.rows), 3)
        msft = self.table.rows[(date.today(), "msft")]
        self.assertEqual((msft[1], msft[4]), (2, 50))
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["zeilen"]), ("ok", 3))
        self.assertIn("count 4, gespeichert 3", run["bemerkung"])

    def test_missing_page_count_stores_page_one_as_partial(self):
        resp = mock.Mock()
        resp.json.return_value = {"results": [api_result("AAPL", 1)]}
        self.get.return_value = resp
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.requested_pages(), [1])
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["api_pages"], run["api_count"]),
                         ("teilweise", None, None))
        self.assertIn("1/? Seiten, count ?", self.telegram_texts()[0])

    def test_page_count_is_capped(self):
        self.serve_pages({n: [[api_result(f"T{n}", n)]] for n in range(1, 6)},
                         count=10 ** 6, total_pages=10 ** 4)
        with mock.patch.object(ApeWisdom, "MAX_PAGES", 3):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.requested_pages(), [1, 2, 3])
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["seiten_ok"]), ("teilweise", 3))
        self.assertIn("nur 3 abgerufen", run["bemerkung"])

    def test_long_name_is_truncated_and_stored(self):
        long_name = {**api_result("LONG", 2), "name": "N" * 150}
        self.serve_pages({1: [[api_result("AAPL", 1)]], 2: [[long_name]]},
                         count=2, total_pages=2)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.table.rows[(date.today(), "long")][3], "N" * 100)
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["zeilen"]), ("ok", 2))
        self.assertIn("Update durchgeführt: 2 Datensätze", self.telegram_texts()[0])

    def test_invalid_ticker_is_dropped_and_reported(self):
        self.serve_pages({1: [[api_result("AAPL", 1), api_result("", 2)]],
                          2: [[api_result("ABCDEFGHIJK", 101), {**api_result("X", 102), "ticker": 7},
                               api_result("TSLA", 103)]]},
                         count=5, total_pages=2)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(sorted(row[2] for row in self.table.rows.values()), ["AAPL", "TSLA"])
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["zeilen"]), ("teilweise", 2))
        self.assertIn("3 ungültige Zeilen verworfen", run["bemerkung"])
        self.assertIn("'ABCDEFGHIJK'", run["bemerkung"])
        (text,) = self.telegram_texts()
        self.assertIn("unvollständig: 2 Datensätze", text)
        self.assertIn("ABCDEFGHIJK", text)

    def test_invalid_numeric_field_is_dropped(self):
        self.serve_pages({1: [[api_result("AAPL", 1),
                               {**api_result("BOOL", 2), "mentions": True},
                               {**api_result("HUGE", 3), "upvotes": 2 ** 31},
                               {**api_result("NORANK", 4), "rank_24h_ago": None},
                               {**api_result("TEXT", 5), "rank": "n/a"},
                               {**api_result("NEW", 6), "mentions_24h_ago": None},
                               {**api_result("STR", 7), "mentions": "42"}]]},
                         count=7, total_pages=1)
        self.assertEqual(self.run_main(), 0)
        rows = {row[2]: row for row in self.table.rows.values()}
        self.assertEqual(set(rows), {"AAPL", "NEW"})
        self.assertIsNone(rows["NEW"][7])
        (run,) = self.table.runs
        self.assertEqual(run["status"], "teilweise")
        self.assertIn("5 ungültige Zeilen verworfen", run["bemerkung"])
        self.assertIn("'STR'", run["bemerkung"])
        self.assertIn("BOOL", self.telegram_texts()[0])

    def test_unexpected_validation_error_drops_only_that_row(self):
        class Exploding(str):
            def __len__(self):
                raise RuntimeError("boom")

        self.serve_pages({1: [[api_result("AAPL", 1)]],
                          2: [[api_result(Exploding("ODD"), 101), api_result("TSLA", 102)]]},
                         count=3, total_pages=2)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(sorted(row[2] for row in self.table.rows.values()), ["AAPL", "TSLA"])
        (run,) = self.table.runs
        self.assertEqual((run["status"], run["zeilen"]), ("teilweise", 2))
        self.assertIn("1 ungültige Zeilen verworfen: 'ODD'", run["bemerkung"])
        (text,) = self.telegram_texts()
        self.assertIn("unvollständig: 2 Datensätze", text)
        self.assertIn("ODD", text)

    def test_no_valid_result_fails_the_run(self):
        self.get.return_value = api_response([api_result("ABCDEFGHIJK", 1)])
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.table.rows, {})
        self.assertEqual([r["status"] for r in self.table.runs], ["fehler"])
        self.assertIn("no valid results", self.telegram_texts()[0])

    def test_missing_run_log_table_does_not_cost_the_day(self):
        self.get.return_value = api_response([api_result("AAPL", 1)])
        real_execute = FakeCursor.execute

        def no_run_table(cursor, sql, values):
            if sql.startswith("INSERT INTO sammel_lauf"):
                raise mysql.connector.errors.ProgrammingError(
                    msg="Table 'apewisdom_database.sammel_lauf' doesn't exist", errno=1146)
            real_execute(cursor, sql, values)

        with mock.patch.object(FakeCursor, "execute", no_run_table):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.table.rows), 1)
        (text,) = self.telegram_texts()
        self.assertIn("1 Datensätze", text)
        self.assertIn("sammel_lauf", text)

    def test_other_run_log_error_fails_the_run(self):
        self.get.return_value = api_response([api_result("AAPL", 1)])
        real_execute = FakeCursor.execute

        def bad_run_row(cursor, sql, values):
            if sql.startswith("INSERT INTO sammel_lauf"):
                raise mysql.connector.errors.DataError(msg="Data truncated", errno=1265)
            real_execute(cursor, sql, values)

        with mock.patch.object(FakeCursor, "execute", bad_run_row):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.table.rows, {})
        self.assertIn("fehlgeschlagen", self.telegram_texts()[0])


class ConnectDbTest(unittest.TestCase):
    @mock.patch.object(ApeWisdom.mysql.connector, "connect")
    def test_db_user_defaults_to_root_and_can_be_set(self, connect):
        with mock.patch.dict(os.environ, {"DB_PASSWORD": "pw"}, clear=True):
            ApeWisdom.connect_db()
        self.assertEqual(connect.call_args.kwargs["user"], "root")
        with mock.patch.dict(os.environ, {"DB_PASSWORD": "pw", "DB_USER": "apewisdom"},
                             clear=True):
            ApeWisdom.connect_db()
        self.assertEqual(connect.call_args.kwargs["user"], "apewisdom")
        self.assertEqual(connect.call_args.kwargs["database"], "apewisdom_database")


class RetryTest(unittest.TestCase):
    def test_non_transient_error_is_raised_immediately(self):
        func = mock.Mock(side_effect=KeyError("rank"))
        sleeps = []
        with self.assertRaises(KeyError):
            ApeWisdom.retry(func, (1, 2), ApeWisdom.is_transient_fetch_error, "t", sleeps.append)
        self.assertEqual(func.call_count, 1)
        self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main()
