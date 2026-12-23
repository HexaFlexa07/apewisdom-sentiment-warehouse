import os
from dotenv import load_dotenv
from fastapi import FastAPI
import pymysql
from datetime import date, timedelta

load_dotenv()
app = FastAPI()

#connection to DB
def get_db_connection():
    return pymysql.connect(
        host="localhost",
        user=os.environ.get("DB_USER") or "root",
        password= os.environ.get("DB_PASSWORD"),
        database="apewisdom_database",
        cursorclass=pymysql.cursors.DictCursor
    )


@app.get("/ticker/{symbol}/all-data")
def get_all_ticker_data(
    symbol: str,
    start: str = None,
    end: str = None
):
    if not start:
        start = (date.today() - timedelta(days=30)).isoformat()
    if not end:
        end = date.today().isoformat()

    connection = get_db_connection()
    try:
        with connection.cursor(pymysql.cursors.DictCursor) as cursor:
            sql = """
                SELECT * FROM apewisdom_daily
                WHERE Ticker = %s
                AND Date BETWEEN %s AND %s
                ORDER BY Date ASC
            """
            cursor.execute(sql, (symbol.upper(), start, end))
            result = cursor.fetchall()

            return {
                "ticker": symbol.upper(),
                "start": start,
                "end": end,
                "count": len(result),
                "results": result
            }
    finally:
        connection.close()

@app.get("/ticker/{symbol}/range")
def get_ticker_range(
    symbol: str,
    start: str = None,
    end: str = None
):
    if not start:
        start = (date.today() - timedelta(days=30)).isoformat()
    if not end:
        end = date.today().isoformat()

    connection = get_db_connection()
    try:
        with connection.cursor() as cursor:
            sql = """
                SELECT Date, Mentions
                FROM apewisdom_daily
                WHERE Ticker = %s
                AND Date BETWEEN %s AND %s
                ORDER BY Date ASC
            """
            cursor.execute(sql, (symbol.upper(), start, end))
            result = cursor.fetchall()

            return {
                "ticker": symbol.upper(),
                "start_date": start,
                "end_date": end,
                "data_points": len(result),
                "data": result
            }
    finally:
        connection.close()


@app.get("/")
def read_root():
    return {"message": "API is running"}
