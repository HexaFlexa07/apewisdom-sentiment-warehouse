# Updating an Existing Installation to the Folder Layout

The scripts used to lie side by side in the project root. They now live in folders, and every job is started as a module from the project root (see [setup.md](setup.md#commands-of-every-job)). An installation from before this change needs new crontab lines, an updated Pi-Cockpit service and a little clean-up, once.

What does **not** change: the database and `schema.sql` (no import needed), the command-line arguments, the job names in `collector_run`, the log texts, the API routes, and the runtime files in the project root (`.env`, `venv/`, `cron.log`, `backup.log`, `cockpit_runs/`). `api.py`, `start_api.sh` and `backup.py` stay in the project root, so the FastAPI backend needs no change. The Mac app needs no change either. The hype warning was added after this change and does need a schema import and its own crontab lines: see [its deployment steps](collectors.md#deploying-on-the-pi).

## Where the files went
| Before (project root) | Now |
| --- | --- |
| `ApeWisdom.py`, `borrow.py`, `market_data.py`, `shares.py`, `finra.py`, `market_sources.py`, `collector_common.py` | `collectors/` |
| `backfill_prices.py`, `backfill_mcap.py`, `backfill_finra.py` | `backfill/` |
| `cockpit.py`, `cockpit_db.py`, `cockpit_jobs.py`, `cockpit_status.py`, `cockpit_static/`, `cockpit@.service` | `cockpit/` |
| `test_*.py` | `tests/` |
| `Grafana_Dashboard_AAPL-1.png`, `Grafana_Dashboard_MSFT-1.png` | `docs/images/` |
| most of the README | `docs/` |

## Steps on the Pi
Do this as the user whose crontab runs the jobs, at a time when no job runs (for example between 08:00 and 15:30 Berlin time; the nightly jobs run from 02:20 until at most 06:30, the backup at 03:00). Replace `<user>` with that user name and `/<your_project_path>` with the project folder (the service expects `/home/<user>/project`).

### 1. Update the files
```bash
cd /<your_project_path>
git pull
```
`git pull` moves the tracked files itself. If the files were copied to the Pi instead, copy the new folders `collectors/`, `backfill/`, `cockpit/`, `tests/` and `docs/` and the root files, then delete the old files in step 4.

### 2. Replace the crontab lines
Open the crontab with `crontab -e`, delete the old lines that start the scripts from the project root (`.../venv/bin/python3 /<your_project_path>/ApeWisdom.py`, `.../borrow.py`, `.../finra.py`, `.../market_data.py`, `.../shares.py` and `/usr/bin/python3 /<your_project_path>/backup.py`), and add these instead (drop the 18:00 line if you did not use the fallback run):
```text
0 16 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.ApeWisdom >> cron.log 2>&1
0 18 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.ApeWisdom >> cron.log 2>&1
5 16 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.borrow --slot 1605 >> cron.log 2>&1
45 21 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.borrow --slot 2145 >> cron.log 2>&1
20 2 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.finra >> cron.log 2>&1
30 2 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.market_data >> cron.log 2>&1
40 2 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.shares >> cron.log 2>&1
0 3 * * * cd /<your_project_path> && /usr/bin/python3 -m backup >> backup.log 2>&1
```
`cron.log` and `backup.log` stay where they were: each line changes into the project folder first. Check the result with `crontab -l`.

### 3. Update the Pi-Cockpit service
The unit file moved to `cockpit/cockpit@.service`, and its `ExecStart` now starts `cockpit.cockpit:app` instead of `cockpit:app` (the working directory is still the project folder). Install the new unit and restart the service:
```bash
sudo cp cockpit/cockpit@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart cockpit@<user>
systemctl status cockpit@<user>
curl -s http://127.0.0.1:8010/api/ping     # {"app":"pi-cockpit"}
```
If you had adjusted `WorkingDirectory` and `ExecStart` in your copy of the unit, keep your paths and only change `cockpit:app` to `cockpit.cockpit:app` in `/etc/systemd/system/cockpit@.service`. `tailscale serve` needs no change.

### 4. Delete the old root files
`git pull` has removed the old scripts already; what is left over are the compiled copies in `__pycache__/`. On a copied installation the old files are still there as well. Delete them (the command only names files that have moved; it keeps `.env`, `venv/`, `cron.log`, `backup.log` and `cockpit_runs/`):
```bash
cd /<your_project_path>
rm -f ApeWisdom.py borrow.py market_data.py shares.py finra.py market_sources.py collector_common.py \
      backfill_prices.py backfill_mcap.py backfill_finra.py \
      cockpit.py cockpit_db.py cockpit_jobs.py cockpit_status.py 'cockpit@.service' \
      test_*.py Grafana_Dashboard_AAPL-1.png Grafana_Dashboard_MSFT-1.png
rm -rf cockpit_static __pycache__
```
Afterwards the project root holds only `README.md`, `LICENSE`, `api.py`, `backup.py`, `schema.sql`, `start_api.sh`, `requirements.txt`, `Grafana_Dashboard.json`, the folders and the runtime files.

### 5. Check
```bash
cd /<your_project_path>
venv/bin/python3 -m collectors.borrow --help
venv/bin/python3 -m collectors.market_data --help
/usr/bin/python3 -m backup --help
venv/bin/python3 -m unittest
```
The next scheduled runs then appear on the cockpit's status page and in `cron.log` as before. A job button in the cockpit starts the same command as its crontab line.
