"""Job buttons of the Pi-Cockpit (cockpit.py): a fixed allowlist, started
like cron starts them.

Only the jobs in JOBS can be started, each with its fixed arguments; a request
carries nothing but the job's id. A job runs exactly like its crontab line
(docs/setup.md): the same interpreter (the venv's python3 for the collectors,
/usr/bin/python3 for backup.py), the script started as a module
(`python3 -m collectors.borrow --slot 1605`), the project root as working
directory and cron's minimal environment. Its output goes to a file in the run
directory, which the app reads while the job runs.

A job is not started while it is already running, also when cron (or a
terminal) started it: the process table is checked for the same script (as a
module or by its file name) with the same fixed arguments (running_pids).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent  # the project root (cockpit/ is one level down)

KEEP_RUNS = 50
RUN_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9_]+-[0-9a-f]{6}$")


@dataclass(frozen=True)
class Job:
    id: str
    label: str
    script: str  # path from the project root, e.g. "collectors/borrow.py"
    args: tuple = ()
    interpreter: str = "venv"  # "venv" (venv/bin/python3) or "system" (/usr/bin/python3)
    schedule: str = ""
    description: str = ""
    # collector_run.job values the script writes (for the status page)
    log_jobs: tuple = ()

    @property
    def module(self):
        """The module name the job is started as: collectors/borrow.py -> collectors.borrow."""
        return self.script[:-len(".py")].replace("/", ".")


JOBS = (
    Job("apewisdom", "Collect ApeWisdom", "collectors/ApeWisdom.py",
        schedule="daily 16:00 and 18:00",
        description="Reddit mentions of all tickers from apewisdom.io. If the day is "
                    "stored already, nothing is fetched.",
        log_jobs=("apewisdom",)),
    Job("borrow_1605", "Borrow data (slot 16:05)", "collectors/borrow.py", ("--slot", "1605"),
        schedule="daily 16:05",
        description="IBKR borrow fee and shares available, slot 1605. A slot that is "
                    "stored already is not added to.",
        log_jobs=("borrow_1605",)),
    Job("borrow_2145", "Borrow data (slot 21:45)", "collectors/borrow.py", ("--slot", "2145"),
        schedule="daily 21:45",
        description="IBKR borrow fee and shares available, slot 2145.",
        log_jobs=("borrow_2145",)),
    Job("hype_warning", "Hype warning", "collectors/hype_warning.py",
        schedule="daily 16:15 and 18:15",
        description="Telegram warning about Reddit-hyped nano and micro caps, and its "
                    "monthly check. A list that is sent already is not sent again.",
        log_jobs=("hype_warning",)),
    Job("finra", "FINRA short data", "collectors/finra.py",
        schedule="daily 02:20",
        description="Short volume of the last US trading day and new short interest figures.",
        log_jobs=("finra",)),
    Job("market_data", "Prices & EDGAR", "collectors/market_data.py",
        schedule="daily 02:30",
        description="Day prices, splits and dividends (Massive) and share counts from "
                    "SEC EDGAR filings.",
        log_jobs=("prices", "edgar")),
    Job("shares", "Share counts (rotation)", "collectors/shares.py",
        schedule="daily 02:40",
        description="Share count and market cap from Massive, in the rotation. "
                    "Can run for up to 4 hours.",
        log_jobs=("shares",)),
    Job("backup", "Backup now", "backup.py", interpreter="system",
        schedule="daily 03:00",
        description="Back up the database, verify it, send it to Telegram and rotate old "
                    "backups.",
        log_jobs=()),
)
JOBS_BY_ID = {job.id: job for job in JOBS}


class JobError(Exception):
    """A job cannot be started; the message is shown as is."""


class UnknownJob(JobError):
    pass


class AlreadyRunning(JobError):
    pass


def get_job(job_id):
    try:
        return JOBS_BY_ID[job_id]
    except KeyError:
        raise UnknownJob(f"Unknown job '{job_id}'.") from None


# --------------------------------------------------------------------------
# How cron runs a job
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Paths:
    venv_python: Path
    system_python: Path
    run_dir: Path
    work_dir: Path

    @classmethod
    def default(cls):
        return cls(
            venv_python=PROJECT_DIR / "venv/bin/python3",
            system_python=Path("/usr/bin/python3"),
            run_dir=PROJECT_DIR / "cockpit_runs",
            work_dir=PROJECT_DIR,
        )


def command(job, paths):
    """The argv of the job, as in its crontab line; it runs with the project
    root as working directory, where `-m` finds the module."""
    python = paths.venv_python if job.interpreter == "venv" else paths.system_python
    return [str(python), "-m", job.module, *job.args]


def cron_environment(base=None):
    """Cron's minimal environment (Debian cron sets HOME, LOGNAME, PATH and
    SHELL), plus unbuffered Python output so the app sees lines as they come.
    The app's own settings (e.g. RO_DB_*) are not passed on; every script
    reads .env itself."""
    base = os.environ if base is None else base
    env = {
        "HOME": base.get("HOME") or str(Path.home()),
        "LOGNAME": base.get("LOGNAME") or base.get("USER") or "",
        "PATH": "/usr/bin:/bin",
        "SHELL": "/bin/sh",
        "PYTHONUNBUFFERED": "1",
    }
    for key in ("LANG", "LC_ALL", "TZ"):
        if base.get(key):
            env[key] = base[key]
    return env


# --------------------------------------------------------------------------
# Is it running?
# --------------------------------------------------------------------------

def normalize_args(args):
    """'--slot=1605' -> '--slot', '1605'."""
    out = []
    for arg in args:
        if arg.startswith("--") and "=" in arg:
            out.extend(arg.split("=", 1))
        else:
            out.append(arg)
    return out


def contains_sequence(items, sequence):
    n = len(sequence)
    if n == 0:
        return True
    return any(items[i:i + n] == list(sequence) for i in range(len(items) - n + 1))


def matches(job, argv):
    """True if argv is a Python process running the job's script with the
    job's fixed arguments (by whatever interpreter and path: cron, the app or
    a terminal), started as a module (`-m collectors.borrow`) or by its file
    name (`.../borrow.py`)."""
    # Case-insensitive: macOS framework builds show up as .../MacOS/Python.
    if len(argv) < 2 or not os.path.basename(argv[0]).lower().startswith("python"):
        return False
    script_name = os.path.basename(job.script)
    for i, arg in enumerate(argv[1:], start=1):
        if arg == "-m" and i + 1 < len(argv):
            return argv[i + 1] == job.module and contains_sequence(
                normalize_args(argv[i + 2:]), job.args)
        if os.path.basename(arg) == script_name:
            return contains_sequence(normalize_args(argv[i + 1:]), job.args)
    return False


def list_processes():
    """[(pid, argv)] of all processes. Linux: /proc; elsewhere `ps` (the
    arguments are then split at spaces, good enough for script paths)."""
    proc = Path("/proc")
    if proc.is_dir():
        found = []
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
            if argv:
                found.append((int(entry.name), argv))
        return found
    out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True,
                         text=True, check=False).stdout
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            found.append((int(parts[0]), parts[1:]))
    return found


def running_pids(job, processes=None):
    processes = list_processes() if processes is None else processes
    own = os.getpid()
    return sorted(pid for pid, argv in processes if pid != own and matches(job, argv))


# --------------------------------------------------------------------------
# Runs started from the app
# --------------------------------------------------------------------------

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Runner:
    """Starts allowlisted jobs and keeps their output and outcome in run_dir
    (<id>.log and <id>.json). Runs survive an app restart: the job runs in its
    own session, and the unit file keeps it alive (KillMode=process)."""

    def __init__(self, paths, processes=list_processes, popen=subprocess.Popen,
                 env=None):
        self.paths = paths
        self.processes = processes
        self.popen = popen
        self.env = env if env is not None else cron_environment()
        self.lock = threading.Lock()
        self.waiters = []  # threads recording the exit codes of started runs

    # -- starting ----------------------------------------------------------

    def start(self, job_id):
        job = get_job(job_id)
        with self.lock:
            pids = running_pids(job, self.processes())
            if pids:
                raise AlreadyRunning(
                    f"{job.label} is already running (PID {', '.join(map(str, pids))}); "
                    "wait until the run has finished.")
            self.paths.run_dir.mkdir(parents=True, exist_ok=True)
            run_id = (datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{job.id}-"
                      + uuid.uuid4().hex[:6])
            log_path = self.paths.run_dir / f"{run_id}.log"
            argv = command(job, self.paths)
            with open(log_path, "wb") as log_file:
                proc = self.popen(argv, cwd=str(self.paths.work_dir), env=self.env,
                                  stdin=subprocess.DEVNULL, stdout=log_file,
                                  stderr=subprocess.STDOUT, start_new_session=True)
            meta = {"id": run_id, "job": job.id, "label": job.label, "argv": argv,
                    "pid": proc.pid, "start": now_iso(), "end": None, "exitcode": None}
            self._write_meta(meta)
        waiter = threading.Thread(target=self._wait, args=(proc, meta), name=run_id, daemon=True)
        waiter.start()
        self.waiters = [w for w in self.waiters if w.is_alive()] + [waiter]
        self.prune()
        return meta

    def _wait(self, proc, meta):
        code = proc.wait()
        self._write_meta({**meta, "end": now_iso(), "exitcode": code})

    def _write_meta(self, meta):
        path = self.paths.run_dir / f"{meta['id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta), encoding="utf-8")
        tmp.replace(path)

    # -- reading -----------------------------------------------------------

    def _read_meta(self, run_id):
        if not RUN_ID_RE.match(run_id or ""):
            raise JobError("Unknown run.")
        path = self.paths.run_dir / f"{run_id}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise JobError("Unknown run.") from None

    def with_state(self, meta, processes=None):
        """The run's metadata with its state: 'running', 'finished' or 'unknown'
        (ended without a recorded exit code, e.g. the app restarted while it
        ran and it has ended since)."""
        if meta.get("exitcode") is None:
            if any(w.name == meta.get("id") and w.is_alive() for w in self.waiters):
                return {**meta, "state": "running"}
            job = JOBS_BY_ID.get(meta.get("job"))
            processes = self.processes() if processes is None else processes
            if job and meta.get("pid") in running_pids(job, processes):
                return {**meta, "state": "running"}
            try:
                meta = self._read_meta(meta.get("id"))
            except JobError:
                pass
        return {**meta, "state": "finished" if meta.get("exitcode") is not None else "unknown"}

    def read(self, run_id, offset=0, limit=256 * 1024):
        """The run's state and its output from byte offset on."""
        meta = self.with_state(self._read_meta(run_id))
        log_path = self.paths.run_dir / f"{run_id}.log"
        offset = max(0, int(offset))
        try:
            with open(log_path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(limit)
        except OSError:
            chunk = b""
        # Do not split a UTF-8 character between two reads.
        cut = len(chunk)
        if len(chunk) == limit:
            while cut > 0 and (chunk[cut - 1] & 0xC0) == 0x80:
                cut -= 1
            if cut > 0 and chunk[cut - 1] >= 0xC0:
                cut -= 1
        text = chunk[:cut].decode("utf-8", "replace")
        return {**meta, "output": text, "offset": offset + cut,
                "more": len(chunk) == limit}

    def recent(self, count=20):
        runs = []
        if not self.paths.run_dir.is_dir():
            return runs
        processes = None
        for path in sorted(self.paths.run_dir.glob("*.json"), reverse=True)[:count]:
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if meta.get("exitcode") is None and processes is None:
                processes = self.processes()
            runs.append(self.with_state(meta, processes or []))
        return runs

    def prune(self, keep=KEEP_RUNS):
        """Keep the output of the newest runs only."""
        metas = sorted(self.paths.run_dir.glob("*.json"), reverse=True)
        for path in metas[keep:]:
            for p in (path, path.with_suffix(".log")):
                try:
                    p.unlink()
                except OSError:
                    pass


def job_overview(processes=None):
    """All allowlisted jobs with their running PIDs (any starter)."""
    processes = list_processes() if processes is None else processes
    return [{"id": j.id, "label": j.label, "script": " ".join((j.script, *j.args)),
             "schedule": j.schedule, "description": j.description,
             "pids": running_pids(j, processes)} for j in JOBS]


if __name__ == "__main__":  # pragma: no cover - manual check
    for job in JOBS:
        print(job.id, command(job, Paths.default()), running_pids(job))
    sys.exit(0)
