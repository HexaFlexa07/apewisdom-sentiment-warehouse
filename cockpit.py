"""Pi-Cockpit: a small web app for the headless Raspberry Pi.

Three functions, nothing else:
  * Status: the collectors' latest runs (sammel_lauf), missing runs, disk,
    database size, CPU temperature, uptime and the latest backup;
  * Jobs: start one of the fixed jobs of cockpit_jobs.JOBS (exactly as cron
    does) and follow its output;
  * Database: browse the tables read-only, filter, sort, look up a ticker and
    export CSV.
There is no SQL input, no shell, no file browser and no log viewer.

It runs as its own service next to api.py (see cockpit.service and the
README), listens on 127.0.0.1 only and is published to the tailnet with
`tailscale serve`. The database is read with a separate SELECT-only account
(RO_DB_USER / RO_DB_PASSWORD in .env, see cockpit_db.py).

Start by hand:  venv/bin/python3 -m uvicorn cockpit:app --host 127.0.0.1 --port 8010
"""

from __future__ import annotations

import csv
import io
import os
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import cockpit_db as db
import cockpit_jobs as jobs
import cockpit_status as status

PROJECT_DIR = Path(__file__).resolve().parent
STATIC_DIR = PROJECT_DIR / "cockpit_static"

CONFIG_KEYS = ("RO_DB_USER", "RO_DB_PASSWORD", "RO_DB_HOST", "RO_DB_PORT", "BACKUP_DIR",
               "COCKPIT_PROJECT_DIR", "COCKPIT_VENV_PYTHON", "COCKPIT_SYSTEM_PYTHON",
               "COCKPIT_RUN_DIR")

TICKER_ROWS = 30
# One section per table on the ticker page: (key, title, table, date column, columns).
TICKER_SECTIONS = (
    ("reddit", "Reddit (ApeWisdom)", "daten_sammlung", "Date",
     ("Date", "Rang", "Mentions", "Upvotes", "rank_24h_ago", "mentions_24h_ago", "Name")),
    ("kurse", "Kurse", "kurs_taeglich", "Date",
     ("Date", "quelle", "open_", "high_", "low_", "close_", "volume", "vwap", "trades",
      "rekonstruiert")),
    ("leihe", "Leihe (IBKR)", "leihe_snapshot", "Date",
     ("Date", "slot", "in_datei", "verfuegbar", "verfuegbar_mehr", "gebuehr_pct",
      "rebate_pct", "datei_stand_et")),
    ("short_volumen", "FINRA Short-Volumen", "finra_short_volumen", "Date",
     ("Date", "short_volumen", "short_exempt_volumen", "gesamt_volumen", "markt",
      "rekonstruiert")),
    ("short_interest", "FINRA Short Interest", "finra_short_interest", "stichtag",
     ("stichtag", "short_interest", "short_interest_vorher", "avg_tagesvolumen",
      "days_to_cover", "markt", "veroeffentlicht", "rekonstruiert")),
    ("aktien", "Aktienanzahl (Massive)", "aktien_snapshot", "Date",
     ("Date", "aktien", "aktien_gewichtet", "market_cap", "typ", "gelistet_seit")),
    ("mcap", "Marktkapitalisierung (rekonstruiert)", "mcap_rekonstruiert", "Date",
     ("Date", "methode", "aktien", "kurs", "market_cap", "split_korrigiert")),
    ("massnahmen", "Splits und Dividenden", "kapitalmassnahme", "stichtag",
     ("stichtag", "art", "split_von", "split_zu", "betrag", "waehrung", "quelle")),
)
TICKER_MAX = 10

SUGGEST_SQL = """SELECT DISTINCT Ticker FROM daten_sammlung WHERE Ticker LIKE %s
    ORDER BY Ticker LIMIT 20"""
TOP_SQL = """SELECT Ticker, Rang, Mentions, Name FROM daten_sammlung
    WHERE Date = (SELECT MAX(Date) FROM daten_sammlung) ORDER BY Rang LIMIT 30"""
CIK_SQL = "SELECT cik FROM ticker_cik WHERE Ticker = %s ORDER BY gueltig_ab DESC LIMIT 1"


def load_config(env_file=PROJECT_DIR / ".env", environ=None):
    """The cockpit's settings: .env, overridden by the process environment."""
    environ = os.environ if environ is None else environ
    config = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
    for key in CONFIG_KEYS:
        if environ.get(key):
            config[key] = environ[key]
    return config


CONFIG = load_config()
RUNNER = jobs.Runner(jobs.Paths.from_config(CONFIG))

app = FastAPI(title="Pi-Cockpit", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def no_cache(request, call_next):
    response = await call_next(request)
    # The app is small and changes with the repo: always ask the server.
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def fail(code, message):
    raise HTTPException(status_code=code, detail=message)


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse({"fehler": exc.detail}, status_code=exc.status_code)


class Database:
    """A read-only session; DB problems become HTTP errors with a German text."""

    def __init__(self, statement_seconds=db.STATEMENT_SECONDS, cursorclass=None):
        self.statement_seconds = statement_seconds
        self.cursorclass = cursorclass
        self.conn = None

    def __enter__(self):
        try:
            self.conn = db.connect(CONFIG, self.statement_seconds, self.cursorclass)
        except (db.ConfigError, db.NotReadOnlyError) as exc:
            fail(503, str(exc))
        except Exception as exc:
            fail(503, f"Datenbank nicht erreichbar: {type(exc).__name__}: {exc}")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if self.conn is not None:
            self.conn.close()
        if exc is not None and not isinstance(exc, (HTTPException, db.QueryError)):
            fail(503, f"Datenbankfehler: {type(exc).__name__}: {exc}")
        return False


def query_error(func):
    try:
        return func()
    except db.QueryError as exc:
        fail(400, str(exc))


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/ping")
def ping():
    """Answered without the database: the Mac app waits for it after
    switching Tailscale on (mac_app/)."""
    return {"app": "pi-cockpit"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------

@app.get("/api/status")
def api_status():
    now = datetime.now(status.BERLIN)
    overview = jobs.job_overview()
    running = {j["id"] for j in overview if j["pids"]}
    result = {"system": status.system_status(), "jobs": None, "laeufe": [],
              "db_groesse": None, "db_fehler": None}
    names = status.scan_backups(status.backup_dir(CONFIG))
    result["backup"] = status.backup_state(names or [], now, "backup" in running)
    if names is None:
        result["backup"]["hinweis"] = f"Backup-Ordner {status.backup_dir(CONFIG)} fehlt"
    try:
        with Database() as conn, conn.cursor() as cur:
            recent, latest = status.read_runs(cur, now)
            result["db_groesse"] = status.database_size(cur)
    except HTTPException as exc:
        result["db_fehler"] = exc.detail
        return result
    result["jobs"] = status.jobs_status(status.runs_by_job(recent, latest), now, running)
    result["laeufe"] = [status.run_view(r) for r in recent]
    return result


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------

def check_same_origin(request: Request):
    """Starting a job must come from the cockpit's own page: a custom header
    (which a foreign page cannot send without CORS, which the app never
    allows) and, if the browser sends one, an Origin of this host."""
    if request.headers.get("x-cockpit") != "1":
        fail(403, "Anfrage nicht vom Cockpit.")
    origin = request.headers.get("origin")
    # Behind `tailscale serve` the page's host may arrive as X-Forwarded-Host.
    hosts = {request.headers.get("host"), request.headers.get("x-forwarded-host")}
    if origin and origin.split("://", 1)[-1].rstrip("/") not in hosts:
        fail(403, "Anfrage von fremder Seite.")


@app.get("/api/jobs")
def api_jobs():
    return {"jobs": jobs.job_overview(), "laeufe": RUNNER.recent()}


@app.post("/api/jobs/{job_id}/start")
def api_start(job_id: str, request: Request):
    check_same_origin(request)
    try:
        return RUNNER.start(job_id)
    except jobs.UnknownJob as exc:
        fail(404, str(exc))
    except jobs.AlreadyRunning as exc:
        fail(409, str(exc))
    except OSError as exc:
        fail(500, f"Start fehlgeschlagen: {exc}")


@app.get("/api/runs/{run_id}")
def api_run(run_id: str, offset: int = 0):
    try:
        return RUNNER.read(run_id, offset)
    except jobs.JobError as exc:
        fail(404, str(exc))


# --------------------------------------------------------------------------
# Database browser (read-only)
# --------------------------------------------------------------------------

def rows_view(cursor):
    return [[db.display_value(v) for v in row] for row in cursor.fetchall()]


def table_info(table):
    return [{"name": c.name, "typ": c.data_type, "art": c.kind,
             "pk": c.name in table.primary_key} for c in table.columns]


@app.get("/api/tables")
def api_tables():
    with Database() as conn, conn.cursor() as cur:
        schema = db.load_schema(cur)
        tables = []
        for name in sorted(schema.tables):
            sql, params = db.build_count(schema, name)
            cur.execute(sql, params)
            tables.append({"name": name, "zeilen": cur.fetchone()[0],
                           "spalten": len(schema.tables[name].columns)})
    return {"tabellen": tables}


def table_request(schema, name, request):
    table = schema.table(name)
    conditions = db.conditions_from_params(table, request.query_params)
    sort = request.query_params.get("sort") or None
    direction = request.query_params.get("dir") or None
    return table, conditions, sort, direction


@app.get("/api/tables/{name}")
def api_table(name: str, request: Request, page: int = 1, size: int = db.PAGE_SIZE_DEFAULT):
    size = max(1, min(size, db.PAGE_SIZE_MAX))
    page = max(1, page)
    with Database() as conn, conn.cursor() as cur:
        schema = db.load_schema(cur)

        def build():
            table, conditions, sort, direction = table_request(schema, name, request)
            select = db.build_select(schema, name, conditions, sort, direction,
                                     limit=size, offset=(page - 1) * size)
            return table, select, db.build_count(schema, name, conditions)

        table, (sql, params, sort, direction), (count_sql, count_params) = query_error(build)
        cur.execute(count_sql, count_params)
        total = cur.fetchone()[0]
        cur.execute(sql, params)
        rows = rows_view(cur)
    return {"tabelle": name, "spalten": table_info(table), "zeilen": rows, "gesamt": total,
            "seite": page, "groesse": size, "sort": sort, "dir": direction}


@app.get("/api/tables/{name}/csv")
def api_table_csv(name: str, request: Request):
    import pymysql

    with Database() as conn, conn.cursor() as cur:
        schema = db.load_schema(cur)

        def build():
            _, conditions, sort, direction = table_request(schema, name, request)
            return db.build_select(schema, name, conditions, sort, direction)

        sql, params, _, _ = query_error(build)
        columns = schema.table(name).column_names

    # A second session with a server-side cursor streams the rows instead of
    # loading the whole table into memory.
    database = Database(db.EXPORT_STATEMENT_SECONDS, pymysql.cursors.SSCursor)
    conn = database.__enter__()

    def generate():
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                buffer = io.StringIO()
                writer = csv.writer(buffer, lineterminator="\n")
                writer.writerow(columns)
                while True:
                    rows = cur.fetchmany(2000)
                    if not rows:
                        break
                    for row in rows:
                        writer.writerow([db.csv_value(v) for v in row])
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
                yield buffer.getvalue()
        finally:
            conn.close()

    stamp = datetime.now(status.BERLIN).strftime("%Y%m%d-%H%M")
    filename = f"{name}_{stamp}.csv"
    return StreamingResponse(generate(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# --------------------------------------------------------------------------
# Ticker
# --------------------------------------------------------------------------

def clean_ticker(symbol):
    symbol = (symbol or "").strip().upper()
    if not symbol or len(symbol) > TICKER_MAX:
        fail(400, f"Ungültiger Ticker '{symbol}'.")
    return symbol


def ticker_sections(cur, schema, symbol):
    sections = []
    for key, title, table_name, date_col, wanted in TICKER_SECTIONS:
        if not schema.has(table_name, "Ticker", date_col):
            continue
        table = schema.table(table_name)
        columns = [c for c in wanted if c in table.column_names]
        cond = [db.Condition("Ticker", "=", symbol)]
        sql, params, _, _ = db.build_select(schema, table_name, cond, date_col, "desc",
                                            limit=TICKER_ROWS, columns=columns)
        cur.execute(sql, params)
        rows = rows_view(cur)
        count_sql, count_params = db.build_count(schema, table_name, cond)
        cur.execute(count_sql, count_params)
        sections.append({"key": key, "titel": title, "tabelle": table_name,
                         "spalten": columns, "arten": [table.column(c).kind for c in columns],
                         "zeilen": rows, "gesamt": cur.fetchone()[0]})
    if schema.has("ticker_cik", "Ticker", "cik") and schema.has("edgar_aktien", "cik"):
        cur.execute(CIK_SQL, (symbol,))
        found = cur.fetchone()
        if found:
            cik = found[0]
            columns = ["stichtag", "konzept", "wert", "eingereicht", "formular"]
            table = schema.table("edgar_aktien")
            columns = [c for c in columns if c in table.column_names]
            cond = [db.Condition("cik", "=", cik)]
            sql, params, _, _ = db.build_select(schema, "edgar_aktien", cond, "eingereicht",
                                                "desc", limit=TICKER_ROWS, columns=columns)
            cur.execute(sql, params)
            rows = rows_view(cur)
            count_sql, count_params = db.build_count(schema, "edgar_aktien", cond)
            cur.execute(count_sql, count_params)
            sections.append({"key": "edgar", "titel": f"SEC-EDGAR-Aktienzahlen (CIK {cik})",
                             "tabelle": "edgar_aktien", "filter": {"cik": f"={cik}"},
                             "spalten": columns,
                             "arten": [table.column(c).kind for c in columns],
                             "zeilen": rows, "gesamt": cur.fetchone()[0]})
    return sections


@app.get("/api/ticker/{symbol}")
def api_ticker(symbol: str):
    symbol = clean_ticker(symbol)
    with Database() as conn, conn.cursor() as cur:
        schema = db.load_schema(cur)
        sections = ticker_sections(cur, schema, symbol)
    return {"ticker": symbol, "abschnitte": sections}


@app.get("/api/tickers")
def api_tickers(q: str = ""):
    q = q.strip().upper()[:TICKER_MAX]
    with Database() as conn, conn.cursor() as cur:
        if q:
            cur.execute(SUGGEST_SQL, (db.like_pattern(q)[1:],))
            return {"treffer": [r[0] for r in cur.fetchall()]}
        cur.execute(TOP_SQL)
        return {"top": [{"ticker": r[0], "rang": r[1], "mentions": r[2], "name": r[3]}
                        for r in cur.fetchall()]}
