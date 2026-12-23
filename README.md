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
- "borrow.py": The daily borrow snapshot: availability and borrow fee from Interactive Brokers for the tickers collected that day (see [Borrow Snapshot](#borrow-snapshot)).
- "market_data.py": The nightly market data job: unadjusted day prices, splits and dividends from Massive, and share counts from SEC EDGAR filings for the collected tickers (see [Market Data](#market-data)).
- "shares.py": The nightly share count / market cap snapshot from Massive, in a rotation (see [Share Count Rotation](#share-count-rotation)).
- "finra.py": The nightly FINRA short data job: daily short volume and twice-monthly short interest for the collected tickers (see [FINRA Short Data](#finra-short-data)).
- "backfill_prices.py" and "backfill_mcap.py": One-time, manual backfills of past prices and of a reconstructed past market cap (see [Backfills](#backfills-run-once-by-hand)).
- "backfill_finra.py": One-time, manual backfill of the FINRA short data since 2025-11-11 (see [FINRA Short Data](#finra-short-data)).
- "market_sources.py": The Massive and SEC EDGAR clients shared by the market data scripts (one pacing rule for all Massive calls).
- "collector_common.py": Helpers shared by all collectors (retry with backoff, logging, database connection, Telegram message, run log).
- "test_apewisdom.py": Unit tests for the collector's paging, retry, notification and insert logic (network and database are mocked).
- "test_borrow.py": Unit tests for the borrow snapshot's file parsing, download fallback and insert logic (network and database are mocked).
- "test_market_data.py", "test_shares.py", "test_backfill.py": Unit tests for the market data jobs and backfills: trading-day mapping, ticker spelling, Massive pacing and paging, never-overwrite inserts, the rotation rules and the market cap reconstruction (network and database are mocked).
- "test_finra.py": Unit tests for the FINRA job and its backfill: trading calendar, settlement and publication dates, file parsing and symbol spelling, skipped and empty days, never-overwrite inserts and resuming (network and database are mocked).
- "api.py": A custom FastAPI backend providing endpoints to fetch the historical data of a ticker for a date range.
- "start_api.sh": A helper script that starts the FastAPI backend from the project folder the script is in, with the `venv` in that folder.
- "cockpit.py", "cockpit_jobs.py", "cockpit_status.py", "cockpit_db.py", "cockpit_static/": The Pi-Cockpit, a small web app for the headless Pi: status overview, job buttons and a read-only database browser (see [Pi-Cockpit](#pi-cockpit)).
- "cockpit@.service": The systemd template unit of the Pi-Cockpit (the instance name is the user that runs the jobs).
- "mac_app/": The Pi-Cockpit Mac app: switches Tailscale on, shows the Pi-Cockpit in its own window and switches Tailscale off again when it is closed (see [Mac App](#mac-app)).
- "test_cockpit_db.py", "test_cockpit_jobs.py", "test_cockpit_status.py", "test_cockpit_app.py": Unit tests for the Pi-Cockpit's read-only query building and account check, the job allowlist and the refusal to start a running job, the status logic and the same-origin check for job starts (no database, network or real job needed).
- "backup.py": The nightly database backup with rotation and a Telegram off-site copy (see [Backup](#backup)).
- "test_backup.py": Unit tests for the backup's rotation, verification and failure handling (database and network are mocked).
- "migrate_to_english.py": One-time, in-place upgrade of an existing database from the former German table, column and value names to the English ones (see [Upgrading from the German names](#upgrading-from-the-german-names)); "test_migrate_to_english.py" tests its planning and checks without a database.
- "docs/name-mapping.md": The complete list of old (German) and new (English) names of tables, columns, stored values and scripts.
- "schema.sql": The database blueprint containing the relational table structure (tables `apewisdom_daily`, `collector_run`, `borrow_snapshot`, the market data tables and the FINRA tables, see [Database Tables](#database-tables)).
- "Grafana_Dashboard.json": The blueprint for the Grafana visualization layer.
- "requirements.txt": A list of all Python dependencies required to run the project.

## Data Collector Behavior
The apewisdom.io API only returns the current snapshot, so a day that is not collected cannot be fetched later. The collector is therefore built to make the most of each run:
- All pages: the API serves 100 tickers per page and reports the total (`count`) and the number of pages (`pages`) with every page. The collector fetches page 1, then pages 2 to `pages` with a 2-second pause between them, and stores every ticker of the day (typically 500 to 1,200), not only the top 100. A ticker that appears on two pages (the ranking can shift while the pages are fetched) keeps its first, best-ranked entry.
- Incomplete runs are stored, not dropped: page 1 is mandatory, but a later page that still fails after its own short retry (3 attempts) is left out. The pages that were fetched are stored, the run is marked `partial` in the run log and the Telegram message names the missing pages. A complete day with a missing tail is better than a lost day.
- One malformed entry does not cost the day: before the insert, every result is checked against the table's columns. A name longer than 100 characters is truncated to 100. A result whose ticker is empty or longer than 10 characters, or whose rank, mentions, upvotes or 24h-ago values are not JSON integers that fit an `INT` column (a number sent as a string counts as invalid; only `mentions_24h_ago` may be empty), is left out, as is any result whose check fails unexpectedly; the remaining rows are stored, the run is marked `partial` and the dropped tickers are named in the run log and the Telegram message.
- Run log: every run, also a failed or skipped one, is recorded in the `collector_run` table with its UTC start and end time, the API's `count` and `pages`, the pages fetched, the rows written and its status (`ok`, `partial`, `failed`, `skipped`).
- Retries with backoff: network errors (for example a temporary DNS failure) are retried for about 25 minutes, and every request has a timeout so a hanging connection cannot block the run. A database that is not reachable yet (for example right after a reboot) is retried for about 4 minutes.
- Telegram notifications: a successful run sends a message with the number of rows written, the pages fetched and the API's `count` (for example `Update done: 529 rows stored in MySQL! (6/6 pages, count 529)`). A run that still fails after all retries sends a message with a short error reason. A failure to send the Telegram message never changes the outcome of the run.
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
The schema only creates tables that do not exist yet, so importing it again into an existing database does not touch the stored data. An installation that still uses the former German table names is upgraded with `migrate_to_english.py` first (see [Upgrading from the German names](#upgrading-from-the-german-names)); importing `schema.sql` before that would add empty tables next to the old ones. When updating an existing installation, import it again before running the new version of the scripts: it adds the tables that are missing (`collector_run`, `borrow_snapshot`, for the market data `price_daily`, `corporate_action`, `shares_snapshot`, `edgar_shares`, `ticker_cik` and `mcap_reconstructed`, and for the FINRA short data `finra_short_volume` and `finra_short_interest`).

Recommended: instead of `root`, use a dedicated database user with only the privileges the scripts need (all collectors, the market data jobs, the FINRA job and the backfills need only `SELECT` and `INSERT` on all tables, never `UPDATE` or `DELETE`; the FastAPI backend and Grafana only `SELECT`), for example:
```sql
CREATE USER 'apewisdom'@'localhost' IDENTIFIED BY 'your_password';
-- covers every table, including the market data and FINRA tables added later
GRANT SELECT, INSERT ON apewisdom_database.* TO 'apewisdom'@'localhost';
```

### Database Tables
- `apewisdom_daily`: one row per ticker per day (primary key `Date`, `Ticker`) with rank, name, mentions, upvotes, and rank and mentions 24 hours earlier. Until the all-pages collector was introduced only the top 100 were stored; since then every ticker of the all-stocks list is. The historic top-100 view of any day is ``WHERE `Rank` <= 100`` (the backticks are needed on MySQL 8, where `RANK` is a reserved word; MariaDB also accepts it without them). The first `apewisdom` entry in `collector_run` marks the first day with all pages.
- `collector_run`: one row per run of a collector job (`apewisdom`, `borrow_1605`, `borrow_2145`, `prices`, `edgar`, `shares`, `finra`, `backfill_prices`, `backfill_mcap`, `backfill_finra`), including failed and skipped runs: collection day (`collection_date`; for `prices`, `shares` and `finra` the US day, for `edgar` the EDGAR index day), UTC start and end, status (`ok`, `partial`, `failed`, `skipped`), the API's `count` and `pages`, pages fetched (`pages_ok`), rows written (`rows_written`), the source's own timestamp (`source_timestamp`, e.g. the IBKR file header) and a remark (`remark`; runs logged before the switch to English names keep their German remarks).
- `borrow_snapshot`: one row per ticker, day and slot (primary key `Date`, `Ticker`, `slot`) from the Interactive Brokers short-stock file: file time in New York time (`file_time_et`), whether IBKR lists the ticker (`in_file`; 0 means not borrowable or not listed there), shares available (`available`; IBKR caps the figure at `>10000000`, stored as 10000000 with `available_capped` = 1), borrow fee and rebate in % p.a. (`fee_pct`, `rebate_pct`; `NA` is stored as NULL), the IBKR contract id and the UTC download time.
- `price_daily`: unadjusted day prices (open, high, low, close, volume, VWAP, number of trades) per US trading day and ticker (primary key `Date`, `Ticker`, `source`), for the tickers collected that day plus SPY and IWM, in the ApeWisdom spelling (`BRK.B`). `source` is `massive` for the nightly job and `massive_backfill` for the backfill; `reconstructed` is 1 for rows fetched after the evening of the trading day (backfill, or a manual catch-up run). A backfilled row never replaces a live one: both can exist for the same day.
- `corporate_action`: splits (`split_from` old shares become `split_to` new ones, on the execution date `effective_date`) and cash dividends (`amount` per share in `currency`, on the ex-date `effective_date`; `kind` is `split` or `dividend`) of every ticker ever collected, with the same `source` / `reconstructed` marks. Several dividends of a ticker on the same ex-date in one currency are summed.
- `shares_snapshot`: what Massive's Ticker Overview reported on the fetch day (primary key `Date`, `Ticker`, `source`): shares outstanding of the share class (`shares`), weighted shares (`shares_weighted`), the vendor's market cap (for checks), the listing date (`list_date`) and the ticker type (`ticker_type`, e.g. `CS` common stock, `ETF`). `Date` is the US date of the fetch, so it lines up with that evening's price. Empty values mean Massive had no share data (ETF, fund, unknown ticker). This is the vendor's view on that day, not a filing date.
- `edgar_shares`: share counts from SEC EDGAR XBRL filings (cover-page `dei:EntityCommonStockSharesOutstanding`, and the balance-sheet `us-gaap:CommonStockSharesOutstanding`) per CIK, filing (`accn`), concept (`concept`) and as-of date (`period_end`), with the share count (`shares`), the filing date `filed` and the form (`form`): strictly point-in-time, a value is known from the day after it was filed.
- `ticker_cik`: ticker to SEC CIK, from SEC's company ticker list, for the collected tickers; a new row (from `valid_from`) is added when a ticker first appears or its CIK changes.
- `mcap_reconstructed`: the market cap of past days **computed** by `backfill_mcap.py`, not observed: point-in-time share count times unadjusted close, with the method (`method`), the share source (`shares_source`), the day the count became public (`shares_known_from`) and whether its split basis was corrected (`split_corrected`). Only the backfill writes it, and it is never mixed with the live tables.
- `finra_short_volume`: FINRA Reg SHO daily short sale volume per US trading day and ticker (primary key `Date`, `Ticker`), for the tickers collected that day plus SPY and IWM, in the ApeWisdom spelling: shares sold short (`short_volume`), the part marked short exempt (`short_exempt_volume`) and all shares traded (`total_volume`), each only in the trades reported to FINRA's facilities (off-exchange trades, see [FINRA Short Data](#finra-short-data)), and the reporting facilities (`market`, `O` for OTC stocks). `reconstructed` is 1 for rows fetched afterwards (backfill, or a missed day caught up).
- `finra_short_interest`: FINRA consolidated short interest (exchange-listed and OTC) per settlement date and ticker (primary key `settlement_date`, `Ticker`), for the tickers collected up to the time the file was fetched plus SPY and IWM (a ticker collected for the first time later is added for the newest published settlement date by the nightly run and for every older one by a rerun of the backfill), as FINRA delivers it: open short position in shares (`short_interest`) and at the previous settlement date (`short_interest_prev`), FINRA's average daily volume (`avg_daily_volume`) and days to cover (`days_to_cover`; 999.99 when there was no volume), the market (`market`), whether the previous cycle was revised (`revised`) or a split took place (`split`), **the publication date `published`: a value must not be used before that day**, the CDN file time (`file_time_utc`) and `reconstructed` (1 = backfill, or a ticker added afterwards).

### 2. Environment Variables:
Create a .env file in the project based on the following example to store your local passwords, token and ID:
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

Make sure to replace "<your_project_path>" with the correct path to your project folder.

Add the borrow snapshot (see [Borrow Snapshot](#borrow-snapshot)) at 16:05, right after the mention snapshot, and at 21:45, shortly before the US market close (both Europe/Berlin):
```text
5 16 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/borrow.py --slot 1605 >> /<your_project_path>/cron.log 2>&1
45 21 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/borrow.py --slot 2145 >> /<your_project_path>/cron.log 2>&1
```

Add the market data jobs (see [Market Data](#market-data)) at 02:30 and 02:40 Berlin time, after Massive publishes the US day (20:15 New York time) and around the 03:00 backup, and the FINRA short data job (see [FINRA Short Data](#finra-short-data)) before them at 02:20:
```text
20 2 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/finra.py >> /<your_project_path>/cron.log 2>&1
30 2 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/market_data.py >> /<your_project_path>/cron.log 2>&1
40 2 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/shares.py >> /<your_project_path>/cron.log 2>&1
```

Optionally, add a later fallback run (here at 6PM). Since the script exits without fetching when the day's data is already stored, this run only collects data when the 4PM run failed; the 4PM data is never overwritten. Note that data collected by the fallback run is a 6PM snapshot:
```text
0 18 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/ApeWisdom.py >> /<your_project_path>/cron.log 2>&1
```

## Upgrading from the German names
Until December 2026 the tables, columns, stored values and several scripts had German names (for example `daten_sammlung`, `sammel_lauf`, `leihe.py`, status `teilweise`). [docs/name-mapping.md](docs/name-mapping.md) lists every old and new name. An existing installation is upgraded in place: `migrate_to_english.py` renames the tables (`RENAME TABLE`) and columns (`ALTER TABLE ... RENAME COLUMN`) and maps the stored status, job, kind and method values (`UPDATE`); no data is copied, dropped or reloaded, and the remarks of runs logged before keep their German text. It needs MariaDB 10.5.2 or later (or MySQL 8). It compares the row count of every table before and after, can be run again safely (a second run reports "Nothing to do") and refuses, before it changes anything, when the database is in a state it does not expect.

Deploy checklist, on the Pi as the user whose crontab runs the jobs, in the project folder (the project folder is now `~/project`; step 3 moves an installation from `~/projekt`):
1. Stop everything that uses the database: comment out the project's lines with `crontab -e` (first save a copy with `crontab -l > ~/crontab-before-english-names.txt`), then stop the Pi-Cockpit, the FastAPI backend and Grafana, and make sure no job is still running:
   ```bash
   sudo systemctl stop cockpit@<user>
   pkill -f "uvicorn api:app"      # or stop the service that runs start_api.sh
   sudo systemctl stop grafana-server
   pgrep -af "ApeWisdom.py|leihe.py|marktdaten.py|aktien.py|finra.py|backfill_|backup.py"   # must print nothing
   ```
2. Back up the database to a file that the backup rotation never deletes, and check it ends with `-- Dump completed`:
   ```bash
   mysqldump --single-transaction apewisdom_database | gzip > ~/backup/before-english-names.sql.gz
   gunzip -c ~/backup/before-english-names.sql.gz | tail -n 1
   ```
3. Move the project folder, update the code and recreate the venv (a moved venv keeps the old folder in the first line of its scripts, so it is built again):
   ```bash
   mv ~/projekt ~/project
   cd ~/project
   git pull
   rm -rf venv
   python3 -m venv venv
   venv/bin/pip install -r requirements.txt
   ```
4. Migrate (first show the plan, then run it; it prints the row counts before and after, all must say `ok`):
   ```bash
   sudo python3 migrate_to_english.py --dry-run
   sudo python3 migrate_to_english.py
   sudo python3 migrate_to_english.py      # check: "Nothing to do"
   ```
   `sudo` lets the `mariadb` client log in as the database's root through the unix socket; the collectors' own account may only `SELECT` and `INSERT`.
5. Swap the crontab entries: in `crontab -e`, uncomment the lines, change the folder in every path to `~/project` (for example `/home/<user>/project/venv/bin/python3 /home/<user>/project/ApeWisdom.py >> /home/<user>/project/cron.log`, also in the backup line) and replace the old script names, `leihe.py` with `borrow.py` (both slots), `marktdaten.py` with `market_data.py` and `aktien.py` with `shares.py`, so they read as in [Automation](#4-automation-cronjob) (`ApeWisdom.py`, `finra.py` and `backup.py` keep their names).
6. Point the system services to the new folder: if the FastAPI backend runs as a service, change the path to `start_api.sh` (and its `WorkingDirectory`, if set) in its unit file with `sudo systemctl edit --full <its name>`. Then install the new `cockpit@.service`, which expects `~/project`:
   ```bash
   sudo cp cockpit@.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```
7. Restart the services. The Pi-Cockpit now keeps the output of jobs started from it in `cockpit_runs/`; the old `cockpit_laeufe/` folder is no longer read and can be deleted.
   ```bash
   sudo systemctl start cockpit@<user>
   ./start_api.sh &                 # or start its service
   sudo systemctl start grafana-server
   rm -rf cockpit_laeufe
   ```
8. Re-import the Grafana dashboard: in Grafana, Dashboards > New > Import, upload `Grafana_Dashboard.json` and overwrite the existing "ApeWisdom" dashboard (its queries now read `apewisdom_daily`). Panels or queries of your own that use the old names must be changed by hand, see [docs/name-mapping.md](docs/name-mapping.md).
9. Check: the Pi-Cockpit's status page shows the last runs of every job (the history carries over under the new job names), and `curl -s "http://localhost:8000/ticker/GME/range"` answers.

If something goes wrong, restore the backup into an emptied database (`sudo mariadb -e 'DROP DATABASE apewisdom_database; CREATE DATABASE apewisdom_database'`, then `gunzip -c ~/backup/before-english-names.sql.gz | sudo mariadb apewisdom_database`), go back to the previous version of the code (`git checkout` the commit before), move the folder back (`mv ~/project ~/projekt`) and recreate its venv as in step 3, reinstall that version's `cockpit@.service` as in step 6, undo the change to the FastAPI unit and put the saved crontab back (`crontab ~/crontab-before-english-names.txt`).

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
"borrow.py" archives how easy it is to borrow (short) the collected tickers. Interactive Brokers publishes its short-stock list `usa.txt` anonymously (no account needed) with the borrow fee, the rebate and the shares available per symbol, but keeps no history: a day that is not archived is lost.

What one run (`--slot 1605` or `--slot 2145`) does:
1. If today's slot already has rows in `borrow_snapshot`, the slot is done: it exits with status 0 without downloading anything (run status `skipped`). Otherwise it reads the tickers stored for today in `apewisdom_daily`, plus the benchmarks SPY and IWM (a ticker longer than the 10-character column is skipped).
2. Downloads `https://www.interactivebrokers.com/shortstock/usa.txt` (fallback: anonymous FTP from `ftp2.interactivebrokers.com`) with a timeout, and checks that the file is complete: it must start with `#BOF|date|time` and end with `#EOF|n`, where n is the number of data lines. Failed or incomplete downloads are retried for about 7.5 minutes.
3. Keeps the USD lines and maps IBKR's class symbols (`BRK B`) to the ApeWisdom spelling (`BRK.B`).
4. Writes one row per ticker into `borrow_snapshot` in a single transaction, and logs the run in `collector_run`. A ticker missing from the file is stored with `in_file` = 0. Rows are never updated, and a stored slot is never added to: a later run of the same slot (for example a manual run after the 18:00 fallback collection) stores nothing. Tickers collected by the 18:00 fallback run are covered by the 21:45 slot.
5. Sends a Telegram message only if the run fails, and then exits non-zero.

If no tickers are stored for today yet and the day's collector run has not logged its outcome in `collector_run`, the collector may still be retrying: the run then checks again every 2 minutes for up to 30 minutes. If the collection failed (or is still missing after that), it stores only the benchmarks (status `skipped`); the collector reports its own failure.

The fee is IBKR's indicative rate for its own customers; other brokers may charge differently.

## Market Data
Prices, corporate actions and share counts for the collected tickers come from Massive (formerly Polygon.io), Stocks Basic plan, and from SEC EDGAR. The free Massive plan allows automated use for your own personal research (no redistribution), 5 calls per minute, and serves 2 years of history. All Massive calls of all scripts share one pacing rule (at least 13 seconds apart, coordinated between processes through a lock file), so jobs running at the same time stay within the limit together.

### Nightly prices: market_data.py (02:30)
The trading day is taken from New York time: at 02:30 Berlin it is 20:30 (in the weeks of the daylight-saving offset 21:30) in New York, after Massive's day data is out (20:15 New York time), so the run gets the US day just ended; a run before 20:15 New York time gets the day before.
1. `prices`: Massive Grouped Daily of that day (all US tickers in one call, unadjusted with `adjusted=false`, OTC included) is filtered to the tickers stored in `apewisdom_daily` for the same day (the 16:00 Berlin collection is 10:00 in New York that trading day) plus SPY and IWM, and stored in `price_daily`. Share classes are matched across spellings (`BRK.B`, `BRK-B`) and stored in the ApeWisdom spelling. Splits and dividends of the last 7 days (late announcements are caught; stored ones are skipped) for every ticker ever collected go into `corporate_action`. An empty Grouped Daily (weekend, holiday) is logged as `skipped`, not as an error; on a weekday it is asked again after 5 and 10 minutes first. A day that is stored already is not fetched again.
2. `edgar`: SEC's daily filing index of the previous days is read; for every collected ticker whose company (CIK, from SEC's ticker list in `ticker_cik`) filed a 10-Q, 10-K, 20-F or 40-F (or an amendment), the share counts of its XBRL companyfacts go into `edgar_shares` with their filing date. The job writes one `collector_run` row per EDGAR index day it handles (these rows mark the day as done) and none when no index day is due; a weekday whose index is not published yet is tried again on the next run (up to 3 days, then it counts as a holiday). Missed days of the last week are caught up.

Telegram messages are sent only for a failed or partial job; the exit status is non-zero when a job failed. A missed day can be fetched by hand later (its rows are then marked `reconstructed` = 1):
```bash
python3 market_data.py --date 2026-12-18
```

### Share Count Rotation
"shares.py" (02:40) stores Massive's Ticker Overview (shares outstanding, the vendor's market cap, listing date, type) in `shares_snapshot`. Massive answers one ticker per call at 5 calls per minute, so the tickers of the newest collection day are asked in a rotation. A ticker is asked **daily** when any of these holds (thresholds are constants at the top of `shares.py`):
- `DAILY_MCAP_LIMIT`: its last known market cap is below $10B;
- `VOL_LIMIT` / `BIG_MOVE`: over the last `VOL_WINDOW` = 20 trading days in `price_daily` its annualized close-to-close volatility is above 60%, or one day moved by 10% or more (closes are corrected for splits; at least `VOL_MIN_RETURNS` = 5 day returns are needed for the volatility);
- `NEW_LISTING_DAYS`: it was listed less than 365 days ago (the Ticker Overview's `list_date`; recent IPOs have too little price history for the volatility test);
- no share count is stored for it yet (never asked, or Massive gave none although the ticker is a company share; ETFs, funds and tickers Massive does not know never get one and are asked at the slower pace).

All other tickers are asked every `OTHER_INTERVAL_DAYS` = 3 days. Each night's queue starts with the never-asked tickers; every other due ticker follows by how overdue it is: days since its last fetch divided by its class interval (1 for daily tickers, 3 for the others), highest first, on a tie the daily ticker first. A calm large cap two intervals behind therefore outranks a daily ticker asked yesterday, and neither class starves the other. The run stops before 06:30 Berlin (`RUN_END`; a manual run at another time after at most 4 hours); tickers not reached carry over to the next night and move up as they grow more overdue. Because of Massive's limit of 5 calls per minute, on days with many tickers the daily class may only be refreshed every 2nd day. The run is logged as `shares` in `collector_run`; Telegram reports it only if it failed, a ticker failed, a never-asked ticker was not reached before the deadline, or a ticker not reached has gone unfetched for more than 2x its class interval (`STALE_FACTOR`: daily tickers more than 2 days, the others more than 6). Any other carry-over is normal: the run stays `ok` and its remark gives the carried-over count. A ticker without shares (ETF) is stored with empty values and is not an error.

### Backfills (run once, by hand)
Both are idempotent and resumable (stored keys are skipped, nothing is overwritten) and log one `collector_run` entry per run. Run them after the market data tables exist, prices first:
```bash
source venv/bin/activate
python3 backfill_prices.py            # prices from 2025-11-11 to the day before the newest US day
python3 backfill_mcap.py             # reconstructed market cap for every stored price day
```
- `backfill_prices.py [--from YYYY-MM-DD] [--to YYYY-MM-DD]`: Grouped Daily for every weekday of the range, filtered like the nightly job (the tickers collected that day plus SPY and IWM), into `price_daily` with `source` = `massive_backfill` and `reconstructed` = 1. Tickers delisted later are included for the days they traded. Splits (from 400 days before the range, as the market cap reconstruction needs them) and dividends of the range go into `corporate_action`, marked the same way. At 5 calls per minute the ~280 trading days take about an hour; progress and the remaining time are printed. A day that already has backfilled rows is skipped without a call, so an interrupted run (Ctrl-C) simply continues when started again. **Massive's free plan reaches back 2 years: data from November 2025 drops out around November 2027, so run the backfill before then.**
- `backfill_mcap.py [--from YYYY-MM-DD] [--to YYYY-MM-DD]`: first fetches the EDGAR share-count history (companyfacts) of every collected ticker's company into `edgar_shares` (companies that already have facts are skipped), then computes the market cap of each stored price day into `mcap_reconstructed` only (method `round2_edgar_v1`). **These values are computed, not observed.** The method follows the round-2 research method without its yfinance part:
  - share count: the cover-page count, or for companies without one the balance-sheet count (share classes of one filing summed); a count is used from the day after its filing date (strictly point-in-time), the one with the latest as-of date wins, counts older than 400 days are not used, and the count is carried across the splits between its as-of date and the day;
  - market cap = that count x the unadjusted close of the day; results below $1M are dropped as measurement errors;
  - split basis: a count that lies more than 2x from the median of its 3 neighbours on each side and is brought within 1.5x by the factor of a split within 90 days is corrected and flagged (`split_corrected` = 1). The neighbours include later share counts (never prices), the one known departure from a strict point-in-time view; isolated outliers (more than 40% from both neighbours) are dropped;
  - foreign filers: a company with any share count from a 20-F or 40-F (or an amendment) is skipped, because the basis of its count is unknown (for ADRs EDGAR counts ordinary shares, not the traded ADS). The rule is part of method `round2_edgar_v1` and depends only on the EDGAR facts, so the result does not depend on when the script runs or on other tables. Skipped tickers are listed in the output and the run log.

  Massive's Ticker Overview is not used for the past: asked for a past date it places SEC values by their period end instead of their filing date (look-ahead).

## FINRA Short Data
"finra.py" adds two free FINRA datasets for the collected tickers. Both come from FINRA's public CDN (`cdn.finra.org`, no account, no key), are free for your own non-commercial use under [FINRA's terms of use](https://www.finra.org/terms-of-use) and reach back years, so the whole period since 2025-11-11 can be filled in afterwards (unlike the IBKR borrow file, which keeps no history). Requests carry the project's generic User-Agent and are paced (1 second before each).

**What the data means, and what it does not mean.** Neither dataset is borrow data: they say nothing about the borrow fee or how many shares can be borrowed (that is `borrow_snapshot`, only from 2026-12-22 on). They show how heavily a stock is shorted, as context for the borrow question:
- **Short volume** (`finra_short_volume`, daily): of the trades reported to FINRA's trade reporting facilities that day (off-exchange trading: wholesalers, dark pools; for OTC stocks the OTC Reporting Facility), how many shares were sold short. It is trading volume, not a position: much of it comes from market makers selling short to fill customer buy orders and covering within the day. `total_volume` is only the volume reported to FINRA, not the stock's whole market volume (trades on the exchanges themselves are missing), so the ratio `short_volume / total_volume` is a share of off-exchange volume; across all stocks its median is around 45% (one sample day), so a high ratio alone does not mean anyone bets against the stock. Use it for changes over time and comparisons, not as "x% of all trading was short".
- **Short interest** (`finra_short_interest`, twice a month): the open short positions brokers report to FINRA at the settlement date (the 15th and the month end, or the trading day before), for exchange-listed and OTC stocks. FINRA publishes it 7 trading days after the settlement date (`published`; the rule gives every date of FINRA's published schedules for 2025 to 2027), so it is 1-2 weeks old when it becomes public. **Use a value only from `published` on**, and to be safe from the following trading day, like the EDGAR share counts. FINRA's CDN file usually appears some days after the publication date (`file_time_utc` is its time).

### Nightly run: finra.py (02:20)
The trading day is taken from New York time: at 02:20 Berlin it is 20:20 (in the weeks of the daylight-saving offset 21:20) in New York, after FINRA's daily files are out (about 17:15 New York time), so the run gets the US trading day just ended; on a weekend or a market holiday (NYSE calendar) it is the trading day before, which is stored already.
1. Short volume: FINRA's two daily files of that day, `CNMSshvol<YYYYMMDD>.txt` (exchange-listed stocks) and `FORFshvol<YYYYMMDD>.txt` (OTC stocks), are checked (header line, and a last line with the number of data lines) and filtered to the tickers stored in `apewisdom_daily` for the same day plus SPY and IWM. FINRA writes share classes as `BRK/B`; they are stored in the ApeWisdom spelling `BRK.B`. Trading days of the last 10 days that are not stored yet (a missed night, or a file that was late) are caught up and marked `reconstructed` = 1. A collected ticker without off-exchange trades that day has no row.
2. Short interest: every settlement date published in the last 30 days that is not stored yet is fetched from `shrt<YYYYMMDD>.csv` and stored for every ticker collected so far plus SPY and IWM. If a wanted ticker has no row for the newest published settlement date (it was collected for the first time after that file was stored, or FINRA's file does not list it), that one file is downloaded again and the tickers now found are added with `reconstructed` = 1; this is at most one extra download per night and is noted in the run remark (since some collected tickers are never in FINRA's file, it usually happens every night). The file writes share classes without separator (`BRKB`); a dotted ticker (`BRK.B`) is matched to that symbol only on NYSE or AMEX, the markets where the file lists share classes (elsewhere a joined symbol is another security, e.g. `BRKC` on ARCA is an ETF).

The run writes one `collector_run` row (job `finra`, `collection_date` = the trading day) and is `skipped` when there is nothing new: a weekend or holiday, everything stored already, or a file not published yet (that is tried again by the next run). Rows are written with plain `INSERT`s and never updated. Telegram is used only when something failed or is overdue (a daily file still missing 3 trading days later, a short interest file still missing on the CDN 14 days after its publication date): status `partial` when other data was stored, else `failed` (exit status 1). A single missed day can be fetched by hand with the backfill (marked `reconstructed` = 1):
```bash
python3 backfill_finra.py --from 2026-12-18 --to 2026-12-18
```

### Backfill: backfill_finra.py (run once, by hand)
After `schema.sql` has created the FINRA tables:
```bash
source venv/bin/activate
python3 backfill_finra.py            # 2025-11-11 to the trading day before the newest one
python3 backfill_finra.py --from 2025-11-11 --to 2026-12-21
```
- Short volume: every trading day of the range, filtered like the nightly job (the tickers collected that day plus SPY and IWM).
- Short interest: every settlement date published from `--from` to today, plus the last one published before `--from` (the value current on that day), for every ticker collected so far plus SPY and IWM, with its publication date.

All rows are marked `reconstructed` = 1. A short-volume day that already has rows, and a settlement date with a row for every wanted ticker, is skipped without a download; a settlement date with wanted tickers missing (collected for the first time after it was stored, or not in FINRA's file) is downloaded again and only those tickers are added, so a rerun fills such gaps. Stored keys are never written again, so rows of the nightly job stay as they are and an interrupted run (Ctrl-C) continues when started again. With the request pacing the ~280 trading days take about 15 minutes; progress is printed. The run is logged as `backfill_finra` in `collector_run`; a file missing on the CDN makes it `partial` (reported via Telegram). FINRA keeps years of history, so there is no deadline. The nightly job only looks 10 days (short volume) and 30 days (short interest) back, so run the backfill once after deploying it.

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

The JSON field names are the table's column names (`Date`, `Rank`, `Ticker`, `Name`, `Mentions`, `Upvotes`, `rank_24h_ago`, `mentions_24h_ago`). Since the switch to English names `/all-data` returns `Rank` where it returned `Rang` before; the URL paths did not change.

## Interactive Swagger UI
FastAPI automatically generates a live documentation and testing interface. You can access it in your browser at:
http://<your_raspberry_pi_ip>:8000/docs


## Pi-Cockpit
The Pi-Cockpit is a small web app on the Pi, so that day-to-day checks need neither the Pi's IP address nor a terminal. It has three pages and nothing else: no SQL input, no shell, no file browser and no log viewer.
- **Status**: per collector job the latest run from `collector_run` (status, collection day, start, duration, rows, remark), with partial (`partial`) and failed (`failed`) runs highlighted, and a red "run ... missing" when a run the crontab (see [Automation](#4-automation-cronjob)) should have started is missing. A scheduled run counts as missing once its grace period has passed without a `collector_run` row of that job starting after the scheduled time (finra 02:20 + 90 min, prices 02:30 + 60 min, shares 02:40 until 07:00, apewisdom 16:00 and 18:00 + 45 min, borrow 16:05 and 21:45 + 60 min); a job that is running is never missing, and `edgar` has no fixed rhythm (it logs only when an index day is due), so it is shown but never reported missing. Below: all runs of the last 48 hours, the free disk space, the database size, CPU temperature, uptime and load, and the newest file in the backup folder (`BACKUP_DIR` or `~/backup`), red when last night's backup is missing (from 03:30) and marked when it nears Telegram's 50 MB upload limit.
- **Jobs**: one button per scheduled job, each with its fixed arguments: ApeWisdom.py, borrow.py `--slot 1605`, borrow.py `--slot 2145`, finra.py, market_data.py, shares.py and backup.py. There are no buttons for the backfills and a request carries nothing but the job's id. After a confirmation the job runs exactly like its cronjob (the venv's `python3`, or `/usr/bin/python3` for backup.py, the script's full path, the home directory as working directory and cron's environment) and its output appears in the app while it runs. A job that is already running, also one started by cron or from a terminal, is not started a second time (the process list is checked for the same script with the same arguments; the two borrow slots are separate jobs). The output of the last 50 runs started from the app is kept in `cockpit_runs/` in the project folder (not in `cron.log`).
- **Database**: the tables with their row counts; any table page by page with sorting and a filter per column (text: contains; `=x` exact, `!=`, `>`, `>=`, `<`, `<=`, `a..b` range, `empty` / `!empty` for empty values; numbers as displayed, like `1,234.5`: a period is the decimal point, commas only separate thousands) and a CSV export of the filtered view (text cells starting with `=`, `+`, `-` or `@` get a leading `'` so spreadsheets do not run them as formulas). A ticker page shows everything stored for one ticker: Reddit rank and mentions, prices, borrow fee and availability, FINRA short volume and short interest, share counts, splits and dividends and SEC EDGAR share counts, each with a link to the full, filterable table.

**Read-only by design.** The browser reads the database with its own account that may only `SELECT`. Table and column names are taken only from the live schema (unknown ones are rejected), all values are query parameters, every session is set to `READ ONLY`, and the app refuses to work with an account whose grants allow more than `SELECT` (for example root). Create the account once (MariaDB):
```sql
CREATE USER 'cockpit'@'localhost' IDENTIFIED BY 'your_cockpit_password';
GRANT SELECT ON apewisdom_database.* TO 'cockpit'@'localhost';
```
and add it to `.env`:
```text
RO_DB_USER="cockpit"
RO_DB_PASSWORD="your_cockpit_password"
```
Optional: `RO_DB_HOST` and `RO_DB_PORT` (default `localhost`, 3306). The cockpit does not use `DB_USER` / `DB_PASSWORD`; without `RO_DB_USER` the status page shows the system values only and the database pages show an error.

**Only on the tailnet.** The app listens on `127.0.0.1:8010` only; `tailscale serve` publishes it as HTTPS under the Pi's MagicDNS name to the devices of your tailnet (not to the internet, that would be `tailscale funnel`). Requests that start a job must come from the cockpit's own page (custom header and same origin). There is no login beyond that.

### Deploying the Pi-Cockpit on the Pi
The app needs no new packages (FastAPI, uvicorn, PyMySQL and python-dotenv are in `requirements.txt` already) and runs as its own service next to `api.py` (port 8000) and Grafana (port 3000), which stay as they are.
1. Update the project folder (e.g. `git pull` in `~/project`, the folder name the unit file expects; an installation in the former folder is moved as in [Upgrading from the German names](#upgrading-from-the-german-names)) and create the read-only account and the `.env` entries above.
2. Install and start the service. `cockpit@.service` is a template: the part after `@` is the user whose crontab runs the jobs (the app and the jobs it starts run as this user), and the project is expected in that user's `~/project` (if it lives elsewhere, adjust `WorkingDirectory` and `ExecStart` in the copied file). Replace `<user>` with that user name (`whoami` as that user prints it):
   ```bash
   sudo cp cockpit@.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now cockpit@<user>
   systemctl status cockpit@<user>
   curl -s http://127.0.0.1:8010/api/ping     # {"app":"pi-cockpit"}
   ```
   `KillMode=process` in the unit keeps a job started from the app running when the service restarts.
3. In the Tailscale admin console, enable MagicDNS and HTTPS certificates (DNS page), once per tailnet.
4. Publish the app to the tailnet (persists across reboots):
   ```bash
   sudo tailscale serve --bg 8010
   tailscale serve status        # https://<pi-name>.<your-tailnet>.ts.net/ -> http://127.0.0.1:8010
   ```
   The cockpit is then at `https://<pi-name>.<your-tailnet>.ts.net/` from every device of the tailnet (the first call can take a few seconds while the certificate is issued).

After an update of the cockpit files: `sudo systemctl restart cockpit@<user>`. To remove it: `sudo tailscale serve --https=443 off`, `sudo systemctl disable --now cockpit@<user>`.

Starting it by hand for a test: `venv/bin/python3 -m uvicorn cockpit:app --host 127.0.0.1 --port 8010`.

### Mac App
`mac_app/` builds "Pi-Cockpit.app", which opens the cockpit with one click from the Dock:
1. On launch it switches Tailscale on with the Tailscale CLI (`/Applications/Tailscale.app/Contents/MacOS/Tailscale`, else `tailscale` from Homebrew; if the Tailscale app is not running, it is opened first). If Tailscale is not logged in, the window says so. The app runs the CLI with `TAILSCALE_BE_CLI=1`: the Mac App Store build of that binary acts as the CLI only when it sees a terminal or this variable, and started from the Dock it would otherwise try to start its GUI and fail ("The Tailscale GUI failed to start"). The Homebrew `tailscale` cannot talk to the App Store version's network extension, so with the App Store app installed the app's own binary is the one that works.
2. It waits until the cockpit answers (up to 45 seconds) and shows it in its own window. If the Pi cannot be reached, the window says so and offers "Try Again" and "Change Pi Address …". CSV exports are saved to the Downloads folder.
3. Closing the window quits the app. On quit it switches Tailscale off again, **but only if the app switched it on**; if Tailscale was already on at launch (for example for SSH to the Pi), it stays on.

At the first launch the app asks once for the Pi's machine name in Tailscale (as the Tailscale app shows it, not its IP address: the certificate of `tailscale serve` only covers that name, so an IP address is refused) and stores it; later launches start right away. The cockpit's address is then the HTTPS name of that tailnet device, looked up in `tailscale status`, so no tailnet name has to be entered. A full address (`https://…`) can be given instead. To change it later use "Change Pi Address …" in the app menu, or set it in a terminal:
```bash
defaults write local.apewisdom.pi-cockpit PiHostName <pi-name>                           # Tailscale machine name of the Pi
defaults write local.apewisdom.pi-cockpit CockpitURL https://<pi-name>.<tailnet>.ts.net/  # or a fixed address instead
defaults delete local.apewisdom.pi-cockpit                                               # forget it: asked again at the next launch
```

Build and install (needs only the Command Line Tools, `xcode-select --install`; no Xcode):
```bash
sh mac_app/build.sh                                 # -> mac_app/build/Pi-Cockpit.app
cp -R mac_app/build/Pi-Cockpit.app /Applications/
open /Applications/Pi-Cockpit.app                   # then right-click the Dock icon: Options > Keep in Dock
```
The app is signed ad hoc for this Mac; built locally, it opens without a Gatekeeper warning. The build output is not part of the repository.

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