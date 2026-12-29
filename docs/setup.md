# Setup and Running

## Preconditions
- Linux environment (Raspberry Pi OS)
- Python 3.9+ (including python3-venv)
- MariaDB / MySQL Server
- Grafana

## 1. Database Configuration
Log into your MariaDB server, create the database and import the provided schema (the scripts expect the database name `apewisdom_database`):
```sql
CREATE DATABASE apewisdom_database;
```
```bash
mysql -u your_username -p apewisdom_database < schema.sql
```
The schema only creates tables that do not exist yet, so importing it again into an existing database does not touch the stored data. When updating an existing installation, import it again before running the new version of the scripts: it adds the tables that are missing (`collector_run`, `borrow_snapshot`, for the market data `price_daily`, `corporate_action`, `shares_snapshot`, `edgar_shares`, `ticker_cik` and `mcap_reconstructed`, for the FINRA short data `finra_short_volume` and `finra_short_interest`, and for the hype warning `hype_warning`, `hype_warning_eval` and `hype_warning_message`). The tables are described in [database.md](database.md).

Recommended: instead of `root`, use a dedicated database user with only the privileges the scripts need (all collectors, the market data jobs, the FINRA job, the hype warning and the backfills need only `SELECT` and `INSERT` on all tables, never `UPDATE` or `DELETE`; the FastAPI backend and Grafana only `SELECT`), for example:
```sql
CREATE USER 'apewisdom'@'localhost' IDENTIFIED BY 'your_password';
-- covers every table, including the market data and FINRA tables added later
GRANT SELECT, INSERT ON apewisdom_database.* TO 'apewisdom'@'localhost';
```

## 2. Environment Variables
Create a `.env` file in the project root based on the following example to store your local passwords, token and ID:
```text
DB_USER="apewisdom"
DB_PASSWORD="your_mariadb_password"
TELEGRAM_BOT_TOKEN="your_telegram_bot_token"
TELEGRAM_CHAT_ID="your_telegram_chat_id"
```
`DB_USER` is optional and defaults to `root`; setting it to a dedicated least-privilege user (see step 1) is recommended.

For the market data jobs add the Massive API key (a free Stocks Basic account at massive.com) and, optionally, the User-Agent sent to SEC EDGAR:
```text
MASSIVE_API_KEY="your_massive_api_key"
SEC_USER_AGENT="your-project-name admin@example.org"
```
The key is only sent in the `Authorization` header and never logged. SEC requires every client to send a User-Agent with an e-mail-like contact; without `SEC_USER_AGENT` a generic one with the placeholder address `admin@example.org` is sent. The small file that coordinates the 5 calls per minute between the market data scripts lives in the system's temp directory.

The Pi-Cockpit reads the database with its own read-only account (`RO_DB_USER`, `RO_DB_PASSWORD`, see [cockpit.md](cockpit.md)); the backup can use `BACKUP_DIR` (see [backup.md](backup.md)).

The scripts find `.env` in the project root from any working directory.

## 3. Python Environment and Dependencies
Set up a virtual environment in the project root and install the required packages:
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Commands of every job
Every script is started as a Python module (`python3 -m <folder>.<script>`) **from the project root**: that is how the scripts in `collectors/`, `backfill/` and `cockpit/` find each other's code. Each command below is run with the project root as the working directory, by hand, from cron (after `cd /<your_project_path> &&`) and from the Pi-Cockpit's job buttons alike. Output that cron appends goes to `cron.log` and `backup.log` in the project root.

| Job (`collector_run.job`) | Command, from the project root | When |
| --- | --- | --- |
| `apewisdom` | `venv/bin/python3 -m collectors.ApeWisdom` | cron 16:00 (and the optional 18:00 fallback) |
| `borrow_1605` | `venv/bin/python3 -m collectors.borrow --slot 1605` | cron 16:05 |
| `hype_warning` | `venv/bin/python3 -m collectors.hype_warning` | cron 16:15 and 18:15 |
| `borrow_2145` | `venv/bin/python3 -m collectors.borrow --slot 2145` | cron 21:45 |
| `finra` | `venv/bin/python3 -m collectors.finra` | cron 02:20 |
| `prices`, `edgar` | `venv/bin/python3 -m collectors.market_data [--date YYYY-MM-DD]` | cron 02:30 |
| `shares` | `venv/bin/python3 -m collectors.shares` | cron 02:40 |
| (backup, no run log) | `/usr/bin/python3 -m backup [--dry-run] [--backup-dir DIR]` | cron 03:00 |
| `backfill_prices` | `venv/bin/python3 -m backfill.backfill_prices [--from YYYY-MM-DD] [--to YYYY-MM-DD]` | by hand: once, and again [for the top-100 price coverage](backfills.md#rerun-once-for-the-top-100-price-coverage) |
| `backfill_mcap` | `venv/bin/python3 -m backfill.backfill_mcap [--from YYYY-MM-DD] [--to YYYY-MM-DD]` | once, by hand |
| `backfill_finra` | `venv/bin/python3 -m backfill.backfill_finra [--from YYYY-MM-DD] [--to YYYY-MM-DD]` | once, by hand |
| FastAPI backend | `./start_api.sh` (or `venv/bin/python3 -m uvicorn api:app --host 0.0.0.0 --port 8000`) | always on |
| Pi-Cockpit | `venv/bin/python3 -m uvicorn cockpit.cockpit:app --host 127.0.0.1 --port 8010` (the service `cockpit/cockpit@.service` runs this) | always on |
| Tests | `venv/bin/python3 -m unittest` | by hand |

Every job script except `collectors/ApeWisdom.py` prints its arguments with `--help`. With the venv activated (`source venv/bin/activate`), `python3 -m ...` works the same as `venv/bin/python3 -m ...`.

## 4. Automation (Cronjob)
To automate the daily data collection, add a cronjob by running `crontab -e` and inserting the following line (here configured to run daily at 4PM):
```text
0 16 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.ApeWisdom >> cron.log 2>&1
```

Make sure to replace "<your_project_path>" with the correct path to your project folder. Every line first changes into the project folder, so the job runs from the project root and `cron.log` stays in the project folder.

Add the borrow snapshot (see [Borrow Snapshot](collectors.md#borrow-snapshot)) at 16:05, right after the mention snapshot, and at 21:45, shortly before the US market close (both Europe/Berlin):
```text
5 16 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.borrow --slot 1605 >> cron.log 2>&1
45 21 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.borrow --slot 2145 >> cron.log 2>&1
```

Add the hype warning (see [Hype Warning](collectors.md#hype-warning)) at 16:15, after the borrow snapshot, and at 18:15, after the optional fallback collection (a list that is sent already is never sent again):
```text
15 16 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.hype_warning >> cron.log 2>&1
15 18 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.hype_warning >> cron.log 2>&1
```

Add the market data jobs (see [Market Data](collectors.md#market-data)) at 02:30 and 02:40 Berlin time, after Massive publishes the US day (20:15 New York time) and around the 03:00 backup, and the FINRA short data job (see [FINRA Short Data](collectors.md#finra-short-data)) before them at 02:20:
```text
20 2 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.finra >> cron.log 2>&1
30 2 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.market_data >> cron.log 2>&1
40 2 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.shares >> cron.log 2>&1
```

Optionally, add a later fallback run (here at 6PM). Since the script exits without fetching when the day's data is already stored, this run only collects data when the 4PM run failed; the 4PM data is never overwritten. Note that data collected by the fallback run is a 6PM snapshot:
```text
0 18 * * * cd /<your_project_path> && venv/bin/python3 -m collectors.ApeWisdom >> cron.log 2>&1
```

Add the nightly backup (see [backup.md](backup.md)) at 03:00; it uses the system python3, not the venv:
```text
0 3 * * * cd /<your_project_path> && /usr/bin/python3 -m backup >> backup.log 2>&1
```

## How to Run
Manually running the data collector from the project root (safe at any time: if today's data is already stored, nothing is fetched or changed):
```bash
source venv/bin/activate
python3 -m collectors.ApeWisdom
```

Running the tests from the project root (no database or network needed):
```bash
source venv/bin/activate
python3 -m unittest
```
The tests of a study in `research/` need its extra packages and run separately, see [research/market-cap-curve](../research/market-cap-curve/README.md#reproduce).
