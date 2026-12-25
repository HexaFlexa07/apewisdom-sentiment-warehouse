"""Daily Telegram warning about Reddit-hyped nano and micro caps, and its monthly check.

An earlier study of the collected data (Nov 2025 to Dec 2026) found that
stocks in the Reddit top 100 with a market cap below $300M trailed comparable
stocks without Reddit hype over the next 20 trading days: below $50M by about
22 percentage points, from $50M to $300M by about 10 (matched control group of
the same size, volatility and run-up). This job turns that into a warning
before buying; it is not a trading signal.

Run after the 16:05 borrow snapshot on every day (cron 16:15, and 18:15 after
the 18:00 fallback collection); on days without US trading it only logs a
skipped run. One run:

1. Evaluates every warning whose 20 trading days are over: entry is the close
   of the warning day, exit the close 20 trading days later (splits from
   corporate_action taken out), compared with IWM over the same days, and,
   for stocks that were borrowable, the borrow fee over the holding time.
   Missing prices, delistings and unexplained price jumps get their own
   outcome and are never counted as a hit.
2. On the first trading days of a month sends the result of the warnings that
   finished in the month before, and of earlier ones that no monthly message
   has reported yet (no message when there are none).
3. Builds today's list (unless it is stored already): today's Reddit top 100
   without ETFs and word-like tickers, with a market cap (newest known share
   count x newest unadjusted close before today, split-safe) below $300M,
   in two groups (below $50M, $50M to $300M), each with its borrow data from
   the 16:05 snapshot. A ticker that no message sent in the 20 trading days
   before named is new. The list is stored in hype_warning.
4. Sends today's list when it has a new ticker and was not sent yet. Lists of
   earlier days are never sent; their stocks stay new and are not evaluated.

Every sent message is recorded in hype_warning_message, so a second run on the
same day sends nothing twice. The run is logged to collector_run (job
hype_warning); a message that could not be sent or recorded, or a list that
could not be built because the collection is missing, makes the run 'partial'
and the exit status 1, and a later run of the same day tries again (a message
that was sent but not recorded is then sent a second time).

    python3 -m collectors.hype_warning
"""

import argparse
import fcntl
import html
import math
import os
import statistics
import sys
import tempfile
import time
import traceback
from datetime import datetime, time as dtime, timedelta, timezone
from decimal import Decimal

import mysql.connector
from dotenv import load_dotenv

from collectors.collector_common import (
    DB_RETRY_DELAYS,
    close_quietly,
    connect_db,
    is_transient_db_error,
    log,
    record_run,
    retry,
    rollback_quietly,
    send_telegram_msg,
    short_reason,
    utc_now,
)
from collectors.finra import add_trading_days, is_trading_day, trading_days
from collectors.market_sources import BERLIN, TICKER_CIK_SQL, latest_ciks, ticker_key

JOB = "hype_warning"

# --------------------------------------------------------------------------
# Selection (as in the study, research round 2, sections 1.1 to 1.3)
# --------------------------------------------------------------------------

TOP_N = 100
NANO_LIMIT = 50_000_000            # bucket 'nano': market cap below $50M
MICRO_LIMIT = 300_000_000          # bucket 'micro': $50M to below $300M
MIN_MCAP = 1_000_000               # below: a measurement error, as in the study
SHARES_STALE_DAYS = 400            # share counts older than this are not used
CLOSE_STALE_TRADING_DAYS = 5       # the newest close must be at most this old
EDGAR_VS_MASSIVE_MAX = 2.5         # EDGAR differs more (ADRs): Massive is used
NEW_AFTER_TRADING_DAYS = 20        # "new": in no message sent on the 20 trading days before

# Word-like / jargon tickers whose Reddit "mentions" are mostly not about the
# stock, and short tickers that are nevertheless discussed as the company:
# copied from the study (research/common.py), together with its rule that all
# 1-2 letter tickers are ambiguous unless whitelisted.
JARGON = frozenset({
    'DTE', 'IQ', 'CC', 'ES', 'FCF', 'WTI', 'UAE', 'CIA', 'GLP', 'BYD', 'API', 'MAGA', 'SMA',
    'YOU', 'ALL', 'NOW', 'LINK', 'JUST', 'ICE', 'DOW', 'LOT', 'PUMP', 'CAN', 'BULL', 'BEAT',
    'FLY', 'BIRD', 'GOAT', 'EDIT', 'PATH', 'CAR', 'GOLD', 'KEEL', 'REAL', 'EVER', 'OUT', 'DAY',
    'ANY', 'TIL', 'PEG', 'LOVE', 'WAY', 'CEO', 'ATH', 'EPS', 'IPO', 'USA', 'DD', 'YOLO', 'CPI',
    'GDP', 'FUD', 'IRS', 'SPCX', 'FOR', 'HERE', 'HELP', 'WANT', 'NEXT', 'PLAY',
    'MAX', 'MAIN', 'NICE', 'LOW', 'TOP', 'FAST', 'FIVE', 'NINE', 'CASH', 'CARE', 'SAFE', 'SELF',
    'WELL', 'MOVE', 'GAIN', 'GROW', 'HOUR', 'CUT', 'TWO', 'RARE', 'PLUS', 'RELY', 'TASK', 'LINE',
    'LOOP', 'ROOT', 'ROCK', 'LUCK', 'NEAR', 'BABY', 'SAVE', 'WOW', 'MOON', 'HOLD', 'EAT', 'RUN',
    'COOK', 'CORN', 'CORP', 'DRIP', 'MOAT', 'NAIL', 'WAVE', 'HUM', 'OWL', 'TIP', 'FIX', 'FLEX'})
WHITELIST = frozenset({
    'MU', 'META', 'HOOD', 'ARM', 'DELL', 'SNAP', 'COST', 'LULU', 'KO', 'CAT', 'BA', 'GE',
    'OXY', 'SAP', 'DIS', 'PEP', 'BAC', 'SHOP', 'AAL', 'BABA', 'POET', 'WEN', 'PLUG', 'NU',
    'FIG', 'LITE', 'TEAM', 'SE', 'HIVE', 'AKAN', 'USAR', 'AMT', 'EA', 'NET', 'SNOW', 'JD',
    'MS', 'GM', 'BB', 'TD', 'AA', 'OPEN', 'GS', 'HD', 'PG', 'VZ', 'WM', 'ZM', 'ZS',
    'QS', 'MP', 'BP', 'BX'})
# The study's ETF heuristic on the company name (ETF_PAT) and its fixed list.
ETF_NAME_WORDS = ('ETF', 'Trust', 'Fund', 'iShares', 'SPDR', 'Vanguard', 'ProShares',
                  'Direxion', 'Invesco', 'Global X', 'BlackRock', 'Index')
ETF_TICKERS = frozenset({'SPY', 'QQQ', 'VOO', 'VTI', 'VT', 'TQQQ', 'SQQQ'})
# Massive ticker types that are funds or notes, not company shares.
FUND_TYPES = frozenset({'ETF', 'ETN', 'ETV', 'ETS', 'FUND'})

BUCKETS = (
    ("nano", "Market cap below $50M", 22),
    ("micro", "Market cap $50M to $300M", 10),
)

# --------------------------------------------------------------------------
# Timing
# --------------------------------------------------------------------------

BENCHMARK = "IWM"
HOLD_TRADING_DAYS = 20
# Exit or benchmark price still missing this many trading days after the exit
# day: the warning is evaluated without a result.
PRICE_GRACE_TRADING_DAYS = 5
# Moves from one close to the next beyond these (split-corrected) are data
# errors, as in the study.
GLITCH_UP, GLITCH_DOWN = 3.0, -0.75
# IBKR charges borrow fees on an actual/360 basis.
FEE_DAY_BASIS = 360

# Berlin start times of the collection (with its fallback) and of the borrow
# snapshot. Before the first one today's collection is not expected yet: a run
# then does not wait for it.
COLLECTION_TIMES = (dtime(16, 0), dtime(18, 0))
BORROW_TIME = dtime(16, 5)
# Wait for today's collection and the 16:05 borrow snapshot: every 2 minutes,
# for up to 40 minutes (the collector retries for about 25 minutes, the borrow
# job waits for it and then downloads for up to 7.5 minutes).
INPUT_WAIT_DELAYS = (120,) * 20
# The monthly result is sent on the first trading day of the month, or (when
# that failed) on one of the following ones.
MONTHLY_SEND_TRADING_DAYS = 5
# Fewer warnings with a result than this: too few to conclude anything.
MIN_SAMPLE = 20

# Telegram allows 4096 characters per message.
MESSAGE_LIMIT = 4000
NAME_SHOWN = 40

LOCK_FILE = os.path.join(tempfile.gettempdir(), "apewisdom-hype-warning.lock")

# --------------------------------------------------------------------------
# SQL
# --------------------------------------------------------------------------

TOP_SQL = """SELECT Ticker, Name, `Rank`, Mentions FROM apewisdom_daily
    WHERE Date = %s AND `Rank` <= %s ORDER BY `Rank`, Ticker"""
COLLECTED_SQL = "SELECT 1 FROM apewisdom_daily WHERE Date = %s LIMIT 1"
RUN_LOGGED_SQL = """SELECT 1 FROM collector_run
    WHERE job = %s AND collection_date = %s AND start_utc >= %s LIMIT 1"""
CLOSES_SQL = """SELECT Ticker, Date, source, close_ FROM price_daily
    WHERE Ticker IN ({}) AND Date >= %s AND Date <= %s AND close_ IS NOT NULL"""
SHARES_SQL = """SELECT Ticker, Date, shares, ticker_type FROM shares_snapshot
    WHERE Ticker IN ({}) AND Date >= %s AND Date < %s"""
EDGAR_SQL = """SELECT cik, accn, concept, period_end, shares, filed, form FROM edgar_shares
    WHERE cik IN ({}) AND filed < %s"""
SPLITS_SQL = """SELECT Ticker, effective_date, split_from, split_to FROM corporate_action
    WHERE kind = 'split' AND Ticker IN ({})"""
BORROW_SQL = """SELECT Ticker, in_file, available, available_capped, fee_pct FROM borrow_snapshot
    WHERE Ticker IN ({}) AND Date = %s AND slot = '1605'"""
BORROW_FEES_SQL = """SELECT Ticker, Date, fee_pct FROM borrow_snapshot
    WHERE slot = '1605' AND in_file = 1 AND fee_pct IS NOT NULL AND Ticker IN ({})
    AND Date >= %s AND Date <= %s"""
# Only a list whose message was sent is a warning (also in the two queries of
# open evaluations below).
RECENT_WARNED_SQL = """SELECT DISTINCT w.Ticker FROM hype_warning w
    JOIN hype_warning_message m ON m.kind = 'daily' AND m.ref_date = w.Date
    WHERE w.Date >= %s AND w.Date < %s"""
WARNINGS_SQL = """SELECT Date, Ticker, Name, bucket, market_cap, is_new, borrow_known,
    borrow_in_file, borrow_available, borrow_available_capped, borrow_fee_pct
    FROM hype_warning WHERE Date = %s ORDER BY bucket, market_cap"""
OPEN_WARNINGS_SQL = """SELECT w.Date, w.Ticker, w.borrow_in_file, w.borrow_available,
    w.borrow_fee_pct FROM hype_warning w
    JOIN hype_warning_message m ON m.kind = 'daily' AND m.ref_date = w.Date
    LEFT JOIN hype_warning_eval e ON e.Date = w.Date AND e.Ticker = w.Ticker
    WHERE w.is_new = 1 AND e.Ticker IS NULL AND w.Date < %s ORDER BY w.Date, w.Ticker"""
# The tickers whose evaluation is still open on a US trading day: market_data.py
# stores their prices although they were not collected that day.
OPEN_WARNING_TICKERS_SQL = """SELECT DISTINCT w.Ticker FROM hype_warning w
    JOIN hype_warning_message m ON m.kind = 'daily' AND m.ref_date = w.Date
    LEFT JOIN hype_warning_eval e ON e.Date = w.Date AND e.Ticker = w.Ticker
    WHERE w.is_new = 1 AND e.Ticker IS NULL AND w.Date <= %s AND w.Date >= %s"""
EVALS_SQL = """SELECT e.Date, e.Ticker, e.exit_date, e.outcome, e.excess_pct, e.borrowable,
    e.short_ret_pct, e.evaluated_utc, w.borrow_known, w.borrow_in_file, w.borrow_available
    FROM hype_warning_eval e JOIN hype_warning w ON w.Date = e.Date AND w.Ticker = e.Ticker
    ORDER BY e.exit_date, e.Ticker"""
MESSAGES_SQL = "SELECT ref_date, sent_utc FROM hype_warning_message WHERE kind = %s"

WARNING_INSERT_SQL = """INSERT INTO hype_warning
    (Date, Ticker, Name, `Rank`, Mentions, bucket, market_cap, shares, shares_source,
     shares_asof, close_price, close_date, is_new, borrow_known, borrow_in_file,
     borrow_available, borrow_available_capped, borrow_fee_pct, created_utc)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
EVAL_INSERT_SQL = """INSERT INTO hype_warning_eval
    (Date, Ticker, exit_date, outcome, entry_close, exit_close, split_factor,
     last_close_date, ret_pct, iwm_ret_pct, excess_pct, borrowable, borrow_fee_avg_pct,
     borrow_days, borrow_cost_pct, short_ret_pct, remark, evaluated_utc)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
MESSAGE_INSERT_SQL = """INSERT INTO hype_warning_message (kind, ref_date, sent_utc, text)
    VALUES (%s, %s, %s, %s)"""

# MySQL/MariaDB error: table does not exist (schema.sql not imported yet).
NO_TABLE_ERRNO = 1146


class Busy(Exception):
    """Another run holds the lock."""


# --------------------------------------------------------------------------
# Calendar
# --------------------------------------------------------------------------

def subtract_trading_days(day, count):
    """The trading day `count` trading days before day."""
    while count > 0:
        day -= timedelta(days=1)
        if is_trading_day(day):
            count -= 1
    return day


def first_trading_day_of_month(day):
    first = day.replace(day=1)
    return add_trading_days(first, 1) if not is_trading_day(first) else first


def previous_month(day):
    """(first day, last day) of the calendar month before day's month."""
    last = day.replace(day=1) - timedelta(days=1)
    return last.replace(day=1), last


# --------------------------------------------------------------------------
# Selection (pure functions)
# --------------------------------------------------------------------------

def is_ambiguous(ticker):
    """The study's primary rule: curated jargon list and all 1-2 letter
    tickers, except the whitelist."""
    ticker = ticker.upper()
    if ticker in WHITELIST:
        return False
    return ticker in JARGON or len(ticker) <= 2


def clean_name(name):
    """The company name as text (the API sends some HTML entities)."""
    return " ".join(html.unescape(name or "").replace("\\n", " ").split())


def is_etf(ticker, name, ticker_type=None):
    if ticker.upper() in ETF_TICKERS or (ticker_type or "").upper() in FUND_TYPES:
        return True
    name = clean_name(name)
    return any(word in name for word in ETF_NAME_WORDS)


def split_factor(splits, start, end):
    """Product of split_to / split_from of the splits with start < date <= end,
    i.e. new shares per old share between the two days. With end before start
    the inverse of the splits in between."""
    if end < start:
        return 1.0 / split_factor(splits, end, start)
    factor = 1.0
    for when, ratio in splits:
        if start < when <= end:
            factor *= ratio
    return factor


def newest_close(closes, day, oldest):
    """(date, close) of the newest close in [oldest, day) or None.
    closes: {date: close}."""
    days = [d for d in closes if oldest <= d < day]
    if not days:
        return None
    newest = max(days)
    return newest, closes[newest]


def edgar_record(rows, day):
    """The newest EDGAR share count of one CIK known on day (filed before it):
    the cover-page concept if the issuer has any, else the balance-sheet one.
    rows: (accn, concept, period_end, shares, filed, form). None for foreign
    filers (20-F/40-F: for ADRs EDGAR counts ordinary shares, not ADS)."""
    rows = [r for r in rows if r[3] and r[3] > 0 and r[4] < day]
    if any((r[5] or "").startswith(("20-F", "40-F")) for r in rows):
        return None
    if any(r[1].startswith("dei:") for r in rows):
        rows = [r for r in rows if r[1].startswith("dei:")]
    if not rows:
        return None
    accn, _, asof, shares, filed, _ = max(rows, key=lambda r: (r[2], r[4], r[0]))
    return {"asof": asof, "shares": int(shares), "source": "edgar"}


def massive_record(rows):
    """The newest Massive share count of a ticker; rows: (date, shares, type)."""
    rows = [r for r in rows if r[1] and r[1] > 0]
    if not rows:
        return None
    asof, shares, _ = max(rows, key=lambda r: r[0])
    return {"asof": asof, "shares": int(shares), "source": "massive"}


def pick_shares(massive, edgar, splits, close_date):
    """The share count used, in the basis of the close on close_date.

    The count with the newer as-of date wins (EDGAR on a tie), as in the study;
    when both exist and differ by more than EDGAR_VS_MASSIVE_MAX after split
    correction (typically ADRs), Massive is used. Returns (record, shares in
    the close's basis) or None. Massive's count is as of the US evening of its
    Date, so a split executed that day is in it already; an EDGAR count is as
    of its period end.
    """
    def basis(rec):
        return rec["shares"] * split_factor(splits, rec["asof"], close_date)

    candidates = [r for r in (massive, edgar)
                  if r and (close_date - r["asof"]).days <= SHARES_STALE_DAYS]
    if not candidates:
        return None
    if len(candidates) == 2:
        m, e = candidates
        if abs(math.log(basis(e) / basis(m))) > math.log(EDGAR_VS_MASSIVE_MAX):
            return m, basis(m)
        chosen = m if m["asof"] > e["asof"] else e
    else:
        chosen = candidates[0]
    return chosen, basis(chosen)


def bucket_of(mcap):
    if mcap < MIN_MCAP or mcap >= MICRO_LIMIT:
        return None
    return "nano" if mcap < NANO_LIMIT else "micro"


def warning_rows(today, top, inputs, recent, created_utc):
    """hype_warning rows of today and the notes of left-out tickers.

    top: [(ticker, name, rank, mentions)]; inputs: dict with 'closes'
    {key: {date: close}}, 'massive' {key: [(date, shares, type)]}, 'edgar'
    {key: [edgar rows]}, 'splits' {key: [(date, ratio)]}, 'borrow' {key: row};
    recent: keys of tickers named in a message of the 20 trading days before today.
    """
    rows, notes = [], {"no_mcap": [], "excluded": 0}
    oldest_close = subtract_trading_days(today, CLOSE_STALE_TRADING_DAYS)
    for ticker, name, rank, mentions in top:
        key = ticker_key(ticker)
        massive_rows = inputs["massive"].get(key, [])
        types = [r[2] for r in sorted(massive_rows, key=lambda r: r[0]) if r[2]]
        if is_ambiguous(ticker) or is_etf(ticker, name, types[-1] if types else None):
            notes["excluded"] += 1
            continue
        close = newest_close(inputs["closes"].get(key, {}), today, oldest_close)
        splits = inputs["splits"].get(key, [])
        picked = None
        if close:
            picked = pick_shares(massive_record(massive_rows),
                                 edgar_record(inputs["edgar"].get(key, []), today),
                                 splits, close[0])
        if not picked:
            notes["no_mcap"].append(ticker)
            continue
        record, shares = picked
        close_date, close_price = close
        mcap = shares * float(close_price)
        bucket = bucket_of(mcap)
        if not bucket:
            continue
        borrow = inputs["borrow"].get(key)
        borrow_values = ((1, borrow[1], borrow[2], borrow[3], borrow[4]) if borrow
                         else (0, None, None, None, None))
        rows.append((today, ticker, clean_name(name)[:100] or None, rank, mentions, bucket,
                     Decimal(str(round(mcap, 2))), int(round(shares)), record["source"],
                     record["asof"], close_price, close_date, int(key not in recent),
                     *borrow_values, created_utc))
    return rows, notes


# --------------------------------------------------------------------------
# Messages (pure functions)
# --------------------------------------------------------------------------

def fmt_pct(value, digits=1, sign=False):
    text = f"{value:+.{digits}f}" if sign else f"{value:.{digits}f}"
    return text.replace("-", "\u2212")


def fmt_mcap(value):
    value = float(value)
    return f"${value / 1e6:.1f}M" if value < 10e6 else f"${value / 1e6:.0f}M"


def shortable_state(w):
    """True: shares to borrow at IBKR; False: not in its file or no shares;
    None: unknown (no 16:05 borrow row, or the file gives no availability)."""
    if not w["borrow_known"]:
        return None
    if not w["borrow_in_file"]:
        return False
    return None if w["borrow_available"] is None else w["borrow_available"] > 0


def borrow_note(w):
    state = shortable_state(w)
    if state is None:
        return "no borrow data"
    if not state:
        return "not borrowable"
    if w["borrow_fee_pct"] is None:
        return "borrowable, fee n/a"
    return f"borrowable, {fmt_pct(float(w['borrow_fee_pct']))} % p.a."


def fee_text(w):
    return "fee n/a" if w["borrow_fee_pct"] is None else \
        f"{fmt_pct(float(w['borrow_fee_pct']))} % p.a."


def daily_message(day, warnings):
    """The HTML text of one day's list; warnings: dicts of hype_warning rows."""
    head = [f"\u26a0\ufe0f <b>Reddit hype warning {day.isoformat()}</b>",
            "These stocks from the Reddit top 100 are statistically likely to "
            "underperform over the next 20 trading days:"]
    blocks = []
    for bucket, title, behind in BUCKETS:
        members = [w for w in warnings if w["bucket"] == bucket]
        if not members:
            continue
        lines = [f"<b>{title}</b> (in the past about {behind} percentage points behind "
                 "similar stocks without Reddit hype)"]
        for w in members:
            name = w["name"] or ""
            if len(name) > NAME_SHOWN:
                name = name[:NAME_SHOWN - 1] + "\u2026"
            mark = "\U0001f195 " if w["is_new"] else ""
            lines.append(f"{mark}<b>{html.escape(w['ticker'])}</b> {html.escape(name)} "
                         f"({fmt_mcap(w['market_cap'])}) \u00b7 {borrow_note(w)}")
        blocks.append(lines)
    unknown = [html.escape(w["ticker"]) for w in warnings if shortable_state(w) is None]
    if len(unknown) == len(warnings):
        shortable = "Shortable at IBKR now: borrow data not available today"
    else:
        names = [f"{html.escape(w['ticker'])} ({fee_text(w)})" for w in warnings
                 if shortable_state(w)]
        shortable = "Shortable at IBKR now: " + (", ".join(names) or "none")
        if unknown:
            shortable += f" (no borrow data for {', '.join(unknown)})"
    foot = [shortable,
            f"\U0001f195 = new (in no warning of the last {NEW_AFTER_TRADING_DAYS} trading "
            "days). Single stocks can still rise sharply. "
            "A warning before buying, not a recommendation to trade."]
    return fit_message(head, blocks, foot)


def fit_message(head, blocks, foot):
    """Join the parts; lines of the last blocks are cut to stay within
    Telegram's limit (with a note how many were left out)."""
    blocks = [list(b) for b in blocks]
    left_out = 0
    while True:
        parts = ["\n".join(head)] + ["\n".join(b) for b in blocks if len(b) > 1]
        tail = list(foot)
        if left_out:
            tail.insert(0, f"\u2026 and {left_out} more (see hype_warning)")
        text = "\n\n".join(parts + ["\n".join(tail)])
        if len(text) <= MESSAGE_LIMIT:
            return text
        longest = max(blocks, key=len)
        if len(longest) <= 1:
            return text[:MESSAGE_LIMIT]
        longest.pop()
        left_out += 1


def summarize(evals):
    """Counts and statistics of evaluation dicts (outcome, excess_pct,
    borrowable, short_ret_pct and the borrow values of the warning)."""
    done = [e for e in evals if e["outcome"] == "ok"]
    excess = [float(e["excess_pct"]) for e in done]
    shorts = [float(e["short_ret_pct"]) for e in done
              if e["borrowable"] and e["short_ret_pct"] is not None]
    skipped = {}
    for e in evals:
        if e["outcome"] != "ok":
            skipped[e["outcome"]] = skipped.get(e["outcome"], 0) + 1
    return {"n": len(done), "behind": sum(1 for x in excess if x < 0),
            "median": statistics.median(excess) if excess else None,
            "mean": statistics.fmean(excess) if excess else None,
            "borrowable": sum(1 for e in evals if e["borrowable"]),
            "borrow_unknown": sum(1 for e in evals if shortable_state(e) is None),
            "shorts": shorts, "skipped": skipped}


OUTCOME_TEXT = {
    "delisted": "no prices any more (delisted or halted)",
    "no_price": "a price missing",
    "no_benchmark": "IWM price missing",
    "price_jump": "an unexplained price jump (data error?)",
}


def monthly_message(month_first, evals, all_evals, waiting):
    """The HTML text of the monthly check, or None when no warning finished.

    evals: evaluations not reported yet whose exit day lies in the month or
    before it; all_evals: every evaluation so far; waiting: warnings of that
    month still without prices.
    """
    s = summarize(evals)
    if not evals:
        return None
    lines = [f"\U0001f4ca <b>Reddit hype warning: check of {month_first:%B %Y}</b>",
             f"Warnings finished (20 trading days after the warning): {len(evals)}, "
             f"with a result: {s['n']}"]
    if s["n"]:
        lines.append(f"Trailed IWM: {s['behind']} of {s['n']} "
                     f"({fmt_pct(100 * s['behind'] / s['n'], 0)} %)")
        lines.append(f"Difference to IWM: median {fmt_pct(s['median'], 1, True)} pp, "
                     f"mean {fmt_pct(s['mean'], 1, True)} pp")
    if s["skipped"]:
        lines.append("Not counted: " + ", ".join(
            f"{n} with {OUTCOME_TEXT.get(k, k)}" for k, n in sorted(s["skipped"].items())))
    earlier = sum(1 for e in evals if e["exit_date"] < month_first)
    if earlier:
        lines.append(f"Included from earlier months (not reported before): {earlier}")
    if waiting:
        lines.append(f"Still waiting for prices: {waiting}")
    if s["borrowable"]:
        borrowable = f"{s['borrowable']}, short result for {len(s['shorts'])}"
    else:
        borrowable = "unknown" if s["borrow_unknown"] == len(evals) else "none"
    if s["borrow_unknown"]:
        borrowable += f", no borrow data for {s['borrow_unknown']}"
    lines.append(f"Borrowable at the warning: {borrowable}")
    if s["shorts"]:
        wins = sum(1 for x in s["shorts"] if x > 0)
        lines.append("Hypothetical short after borrow fee: "
                     f"median {fmt_pct(statistics.median(s['shorts']), 1, True)} %, "
                     f"mean {fmt_pct(statistics.fmean(s['shorts']), 1, True)} %, "
                     f"{wins} of {len(s['shorts'])} with a gain")
    if s["n"] < MIN_SAMPLE:
        lines.append(f"Too few results to conclude anything (fewer than {MIN_SAMPLE}).")
    total = summarize(all_evals)
    if total["n"]:
        lines.append(f"Since the start: {len(all_evals)} finished, {total['n']} with a result; "
                     f"of these {fmt_pct(100 * total['behind'] / total['n'], 0)} % trailed IWM, "
                     f"median {fmt_pct(total['median'], 1, True)} pp")
    lines.append("The study compared with a matched control group, these figures with "
                 "IWM, so they are not the same measure.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Evaluation (pure functions)
# --------------------------------------------------------------------------

def evaluate(warning, today, closes, iwm, splits, fees, evaluated_utc):
    """The hype_warning_eval row of one new warning, or None while it is not due.

    warning: dict with date, ticker, borrow_in_file, borrow_available,
    borrow_fee_pct; closes / iwm: {date: close} of the ticker and the
    benchmark; splits: [(date, ratio)]; fees: {date: fee_pct} of the 16:05
    borrow snapshots.
    """
    entry_day = warning["date"]
    exit_day = add_trading_days(entry_day, HOLD_TRADING_DAYS)
    if today <= exit_day:
        return None
    overdue = today > add_trading_days(exit_day, PRICE_GRACE_TRADING_DAYS)
    entry, exit_ = closes.get(entry_day), closes.get(exit_day)
    seen = [d for d in trading_days(entry_day, exit_day) if d in closes]
    last_close_day = max(seen) if seen else None
    borrowable = int(bool(warning["borrow_in_file"]) and (warning["borrow_available"] or 0) > 0)

    def row(outcome, remark, **values):
        return (entry_day, warning["ticker"], exit_day, outcome,
                values.get("entry"), values.get("exit"),
                Decimal(str(round(values.get("factor", 1.0), 8))), last_close_day,
                values.get("ret"), values.get("iwm_ret"), values.get("excess"), borrowable,
                values.get("fee"), values.get("days"), values.get("cost"),
                values.get("short"), remark, evaluated_utc)

    if iwm.get(entry_day) is None or iwm.get(exit_day) is None:
        if not overdue:
            return None
        return row("no_benchmark", "no IWM close on the entry or exit day",
                   entry=entry, exit=exit_)
    if entry is None:
        if not overdue:
            return None
        return row("no_price", f"no close on the warning day {entry_day}", exit=exit_)
    if exit_ is None:
        if not overdue:
            return None
        later = [d for d in closes if d > exit_day]
        if last_close_day and last_close_day < exit_day and not later:
            return row("delisted", f"last close {last_close_day}, none after it", entry=entry)
        return row("no_price", f"no close on the exit day {exit_day}", entry=entry)

    # Unexplained jumps between consecutive closes (split-corrected): a data error.
    for prev, cur in zip(seen, seen[1:]):
        move = float(closes[cur]) * split_factor(splits, prev, cur) / float(closes[prev]) - 1
        if move > GLITCH_UP or move < GLITCH_DOWN:
            return row("price_jump", f"{prev}..{cur}: {move:+.0%} without a known split",
                       entry=entry, exit=exit_)
    factor = split_factor(splits, entry_day, exit_day)
    ret = float(exit_) * factor / float(entry) - 1
    iwm_ret = float(iwm[exit_day]) / float(iwm[entry_day]) - 1
    values = {"entry": entry, "exit": exit_, "factor": factor,
              "ret": pct(ret), "iwm_ret": pct(iwm_ret), "excess": pct(ret - iwm_ret)}
    if borrowable:
        period = [float(v) for d, v in fees.items() if entry_day <= d <= exit_day]
        fee = (statistics.fmean(period) if period
               else float(warning["borrow_fee_pct"]) if warning["borrow_fee_pct"] is not None
               else None)
        if fee is not None:
            days = (exit_day - entry_day).days
            cost = fee * days / FEE_DAY_BASIS
            values.update(fee=Decimal(str(round(fee, 4))), days=days, cost=pct(cost / 100),
                          short=pct(-ret - cost / 100))
    return row("ok", None, **values)


def pct(fraction):
    return Decimal(str(round(fraction * 100, 4)))


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def db_call(func, sleep, label="Database"):
    """Run func(cursor) in one transaction, with the usual database retry."""
    def once():
        db = connect_db()
        try:
            result = func(db.cursor())
            db.commit()
            return result
        except BaseException:
            rollback_quietly(db)
            raise
        finally:
            close_quietly(db)
    return retry(once, DB_RETRY_DELAYS, is_transient_db_error, label, sleep)


def placeholders(values):
    return ", ".join(["%s"] * len(values))


def fetch(cursor, sql, params=()):
    cursor.execute(sql, params)
    return cursor.fetchall()


def fetch_in(cursor, sql, values, params=()):
    """Rows of a query with one IN list (empty list: no rows). The IN list must
    be the query's first placeholder: its values are bound before params."""
    values = list(values)
    if not values:
        return []
    cursor.execute(sql.format(placeholders(values)), (*values, *params))
    return cursor.fetchall()


def closes_by_ticker(rows):
    """{ticker_key: {date: close}}; of several sources on a day the live
    'massive' row wins."""
    out, rank = {}, {}
    for ticker, day, source, close in rows:
        key = ticker_key(ticker)
        order = 0 if source == "massive" else 1
        if rank.get((key, day), 9) > order:
            rank[(key, day)] = order
            out.setdefault(key, {})[day] = close
    return out


def splits_by_ticker(rows):
    """{ticker_key: [(date, ratio)]}; a split stored by several sources counts once."""
    out = {}
    for ticker, when, split_from, split_to in rows:
        if split_from and split_to and split_from > 0 and split_to > 0:
            out.setdefault(ticker_key(ticker), {}).setdefault(
                when, float(split_to) / float(split_from))
    return {key: list(ratios.items()) for key, ratios in out.items()}


def load_list_inputs(cursor, today):
    """Everything needed for today's list (only data stored before now)."""
    top = [tuple(r) for r in fetch(cursor, TOP_SQL, (today, TOP_N))]
    tickers = [r[0] for r in top]
    oldest = subtract_trading_days(today, CLOSE_STALE_TRADING_DAYS)
    closes = closes_by_ticker(fetch_in(cursor, CLOSES_SQL, tickers,
                                       (oldest, today - timedelta(days=1))))
    massive = {}
    for ticker, day, shares, ticker_type in fetch_in(
            cursor, SHARES_SQL, tickers, (today - timedelta(days=SHARES_STALE_DAYS), today)):
        massive.setdefault(ticker_key(ticker), []).append((day, shares, ticker_type))
    ciks = latest_ciks([tuple(r) for r in fetch(cursor, TICKER_CIK_SQL)])
    wanted_ciks = {ciks[ticker_key(t)]: ticker_key(t) for t in tickers if ticker_key(t) in ciks}
    edgar = {}
    for cik, accn, concept, period_end, shares, filed, form in fetch_in(
            cursor, EDGAR_SQL, wanted_ciks, (today,)):
        edgar.setdefault(wanted_ciks[cik], []).append(
            (accn, concept, period_end, shares, filed, form))
    splits = splits_by_ticker(fetch_in(cursor, SPLITS_SQL, tickers))
    borrow = {ticker_key(r[0]): tuple(r) for r in fetch_in(cursor, BORROW_SQL, tickers, (today,))}
    first = subtract_trading_days(today, NEW_AFTER_TRADING_DAYS)
    recent = {ticker_key(r[0]) for r in fetch(cursor, RECENT_WARNED_SQL, (first, today))}
    return top, {"closes": closes, "massive": massive, "edgar": edgar, "splits": splits,
                 "borrow": borrow}, recent


def warning_dicts(rows):
    keys = ("date", "ticker", "name", "bucket", "market_cap", "is_new", "borrow_known",
            "borrow_in_file", "borrow_available", "borrow_available_capped", "borrow_fee_pct")
    return [dict(zip(keys, r)) for r in rows]


def insert_rows(cursor, sql, rows):
    """Plain INSERTs; returns the number inserted, None when a key existed
    already (another run stored them: the caller's transaction is rolled back)."""
    for row in rows:
        try:
            cursor.execute(sql, row)
        except mysql.connector.errors.IntegrityError as exc:
            if exc.errno == 1062:
                return None
            raise
    return len(rows)


def open_warning_tickers(cursor, day):
    """Tickers with an evaluation still open on the US trading day `day`, for
    market_data.py; empty while hype_warning does not exist yet."""
    try:
        rows = fetch(cursor, OPEN_WARNING_TICKERS_SQL, (day, day - timedelta(days=60)))
    except mysql.connector.Error as exc:
        if exc.errno == NO_TABLE_ERRNO:
            return []
        raise
    return [r[0] for r in rows]


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------

def evaluate_due(today, sleep, notes):
    """Insert the evaluations that are due; returns how many."""
    now = utc_now()

    def work(cursor):
        open_rows = fetch(cursor, OPEN_WARNINGS_SQL, (today,))
        if not open_rows:
            return 0
        tickers = sorted({r[1] for r in open_rows})
        first = min(r[0] for r in open_rows)
        last = today
        closes = closes_by_ticker(fetch_in(cursor, CLOSES_SQL, tickers + [BENCHMARK],
                                           (first, last)))
        splits = splits_by_ticker(fetch_in(cursor, SPLITS_SQL, tickers))
        fees = {}
        for ticker, day, fee in fetch_in(cursor, BORROW_FEES_SQL, tickers, (first, last)):
            fees.setdefault(ticker_key(ticker), {})[day] = fee
        iwm = closes.get(ticker_key(BENCHMARK), {})
        rows = []
        for entry_day, ticker, in_file, available, fee in open_rows:
            key = ticker_key(ticker)
            row = evaluate({"date": entry_day, "ticker": ticker, "borrow_in_file": in_file,
                            "borrow_available": available, "borrow_fee_pct": fee},
                           today, closes.get(key, {}), iwm, splits.get(key, []),
                           fees.get(key, {}), now)
            if row:
                rows.append(row)
        if rows and insert_rows(cursor, EVAL_INSERT_SQL, rows) is None:
            raise RuntimeError("evaluations stored by another run meanwhile")
        return len(rows)

    count = db_call(work, sleep, "Evaluation")
    if count:
        notes.append(f"{count} warnings evaluated")
    return count


def utc_start(day, berlin_time):
    """A Berlin start time as naive UTC, as stored in collector_run."""
    return (datetime.combine(day, berlin_time, tzinfo=BERLIN)
            .astimezone(timezone.utc).replace(tzinfo=None))


def wait_for_inputs(today, now_berlin, sleep):
    """True when today's collection is stored (waiting for it and for the
    16:05 borrow snapshot while they may still be running). Only a run of the
    latest scheduled start counts as finished: the failed 16:00 run says
    nothing about the 18:00 fallback."""
    started = [t for t in COLLECTION_TIMES if t <= now_berlin.time()]
    expected = bool(started)
    ape_since = utc_start(today, max(started, default=COLLECTION_TIMES[0]))
    borrow_since = utc_start(today, BORROW_TIME)
    for delay in (*INPUT_WAIT_DELAYS, None):
        def check(cursor):
            collected = bool(fetch(cursor, COLLECTED_SQL, (today,)))
            ape_done = bool(fetch(cursor, RUN_LOGGED_SQL,
                                  ("apewisdom", today, ape_since)))
            borrow_done = bool(fetch(cursor, RUN_LOGGED_SQL,
                                     ("borrow_1605", today, borrow_since)))
            return collected, ape_done, borrow_done
        collected, ape_done, borrow_done = db_call(check, sleep, "Database read")
        if collected and borrow_done:
            return True
        if not expected or delay is None or (ape_done and not collected):
            return collected
        log(f"Waiting for {'the borrow snapshot' if collected else 'the collection'} "
            f"of {today}; checking again in {delay}s")
        sleep(delay)


def build_list(today, sleep, notes):
    """Store today's list unless stored already; returns (its rows as dicts,
    rows inserted by this run)."""
    created = utc_now()

    def work(cursor):
        stored = fetch(cursor, WARNINGS_SQL, (today,))
        if stored:
            return warning_dicts(stored), None
        top, inputs, recent = load_list_inputs(cursor, today)
        rows, info = warning_rows(today, top, inputs, recent, created)
        if info["no_mcap"]:
            notes.append(f"no market cap yet: {', '.join(info['no_mcap'][:15])}"
                         f"{', ...' if len(info['no_mcap']) > 15 else ''}")
        if rows and insert_rows(cursor, WARNING_INSERT_SQL, rows) is None:
            raise RuntimeError("today's list stored by another run meanwhile")
        return (warning_dicts(fetch(cursor, WARNINGS_SQL, (today,))) if rows else [],
                len(rows))

    warnings, inserted = db_call(work, sleep, "Daily list")
    new = sum(1 for w in warnings if w["is_new"])
    notes.append(f"list {'stored already' if inserted is None else 'built'}: "
                 f"{len(warnings)} tickers, {new} new")
    return warnings, inserted or 0


def send_and_record(kind, ref_date, text, sleep):
    """Send the message and record it; returns None, or what went wrong:
    'not sent' or 'sent but not recorded'."""
    if not send_telegram_msg(text, sleep):
        return "not sent"
    sent = utc_now()
    try:
        db_call(lambda c: c.execute(MESSAGE_INSERT_SQL, (kind, ref_date, sent, text)),
                sleep, "Message record")
    except Exception as exc:
        # Sent but not recorded: the next run may send it again.
        log(f"{kind} message of {ref_date} sent but not recorded: {short_reason(exc)}")
        return "sent but not recorded"
    return None


def send_daily(today, warnings, sleep, notes, problems):
    """Send today's list if it has a new ticker and was not sent yet."""
    if not any(w["is_new"] for w in warnings):
        return 0
    messages = db_call(lambda c: fetch(c, MESSAGES_SQL, ("daily",)), sleep, "Database read")
    if today in {ref_date for ref_date, _ in messages}:
        return 0
    problem = send_and_record("daily", today, daily_message(today, warnings), sleep)
    if problem:
        problems.append(f"list of {today} {problem}")
        return 0
    notes.append(f"list of {today} sent")
    return 1


def send_monthly(today, sleep, notes, problems):
    """Send the check of the month before on the first trading days of a month,
    with the earlier evaluations no monthly message has reported yet."""
    ref = first_trading_day_of_month(today)
    if today < ref or today > add_trading_days(ref, MONTHLY_SEND_TRADING_DAYS - 1):
        return 0
    month_first, month_last = previous_month(today)

    def load(cursor):
        messages = fetch(cursor, MESSAGES_SQL, ("monthly",))
        evals = [dict(zip(("date", "ticker", "exit_date", "outcome", "excess_pct",
                           "borrowable", "short_ret_pct", "evaluated_utc", "borrow_known",
                           "borrow_in_file", "borrow_available"), r))
                 for r in fetch(cursor, EVALS_SQL)]
        open_rows = fetch(cursor, OPEN_WARNINGS_SQL, (today,))
        return messages, evals, open_rows

    messages, evals, open_rows = db_call(load, sleep, "Database read")
    if ref in {ref_date for ref_date, _ in messages}:
        return 0

    def reported(e):
        return any(e["exit_date"] < ref_date.replace(day=1) and e["evaluated_utc"] <= sent
                   for ref_date, sent in messages)

    unreported = [e for e in evals if e["exit_date"] <= month_last and not reported(e)]
    waiting = sum(1 for r in open_rows
                  if month_first <= add_trading_days(r[0], HOLD_TRADING_DAYS) <= month_last)
    text = monthly_message(month_first, unreported, evals, waiting)
    if text is None:
        notes.append(f"no warning finished in {month_first:%Y-%m}")
        return 0
    problem = send_and_record("monthly", ref, text, sleep)
    if problem:
        problems.append(f"check of {month_first:%Y-%m} {problem}")
        return 0
    notes.append(f"check of {month_first:%Y-%m} sent")
    return 1


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def acquire_lock(path=None):
    handle = open(path or LOCK_FILE, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise Busy("another hype warning run is active") from None
    return handle


def collect(today, now_berlin, run, sleep):
    """One run; returns (status, log line) and writes the run entry."""
    if not is_trading_day(today):
        record_run({**run, "end_utc": utc_now(), "status": "skipped",
                    "remark": "no US trading today"})
        return "skipped", f"{today} is not a US trading day; nothing to do."
    notes, problems = [], []
    written = evaluate_due(today, sleep, notes)
    sent = send_monthly(today, sleep, notes, problems)
    if wait_for_inputs(today, now_berlin, sleep):
        warnings, inserted = build_list(today, sleep, notes)
        written += inserted
        sent += send_daily(today, warnings, sleep, notes, problems)
    else:
        expected = now_berlin.time() >= COLLECTION_TIMES[0]
        (problems if expected else notes).append(
            f"no collection for {today} yet: list not built")
    # skipped: nothing new stored or sent (e.g. a second run of the day)
    status = "partial" if problems else "ok" if written or sent else "skipped"
    remark = "; ".join(problems + notes)
    record_run({**run, "end_utc": utc_now(), "status": status, "rows_written": written,
                "remark": remark})
    return status, f"Hype warning {today} ({status}): {remark}"


def main(argv=None, sleep=time.sleep, now=None):
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)
    load_dotenv()
    now_berlin = (now or datetime.now(timezone.utc)).astimezone(BERLIN)
    today = now_berlin.date()
    run = {"job": JOB, "collection_date": today, "start_utc": utc_now()}
    try:
        lock = acquire_lock()
    except Busy as exc:
        log(f"{exc}; nothing to do.")
        record_run({**run, "end_utc": utc_now(), "status": "skipped", "remark": str(exc)})
        return 0
    try:
        status, message = collect(today, now_berlin, run, sleep)
    except Exception as exc:
        traceback.print_exc()
        log("Hype warning failed.")
        send_telegram_msg(f"Hype warning {today} failed!\n"
                          f"Reason: {html.escape(short_reason(exc))}", sleep)
        record_run({**run, "end_utc": utc_now(), "status": "failed",
                    "remark": short_reason(exc)})
        return 1
    finally:
        lock.close()
    log(message)
    # A message Telegram did not take cannot be reported there: the exit
    # status and the run log show it, and a later run of the day sends it.
    return 1 if status == "partial" else 0


if __name__ == "__main__":
    sys.exit(main())
