"""Tests for the retry, notification and no-overwrite insert logic of ApeWisdom.py.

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

TOKEN = "123:secret-token"
ENV = {"DB_PASSWORD": "pw", "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "42"}


def api_result(ticker, rank, mentions=10):
    return {"rank": rank, "ticker": ticker, "name": f"{ticker} Inc.", "mentions": mentions,
            "upvotes": 5, "rank_24h_ago": rank + 1, "mentions_24h_ago": mentions - 1}


def api_response(results):
    resp = mock.Mock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"results": results}
    return resp


class FakeTable:
    """daten_sammlung with its PRIMARY KEY (Date, Ticker) under a _ci collation."""

    def __init__(self):
        self.rows = {}

    def connect(self, **kwargs):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, table):
        self.table = table
        self.pending = {}
        self.commits = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.table.rows.update(self.pending)
        self.pending = {}
        self.commits += 1

    def rollback(self):
        self.pending = {}

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = -1
        self.result = []

    def execute(self, sql, values):
        visible = {**self.conn.table.rows, **self.conn.pending}
        if sql.startswith("SELECT"):
            self.result = [(1,)] if any(day == values[0] for day, _ in visible) else []
            return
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
        self.assertEqual(self.connect.call_count, 1)  # only the startup check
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
        self.assertEqual(self.connect.call_count, 1)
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
        self.assertEqual(conn.commits, 0)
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
