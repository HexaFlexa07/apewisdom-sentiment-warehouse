# Automated Reddit Stock Sentiment Historicization via FastAPI

### Motivation
This Project emerged from the conviction that social media sentiment (specifically forum mentions and upvotes on Reddit) has a significant, short-term influence on the volatility and price development of modern financial instruments.

### The Problem
The platform apewisdom.io provides this sentiment data via its API endpoints. These responses only represent current snapshots of the past 24 hours. A single, isolated dataset cannot capture dynamics or trend developments over time, and historical time-series data is not provided by the API. 

### The Solution
To be able to analyze these market dynamics over the long term, this project implements a Relational Data Warehouse. Through a daily, automated script, the data is fetched and historicized to build a consistent database. This historical data storage enables analyses of trends, correlations, and market participant behavior either visually via a Grafana dashboard or programmatically through statistical models using the custom FastAPI interface.

![Grafana Dashboard Example for Apple Inc.](Grafana_Dashboard_AAPL-1.png)

![Grafana Dashboard Example for Microsoft Corp.](Grafana_Dashboard_MSFT-1.png)

## Architecture and Components
- "ApeWisdom.py": The data collector script that fetches the JSON API data (all pages of the all-stocks list, 100 tickers per page) and saves it into MariaDB. It includes a Telegram Bot integration for automated daily status notifications (see "Data Collector Behavior" below).
- "leihe.py": The daily borrow snapshot: availability and borrow fee from Interactive Brokers for the tickers collected that day (see [Borrow Snapshot](#borrow-snapshot)).
- "sammel_common.py": Helpers shared by both collectors (retry with backoff, logging, database connection, Telegram message, run log).
- "test_apewisdom.py": Unit tests for the collector's paging, retry, notification and insert logic (network and database are mocked).
- "test_leihe.py": Unit tests for the borrow snapshot's file parsing, download fallback and insert logic (network and database are mocked).
- "api.py": A custom FastAPI backend providing endpoints to fetch the historical data of a ticker for a date range.
- "start_api.sh": A helper script that starts the FastAPI backend (adjust the project path inside it to your setup).
- "backup.py": The nightly database backup with rotation and a Telegram off-site copy (see [Backup](#backup)).
- "test_backup.py": Unit tests for the backup's rotation, verification and failure handling (database and network are mocked).
- "schema.sql": The database blueprint containing the relational table structure (tables `daten_sammlung`, `sammel_lauf` and `leihe_snapshot`, see [Database Tables](#database-tables)).
- "Grafana_Dashboard.json": The blueprint for the Grafana visualization layer.
- "requirements.txt": A list of all Python dependencies required to run the project.

## Data Collector Behavior
The apewisdom.io API only returns the current snapshot, so a day that is not collected cannot be fetched later. The collector is therefore built to make the most of each run:
- All pages: the API serves 100 tickers per page and reports the total (`count`) and the number of pages (`pages`) with every page. The collector fetches page 1, then pages 2 to `pages` with a 2-second pause between them, and stores every ticker of the day (typically 500 to 1,200), not only the top 100. A ticker that appears on two pages (the ranking can shift while the pages are fetched) keeps its first, best-ranked entry.
- Incomplete runs are stored, not dropped: page 1 is mandatory, but a later page that still fails after its own short retry (3 attempts) is left out. The pages that were fetched are stored, the run is marked `teilweise` in the run log and the Telegram message names the missing pages. A complete day with a missing tail is better than a lost day.
- One malformed entry does not cost the day: before the insert, every result is checked against the table's columns. A name longer than 100 characters is truncated to 100. A result whose ticker is empty or longer than 10 characters, or whose rank, mentions, upvotes or 24h-ago values are not JSON integers that fit an `INT` column (a number sent as a string counts as invalid; only `mentions_24h_ago` may be empty), is left out, as is any result whose check fails unexpectedly; the remaining rows are stored, the run is marked `teilweise` and the dropped tickers are named in the run log and the Telegram message.
- Run log: every run, also a failed or skipped one, is recorded in the `sammel_lauf` table with its UTC start and end time, the API's `count` and `pages`, the pages fetched, the rows written and its status (`ok`, `teilweise`, `fehler`, `uebersprungen`).
- Retries with backoff: network errors (for example a temporary DNS failure) are retried for about 25 minutes, and every request has a timeout so a hanging connection cannot block the run. A database that is not reachable yet (for example right after a reboot) is retried for about 4 minutes.
- Telegram notifications: a successful run sends a message with the number of rows written, the pages fetched and the API's `count` (for example `Update durchgeführt: 529 Datensätze erfolgreich in MYSQL gespeichert! (6/6 Seiten, count 529)`). A run that still fails after all retries sends a message with a short error reason. A failure to send the Telegram message never changes the outcome of the run.
- Exit code: the script exits with status 0 on success and 1 on failure, so failed runs show up in cron.log.
- The 4PM data is never overwritten: one row per ticker per day (primary key Date + Ticker). When the database already contains rows for today, the script logs this and exits with status 0 without calling the API (and without a Telegram message). Rows are written with a plain `INSERT` in a single transaction, so existing rows are never updated or replaced. If another run stores today's data at the same moment, the duplicate key is detected, nothing is written and the script exits with status 0. This makes a manual re-run, or the optional fallback cron run described below, safe: it only collects data if the scheduled run failed.

## Preconditions
- Linux environment (Raspberry Pi OS)
- Python 3.9+ (including python3-venv)
- MariaDB / MySQL Server
- Grafana

## Setup and Installation
### 1. Database Configuration
Log into your MariaDB server, create the database and import the provided schema (the scripts expect the database name `apewisdom_database`):
```sql
CREATE DATABASE apewisdom_database;
```
```bash
mysql -u your_username -p apewisdom_database < schema.sql
```
The schema only creates tables that do not exist yet, so importing it again into an existing database does not touch the stored data. When updating an existing installation, import it again before running the new version of the scripts: it adds the tables `sammel_lauf` and `leihe_snapshot`.

Recommended: instead of `root`, use a dedicated database user with only the privileges the scripts need (the collector and `leihe.py` need `SELECT` and `INSERT` on all three tables, never `UPDATE` or `DELETE`; the FastAPI backend and Grafana only `SELECT`), for example:
```sql
CREATE USER 'apewisdom'@'localhost' IDENTIFIED BY 'your_password';
-- covers daten_sammlung, sammel_lauf and leihe_snapshot
GRANT SELECT, INSERT ON apewisdom_database.* TO 'apewisdom'@'localhost';
```

### Database Tables
- `daten_sammlung`: one row per ticker per day (primary key `Date`, `Ticker`) with rank, name, mentions, upvotes, and rank and mentions 24 hours earlier. Until the all-pages collector was introduced only the top 100 were stored; since then every ticker of the all-stocks list is. The historic top-100 view of any day is `WHERE Rang <= 100`. The first `apewisdom` entry in `sammel_lauf` marks the first day with all pages.
- `sammel_lauf`: one row per run of a collector job (`apewisdom`, `leihe_1605`, `leihe_2145`), including failed and skipped runs: collection day, UTC start and end, status (`ok`, `teilweise`, `fehler`, `uebersprungen`), the API's `count` and `pages`, pages fetched (`seiten_ok`), rows written (`zeilen`), the source's own timestamp (`quelle_stand`, e.g. the IBKR file header) and a remark.
- `leihe_snapshot`: one row per ticker, day and slot (primary key `Date`, `Ticker`, `slot`) from the Interactive Brokers short-stock file: file time in New York time (`datei_stand_et`), whether IBKR lists the ticker (`in_datei`; 0 means not borrowable or not listed there), shares available (`verfuegbar`; IBKR caps the figure at `>10000000`, stored as 10000000 with `verfuegbar_mehr` = 1), borrow fee and rebate in % p.a. (`gebuehr_pct`, `rebate_pct`; `NA` is stored as NULL), the IBKR contract id and the UTC download time.

### 2. Environment Variables:
Create a .env file in the project based on the following example to store your local passwords, token and ID:
```text
DB_USER="apewisdom"
DB_PASSWORD="your_mariadb_password"
TELEGRAM_BOT_TOKEN="your_telegram_bot_token"
TELEGRAM_CHAT_ID="your_telegram_chat_id"
```
`DB_USER` is optional and defaults to `root`; setting it to a dedicated least-privilege user (see step 1) is recommended.

### 3. Python Environment and Dependencies:
Set up a virtual environment and install the required packages:
```bash
python3 -m venv venv
source venv/bin/activate 
pip install -r requirements.txt
```

### 4. Automation (Cronjob)
To automate the daily data collection, add a cronjob by running crontab -e and inserting the following line (here configured to run daily at 4PM):
```text
0 16 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/ApeWisdom.py >> /<your_project_path>/cron.log 2>&1
```

Make sure to replace „<your_project_path>“ with the correct path to your project folder.

Add the borrow snapshot (see [Borrow Snapshot](#borrow-snapshot)) at 16:05, right after the mention snapshot, and at 21:45, shortly before the US market close (both Europe/Berlin):
```text
5 16 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/leihe.py --slot 1605 >> /<your_project_path>/cron.log 2>&1
45 21 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/leihe.py --slot 2145 >> /<your_project_path>/cron.log 2>&1
```

Optionally, add a later fallback run (here at 6PM). Since the script exits without fetching when the day's data is already stored, this run only collects data when the 4PM run failed; the 4PM data is never overwritten. Note that data collected by the fallback run is a 6PM snapshot:
```text
0 18 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/ApeWisdom.py >> /<your_project_path>/cron.log 2>&1
```

## How to Run
Manually running the data collector (safe at any time: if today's data is already stored, nothing is fetched or changed):
```bash
source venv/bin/activate
python3 ApeWisdom.py
```

Running the tests (no database or network needed):
```bash
source venv/bin/activate
python3 -m unittest
```

## Borrow Snapshot
"leihe.py" archives how easy it is to borrow (short) the collected tickers. Interactive Brokers publishes its short-stock list `usa.txt` anonymously (no account needed) with the borrow fee, the rebate and the shares available per symbol, but keeps no history: a day that is not archived is lost.

What one run (`--slot 1605` or `--slot 2145`) does:
1. If today's slot already has rows in `leihe_snapshot`, the slot is done: it exits with status 0 without downloading anything (run status `uebersprungen`). Otherwise it reads the tickers stored for today in `daten_sammlung`, plus the benchmarks SPY and IWM (a ticker longer than the 10-character column is skipped).
2. Downloads `https://www.interactivebrokers.com/shortstock/usa.txt` (fallback: anonymous FTP from `ftp2.interactivebrokers.com`) with a timeout, and checks that the file is complete: it must start with `#BOF|date|time` and end with `#EOF|n`, where n is the number of data lines. Failed or incomplete downloads are retried for about 7.5 minutes.
3. Keeps the USD lines and maps IBKR's class symbols (`BRK B`) to the ApeWisdom spelling (`BRK.B`).
4. Writes one row per ticker into `leihe_snapshot` in a single transaction, and logs the run in `sammel_lauf`. A ticker missing from the file is stored with `in_datei` = 0. Rows are never updated, and a stored slot is never added to: a later run of the same slot (for example a manual run after the 18:00 fallback collection) stores nothing. Tickers collected by the 18:00 fallback run are covered by the 21:45 slot.
5. Sends a Telegram message only if the run fails, and then exits non-zero.

If no tickers are stored for today yet and the day's collector run has not logged its outcome in `sammel_lauf`, the collector may still be retrying: the run then checks again every 2 minutes for up to 30 minutes. If the collection failed (or is still missing after that), it stores only the benchmarks (status `uebersprungen`); the collector reports its own failure.

The fee is IBKR's indicative rate for its own customers; other brokers may charge differently.

## Starting the FastAPI Backend
To launch the API server so it can be accessed within your local network (for example by Grafana):
```bash
source venv/bin/activate
uvicorn api:app --host 0.0.0.0 --port 8000
```

## API Endpoints
Once the FastAPI server is running, the following endpoints are available. Both accept the optional query parameters `start` and `end` (Format: YYYY-MM-DD); without them they return the last 30 days up to today. The ticker symbol is case-insensitive.

GET /ticker/{symbol}/all-data - Fetches all stored columns (rank, name, mentions, upvotes, rank and mentions 24h ago) of a specific ticker for the date range.

GET /ticker/{symbol}/range - Fetches only the date and the number of mentions of a specific ticker for the date range.

Example: `GET /ticker/AAPL/range?start=2026-01-01&end=2026-03-31`

## Interactive Swagger UI
FastAPI automatically generates a live documentation and testing interface. You can access it in your browser at:
http://<your_raspberry_pi_ip>:8000/docs


## Backup
"backup.py" backs up the database once a night. It only needs the system python3 (standard library only) and the MariaDB client tools.

What one run does:
1. Dumps `apewisdom_database` with `mysqldump --single-transaction` and gzips it to `~/backup/apewisdom_database_YYYY-MM-DD.sql.gz`. It logs in exactly like a plain `mysqldump` from cron: as the user the cronjob runs as, through that user's MariaDB client config or the unix socket. It does not read `DB_USER` / `DB_PASSWORD` from `.env`; those are only used by the collectors and the FastAPI backend.
2. Verifies the new file: gzip integrity, a minimum size, and mysqldump's `-- Dump completed` trailer. If the dump or the check fails, nothing is deleted.
3. Sends the file silently (no notification) to the Telegram chat through the existing bot (`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from `.env`). This is the off-site copy: if the SD card dies, the backups are still in the chat. Telegram accepts bot uploads of at most 50 MB: above 35 MB the script first sends a (notifying) warning that the backup needs to be split soon and still uploads it; above 50 MB it skips the upload, keeps the local file and reports the run as failed with that reason.
4. Rotates `~/backup`: keeps the newest 14 daily backups plus the newest backup of each of the last 12 calendar months, and deletes everything older. Only files named `apewisdom_database_YYYY-MM-DD.sql.gz` or the legacy uncompressed `apewisdom_database_YYYY-MM-DD.sql` are touched, so the old pile of uncompressed dumps is thinned by the same rule. Other files in the folder are never deleted.
5. On any failure (dump, verification, upload, or a file too large to upload) it sends a normal Telegram message with the reason and exits non-zero.

Preview what it would send and delete, without dumping or deleting anything:
```bash
python3 backup.py --dry-run
```
Use `--backup-dir` (or `BACKUP_DIR` in `.env`) to back up somewhere other than `~/backup`.

Cronjob (one job at 03:00; it replaces any older backup cronjobs):
```text
0 3 * * * /usr/bin/python3 /<your_project_path>/backup.py >> /<your_project_path>/backup.log 2>&1
```

Restore from a backup (download it from the Telegram chat first if the local copy is gone):
```bash
mysql -e 'CREATE DATABASE IF NOT EXISTS apewisdom_database'
gunzip -c ~/backup/apewisdom_database_YYYY-MM-DD.sql.gz | mysql apewisdom_database
```

Run only the backup tests (no database, network or virtual environment needed); `python3 -m unittest` from "How to Run" runs them together with the collector tests:
```bash
python3 -m unittest test_backup
```

## Future Outlook
While the core functionality of data collection, historicization and API access is fully operational, the following features are planned for future development:
- More API Endpoints: Developing additional, more specialized endpoints 
- Public API Deployment: Moving the backend from a local network environment to a cloud-hosted infrastructure to make the API publicly accessible, including the implementation of API token authentication.
- Advanced Grafana Analytics and views: Expanding the visualization layer to include not only the number of mentions but also upvotes and ranks.