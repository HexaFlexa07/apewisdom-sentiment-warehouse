import os
from dotenv import load_dotenv
import requests
import mysql.connector
from datetime import date
import json

load_dotenv()

# connection to DB
my_db = mysql.connector.connect(
    host="localhost",
    user="root",
    password=os.environ.get("DB_PASSWORD"),
    database="apewisdom_database"
)

my_cursor = my_db.cursor()


#Message in case of success
def send_telegram_msg(message):
	token = os.environ.get("TELEGRAM_BOT_TOKEN")
	chat_id = os.environ.get("TELEGRAM_CHAT_ID")
	url_telegram = f"https://api.telegram.org/bot{token}/sendMessage"

	payload = {
		"chat_id": chat_id,
		"text": message,
		"parse_mode": "HTML"
	}

	requests.post(url_telegram, data=payload)

url = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/1"
resp = requests.get(url)
data = resp.json()

today = date.today()

json_data = json.dumps(data)



daten = data["results"]
for dict in daten:
    sql = """INSERT INTO daten_sammlung (Date, Rang, Ticker, Name, Mentions, Upvotes, rank_24h_ago, mentions_24h_ago)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""
    values = (today, dict["rank"], dict["ticker"], dict["name"], dict["mentions"], dict["upvotes"], dict["rank_24h_ago"], dict["mentions_24h_ago"])
    my_cursor.execute(sql, values)

my_db.commit()
my_db.close()
print("Datensätze wurden eingefügt.")

send_telegram_msg("Update durchgeführt: Daten erfolgreich in MYSQL gespeichert!")






