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
- "ApeWisdom.py": The data collector script that fetches the JSON API data and saves it into MariaDB. It includes a Telegram Bot integration for automated daily status notifications.
- "api.py": A custom FastAPI backend providing endpoints to fetch historical data and specific date ranges.
- "backup.py": The nightly database backup with rotation and a Telegram off-site copy (see [Backup](#backup)).
- "schema.sql": The database blueprint containing the relational table structure.
- "Grafana_Dashboard.json": The blueprint for the Grafana visualization layer.
- "requirements.txt": A list of all Python dependencies required to run the project.

## Preconditions
- Linux environment (Raspberry Pi OS)
- Python 3.9+ (including python3-venv)
- MariaDB / MySQL Server
- Grafana

## Setup and Installation
### 1. Database Configuration
Log into your MariaDB server, create a database and import the provided schema:
```sql
CREATE DATABASE apewisdom_db;
```
```bash 
mysql -u your_username -p apewisdom_db < schema.sql
```

### 2. Environment Variables:
Create a .env file in the project based on the following example to store your local passwords, token and ID:
```text
DB_PASSWORD="your_mariadb_password"
TELEGRAM_BOT_TOKEN="your_telegram_bot_token"
TELEGRAM_CHAT_ID="your_telegram_chat_id"
```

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

## How to Run
Manually running the data collector:
```bash
source venv/bin/activate
python3 ApeWisdom.py
```

## Starting the FastAPI Backend
To launch the API server so it can be accessed within your local network (for example by Grafana):
```bash
source venv/bin/activate
uvicorn api:app --host 0.0.0.0 --port 8000
```

## API Endpoints
Once the FastAPI server is running, the following endpoints are available:

GET /ticker/{symbol}/all-data - Fetches the complete historical time-series data for a specific ticker.

GET /ticker/{symbol}/range - Fetches historical data filtered by optional start and end dates (Format: YYYY-MM-DD).

## Interactive Swagger UI
FastAPI automatically generates a live documentation and testing interface. You can access it in your browser at:
http://<your_raspberry_pi_ip>:8000/docs


## Backup
"backup.py" backs up the database once a night. It only needs the system python3 (standard library only) and the MariaDB client tools.

What one run does:
1. Dumps `apewisdom_database` with `mysqldump --single-transaction` and gzips it to `~/backup/apewisdom_database_YYYY-MM-DD.sql.gz`. It logs in exactly like a plain `mysqldump` from cron (your MariaDB client config or the unix socket).
2. Verifies the new file: gzip integrity, a minimum size, and mysqldump's `-- Dump completed` trailer. If the dump or the check fails, nothing is deleted.
3. Sends the file silently (no notification) to the Telegram chat through the existing bot (`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from `.env`). This is the off-site copy: if the SD card dies, the backups are still in the chat.
4. Rotates `~/backup`: keeps the newest 14 daily backups plus the newest backup of each of the last 12 calendar months, and deletes everything older. Only files named `apewisdom_database_YYYY-MM-DD.sql.gz` or the legacy uncompressed `apewisdom_database_YYYY-MM-DD.sql` are touched, so the old pile of uncompressed dumps is thinned by the same rule. Other files in the folder are never deleted.
5. On any failure (dump, verification or upload) it sends a normal Telegram message with the reason and exits non-zero.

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

Run the backup tests (no database or network needed):
```bash
python3 -m unittest discover -s tests
```

## Future Outlook
While the core functionality of data collection, historicization and API access is fully operational, the following features are planned for future development:
- More API Endpoints: Developing additional, more specialized endpoints 
- Public API Deployment: Moving the backend from a local network environment to a cloud-hosted infrastructure to make the API publicly accessible, including the implementation of API token authentication.
- Advanced Grafana Analytics and views: Expanding the visualization layer to include not only the number of mentions but also upvotes and ranks.