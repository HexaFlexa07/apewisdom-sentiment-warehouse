"""Tests for cockpit_status.py: expected and missing runs, highlighting and
the backup card.

No database: runs are given as dicts like the sammel_lauf rows.
Run with: python3 -m unittest test_cockpit_status
"""

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cockpit_status as status  # noqa: E402

BERLIN = status.BERLIN
EXPECT = {e.job: e for e in status.EXPECTATIONS}


def berlin(*args):
    return datetime(*args, tzinfo=BERLIN)


def run(job, start_berlin, state="ok", zeilen=10, run_id=1, datum=None):
    start = start_berlin.astimezone(timezone.utc).replace(tzinfo=None)
    return {"id": run_id, "job": job, "datum": datum or start_berlin.date(), "start_utc": start,
            "ende_utc": start + timedelta(minutes=5), "status": state, "api_count": None,
            "api_pages": None, "seiten_ok": None, "zeilen": zeilen, "quelle_stand": None,
            "bemerkung": None}


class DueStartTest(unittest.TestCase):
    def test_before_the_grace_has_passed_yesterdays_run_is_due(self):
        e = EXPECT["apewisdom"]
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 16, 30)), berlin(2026, 12, 22, 18, 0))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 16, 45)), berlin(2026, 12, 23, 16, 0))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 19, 0)), berlin(2026, 12, 23, 18, 0))

    def test_aktien_gets_until_seven(self):
        e = EXPECT["aktien"]
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 6, 59)), berlin(2026, 12, 22, 2, 40))
        self.assertEqual(status.due_start(e, berlin(2026, 12, 23, 7, 0)), berlin(2026, 12, 23, 2, 40))

    def test_aware_utc_now_is_converted(self):
        e = EXPECT["leihe_2145"]
        now = datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc)  # 23:00 Berlin
        self.assertEqual(status.due_start(e, now), berlin(2026, 12, 23, 21, 45))


class JobStateTest(unittest.TestCase):
    def test_last_nights_run_present_is_ok(self):
        e = EXPECT["finra"]
        card = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20))], berlin(2026, 12, 23, 9, 0))
        self.assertFalse(card["fehlt"])
        self.assertEqual(card["stufe"], status.OK)
        self.assertIsNone(card["hinweis"])
        self.assertEqual(card["letzter"]["zeilen"], 10)
        self.assertEqual(card["letzter"]["start"], "2026-12-23T02:20:00+01:00")

    def test_missing_run_is_an_error(self):
        e = EXPECT["kurse"]
        runs = [run("kurse", berlin(2026, 12, 22, 2, 30))]
        card = status.job_state(e, runs, berlin(2026, 12, 23, 9, 0))
        self.assertTrue(card["fehlt"])
        self.assertEqual(card["stufe"], status.ERROR)
        self.assertEqual(card["hinweis"], "Lauf von 23.12. 02:30 fehlt")

    def test_job_that_never_ran_is_missing(self):
        card = status.job_state(EXPECT["leihe_1605"], [], berlin(2026, 12, 23, 18, 0))
        self.assertTrue(card["fehlt"])
        self.assertIsNone(card["letzter"])

    def test_running_job_is_not_missing(self):
        e = EXPECT["aktien"]
        card = status.job_state(e, [], berlin(2026, 12, 23, 8, 0), running=True)
        self.assertFalse(card["fehlt"])
        self.assertEqual(card["hinweis"], "läuft gerade")

    def test_partial_and_failed_runs_are_highlighted(self):
        now = berlin(2026, 12, 23, 9, 0)
        e = EXPECT["finra"]
        partial = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20), "teilweise")], now)
        failed = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20), "fehler")], now)
        skipped = status.job_state(e, [run("finra", berlin(2026, 12, 23, 2, 20), "uebersprungen")], now)
        self.assertEqual((partial["stufe"], failed["stufe"], skipped["stufe"]),
                         (status.WARN, status.ERROR, status.INFO))
        self.assertFalse(failed["fehlt"])

    def test_manual_run_after_the_scheduled_time_counts(self):
        e = EXPECT["apewisdom"]
        runs = [run("apewisdom", berlin(2026, 12, 23, 19, 30))]
        self.assertFalse(status.job_state(e, runs, berlin(2026, 12, 23, 20, 0))["fehlt"])

    def test_the_four_pm_run_does_not_cover_the_six_pm_run(self):
        e = EXPECT["apewisdom"]
        runs = [run("apewisdom", berlin(2026, 12, 23, 16, 0))]
        self.assertFalse(status.job_state(e, runs, berlin(2026, 12, 23, 18, 30))["fehlt"])
        self.assertTrue(status.job_state(e, runs, berlin(2026, 12, 23, 18, 50))["fehlt"])

    def test_daylight_saving_change_night(self):
        # 2027-03-28: 02:00 CET jumps to 03:00 CEST; cron starts the 02:30 job at 03:00 CEST.
        e = EXPECT["kurse"]
        runs = [run("kurse", berlin(2027, 3, 28, 3, 0))]
        self.assertFalse(status.job_state(e, runs, berlin(2027, 3, 28, 9, 0))["fehlt"])

    def test_cards_for_all_jobs(self):
        now = berlin(2026, 12, 23, 9, 0)
        cards = status.jobs_status({"edgar": [run("edgar", berlin(2026, 12, 20, 2, 31))]}, now,
                                   running_buttons={"marktdaten"})
        by_job = {c["job"]: c for c in cards}
        self.assertEqual(set(by_job), {"finra", "kurse", "aktien", "apewisdom", "leihe_1605",
                                       "leihe_2145", "edgar"})
        # EDGAR has no fixed rhythm: never missing
        self.assertFalse(by_job["edgar"]["fehlt"])
        self.assertTrue(by_job["kurse"]["laeuft"])
        self.assertFalse(by_job["kurse"]["fehlt"])
        self.assertTrue(by_job["finra"]["fehlt"])


class RunsByJobTest(unittest.TestCase):
    def test_recent_runs_plus_older_latest_newest_first(self):
        a = run("apewisdom", berlin(2026, 12, 22, 16, 0), run_id=10)
        b = run("apewisdom", berlin(2026, 12, 22, 18, 0), "uebersprungen", run_id=11)
        old = run("aktien", berlin(2026, 12, 1, 2, 40), run_id=3)
        grouped = status.runs_by_job([b, a], [b, old])
        self.assertEqual([r["id"] for r in grouped["apewisdom"]], [11, 10])
        self.assertEqual([r["id"] for r in grouped["aktien"]], [3])


class RunViewTest(unittest.TestCase):
    def test_times_in_berlin_duration_and_pages(self):
        r = run("apewisdom", berlin(2026, 12, 22, 16, 0), "teilweise", zeilen=500)
        r.update(seiten_ok=5, api_pages=6)
        view = status.run_view(r)
        self.assertEqual(view["start"], "2026-12-22T16:00:00+01:00")
        self.assertEqual(view["dauer_s"], 300)
        self.assertEqual(view["seiten"], "5/6")
        self.assertEqual(view["status_text"], "teilweise")
        self.assertEqual(view["stufe"], status.WARN)
        self.assertIsNone(status.run_view(None))


class BackupTest(unittest.TestCase):
    NOW = berlin(2026, 12, 23, 10, 0)

    def test_last_nights_backup_present(self):
        files = [("apewisdom_database_2026-12-22.sql.gz", 2_000_000),
                 ("apewisdom_database_2026-12-23.sql.gz", 2_100_000), ("notes.txt", 5)]
        card = status.backup_state(files, self.NOW)
        self.assertEqual((card["datei"], card["groesse"], card["stufe"], card["fehlt"]),
                         ("apewisdom_database_2026-12-23.sql.gz", 2_100_000, status.OK, False))

    def test_missing_backup(self):
        card = status.backup_state([("apewisdom_database_2026-12-22.sql.gz", 1)], self.NOW)
        self.assertTrue(card["fehlt"])
        self.assertEqual(card["stufe"], status.ERROR)
        self.assertEqual(card["hinweis"], "Backup vom 23.12. fehlt")
        self.assertTrue(status.backup_state([], self.NOW)["fehlt"])

    def test_before_half_past_three_yesterdays_backup_is_enough(self):
        files = [("apewisdom_database_2026-12-22.sql.gz", 1)]
        self.assertFalse(status.backup_state(files, berlin(2026, 12, 23, 3, 20))["fehlt"])
        self.assertTrue(status.backup_state(files, berlin(2026, 12, 23, 3, 31))["fehlt"])

    def test_running_backup_is_not_missing(self):
        card = status.backup_state([], self.NOW, running=True)
        self.assertFalse(card["fehlt"])
        self.assertEqual(card["hinweis"], "läuft gerade")

    def test_size_warnings_follow_the_telegram_limit(self):
        name = "apewisdom_database_2026-12-23.sql.gz"
        self.assertEqual(status.backup_state([(name, 36_000_000)], self.NOW)["stufe"], status.WARN)
        self.assertEqual(status.backup_state([(name, 51_000_000)], self.NOW)["stufe"], status.ERROR)

    def test_legacy_uncompressed_backups_count(self):
        card = status.backup_state([("apewisdom_database_2026-12-23.sql", 9)], self.NOW)
        self.assertEqual(card["datum"], date(2026, 12, 23).isoformat())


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
