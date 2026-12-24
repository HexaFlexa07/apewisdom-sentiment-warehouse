"""Tests for cockpit_jobs.py: the job allowlist, cron-like start and the
refusal to start a job that is already running.

No real job is started: Popen and the process table are replaced.
Run with: python3 -m unittest tests.test_cockpit_jobs
"""

import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from cockpit import cockpit_jobs as jobs

PROJECT = Path("/home/<user>/project")


def paths(run_dir):
    return jobs.Paths(project_dir=PROJECT, venv_python=PROJECT / "venv/bin/python3",
                      system_python=Path("/usr/bin/python3"), run_dir=Path(run_dir),
                      work_dir=PROJECT)


class FakeProcess:
    def __init__(self, pid=4242, code=0):
        self.pid = pid
        self.code = code

    def wait(self):
        return self.code


class AllowlistTest(unittest.TestCase):
    def test_exactly_the_scheduled_jobs_with_their_fixed_arguments(self):
        self.assertEqual(
            {job.id: (job.script, job.args, job.interpreter) for job in jobs.JOBS},
            {"apewisdom": ("collectors/ApeWisdom.py", (), "venv"),
             "borrow_1605": ("collectors/borrow.py", ("--slot", "1605"), "venv"),
             "borrow_2145": ("collectors/borrow.py", ("--slot", "2145"), "venv"),
             "finra": ("collectors/finra.py", (), "venv"),
             "market_data": ("collectors/market_data.py", (), "venv"),
             "shares": ("collectors/shares.py", (), "venv"),
             "backup": ("backup.py", (), "system")})

    def test_every_job_script_exists_in_the_project(self):
        root = Path(jobs.__file__).resolve().parent.parent
        for job in jobs.JOBS:
            with self.subTest(job=job.id):
                self.assertTrue((root / job.script).is_file(), job.script)

    def test_no_backfill_buttons(self):
        self.assertFalse([j for j in jobs.JOBS if "backfill" in j.script])

    def test_unknown_job_is_refused(self):
        for job_id in ("backfill_prices", "../backup", "backup.py", "", "apewisdom --date x"):
            with self.subTest(job_id=job_id), self.assertRaises(jobs.UnknownJob):
                jobs.get_job(job_id)

    def test_commands_match_the_crontab(self):
        p = paths("/tmp/x")
        self.assertEqual(jobs.command(jobs.get_job("apewisdom"), p),
                         ["/home/<user>/project/venv/bin/python3", "-m", "collectors.ApeWisdom"])
        self.assertEqual(jobs.command(jobs.get_job("borrow_2145"), p),
                         ["/home/<user>/project/venv/bin/python3", "-m", "collectors.borrow",
                          "--slot", "2145"])
        self.assertEqual(jobs.command(jobs.get_job("backup"), p),
                         ["/usr/bin/python3", "-m", "backup"])

    def test_jobs_run_in_the_project_root(self):
        self.assertEqual(jobs.Paths.default().work_dir, jobs.PROJECT_DIR)
        self.assertTrue((jobs.PROJECT_DIR / "collectors").is_dir())

    def test_cron_environment_drops_the_apps_settings(self):
        env = jobs.cron_environment({"HOME": "/home/<user>", "USER": "<user>", "PATH": "/opt/x:/usr/bin",
                                     "RO_DB_PASSWORD": "secret", "LANG": "de_DE.UTF-8"})
        self.assertEqual(env, {"HOME": "/home/<user>", "LOGNAME": "<user>", "PATH": "/usr/bin:/bin",
                               "SHELL": "/bin/sh", "PYTHONUNBUFFERED": "1",
                               "LANG": "de_DE.UTF-8"})


class MatchTest(unittest.TestCase):
    def test_cron_app_and_terminal_starts_are_recognised(self):
        apewisdom = jobs.get_job("apewisdom")
        for argv in (["/home/<user>/project/venv/bin/python3", "-m", "collectors.ApeWisdom"],
                     ["python3", "-u", "-m", "collectors.ApeWisdom"],
                     ["python3", "-mcollectors.ApeWisdom"],
                     ["/home/<user>/project/venv/bin/python3",
                      "/home/<user>/project/collectors/ApeWisdom.py"],
                     ["python3", "ApeWisdom.py"],
                     ["/usr/bin/python3", "-u", "./ApeWisdom.py"],
                     ["/Library/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/"
                      "Contents/MacOS/Python", "/x/ApeWisdom.py"]):
            with self.subTest(argv=argv):
                self.assertTrue(jobs.matches(apewisdom, argv))

    def test_other_processes_do_not_count(self):
        apewisdom = jobs.get_job("apewisdom")
        for argv in (["/bin/sh", "-c", "/home/<user>/project/venv/bin/python3 ApeWisdom.py >> cron.log"],
                     ["nano", "ApeWisdom.py"],
                     ["tail", "-f", "cron.log"],
                     ["python3", "borrow.py", "--slot", "1605"],
                     ["python3", "-m", "collectors.borrow", "--slot", "1605"],
                     ["python3", "-m", "ApeWisdom"],
                     ["python3", "-m", "uvicorn", "cockpit.cockpit:app"],
                     ["python3", "-m"],
                     ["python3"]):
            with self.subTest(argv=argv):
                self.assertFalse(jobs.matches(apewisdom, argv))

    def test_borrow_slots_are_separate_jobs(self):
        slot_1605, slot_2145 = jobs.get_job("borrow_1605"), jobs.get_job("borrow_2145")
        argv = ["/home/<user>/project/venv/bin/python3", "-m", "collectors.borrow", "--slot", "1605"]
        self.assertTrue(jobs.matches(slot_1605, argv))
        self.assertFalse(jobs.matches(slot_2145, argv))
        self.assertTrue(jobs.matches(slot_2145, ["python3", "-m", "collectors.borrow", "--slot=2145"]))
        self.assertTrue(jobs.matches(slot_2145, ["python3", "borrow.py", "--slot=2145"]))

    def test_running_pids_ignores_the_app_itself(self):
        backup = jobs.get_job("backup")
        processes = [(1, ["/sbin/init"]), (77, ["/usr/bin/python3", "-m", "backup"]),
                     (78, ["/usr/bin/python3", "/p/backup.py", "--dry-run"])]
        self.assertEqual(jobs.running_pids(backup, processes), [77, 78])
        with mock.patch("os.getpid", return_value=77):
            self.assertEqual(jobs.running_pids(backup, processes), [78])


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.processes = []
        self.popen = mock.Mock(return_value=FakeProcess())
        self.runner = jobs.Runner(paths(self.tmp.name), processes=lambda: self.processes,
                                  popen=self.popen, env={"PATH": "/usr/bin:/bin"})
        # Runs before the temporary directory is removed (cleanups run last-in first-out).
        self.addCleanup(lambda: [w.join() for w in self.runner.waiters])

    def test_start_runs_the_job_like_cron(self):
        meta = self.runner.start("borrow_1605")
        args, kwargs = self.popen.call_args
        self.assertEqual(args[0], ["/home/<user>/project/venv/bin/python3",
                                   "-m", "collectors.borrow", "--slot", "1605"])
        self.assertEqual(kwargs["cwd"], "/home/<user>/project")
        self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin"})
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("shell", kwargs)
        self.assertEqual(meta["job"], "borrow_1605")
        self.assertTrue(jobs.RUN_ID_RE.match(meta["id"]))

    def test_job_started_by_cron_is_not_started_again(self):
        self.processes = [(555, ["/home/<user>/project/venv/bin/python3",
                                 "-m", "collectors.ApeWisdom"])]
        with self.assertRaises(jobs.AlreadyRunning) as ctx:
            self.runner.start("apewisdom")
        self.assertIn("555", str(ctx.exception))
        self.popen.assert_not_called()

    def test_other_slot_may_run_meanwhile(self):
        self.processes = [(556, ["python3", "-m", "collectors.borrow", "--slot", "2145"])]
        self.runner.start("borrow_1605")
        self.popen.assert_called_once()

    def test_unknown_job_never_reaches_popen(self):
        with self.assertRaises(jobs.UnknownJob):
            self.runner.start("backfill_mcap")
        self.popen.assert_not_called()

    def test_output_and_outcome_are_read_back(self):
        meta = self.runner.start("backup")
        run_dir = Path(self.tmp.name)
        (run_dir / f"{meta['id']}.log").write_bytes("line 1\ncafé\n".encode())
        for waiter in self.runner.waiters:  # it records the exit code
            waiter.join()
        first = self.runner.read(meta["id"], 0)
        self.assertEqual(first["state"], "finished")
        self.assertEqual(first["exitcode"], 0)
        self.assertEqual(first["output"], "line 1\ncafé\n")
        rest = self.runner.read(meta["id"], first["offset"])
        self.assertEqual(rest["output"], "")

    def test_reads_do_not_split_utf8_characters(self):
        meta = self.runner.start("backup")
        (Path(self.tmp.name) / f"{meta['id']}.log").write_bytes("aé".encode())
        part = self.runner.read(meta["id"], 0, limit=2)
        self.assertEqual((part["output"], part["offset"]), ("a", 1))
        self.assertEqual(self.runner.read(meta["id"], 1)["output"], "é")

    def test_run_ids_cannot_escape_the_run_directory(self):
        for run_id in ("../../etc/passwd", "x", "20261223-132326-backup-zzzzzz"):
            with self.subTest(run_id=run_id), self.assertRaises(jobs.JobError):
                self.runner.read(run_id)

    def test_run_without_exit_code_is_running_while_its_process_lives(self):
        meta = {"id": "x", "job": "backup", "pid": 900, "exitcode": None}

        def state(meta, processes):
            return self.runner.with_state(meta, processes)["state"]

        self.assertEqual(state(meta, [(900, ["/usr/bin/python3", "-m", "backup"])]), "running")
        self.assertEqual(state(meta, [(900, ["/usr/bin/vim"])]), "unknown")
        self.assertEqual(state({**meta, "exitcode": 1}, []), "finished")

    def test_run_is_not_unknown_while_its_exit_code_is_being_recorded(self):
        exited = threading.Event()
        self.addCleanup(exited.set)

        class SlowProcess(FakeProcess):
            def wait(self):
                exited.wait()
                return self.code

        self.popen.return_value = SlowProcess()
        meta = self.runner.start("backup")
        self.assertEqual(self.runner.read(meta["id"])["state"], "running")
        exited.set()
        for waiter in self.runner.waiters:
            waiter.join()
        done = self.runner.read(meta["id"])
        self.assertEqual((done["state"], done["exitcode"]), ("finished", 0))

    def test_stale_metadata_is_reread_once_the_process_is_gone(self):
        meta = self.runner.start("backup")
        for waiter in self.runner.waiters:
            waiter.join()
        stale = {**meta, "exitcode": None}
        settled = self.runner.with_state(stale, [])
        self.assertEqual((settled["state"], settled["exitcode"]), ("finished", 0))

    def test_old_runs_are_pruned(self):
        run_dir = Path(self.tmp.name)
        for i in range(5):
            (run_dir / f"2026122{i}-000000-backup-abcdef.json").write_text("{}")
            (run_dir / f"2026122{i}-000000-backup-abcdef.log").write_text("")
        self.runner.prune(keep=2)
        self.assertEqual(sorted(p.name for p in run_dir.glob("*.json")),
                         ["20261223-000000-backup-abcdef.json", "20261224-000000-backup-abcdef.json"])
        self.assertEqual(len(list(run_dir.glob("*.log"))), 2)


if __name__ == "__main__":
    unittest.main()
