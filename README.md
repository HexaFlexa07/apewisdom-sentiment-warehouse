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
- "ApeWisdom.py": The data collector script that fetches the JSON API data and saves it into MariaDB. It includes a Telegram Bot integration for automated daily status notifications. Transient network and database errors are retried with backoff (the API fetch for about 25 minutes), a failed run sends a Telegram message with the reason and exits with a non-zero status, and once a day's data is stored it is never overwritten: a later run on the same day exits without calling the API.
- "test_apewisdom.py": Unit tests for the collector's retry, notification and insert logic (network and database are mocked).
- "api.py": A custom FastAPI backend providing endpoints to fetch historical data and specific date ranges.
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

Optionally, add a later fallback run (here at 6PM). Since the script exits without fetching when the day's data is already stored, this run only collects data when the 4PM run failed; the 4PM data is never overwritten:
```text
0 18 * * * /<your_project_path>/venv/bin/python3 /<your_project_path>/ApeWisdom.py >> /<your_project_path>/cron.log 2>&1
```

## How to Run
Manually running the data collector:
```bash
source venv/bin/activate
python3 ApeWisdom.py
```

Running the tests (no database or network needed):
```bash
source venv/bin/activate
python3 -m unittest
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


## Future Outlook
While the core functionality of data collection, historicization and API access is fully operational, the following features are planned for future development:
- More API Endpoints: Developing additional, more specialized endpoints 
- Public API Deployment: Moving the backend from a local network environment to a cloud-hosted infrastructure to make the API publicly accessible, including the implementation of API token authentication.
- Advanced Grafana Analytics and views: Expanding the visualization layer to include not only the number of mentions but also upvotes and ranks.