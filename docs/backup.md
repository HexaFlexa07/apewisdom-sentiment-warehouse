# Backup

"backup.py" (in the project root) backs up the database once a night. It only needs the system python3 (standard library only) and the MariaDB client tools.

What one run does:
1. Dumps `apewisdom_database` with `mysqldump --single-transaction` and gzips it to `~/backup/apewisdom_database_YYYY-MM-DD.sql.gz`. It logs in exactly like a plain `mysqldump` from cron: as the user the cronjob runs as, through that user's MariaDB client config or the unix socket. It does not read `DB_USER` / `DB_PASSWORD` from `.env`; those are only used by the collectors and the FastAPI backend.
2. Verifies the new file: gzip integrity, a minimum size, and mysqldump's `-- Dump completed` trailer. If the dump or the check fails, nothing is deleted.
3. Sends the file silently (no notification, so that the [hype warning](collectors.md#hype-warning) of the same bot stands out) to the Telegram chat through the existing bot (`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from `.env`). This is the off-site copy: if the SD card dies, the backups are still in the chat. Telegram accepts bot uploads of at most 50 MB: above 35 MB the script first sends a (notifying) warning that the backup needs to be split soon and still uploads it; above 50 MB it skips the upload, keeps the local file and reports the run as failed with that reason.
4. Rotates `~/backup`: keeps the newest 14 daily backups plus the newest backup of each of the last 12 calendar months, and deletes everything older. Only files named `apewisdom_database_YYYY-MM-DD.sql.gz` or the legacy uncompressed `apewisdom_database_YYYY-MM-DD.sql` are touched, so the old pile of uncompressed dumps is thinned by the same rule. Other files in the folder are never deleted.
5. On any failure (dump, verification, upload, or a file too large to upload) it sends a normal Telegram message with the reason and exits non-zero.

Preview what it would send and delete, without dumping or deleting anything (from the project root):
```bash
python3 -m backup --dry-run
```
Use `--backup-dir` (or `BACKUP_DIR` in `.env`) to back up somewhere other than `~/backup`.

Cronjob (one job at 03:00; it replaces any older backup cronjobs; it runs from the project root, like every job, see [setup.md](setup.md#commands-of-every-job)):
```text
0 3 * * * cd /<your_project_path> && /usr/bin/python3 -m backup >> backup.log 2>&1
```

Restore from a backup (download it from the Telegram chat first if the local copy is gone):
```bash
mysql -e 'CREATE DATABASE IF NOT EXISTS apewisdom_database'
gunzip -c ~/backup/apewisdom_database_YYYY-MM-DD.sql.gz | mysql apewisdom_database
```

Run only the backup tests from the project root (no database, network or virtual environment needed); `python3 -m unittest` from [How to Run](setup.md#how-to-run) runs them together with the collector tests:
```bash
python3 -m unittest tests.test_backup
```
