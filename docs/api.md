# FastAPI Backend

`api.py` in the project root serves the stored ApeWisdom data over HTTP, for example to Grafana.

## Starting the FastAPI Backend
To launch the API server so it can be accessed within your local network (for example by Grafana), from the project root:
```bash
source venv/bin/activate
uvicorn api:app --host 0.0.0.0 --port 8000
```
`start_api.sh` does the same from any working directory: it changes into the project folder it lies in and uses the `venv` there (`./start_api.sh`).

## API Endpoints
Once the FastAPI server is running, the following endpoints are available. Both accept the optional query parameters `start` and `end` (Format: YYYY-MM-DD); without them they return the last 30 days up to today. The ticker symbol is case-insensitive.

GET /ticker/{symbol}/all-data - Fetches all stored columns (rank, name, mentions, upvotes, rank and mentions 24h ago) of a specific ticker for the date range.

GET /ticker/{symbol}/range - Fetches only the date and the number of mentions of a specific ticker for the date range.

Example: `GET /ticker/AAPL/range?start=2026-01-01&end=2026-03-31`

The JSON field names are the table's column names (`Date`, `Rank`, `Ticker`, `Name`, `Mentions`, `Upvotes`, `rank_24h_ago`, `mentions_24h_ago`). Since the switch to English names `/all-data` returns `Rank` where it returned `Rang` before; the URL paths did not change.

## Interactive Swagger UI
FastAPI automatically generates a live documentation and testing interface. You can access it in your browser at:
http://<your_raspberry_pi_ip>:8000/docs

