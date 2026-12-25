"""Tests for backup.py: rotation selection, verification and failure handling.

No database or network: mysqldump and Telegram are mocked.
Run with: python3 -m unittest tests.test_backup
"""

import gzip
import http.client
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import backup

TODAY = date(2026, 12, 20)


def legacy(day):
    return f"apewisdom_database_{day.isoformat()}.sql"


def gz(day):
    return f"apewisdom_database_{day.isoformat()}.sql.gz"


def days_back(start, count):
    return [start - timedelta(days=i) for i in range(count)]


def deleted_dates(names):
    return {backup.backup_date(n) for n in backup.select_deletions(names, TODAY)}


DUMP = b"-- MariaDB dump\nCREATE TABLE t (x int);\n" + b"INSERT INTO t VALUES (1);\n" * 2000 + \
    b"-- Dump completed on 2026-12-20  3:00:01\n"


class SelectDeletionsTest(unittest.TestCase):
    def test_first_run_thins_legacy_pile(self):
        # ~380 legacy daily dumps up to yesterday, plus today's new compressed backup.
        names = [legacy(d) for d in days_back(TODAY - timedelta(days=1), 380)] + [gz(TODAY)]
        doomed = set(backup.select_deletions(names, TODAY))
        kept = set(names) - doomed

        newest_14 = {gz(TODAY)} | {legacy(d) for d in days_back(TODAY - timedelta(days=1), 13)}
        month_ends = {legacy(date(2026, m + 1, 1) - timedelta(days=1)) for m in range(1, 12)}
        self.assertEqual(kept, newest_14 | month_ends)
        # December 2025 is the 13th month back: none of it survives.
        self.assertFalse(any("2025-12" in n for n in kept))
        self.assertEqual(len(kept), 14 + 11)

    def test_fewer_than_fourteen_backups_deletes_nothing(self):
        names = [gz(d) for d in days_back(TODAY, 10)]
        self.assertEqual(backup.select_deletions(names, TODAY), [])

    def test_only_own_naming_pattern_is_ever_deleted(self):
        foreign = [
            "apewisdom_database.sql",
            "backup_apewisdom.sh",
            "apewisdom_database_2020-01-01.sql.bak",
            "apewisdom_database_2020-01-01.sql.gz.partial",
            ".apewisdom_database_2020-01-01.sql.gz.partial",
            "other_database_2020-01-01.sql.gz",
            "apewisdom_database_2020-13-45.sql",
            "notes.txt",
        ]
        old = [legacy(d) for d in days_back(date(2020, 6, 30), 60)]
        doomed = backup.select_deletions(foreign + old, TODAY)
        self.assertEqual(set(doomed), set(old[14:]))
        self.assertTrue(set(foreign).isdisjoint(doomed))

    def test_newest_fourteen_are_kept_even_when_old(self):
        # The daily rule counts backups, not calendar days: a long outage keeps the last 14.
        names = [gz(d) for d in days_back(date(2024, 3, 31), 30)]
        doomed = set(backup.select_deletions(names, TODAY))
        self.assertEqual(set(names) - doomed, set(names[:14]))

    def test_one_backup_per_month_for_twelve_months(self):
        # Two backups a month for 18 months, then the newest 14 days.
        monthly = []
        for back in range(1, 19):
            index = backup.month_index(TODAY) - back
            year, month = divmod(index, 12)
            monthly += [gz(date(year, month + 1, 5)), gz(date(year, month + 1, 20))]
        recent = [gz(d) for d in days_back(TODAY, 14)]
        kept = set(monthly + recent) - set(backup.select_deletions(monthly + recent, TODAY))
        expected_monthly = set()
        for back in range(1, 12):  # 11 previous months; December is covered by today
            index = backup.month_index(TODAY) - back
            year, month = divmod(index, 12)
            expected_monthly.add(gz(date(year, month + 1, 20)))
        self.assertEqual(kept, set(recent) | expected_monthly)

    def test_month_gap_is_skipped_not_backfilled(self):
        names = [gz(d) for d in days_back(TODAY, 14)] + [gz(date(2026, 9, 1)), gz(date(2025, 6, 1))]
        self.assertEqual(deleted_dates(names), {date(2025, 6, 1)})

    def test_legacy_and_gz_of_same_day_count_as_one_backup(self):
        days = days_back(TODAY, 16)
        names = [gz(d) for d in days] + [legacy(d) for d in days]
        doomed = backup.select_deletions(names, TODAY)
        # 14 newest dates kept (both formats); the two older dates fall in
        # December, whose monthly slot is already today's backup.
        self.assertEqual(deleted_dates(names), set(days[14:]))
        self.assertEqual(len(doomed), 4)


class VerifyBackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "b.sql.gz"

    def tearDown(self):
        self.tmp.cleanup()

    def test_complete_dump_passes(self):
        self.path.write_bytes(gzip.compress(DUMP))
        backup.verify_backup(self.path, min_bytes=100)

    def test_missing_trailer_fails(self):
        self.path.write_bytes(gzip.compress(DUMP.rsplit(b"-- Dump", 1)[0]))
        with self.assertRaisesRegex(backup.BackupError, "incomplete"):
            backup.verify_backup(self.path, min_bytes=100)

    def test_truncated_gzip_fails(self):
        self.path.write_bytes(gzip.compress(DUMP)[:-20])
        with self.assertRaisesRegex(backup.BackupError, "gzip"):
            backup.verify_backup(self.path, min_bytes=100)

    def test_too_small_fails(self):
        self.path.write_bytes(gzip.compress(DUMP))
        with self.assertRaisesRegex(backup.BackupError, "bytes"):
            backup.verify_backup(self.path, min_bytes=10 ** 6)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old = [legacy(d) for d in days_back(TODAY - timedelta(days=1), 60)]
        for name in self.old + ["apewisdom_database.sql"]:
            (self.dir / name).write_bytes(b"old")
        self.config = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}

    def tearDown(self):
        self.tmp.cleanup()

    def files(self):
        return {p.name for p in self.dir.iterdir()}

    @staticmethod
    def fake_dump(target):
        with gzip.open(target, "wb") as out:
            out.write(DUMP)

    def test_failed_dump_deletes_nothing(self):
        before = self.files()
        with mock.patch.object(backup, "dump_database", side_effect=backup.BackupError("boom")), \
                mock.patch.object(backup, "send_document") as send:
            with self.assertRaises(backup.BackupError):
                backup.run(self.dir, self.config, TODAY, dry_run=False, min_bytes=100)
        self.assertEqual(self.files(), before)
        send.assert_not_called()

    def test_failed_verification_deletes_nothing_and_leaves_no_partial(self):
        before = self.files()

        def bad_dump(target):
            with gzip.open(target, "wb") as out:
                out.write(b"-- MariaDB dump\nCREATE TABLE t (x int);\n" * 100)

        with mock.patch.object(backup, "dump_database", side_effect=bad_dump), \
                mock.patch.object(backup, "send_document") as send:
            with self.assertRaises(backup.BackupError):
                backup.run(self.dir, self.config, TODAY, dry_run=False, min_bytes=100)
        self.assertEqual(self.files(), before)
        send.assert_not_called()

    def test_success_sends_and_rotates(self):
        with mock.patch.object(backup, "dump_database", side_effect=self.fake_dump), \
                mock.patch.object(backup, "send_document") as send:
            backup.run(self.dir, self.config, TODAY, dry_run=False, min_bytes=100)
        send.assert_called_once()
        self.assertEqual(send.call_args[0][1], self.dir / gz(TODAY))
        expected = {gz(TODAY), "apewisdom_database.sql"} | set(self.old[:13]) | {
            legacy(date(2026, 11, 30)), legacy(date(2026, 10, 31))}
        self.assertEqual(self.files(), expected)

    def test_upload_failure_still_rotates_and_raises(self):
        with mock.patch.object(backup, "dump_database", side_effect=self.fake_dump), \
                mock.patch.object(backup, "send_document", side_effect=backup.BackupError("telegram down")):
            with self.assertRaisesRegex(backup.BackupError, "telegram down"):
                backup.run(self.dir, self.config, TODAY, dry_run=False, min_bytes=100)
        self.assertIn(gz(TODAY), self.files())
        self.assertEqual(len(self.files()), 14 + 2 + 1)

    def run_with_size_limits(self, warn, limit, send_message=None):
        with mock.patch.object(backup, "dump_database", side_effect=self.fake_dump), \
                mock.patch.object(backup, "send_document") as send, \
                mock.patch.object(backup, "send_message", side_effect=send_message) as notify, \
                mock.patch.object(backup, "WARN_BYTES", warn), \
                mock.patch.object(backup, "LIMIT_BYTES", limit), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            try:
                backup.run(self.dir, self.config, TODAY, dry_run=False, min_bytes=100)
                error = None
            except backup.BackupError as exc:
                error = exc
        return send, notify, error

    def test_size_below_warning_uploads_without_warning(self):
        send, notify, error = self.run_with_size_limits(warn=10 ** 6, limit=10 ** 7)
        self.assertIsNone(error)
        send.assert_called_once()
        notify.assert_not_called()

    def test_size_above_warning_warns_and_still_uploads(self):
        send, notify, error = self.run_with_size_limits(warn=10, limit=10 ** 7)
        self.assertIsNone(error)
        send.assert_called_once()
        notify.assert_called_once()
        self.assertIn("split", notify.call_args[0][1])

    def test_failed_size_warning_does_not_fail_the_run(self):
        send, notify, error = self.run_with_size_limits(
            warn=10, limit=10 ** 7, send_message=backup.BackupError("telegram down"))
        self.assertIsNone(error)
        send.assert_called_once()

    def test_size_above_limit_skips_upload_keeps_local_copy_and_fails(self):
        send, notify, error = self.run_with_size_limits(warn=10, limit=20)
        send.assert_not_called()
        notify.assert_not_called()  # main() reports the failure once
        self.assertIsNotNone(error)
        self.assertIn("upload limit", str(error))
        self.assertIn("split", str(error))
        self.assertIn(gz(TODAY), self.files())
        self.assertEqual(len(self.files()), 14 + 2 + 1)  # rotation still ran

    def test_dry_run_changes_nothing(self):
        before = self.files()
        with mock.patch.object(backup, "dump_database") as dump, \
                mock.patch.object(backup, "send_document") as send:
            backup.run(self.dir, self.config, TODAY, dry_run=True)
        dump.assert_not_called()
        send.assert_not_called()
        self.assertEqual(self.files(), before)

    def test_main_notifies_and_exits_nonzero_on_failure(self):
        env = self.dir / "env"
        env.write_text('TELEGRAM_BOT_TOKEN="t"\nTELEGRAM_CHAT_ID=1\n')
        with mock.patch.object(backup, "dump_database", side_effect=backup.BackupError("access denied")), \
                mock.patch.object(backup, "send_message") as notify, \
                mock.patch.dict("os.environ", {}, clear=True):
            code = backup.main(["--backup-dir", str(self.dir), "--env-file", str(env)])
        self.assertEqual(code, 1)
        notify.assert_called_once()
        self.assertEqual(notify.call_args[0][0]["TELEGRAM_CHAT_ID"], "1")
        self.assertIn("access denied", notify.call_args[0][1])


class EnvFileTest(unittest.TestCase):
    def test_parses_quotes_comments_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text('# comment\nDB_PASSWORD="p\\"w"\nexport TELEGRAM_CHAT_ID=\'42\'\n\nJUNK\n')
            self.assertEqual(backup.load_env_file(env), {"DB_PASSWORD": 'p"w', "TELEGRAM_CHAT_ID": "42"})

    def test_missing_file_is_empty(self):
        self.assertEqual(backup.load_env_file(Path("/nonexistent/.env")), {})


class DumpDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def fake_mysqldump(self, script):
        exe = self.bin / "mysqldump"
        exe.write_text("#!/bin/sh\n" + script)
        exe.chmod(0o755)

    def dump(self):
        target = self.dir / "out.sql.gz"
        with mock.patch.dict("os.environ", {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}):
            backup.dump_database(target)
        return gzip.decompress(target.read_bytes())

    def test_runs_plain_mysqldump_like_cron_and_gzips_output(self):
        self.fake_mysqldump('echo "ARGS:$*"\necho "-- Dump completed"\n')
        self.assertEqual(self.dump(),
                         b"ARGS:--single-transaction --quick apewisdom_database\n-- Dump completed\n")

    def test_nonzero_exit_reports_last_stderr_line(self):
        self.fake_mysqldump('echo "Got error: 1045: Access denied" >&2\nexit 2\n')
        with self.assertRaisesRegex(backup.BackupError, "exited with 2: Got error: 1045: Access denied"):
            self.dump()


class TelegramPostTest(unittest.TestCase):
    def test_truncated_response_becomes_backup_error(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b'{"ok"', 100)
        with mock.patch("urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(backup.BackupError, "Telegram sendDocument failed"):
                backup.telegram_post("t", "sendDocument", b"", "text/plain")

    def test_backup_file_is_silent_and_failure_notice_makes_a_sound(self):
        # The daily backup must not ring, so that the hype warning (same bot) stands out;
        # a failure notice keeps its sound.
        config = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "apewisdom_database_2026-12-20.sql.gz"
            path.write_bytes(b"x")
            with mock.patch.object(backup, "telegram_post") as post:
                backup.send_document(config, path, "caption")
                backup.send_message(config, "FAILED")
        (doc_method, doc_body), (msg_method, msg_body) = [
            (c.args[1], c.args[2]) for c in post.call_args_list]
        self.assertEqual(doc_method, "sendDocument")
        self.assertIn(b'name="disable_notification"\r\n\r\ntrue', doc_body)
        self.assertEqual(msg_method, "sendMessage")
        self.assertNotIn(b"disable_notification", msg_body)


if __name__ == "__main__":
    unittest.main()
