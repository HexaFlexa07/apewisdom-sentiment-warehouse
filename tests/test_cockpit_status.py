"""Tests for cockpit_status.py: expected and missing runs, highlighting and
the backup card.

No database: runs are given as dicts like the collector_run rows.
Run with: python3 -m unittest tests.test_cockpit_status
"""

import unittest
from datetime import date, datetime, time, timedelta, timezone

from cockpit import cockpit_status as status

BERLIN = status.BERLIN
EXPECT = {e.job: e for e in status.EXPECTATIONS}


def berlin(*args):
    return datetime(*args, tzinfo=BERLIN)


def run(job, start_berlin, state="ok", rows_written=10, run_id=1, collection_date=None):
    start = start_berlin.astimezone(timezone.utc).replace(tzinfo=None)
    return {"id": run_id, "job": job, "collection_date": collection_date or start_berlin.date(),
            "start_utc": start, "end_utc": start + timedelta(minutes=5), "status": state,
            "api_count": None, "api_pages": None, "pages_ok": None, "rows_written": rows_written,
            "source_timestamp": None, "remark": None}


class DueStartTest(unittest.TestCase):
    def test_before_the_grace_has_passed_yesterdays_run_is_due(self):
        e = EXPECT["apewisdom"]
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 16, 30)), berlin(2026, 12, 22, 18, 0))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 16, 45)), berlin(2026, 12, 23, 16, 0))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 19, 0)), berlin(2026, 12, 23, 18, 0))

    def test_shares_gets_until_seven(self):
        e = EXPECT["shares"]
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 6, 59)), berlin(2026, 12, 22, 2, 40))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 7, 0)), berlin(2026, 12, 23, 2, 40))

    def test_aware_utc_now_is_converted(self):
        e = EXPECT["borrow_2145"]
        now = datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc)  # 23:00 Berlin
        self.assertEqual(status.due_start(e, now), berlin(2026, 12, 23, 21, 45))


class JobStateTest(unittest.TestCase):
    def test_last_nights_run_present_is_ok(self):
        e = EXPECT["finra"]
        card = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20))], berlin(2026, 12, 23, 9, 0))
        self.assertFalse(card["missing"])
        self.assertEqual(card["level"], status.OK)
        self.assertIsNone(card["hint"])
        self.assertEqual(card["latest"]["rows_written"], 10)
        self.assertEqual(card["latest"]["start"], "2026-12-23T02:20:00+01:00")

    def test_missing_run_is_an_error(self):
        e = EXPECT["prices"]
        runs = [run("prices", berlin(2026, 12, 22, 2, 30))]
        card = status.job_state(e, runs, berlin(2026, 12, 23, 9, 0))
        self.assertTrue(card["missing"])
        self.assertEqual(card["level"], status.ERROR)
        self.assertEqual(card["hint"], "run of 2026-12-23 02:30 missing")

    def test_job_that_never_ran_is_missing(self):
        card = status.job_state(EXPECT["borrow_1605"], [], berlin(2026, 12, 23, 18, 0))
        self.assertTrue(card["missing"])
        self.assertIsNone(card["latest"])

    def test_running_job_is_not_missing(self):
        e = EXPECT["shares"]
        card = status.job_state(e, [], berlin(2026, 12, 23, 8, 0), running=True)
        self.assertFalse(card["missing"])
        self.assertEqual(card["hint"], "running now")

    def test_partial_and_failed_runs_are_highlighted(self):
        now = berlin(2026, 12, 23, 9, 0)
        e = EXPECT["finra"]
        partial = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20), "partial")], now)
        failed = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20), "failed")], now)
        skipped = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20), "skipped")], now)
        self.assertEqual((partial["level"], failed["level"], skipped["level"]),
                         (status.WARN, status.ERROR, status.INFO))
        self.assertFalse(failed["missing"])

    def test_manual_run_after_the_scheduled_time_counts(self):
        e = EXPECT["apewisdom"]
        runs = [run("apewisdom", berlin(2026, 12, 23, 19, 30))]
        self.assertFalse(status.job_state(e, runs, berlin(2026, 12, 23, 20, 0))["missing"])

    def test_hype_warning_after_both_collections(self):
        e = EXPECT["hype_warning"]
        self.assertEqual(e.times, (time(16, 15), time(18, 15)))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 17, 20)),
                         berlin(2026, 12, 23, 16, 15))
        self.assertEqual(e.cockpit_job, "hype_warning")

    def test_the_four_pm_run_does_not_cover_the_six_pm_run(self):
        e = EXPECT["apewisdom"]
        runs = [run("apewisdom", berlin(2026, 12, 23, 16, 0))]
        self.assertFalse(status.job_state(e, runs, berlin(2026, 12, 23, 18, 30))["missing"])
        self.assertTrue(status.job_state(e, runs, berlin(2026, 12, 23, 18, 50))["missing"])

    def test_daylight_saving_change_night(self):
        # 2027-03-28: 02:00 CET jumps to 03:00 CEST; cron starts the 02:30 job at 03:00 CEST.
        e = EXPECT["prices"]
        runs = [run("prices", berlin(2027, 3, 28, 3, 0))]
        self.assertFalse(status.job_state(e, runs, berlin(2027, 3, 28, 9, 0))["missing"])

    def test_cards_for_all_jobs(self):
        now = berlin(2026, 12, 23, 9, 0)
        cards = status.jobs_status({"edgar": [run("edgar", berlin(2026, 12, 20, 2, 31))]}, now,
                                   running_buttons={"market_data"})
        by_job = {c["job"]: c for c in cards}
        self.assertEqual(set(by_job), {"finra", "prices", "shares", "apewisdom", "borrow_1605",
                                       "hype_warning", "borrow_2145", "edgar"})
        # EDGAR has no fixed rhythm: never missing
        self.assertFalse(by_job["edgar"]["missing"])
        self.assertTrue(by_job["prices"]["running"])
        self.assertFalse(by_job["prices"]["missing"])
        self.assertTrue(by_job["finra"]["missing"])


class RunsByJobTest(unittest.TestCase):
    def test_recent_runs_plus_older_latest_newest_first(self):
        a = run("apewisdom", berlin(2026, 12, 22, 16, 0), run_id=10)
        b = run("apewisdom", berlin(2026, 12, 22, 18, 0), "skipped", run_id=11)
        old = run("shares", berlin(2026, 12, 1, 2, 40), run_id=3)
        grouped = status.runs_by_job([b, a], [b, old])
        self.assertEqual([r["id"] for r in grouped["apewisdom"]], [11, 10])
        self.assertEqual([r["id"] for r in grouped["shares"]], [3])


class RunViewTest(unittest.TestCase):
    def test_times_in_berlin_duration_and_pages(self):
        r = run("apewisdom", berlin(2026, 12, 22, 16, 0), "partial", rows_written=500)
        r.update(pages_ok=5, api_pages=6)
        view = status.run_view(r)
        self.assertEqual(view["start"], "2026-12-22T16:00:00+01:00")
        self.assertEqual(view["duration_s"], 300)
        self.assertEqual(view["pages"], "5/6")
        self.assertEqual(view["status_text"], "partial")
        self.assertEqual(view["level"], status.WARN)
        self.assertIsNone(status.run_view(None))


class BackupTest(unittest.TestCase):
    NOW = berlin(2026, 12, 23, 10, 0)

    def test_last_nights_backup_present(self):
        files = [("apewisdom_database_2026-12-22.sql.gz", 2_000_000),
                 ("apewisdom_database_2026-12-23.sql.gz", 2_100_000), ("notes.txt", 5)]
        card = status.backup_state(files, self.NOW)
        self.assertEqual((card["file"], card["size"], card["level"], card["missing"]),
                         ("apewisdom_database_2026-12-23.sql.gz", 2_100_000, status.OK, False))

    def test_missing_backup(self):
        card = status.backup_state([("apewisdom_database_2026-12-22.sql.gz", 1)], self.NOW)
        self.assertTrue(card["missing"])
        self.assertEqual(card["level"], status.ERROR)
        self.assertEqual(card["hint"], "backup of 2026-12-23 missing")
        self.assertTrue(status.backup_state([], self.NOW)["missing"])

    def test_before_half_past_three_yesterdays_backup_is_enough(self):
        files = [("apewisdom_database_2026-12-22.sql.gz", 1)]
        self.assertFalse(status.backup_state(files, berlin(2026, 12, 23, 3, 20))["missing"])
        self.assertTrue(status.backup_state(files, berlin(2026, 12, 23, 3, 31))["missing"])

    def test_running_backup_is_not_missing(self):
        card = status.backup_state([], self.NOW, running=True)
        self.assertFalse(card["missing"])
        self.assertEqual(card["hint"], "running now")

    def test_size_warnings_follow_the_telegram_limit(self):
        name = "apewisdom_database_2026-12-23.sql.gz"
        self.assertEqual(status.backup_state([(name, 36_000_000)], self.NOW)["level"], status.WARN)
        self.assertEqual(status.backup_state([(name, 51_000_000)], self.NOW)["level"], status.ERROR)

    def test_legacy_uncompressed_backups_count(self):
        card = status.backup_state([("apewisdom_database_2026-12-23.sql", 9)], self.NOW)
        self.assertEqual(card["date"], date(2026, 12, 23).isoformat())


class SystemTest(unittest.TestCase):
    def test_missing_sensors_give_none(self):
        self.assertIsNone(status.cpu_temperature("/nonexistent/temp"))
        self.assertIsNone(status.uptime_seconds("/nonexistent/uptime"))

    def test_levels(self):
        self.assertEqual(status.level(65.0, 70, 80), status.OK)
        self.assertEqual(status.level(72.0, 70, 80), status.WARN)
        self.assertEqual(status.level(81.0, 70, 80), status.ERROR)
        self.assertEqual(status.level(None, 70, 80), status.INFO)


if __name__ == "__main__":
    unittest.main()
