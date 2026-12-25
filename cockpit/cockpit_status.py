"""Status overview of the Pi-Cockpit (cockpit.py): did the jobs run, and how
is the Pi doing.

The expected runs follow the crontab in docs/setup.md (Berlin time). A run is
missing when the latest scheduled start whose grace period has passed has no
collector_run row of that job starting after it. The grace period covers the
job's own retries and waits (e.g. shares.py may run until 06:30). Jobs that
are running right now are never reported missing.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import backup

BERLIN = ZoneInfo("Europe/Berlin")

# A run that started up to this long before its scheduled time counts for it.
# Covers the hour cron skips or repeats on a daylight-saving change (a 02:30
# job then starts at 03:00 local time, which is earlier than 02:30 computed
# with the old offset) and a manual run shortly before.
EARLY_TOLERANCE = timedelta(minutes=65)

# Highlight levels in the UI.
OK, INFO, WARN, ERROR = "ok", "info", "warn", "error"

STATUS_LEVEL = {"ok": OK, "skipped": INFO, "partial": WARN, "failed": ERROR}
STATUS_TEXT = {"ok": "ok", "skipped": "skipped", "partial": "partial", "failed": "failed"}

TEMP_WARN, TEMP_ERROR = 70.0, 80.0
DISK_WARN, DISK_ERROR = 0.85, 0.95

# Telegram limits from backup.py: warn above 35 MB, upload refused above 50 MB.
BACKUP_WARN_BYTES = backup.WARN_BYTES
BACKUP_LIMIT_BYTES = backup.LIMIT_BYTES
BACKUP_TIME = dtime(3, 0)
BACKUP_GRACE = timedelta(minutes=30)


@dataclass(frozen=True)
class Expectation:
    """A collector_run job that cron starts at fixed Berlin times."""
    job: str
    label: str
    times: tuple       # cron start times (Berlin)
    grace: timedelta   # time after the start by which the row must exist
    cockpit_job: str   # the button (cockpit_jobs.JOBS id) that starts it


EXPECTATIONS = (
    Expectation("finra", "FINRA short data", (dtime(2, 20),), timedelta(minutes=90), "finra"),
    Expectation("prices", "Prices", (dtime(2, 30),), timedelta(minutes=60), "market_data"),
    Expectation("shares", "Share counts", (dtime(2, 40),),
                timedelta(hours=4, minutes=20), "shares"),  # runs until 06:30 at most
    Expectation("apewisdom", "ApeWisdom", (dtime(16, 0), dtime(18, 0)),
                timedelta(minutes=45), "apewisdom"),
    Expectation("borrow_1605", "Borrow data 16:05", (dtime(16, 5),), timedelta(minutes=60),
                "borrow_1605"),
    Expectation("hype_warning", "Hype warning", (dtime(16, 15), dtime(18, 15)),
                timedelta(minutes=60), "hype_warning"),  # waits up to 40 min for its inputs
    Expectation("borrow_2145", "Borrow data 21:45", (dtime(21, 45),), timedelta(minutes=60),
                "borrow_2145"),
)
# Logged by a scheduled script, but not on a fixed rhythm (EDGAR writes a row
# only when an index day is due): shown, never reported missing.
UNSCHEDULED = (("edgar", "EDGAR", "market_data"),)


def berlin(dt_utc_naive):
    """A naive UTC datetime (as stored in collector_run) in Berlin time."""
    if dt_utc_naive is None:
        return None
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(BERLIN)


def due_start(expectation, now):
    """The latest scheduled start (aware, Berlin) whose grace has passed at now."""
    now = now.astimezone(BERLIN)
    candidates = []
    for back in range(0, 3):
        day = now.date() - timedelta(days=back)
        for t in expectation.times:
            start = datetime.combine(day, t, tzinfo=BERLIN)
            if start + expectation.grace <= now:
                candidates.append(start)
    return max(candidates)


def job_state(expectation, runs, now, running=False):
    """The status card of one expected job.

    runs: this job's collector_run rows as dicts, newest first (start_utc naive UTC).
    """
    latest = runs[0] if runs else None
    due = due_start(expectation, now)
    due_utc = due.astimezone(timezone.utc).replace(tzinfo=None)
    since = due_utc - EARLY_TOLERANCE
    covered = any(r["start_utc"] is not None and r["start_utc"] >= since for r in runs)
    missing = not covered and not running
    level = STATUS_LEVEL.get(latest["status"], INFO) if latest else INFO
    if missing:
        level = ERROR
    if running:
        hint = "running now"
    elif missing:
        hint = f"run of {due:%Y-%m-%d %H:%M} missing"
    else:
        hint = None
    return {"job": expectation.job, "label": expectation.label,
            "button": expectation.cockpit_job, "running": running,
            "missing": missing, "expected_since": due.isoformat(), "level": level,
            "hint": hint, "latest": run_view(latest)}


def unscheduled_state(job, label, button, runs, running=False):
    latest = runs[0] if runs else None
    return {"job": job, "label": label, "button": button, "running": running, "missing": False,
            "expected_since": None,
            "level": STATUS_LEVEL.get(latest["status"], INFO) if latest else INFO,
            "hint": "running now" if running else "no fixed schedule",
            "latest": run_view(latest)}


def run_view(run):
    if not run:
        return None
    start, end = berlin(run.get("start_utc")), berlin(run.get("end_utc"))
    return {
        "id": run.get("id"),
        "job": run.get("job"),
        "collection_date": (run["collection_date"].isoformat()
                            if run.get("collection_date") else None),
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "duration_s": int((end - start).total_seconds()) if start and end else None,
        "status": run.get("status"),
        "status_text": STATUS_TEXT.get(run.get("status"), run.get("status")),
        "level": STATUS_LEVEL.get(run.get("status"), INFO),
        "rows_written": run.get("rows_written"),
        "pages": (f"{run['pages_ok']}/{run['api_pages']}"
                   if run.get("pages_ok") is not None and run.get("api_pages") else None),
        "remark": run.get("remark"),
    }


def jobs_status(runs_by_job, now, running_buttons=()):
    """Cards for every expected and unscheduled job.

    runs_by_job: {collector_run job: [rows newest first]};
    running_buttons: ids of the cockpit jobs that are running now.
    """
    cards = [job_state(e, runs_by_job.get(e.job, []), now, e.cockpit_job in running_buttons)
             for e in EXPECTATIONS]
    cards += [unscheduled_state(job, label, button, runs_by_job.get(job, []),
                                button in running_buttons)
              for job, label, button in UNSCHEDULED]
    return cards


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------

def backup_dir(config):
    return Path(config.get("BACKUP_DIR") or "~/backup").expanduser()


def latest_backup(names_and_sizes):
    """(name, day, size) of the newest backup file, or None."""
    best = None
    for name, size in names_and_sizes:
        day = backup.backup_date(name)
        if day and (best is None or (day, name.endswith(".gz")) > (best[1], best[0].endswith(".gz"))):
            best = (name, day, size)
    return best


def backup_state(names_and_sizes, now, running=False):
    """The backup card: the newest file, whether last night's is there and
    whether it nears Telegram's upload limit."""
    now = now.astimezone(BERLIN)
    expected = now.date()
    if now < datetime.combine(now.date(), BACKUP_TIME, tzinfo=BERLIN) + BACKUP_GRACE:
        expected -= timedelta(days=1)
    newest = latest_backup(names_and_sizes)
    card = {"job": "backup", "label": "Backup", "button": "backup", "running": running,
            "expected": expected.isoformat(), "file": None, "date": None, "size": None,
            "missing": False, "level": OK, "hint": None}
    if newest:
        name, day, size = newest
        card.update(file=name, date=day.isoformat(), size=size)
    if running:
        card.update(level=INFO, hint="running now")
    elif not newest or newest[1] < expected:
        card.update(missing=True, level=ERROR,
                    hint=f"backup of {expected:%Y-%m-%d} missing")
    elif newest[2] > BACKUP_LIMIT_BYTES:
        card.update(level=ERROR, hint="larger than 50 MB: not sent to Telegram")
    elif newest[2] > BACKUP_WARN_BYTES:
        card.update(level=WARN, hint="over 35 MB: soon too large for Telegram")
    return card


def scan_backups(directory):
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return None
    return [(e.name, e.stat().st_size) for e in entries
            if e.is_file() and backup.BACKUP_RE.match(e.name)]


# --------------------------------------------------------------------------
# The Pi itself
# --------------------------------------------------------------------------

def level(value, warn, error):
    if value is None:
        return INFO
    return ERROR if value >= error else WARN if value >= warn else OK


def cpu_temperature(path="/sys/class/thermal/thermal_zone0/temp"):
    """CPU temperature in °C, or None when the system does not report it."""
    try:
        return int(Path(path).read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def uptime_seconds(path="/proc/uptime"):
    try:
        return float(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def disk_usage(path="/"):
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"path": path, "total": usage.total, "used": usage.used, "free": usage.free,
            "fraction": usage.used / usage.total if usage.total else None}


def system_status():
    temp = cpu_temperature()
    disk = disk_usage("/")
    try:
        load = os.getloadavg()
    except OSError:
        load = None
    return {
        "temperature": temp, "temperature_level": level(temp, TEMP_WARN, TEMP_ERROR),
        "uptime_s": uptime_seconds(),
        "load": [round(x, 2) for x in load] if load else None,
        "disk": disk,
        "disk_level": level(disk["fraction"] if disk else None, DISK_WARN, DISK_ERROR),
        "time": datetime.now(BERLIN).isoformat(timespec="seconds"),
        "time_unix": int(time.time()),
    }


# --------------------------------------------------------------------------
# Database part (read-only account)
# --------------------------------------------------------------------------

RECENT_RUNS_SQL = """SELECT id, job, collection_date, start_utc, end_utc, status, api_count,
    api_pages, pages_ok, rows_written, source_timestamp, remark
    FROM collector_run WHERE start_utc >= %s ORDER BY start_utc DESC, id DESC"""
LATEST_PER_JOB_SQL = """SELECT s.id, s.job, s.collection_date, s.start_utc, s.end_utc, s.status,
    s.api_count, s.api_pages, s.pages_ok, s.rows_written, s.source_timestamp, s.remark
    FROM collector_run s
    JOIN (SELECT job, MAX(id) AS id FROM collector_run GROUP BY job) m ON m.id = s.id"""
DB_SIZE_SQL = """SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0)
    FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()"""

RUN_COLUMNS = ("id", "job", "collection_date", "start_utc", "end_utc", "status", "api_count",
               "api_pages", "pages_ok", "rows_written", "source_timestamp", "remark")


def runs_by_job(recent_rows, latest_rows):
    """{job: [rows newest first]} from the recent runs plus each job's latest
    run (so a job that has not run for days still shows its last run)."""
    grouped = {}
    seen = set()
    for row in recent_rows:
        grouped.setdefault(row["job"], []).append(row)
        seen.add(row["id"])
    for row in latest_rows:
        if row["id"] not in seen:
            grouped.setdefault(row["job"], []).append(row)
    for rows in grouped.values():
        rows.sort(key=lambda r: (r["start_utc"] or datetime.min, r["id"] or 0), reverse=True)
    return grouped


def read_runs(cursor, now, hours=48):
    since = (now.astimezone(timezone.utc) - timedelta(hours=hours)).replace(tzinfo=None)
    cursor.execute(RECENT_RUNS_SQL, (since,))
    recent = [dict(zip(RUN_COLUMNS, row)) for row in cursor.fetchall()]
    cursor.execute(LATEST_PER_JOB_SQL)
    latest = [dict(zip(RUN_COLUMNS, row)) for row in cursor.fetchall()]
    return recent, latest


def database_size(cursor):
    cursor.execute(DB_SIZE_SQL)
    return int(cursor.fetchone()[0] or 0)

