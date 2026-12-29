# Documentation

The detailed guides of the project. The [main README](../README.md) gives the short overview, and [research/](../research/README.md) holds the studies built on the collected data.

| Guide | Contents |
| --- | --- |
| [setup.md](setup.md) | Preconditions, database, `.env`, Python environment, the crontab and the exact command of every job, running the tests |
| [database.md](database.md) | Every table of `schema.sql` and what its columns mean |
| [collectors.md](collectors.md) | What the scheduled collectors do: ApeWisdom mentions, the borrow snapshot, market data, the share count rotation, the FINRA short data and the hype warning |
| [backfills.md](backfills.md) | The one-time, manual backfills of past prices, market caps and FINRA short data |
| [api.md](api.md) | Starting the FastAPI backend, its endpoints and the Swagger UI |
| [cockpit.md](cockpit.md) | The Pi-Cockpit web app, deploying it on the Pi, and the Mac app |
| [backup.md](backup.md) | The nightly database backup, its cronjob and restoring a backup |
| [updating-to-folders.md](updating-to-folders.md) | Updating an existing installation to the folder layout (new crontab lines, the service change, old files to delete) |

## Architecture and Components
All commands run from the project root (see [setup.md](setup.md#commands-of-every-job)).

`collectors/`: the scheduled jobs that collect data, and their shared code.
- `collectors/ApeWisdom.py`: The data collector script that fetches the JSON API data (all pages of the all-stocks list, 100 tickers per page) and saves it into MariaDB. It includes a Telegram Bot integration for automated daily status notifications (see [Data Collector Behavior](collectors.md#data-collector-behavior)).
- `collectors/borrow.py`: The daily borrow snapshot: availability and borrow fee from Interactive Brokers for the tickers collected that day (see [Borrow Snapshot](collectors.md#borrow-snapshot)).
- `collectors/market_data.py`: The nightly market data job: unadjusted day prices, splits and dividends from Massive, and share counts from SEC EDGAR filings for the collected tickers (see [Market Data](collectors.md#market-data)).
- `collectors/shares.py`: The nightly share count / market cap snapshot from Massive, in a rotation (see [Share Count Rotation](collectors.md#share-count-rotation)).
- `collectors/finra.py`: The nightly FINRA short data job: daily short volume and twice-monthly short interest for the collected tickers (see [FINRA Short Data](collectors.md#finra-short-data)).
- `collectors/hype_warning.py`: The daily Telegram warning about Reddit-hyped stocks below $50M market cap, with their borrow data, and its monthly check against the S&P 500 (SPY) after 20 trading days (see [Hype Warning](collectors.md#hype-warning)).
- `collectors/market_sources.py`: The Massive and SEC EDGAR clients shared by the market data scripts (one pacing rule for all Massive calls).
- `collectors/collector_common.py`: Helpers shared by all collectors (retry with backoff, logging, database connection, Telegram message, run log).

`backfill/`: the scripts that load past data, run once by hand.
- `backfill/backfill_prices.py` and `backfill/backfill_mcap.py`: One-time, manual backfills of past prices and of a reconstructed past market cap (see [Backfills](backfills.md#prices-and-market-cap)).
- `backfill/backfill_finra.py`: One-time, manual backfill of the FINRA short data since 2025-11-11 (see [FINRA backfill](backfills.md#finra-short-data-backfill_finrapy)).

`cockpit/`: the Pi-Cockpit, a small web app for the headless Pi.
- `cockpit/cockpit.py`, `cockpit/cockpit_jobs.py`, `cockpit/cockpit_status.py`, `cockpit/cockpit_db.py`, `cockpit/cockpit_static/`: status overview, job buttons and a read-only database browser (see [Pi-Cockpit](cockpit.md)).
- `cockpit/cockpit@.service`: The systemd template unit of the Pi-Cockpit (the instance name is the user that runs the jobs).

`mac_app/`: The Pi-Cockpit Mac app: switches Tailscale on, shows the Pi-Cockpit in its own window and switches Tailscale off again when it is closed (see [Mac App](cockpit.md#mac-app)).

`tests/`: the unit tests (no database, network or real job needed).
- `tests/test_apewisdom.py`: Unit tests for the collector's paging, retry, notification and insert logic (network and database are mocked).
- `tests/test_borrow.py`: Unit tests for the borrow snapshot's file parsing, download fallback and insert logic (network and database are mocked).
- `tests/test_market_data.py`, `tests/test_shares.py`, `tests/test_backfill.py`: Unit tests for the market data jobs and backfills: trading-day mapping, ticker spelling, Massive pacing and paging, never-overwrite inserts, the price coverage of the top 100 and the backfill rerun that fills gaps, the rotation rules and the market cap reconstruction (network and database are mocked).
- `tests/test_finra.py`: Unit tests for the FINRA job and its backfill: trading calendar, settlement and publication dates, file parsing and symbol spelling, skipped and empty days, never-overwrite inserts and resuming (network and database are mocked).
- `tests/test_hype_warning.py`: Unit tests for the hype warning: the selection rules, the point-in-time and split-safe market cap, the message texts, the check after 20 trading days with splits, squeezes, missing splits, delistings and missing prices, and that no message is sent twice (database and Telegram are mocked).
- `tests/test_cockpit_db.py`, `tests/test_cockpit_jobs.py`, `tests/test_cockpit_status.py`, `tests/test_cockpit_app.py`: Unit tests for the Pi-Cockpit's read-only query building and account check, the job allowlist and the refusal to start a running job, the status logic and the same-origin check for job starts.
- `tests/test_backup.py`: Unit tests for the backup's rotation, verification and failure handling (database and network are mocked).

`research/`: the studies built on the collected data (see [research/README.md](../research/README.md)), each in its own folder with its write-up, one script that recomputes its result files and charts read-only from the database, its offline tests, extra requirements, aggregated results and charts.
- `research/market-cap-curve/`: how new Reddit top-100 stocks did over the next 20 trading days compared with the S&P 500, by market cap. It needs the [price coverage of the top 100](collectors.md#price-coverage-of-the-top-100).

`docs/`: these guides, and the screenshots in `docs/images/`.

Project root:
- `api.py`: A custom FastAPI backend providing endpoints to fetch the historical data of a ticker for a date range (see [api.md](api.md)).
- `start_api.sh`: A helper script that starts the FastAPI backend from the project folder the script is in, with the `venv` in that folder.
- `backup.py`: The nightly database backup with rotation and a Telegram off-site copy (see [backup.md](backup.md)).
- `schema.sql`: The database blueprint containing the relational table structure (tables `apewisdom_daily`, `collector_run`, `borrow_snapshot`, the market data tables, the FINRA tables and the hype warning tables, see [database.md](database.md)).
- `Grafana_Dashboard.json`: The blueprint for the Grafana visualization layer.
- `requirements.txt`: A list of all Python dependencies required to run the project.

Runtime files stay in the project root and are not part of the repository: `.env`, `venv/`, `cron.log`, `backup.log` and `cockpit_runs/`.
