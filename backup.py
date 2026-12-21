#!/usr/bin/env python3
"""Nightly backup of apewisdom_database with rotation and a Telegram off-site copy.

Run once a day from cron (see the README's Backup section). The script:

1. dumps the database with ``mysqldump --single-transaction`` and gzips it to
   ``<backup dir>/apewisdom_database_YYYY-MM-DD.sql.gz``;
2. verifies the new file (gzip integrity, minimum size, mysqldump's
   ``-- Dump completed`` trailer); if anything failed, nothing is deleted;
3. sends the file silently to the Telegram chat via the bot's sendDocument.
   Above ``WARN_BYTES`` (35 MB) a warning message is sent first, as the dump
   nears Telegram's 50 MB limit for bot uploads; above ``LIMIT_BYTES`` (50 MB)
   the upload is skipped and the run fails with a clear message (the local
   backup is kept and rotation still runs);
4. rotates the backup dir: keeps the newest 14 daily backups plus the newest
   backup of each of the last 12 calendar months and deletes the rest. Only
   files named ``apewisdom_database_YYYY-MM-DD.sql`` (legacy, uncompressed) or
   ``apewisdom_database_YYYY-MM-DD.sql.gz`` are ever considered;
5. on any failure sends a normal (notifying) Telegram message and exits 1.

Only the Python standard library is used, so the system python3 can run it.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date
from pathlib import Path

DB_NAME = "apewisdom_database"
KEEP_DAILY = 14
KEEP_MONTHLY = 12
DEFAULT_MIN_BYTES = 10 * 1024
DUMP_TRAILER = b"-- Dump completed"
BACKUP_RE = re.compile(r"^" + re.escape(DB_NAME) + r"_(\d{4}-\d{2}-\d{2})\.sql(\.gz)?$")
TELEGRAM_API = "https://api.telegram.org"
UPLOAD_ATTEMPTS = 3
# Telegram bots may upload files of at most 50 MB with sendDocument
# (https://core.telegram.org/bots/api#senddocument). Decimal megabytes keep a
# safety margin below the limit.
LIMIT_BYTES = 50 * 1000 * 1000
WARN_BYTES = 35 * 1000 * 1000

PROJECT_DIR = Path(__file__).resolve().parent


class BackupError(Exception):
    """A failure that must be reported to Telegram and end the run non-zero."""


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file (comments, blank lines, quotes)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            quote, value = value[0], value[1:-1]
            if quote == '"':
                value = re.sub(r'\\(["\\])', r"\1", value)
        values[key] = value
    return values


def build_config(env_file: Path) -> dict[str, str]:
    """Values from the .env file, overridden by the process environment."""
    config = load_env_file(env_file)
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "BACKUP_DIR"):
        if os.environ.get(key):
            config[key] = os.environ[key]
    return config


# --------------------------------------------------------------------------
# Rotation
# --------------------------------------------------------------------------

def backup_date(name: str) -> date | None:
    """The date in a backup file name, or None if the name is not ours."""
    match = BACKUP_RE.match(name)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def month_index(day: date) -> int:
    return day.year * 12 + day.month - 1


def dates_to_keep(dates, today: date, keep_daily: int = KEEP_DAILY,
                  keep_monthly: int = KEEP_MONTHLY) -> set[date]:
    """The backup dates retained by the rotation rule.

    Keeps the newest ``keep_daily`` dates, plus the newest date of each of the
    last ``keep_monthly`` calendar months (today's month and the ones before).
    """
    unique = sorted(set(dates), reverse=True)
    keep = set(unique[:keep_daily])
    oldest_month = month_index(today) - (keep_monthly - 1)
    seen_months: set[int] = set()
    for day in unique:
        month = month_index(day)
        if month < oldest_month or month in seen_months:
            continue
        seen_months.add(month)
        keep.add(day)
    return keep


def select_deletions(names, today: date, keep_daily: int = KEEP_DAILY,
                     keep_monthly: int = KEEP_MONTHLY) -> list[str]:
    """File names to delete. Names not matching the backup pattern are never returned.

    A date with both a legacy ``.sql`` and a ``.sql.gz`` file counts as one
    backup; every file of a kept date is kept.
    """
    by_name = {}
    for name in names:
        day = backup_date(name)
        if day is not None:
            by_name[name] = day
    keep = dates_to_keep(by_name.values(), today, keep_daily, keep_monthly)
    return sorted(name for name, day in by_name.items() if day not in keep)


def rotate(backup_dir: Path, today: date, dry_run: bool, extra_names=()) -> list[str]:
    """Delete backups outside the retention rule; return the deleted (or would-be deleted) names."""
    names = [p.name for p in backup_dir.iterdir() if p.is_file() and not p.is_symlink()]
    names.extend(extra_names)
    doomed = select_deletions(names, today)
    for name in doomed:
        if dry_run:
            print(f"[dry-run] would delete {backup_dir / name}")
        else:
            (backup_dir / name).unlink()
            print(f"deleted {backup_dir / name}")
    return doomed


# --------------------------------------------------------------------------
# Dump and verification
# --------------------------------------------------------------------------

MYSQLDUMP_CMD = ["mysqldump", "--single-transaction", "--quick", DB_NAME]


def dump_database(target: Path) -> None:
    """Run mysqldump and gzip its output into ``target``.

    mysqldump authenticates exactly like a plain ``mysqldump apewisdom_database``
    from cron (the user's client config or the unix socket).
    """
    with tempfile.TemporaryFile() as stderr, gzip.open(target, "wb") as out:
        try:
            proc = subprocess.Popen(MYSQLDUMP_CMD, stdout=subprocess.PIPE, stderr=stderr)
        except OSError as exc:
            raise BackupError(f"mysqldump could not start: {exc}") from exc
        try:
            for chunk in iter(lambda: proc.stdout.read(1 << 16), b""):
                out.write(chunk)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            proc.stdout.close()
        code = proc.wait()
        if code != 0:
            stderr.seek(0)
            detail = stderr.read().decode("utf-8", "replace").strip().splitlines()
            reason = detail[-1] if detail else "no error output"
            raise BackupError(f"mysqldump exited with {code}: {reason}")


def verify_backup(path: Path, min_bytes: int = DEFAULT_MIN_BYTES) -> None:
    """Raise BackupError unless ``path`` is a complete, intact gzipped dump."""
    size = path.stat().st_size
    if size < min_bytes:
        raise BackupError(f"backup is only {size} bytes (minimum {min_bytes})")
    tail = b""
    try:
        with gzip.open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                tail = (tail + chunk)[-4096:]
    except (OSError, EOFError) as exc:
        raise BackupError(f"gzip integrity check failed: {exc}") from exc
    last_line = tail.rstrip().rsplit(b"\n", 1)[-1]
    if not last_line.startswith(DUMP_TRAILER):
        raise BackupError("dump is incomplete: no '-- Dump completed' trailer")


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

def telegram_post(token: str, method: str, body: bytes, content_type: str) -> None:
    request = urllib.request.Request(
        f"{TELEGRAM_API}/bot{token}/{method}",
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            description = json.loads(exc.read().decode("utf-8")).get("description", "")
        except (ValueError, OSError):
            description = ""
        raise BackupError(f"Telegram {method} failed: HTTP {exc.code} {description}".strip()) from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        raise BackupError(f"Telegram {method} failed: {exc}") from exc
    if not payload.get("ok"):
        raise BackupError(f"Telegram {method} failed: {payload.get('description', 'unknown error')}")


def telegram_credentials(config: dict[str, str]) -> tuple[str, str]:
    token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = config.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise BackupError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set")
    return token, chat_id


def send_document(config: dict[str, str], path: Path, caption: str) -> None:
    """Upload ``path`` silently (disable_notification) with sendDocument, retrying."""
    token, chat_id = telegram_credentials(config)
    boundary = uuid.uuid4().hex
    fields = {"chat_id": chat_id, "caption": caption, "disable_notification": "true"}
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    parts.append(
        (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"\r\n'
         "Content-Type: application/gzip\r\n\r\n").encode("utf-8")
    )
    parts.append(path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            telegram_post(token, "sendDocument", body, f"multipart/form-data; boundary={boundary}")
            return
        except BackupError:
            if attempt == UPLOAD_ATTEMPTS:
                raise
            time.sleep(10 * attempt)


def send_message(config: dict[str, str], text: str) -> None:
    """Send a normal, notifying text message."""
    token, chat_id = telegram_credentials(config)
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    telegram_post(token, "sendMessage", body, "application/x-www-form-urlencoded")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def megabytes(size: int) -> str:
    return f"{size / 1000 / 1000:.1f} MB"


def warn_size(config: dict[str, str], today: date, size: int) -> None:
    """Warn (notifying) that the backup nears Telegram's upload limit; never raises."""
    text = (f"⚠️ {DB_NAME} backup {today.isoformat()} is {megabytes(size)}: Telegram accepts at most "
            f"{megabytes(LIMIT_BYTES)}, so the backup needs to be split soon. Uploading it this time.")
    print(text)
    try:
        send_message(config, text)
    except BackupError as exc:
        print(f"could not send size warning: {exc}", file=sys.stderr)


def run(backup_dir: Path, config: dict[str, str], today: date, dry_run: bool,
        min_bytes: int = DEFAULT_MIN_BYTES) -> None:
    final = backup_dir / f"{DB_NAME}_{today.isoformat()}.sql.gz"
    if dry_run:
        print(f"[dry-run] would dump {DB_NAME} to {final}")
        print(f"[dry-run] would send {final.name} to Telegram chat {config.get('TELEGRAM_CHAT_ID', '(unset)')}")
        rotate(backup_dir, today, dry_run=True, extra_names=[final.name])
        return

    backup_dir.mkdir(parents=True, exist_ok=True)
    # Dot-prefixed temp name never matches the rotation pattern.
    partial = backup_dir / f".{final.name}.partial"
    try:
        dump_database(partial)
        verify_backup(partial, min_bytes)
        os.replace(partial, final)
    finally:
        if partial.exists():
            partial.unlink()
    size = final.stat().st_size
    size_kb = size / 1024
    print(f"wrote {final} ({size_kb:.0f} KB)")

    upload_error = None
    if size > LIMIT_BYTES:
        upload_error = BackupError(
            f"backup is {megabytes(size)}, over Telegram's {megabytes(LIMIT_BYTES)} upload limit: "
            f"not sent to Telegram, the local copy {final} is kept; the backup needs to be split")
    else:
        if size > WARN_BYTES:
            warn_size(config, today, size)
        try:
            send_document(config, final, f"{DB_NAME} backup {today.isoformat()} ({size_kb:.0f} KB)")
            print("sent to Telegram")
        except BackupError as exc:
            upload_error = exc

    # The new backup is verified, so the local rotation is safe even if the upload failed.
    rotate(backup_dir, today, dry_run=False)
    if upload_error:
        raise upload_error


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be dumped, sent and deleted without doing it")
    parser.add_argument("--backup-dir", type=Path,
                        help="where backups live (default: $BACKUP_DIR or ~/backup)")
    parser.add_argument("--env-file", type=Path, default=PROJECT_DIR / ".env",
                        help="project .env with TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    parser.add_argument("--min-bytes", type=int, default=DEFAULT_MIN_BYTES,
                        help=f"smallest acceptable compressed backup (default {DEFAULT_MIN_BYTES})")
    args = parser.parse_args(argv)

    config = build_config(args.env_file)
    backup_dir = (args.backup_dir or Path(config.get("BACKUP_DIR") or "~/backup")).expanduser()
    today = date.today()
    try:
        run(backup_dir, config, today, args.dry_run, args.min_bytes)
    except Exception as exc:  # noqa: BLE001 - every failure must be reported
        reason = str(exc) or type(exc).__name__
        print(f"backup failed: {reason}", file=sys.stderr)
        if not args.dry_run:
            try:
                send_message(config, f"⚠️ {DB_NAME} backup {today.isoformat()} FAILED: {reason}")
            except Exception as notify_exc:  # noqa: BLE001
                print(f"could not send failure notice: {notify_exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
