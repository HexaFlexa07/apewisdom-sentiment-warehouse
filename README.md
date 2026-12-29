# Automated Reddit Stock Sentiment Historicization via FastAPI

### Motivation
This Project emerged from the conviction that social media sentiment (specifically forum mentions and upvotes on Reddit) has a significant, short-term influence on the volatility and price development of modern financial instruments.

### The Problem
The platform apewisdom.io provides this sentiment data via its API endpoints. These responses only represent current snapshots of the past 24 hours. A single, isolated dataset cannot capture dynamics or trend developments over time, and historical time-series data is not provided by the API. 

### The Solution
To be able to analyze these market dynamics over the long term, this project implements a Relational Data Warehouse. Through a daily, automated script, the data is fetched and historicized to build a consistent database. This historical data storage enables analyses of trends, correlations, and market participant behavior either visually via a Grafana dashboard or programmatically through statistical models using the custom FastAPI interface.

Next to the daily Reddit mentions, nightly jobs store the borrow fee and availability from Interactive Brokers, prices, splits, dividends and share counts from Massive and SEC EDGAR, and FINRA short data for the collected tickers. On trading days a Telegram message warns about Reddit-hyped stocks below $50M market cap, which in the past mostly did worse than the S&P 500, and checks the warnings once a month. A small web app on the Pi, the Pi-Cockpit, shows the job status, starts jobs and browses the database read-only.

## Research
The warehouse is the base of small studies in [research/](research/README.md), each with one script that recomputes its result files and charts from the project's own tables. The first, [market-cap-curve](research/market-cap-curve/README.md), finds that of 92 new entries (signals) of stocks below $50M market cap into the Reddit top 100 from December 2025 to November 2026, 82 % did worse than the S&P 500 over the next 20 trading days (median: 30 points worse), while from about $100M up there was no pattern. This is an association in past data, not a forecast.

![20-day return minus the S&P 500 by market cap](research/market-cap-curve/figures/curve.png)

![Grafana Dashboard Example for Apple Inc.](docs/images/Grafana_Dashboard_AAPL-1.png)

![Grafana Dashboard Example for Microsoft Corp.](docs/images/Grafana_Dashboard_MSFT-1.png)

## Folders
| Folder / file | Contents |
| --- | --- |
| `collectors/` | The scheduled jobs that collect data (ApeWisdom mentions, borrow snapshot, market data, share counts, FINRA short data), the daily hype warning, and their shared code |
| `backfill/` | The scripts that load past data once, by hand |
| `cockpit/` | The Pi-Cockpit web app for the Raspberry Pi and its systemd unit |
| `mac_app/` | The Pi-Cockpit Mac app |
| `tests/` | The unit tests (no database or network needed) |
| `research/` | The studies built on the collected data: write-up, script, aggregated results and charts |
| `docs/` | The detailed guides and the screenshots |
| `api.py`, `start_api.sh` | The FastAPI backend and its start script |
| `backup.py` | The nightly database backup |
| `schema.sql` | The database tables |
| `Grafana_Dashboard.json` | The Grafana dashboard |
| `requirements.txt` | The Python dependencies |

Every file is described in [docs/README.md](docs/README.md#architecture-and-components).

## Setup
Needs Raspberry Pi OS (or another Linux), Python 3.9+ with python3-venv, MariaDB / MySQL and Grafana. In short:
1. Create the database `apewisdom_database` and import the tables: `mysql -u your_username -p apewisdom_database < schema.sql`.
2. Put the database user, password and Telegram bot settings into a `.env` file in the project root.
3. Create the virtual environment in the project root: `python3 -m venv venv && venv/bin/pip install -r requirements.txt`.
4. Add the cronjobs.

The full steps, every `.env` setting and the crontab lines are in [docs/setup.md](docs/setup.md).

## Running
Every script runs as a module **from the project root**, by hand, from cron and from the Pi-Cockpit alike:
```bash
cd /<your_project_path>
venv/bin/python3 -m collectors.ApeWisdom              # collect today's Reddit mentions
venv/bin/python3 -m collectors.borrow --slot 1605     # one of the nightly or daily jobs
venv/bin/python3 -m backfill.backfill_prices          # a backfill, once
./start_api.sh                                        # the FastAPI backend on port 8000
venv/bin/python3 -m unittest                          # the tests
```
The command of every job is listed in [docs/setup.md](docs/setup.md#commands-of-every-job).

An installation from before the folder layout needs new crontab lines and an updated cockpit service once: see [docs/updating-to-folders.md](docs/updating-to-folders.md).

## Documentation
- [Setup and running](docs/setup.md): database, `.env`, Python environment, crontab, the command of every job, tests
- [Database tables](docs/database.md)
- [Collectors](docs/collectors.md): ApeWisdom mentions, borrow snapshot, market data, share count rotation, FINRA short data, hype warning
- [Backfills](docs/backfills.md)
- [FastAPI backend](docs/api.md): endpoints and Swagger UI
- [Pi-Cockpit and Mac app](docs/cockpit.md)
- [Backup](docs/backup.md)
- [Updating an existing installation to the folder layout](docs/updating-to-folders.md)
- [Research](research/README.md): the studies built on the collected data

## Future Outlook
While the core functionality of data collection, historicization and API access is fully operational, the following features are planned for future development:
- More API Endpoints: Developing additional, more specialized endpoints 
- Public API Deployment: Moving the backend from a local network environment to a cloud-hosted infrastructure to make the API publicly accessible, including the implementation of API token authentication.
- Advanced Grafana Analytics and views: Expanding the visualization layer to include not only the number of mentions but also upvotes and ranks.
