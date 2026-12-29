# Collectors

The scheduled jobs in `collectors/`. Their crontab lines and exact commands are in [setup.md](setup.md#commands-of-every-job); every command runs from the project root.

## Data Collector Behavior
The apewisdom.io API only returns the current snapshot, so a day that is not collected cannot be fetched later. The collector is therefore built to make the most of each run:
- All pages: the API serves 100 tickers per page and reports the total (`count`) and the number of pages (`pages`) with every page. The collector fetches page 1, then pages 2 to `pages` with a 2-second pause between them, and stores every ticker of the day (typically 500 to 1,200), not only the top 100. A ticker that appears on two pages (the ranking can shift while the pages are fetched) keeps its first, best-ranked entry.
- Incomplete runs are stored, not dropped: page 1 is mandatory, but a later page that still fails after its own short retry (3 attempts) is left out. The pages that were fetched are stored, the run is marked `partial` in the run log and the Telegram message names the missing pages. A complete day with a missing tail is better than a lost day.
- One malformed entry does not cost the day: before the insert, every result is checked against the table's columns. A name longer than 100 characters is truncated to 100. A result whose ticker is empty or longer than 10 characters, or whose rank, mentions, upvotes or 24h-ago values are not JSON integers that fit an `INT` column (a number sent as a string counts as invalid; only `mentions_24h_ago` may be empty), is left out, as is any result whose check fails unexpectedly; the remaining rows are stored, the run is marked `partial` and the dropped tickers are named in the run log and the Telegram message.
- Run log: every run, also a failed or skipped one, is recorded in the `collector_run` table with its UTC start and end time, the API's `count` and `pages`, the pages fetched, the rows written and its status (`ok`, `partial`, `failed`, `skipped`).
- Retries with backoff: network errors (for example a temporary DNS failure) are retried for about 25 minutes, and every request has a timeout so a hanging connection cannot block the run. A database that is not reachable yet (for example right after a reboot) is retried for about 4 minutes.
- Telegram notifications: a successful run sends a message with the number of rows written, the pages fetched and the API's `count` (for example `Update done: 529 rows stored in MySQL! (6/6 pages, count 529)`). A run that still fails after all retries sends a message with a short error reason. A failure to send the Telegram message never changes the outcome of the run.
- Exit code: the script exits with status 0 on success and 1 on failure, so failed runs show up in cron.log.
- The 4PM data is never overwritten: one row per ticker per day (primary key Date + Ticker). When the database already contains rows for today, the script logs this and exits with status 0 without calling the API (and without a Telegram message). Rows are written with a plain `INSERT` in a single transaction, so existing rows are never updated or replaced. If another run stores today's data at the same moment, the duplicate key is detected, nothing is written and the script exits with status 0. This makes a manual re-run, or the optional fallback cron run (see [setup.md](setup.md#4-automation-cronjob)), safe: it only collects data if the scheduled run failed.

## Borrow Snapshot
"collectors/borrow.py" archives how easy it is to borrow (short) the collected tickers. Interactive Brokers publishes its short-stock list `usa.txt` anonymously (no account needed) with the borrow fee, the rebate and the shares available per symbol, but keeps no history: a day that is not archived is lost.

What one run (`--slot 1605` or `--slot 2145`) does:
1. If today's slot already has rows in `borrow_snapshot`, the slot is done: it exits with status 0 without downloading anything (run status `skipped`). Otherwise it reads the tickers stored for today in `apewisdom_daily`, plus the benchmarks SPY and IWM and the tickers whose [hype warning](#hype-warning) check is still open (also when they left the Reddit list; none while the hype warning tables do not exist) (a ticker longer than the 10-character column is skipped).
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
1. `prices`: Massive Grouped Daily of that day (all US tickers in one call, unadjusted with `adjusted=false`, OTC included) is filtered to the tickers stored in `apewisdom_daily` for the same day (the 16:00 Berlin collection is 10:00 in New York that trading day) plus SPY and IWM and the tickers of [hype warnings](#the-check-after-20-trading-days-and-the-monthly-message) whose check is still open, and stored in `price_daily`. Share classes are matched across spellings (`BRK.B`, `BRK-B`) and stored in the ApeWisdom spelling. Splits and dividends of the last 7 days (late announcements are caught; stored ones are skipped) for every ticker ever collected go into `corporate_action`. An empty Grouped Daily (weekend, holiday) is logged as `skipped`, not as an error; on a weekday it is asked again after 5 and 10 minutes first. A day that is stored already is not fetched again.
2. `edgar`: SEC's daily filing index of the previous days is read; for every collected ticker whose company (CIK, from SEC's ticker list in `ticker_cik`) filed a 10-Q, 10-K, 20-F or 40-F (or an amendment), the share counts of its XBRL companyfacts go into `edgar_shares` with their filing date. The job writes one `collector_run` row per EDGAR index day it handles (these rows mark the day as done) and none when no index day is due; a weekday whose index is not published yet is tried again on the next run (up to 3 days, then it counts as a holiday). Missed days of the last week are caught up.

Telegram messages are sent only for a failed or partial job; the exit status is non-zero when a job failed. A missed day can be fetched by hand later, from the project root (its rows are then marked `reconstructed` = 1):
```bash
python3 -m collectors.market_data --date 2026-12-18
```

### Share Count Rotation
"collectors/shares.py" (02:40) stores Massive's Ticker Overview (shares outstanding, the vendor's market cap, listing date, type) in `shares_snapshot`. Massive answers one ticker per call at 5 calls per minute, so the tickers of the newest collection day are asked in a rotation. A ticker is asked **daily** when any of these holds (thresholds are constants at the top of `collectors/shares.py`):
- `DAILY_MCAP_LIMIT`: its last known market cap is below $10B;
- `VOL_LIMIT` / `BIG_MOVE`: over the last `VOL_WINDOW` = 20 trading days in `price_daily` its annualized close-to-close volatility is above 60%, or one day moved by 10% or more (closes are corrected for splits; at least `VOL_MIN_RETURNS` = 5 day returns are needed for the volatility);
- `NEW_LISTING_DAYS`: it was listed less than 365 days ago (the Ticker Overview's `list_date`; recent IPOs have too little price history for the volatility test);
- no share count is stored for it yet (never asked, or Massive gave none although the ticker is a company share; ETFs, funds and tickers Massive does not know never get one and are asked at the slower pace).

All other tickers are asked every `OTHER_INTERVAL_DAYS` = 3 days. Each night's queue starts with the never-asked tickers; every other due ticker follows by how overdue it is: days since its last fetch divided by its class interval (1 for daily tickers, 3 for the others), highest first, on a tie the daily ticker first. A calm large cap two intervals behind therefore outranks a daily ticker asked yesterday, and neither class starves the other. The run stops before 06:30 Berlin (`RUN_END`; a manual run at another time after at most 4 hours); tickers not reached carry over to the next night and move up as they grow more overdue. Because of Massive's limit of 5 calls per minute, on days with many tickers the daily class may only be refreshed every 2nd day. The run is logged as `shares` in `collector_run`; Telegram reports it only if it failed, a ticker failed, a never-asked ticker was not reached before the deadline, or a ticker not reached has gone unfetched for more than 2x its class interval (`STALE_FACTOR`: daily tickers more than 2 days, the others more than 6). Any other carry-over is normal: the run stays `ok` and its remark gives the carried-over count. A ticker without shares (ETF) is stored with empty values and is not an error.

## FINRA Short Data
"collectors/finra.py" adds two free FINRA datasets for the collected tickers. Both come from FINRA's public CDN (`cdn.finra.org`, no account, no key), are free for your own non-commercial use under [FINRA's terms of use](https://www.finra.org/terms-of-use) and reach back years, so the whole period since 2025-11-11 can be filled in afterwards (unlike the IBKR borrow file, which keeps no history). Requests carry the project's generic User-Agent and are paced (1 second before each).

**What the data means, and what it does not mean.** Neither dataset is borrow data: they say nothing about the borrow fee or how many shares can be borrowed (that is `borrow_snapshot`, only from 2026-12-22 on). They show how heavily a stock is shorted, as context for the borrow question:
- **Short volume** (`finra_short_volume`, daily): of the trades reported to FINRA's trade reporting facilities that day (off-exchange trading: wholesalers, dark pools; for OTC stocks the OTC Reporting Facility), how many shares were sold short. It is trading volume, not a position: much of it comes from market makers selling short to fill customer buy orders and covering within the day. `total_volume` is only the volume reported to FINRA, not the stock's whole market volume (trades on the exchanges themselves are missing), so the ratio `short_volume / total_volume` is a share of off-exchange volume; across all stocks its median is around 45% (one sample day), so a high ratio alone does not mean anyone bets against the stock. Use it for changes over time and comparisons, not as "x% of all trading was short".
- **Short interest** (`finra_short_interest`, twice a month): the open short positions brokers report to FINRA at the settlement date (the 15th and the month end, or the trading day before), for exchange-listed and OTC stocks. FINRA publishes it 7 trading days after the settlement date (`published`; the rule gives every date of FINRA's published schedules for 2025 to 2027), so it is 1-2 weeks old when it becomes public. **Use a value only from `published` on**, and to be safe from the following trading day, like the EDGAR share counts. FINRA's CDN file usually appears some days after the publication date (`file_time_utc` is its time).

### Nightly run: finra.py (02:20)
The trading day is taken from New York time: at 02:20 Berlin it is 20:20 (in the weeks of the daylight-saving offset 21:20) in New York, after FINRA's daily files are out (about 17:15 New York time), so the run gets the US trading day just ended; on a weekend or a market holiday (NYSE calendar) it is the trading day before, which is stored already.
1. Short volume: FINRA's two daily files of that day, `CNMSshvol<YYYYMMDD>.txt` (exchange-listed stocks) and `FORFshvol<YYYYMMDD>.txt` (OTC stocks), are checked (header line, and a last line with the number of data lines) and filtered to the tickers stored in `apewisdom_daily` for the same day plus SPY and IWM. FINRA writes share classes as `BRK/B`; they are stored in the ApeWisdom spelling `BRK.B`. Trading days of the last 10 days that are not stored yet (a missed night, or a file that was late) are caught up and marked `reconstructed` = 1. A collected ticker without off-exchange trades that day has no row.
2. Short interest: every settlement date published in the last 30 days that is not stored yet is fetched from `shrt<YYYYMMDD>.csv` and stored for every ticker collected so far plus SPY and IWM. If a wanted ticker has no row for the newest published settlement date (it was collected for the first time after that file was stored, or FINRA's file does not list it), that one file is downloaded again and the tickers now found are added with `reconstructed` = 1; this is at most one extra download per night and is noted in the run remark (since some collected tickers are never in FINRA's file, it usually happens every night). The file writes share classes without separator (`BRKB`); a dotted ticker (`BRK.B`) is matched to that symbol only on NYSE or AMEX, the markets where the file lists share classes (elsewhere a joined symbol is another security, e.g. `BRKC` on ARCA is an ETF).

The run writes one `collector_run` row (job `finra`, `collection_date` = the trading day) and is `skipped` when there is nothing new: a weekend or holiday, everything stored already, or a file not published yet (that is tried again by the next run). Rows are written with plain `INSERT`s and never updated. Telegram is used only when something failed or is overdue (a daily file still missing 3 trading days later, a short interest file still missing on the CDN 14 days after its publication date): status `partial` when other data was stored, else `failed` (exit status 1). A single missed day can be fetched by hand with the backfill ([backfills.md](backfills.md#finra-short-data-backfill_finrapy)), from the project root (marked `reconstructed` = 1):
```bash
python3 -m backfill.backfill_finra --from 2026-12-18 --to 2026-12-18
```

## Hype Warning
"collectors/hype_warning.py" sends a short Telegram warning about Reddit-hyped stocks below $50M market cap, through the same bot that sends the backups. A look back over the collected data found that of 94 stocks below $50M market cap that newly entered the Reddit top 100 from December 2025 to November 2026, 81 % did worse than the S&P 500 over the next 20 trading days (median: 30 percentage points worse); from $50M up the effect was not proven, so larger stocks are not listed. The message is a warning before buying, not a trading tip and not a forecast for a single stock: single stocks can still rise sharply, and most of these stocks cannot be borrowed for a short sale.

Example of the daily message:
```text
⚠️ Reddit hype warning 2026-12-28
These stocks from the Reddit top 100 with a market cap below $50M are statistically likely to underperform over the next 20 trading days:

🆕 RSPL Reverse Split Ltd ($15M) · borrowable, 0.8 % p.a.
🆕 TINY Tiny Corp ($20M) · borrowable, 12.8 % p.a.
MIDC Mid & Co ($40M) · not borrowable

Shortable at IBKR now: RSPL (0.8 % p.a.), TINY (12.8 % p.a.)
Of 94 stocks below $50M market cap that newly entered the Reddit top 100 from Dec 2025 to Nov 2026, 81 % did worse than the S&P 500 over the next 20 trading days (median: 30 points worse). A look back, not a forecast for a single stock.
🆕 = new (in no warning of the last 20 trading days). Single stocks can still rise sharply. A warning before buying, not a recommendation to trade.
```

Example of the monthly check:
```text
📊 Reddit hype warning: check of December 2026
Warnings finished (20 trading days after the warning): 5, counted: 4
Did worse than the S&P 500: 2 of 4 (50 %)
Difference to the S&P 500: median −5.0 points, mean +60.1 points
Counted with their last close (stopped trading or delisted): GONE (last close 2026-12-11)
Not counted: SPLT (looks like a split missing in the data)
Too few to conclude anything (fewer than 20 counted).
Since the start: 5 finished, 4 counted; 50 % did worse than the S&P 500, median −5.0 points
Price returns without dividends, against SPY over the same days.
```

### The daily list (16:15, again at 18:15)
On every US trading day (NYSE calendar, the same one the FINRA job uses) the run builds the day's list once and stores it in `hype_warning`:
1. **Universe**, as in the evaluation: today's top 100 of `apewisdom_daily` (``Rank`` <= 100), without ETFs and funds (the evaluation's name pattern `ETF|Trust|Fund|iShares|SPDR|Vanguard|ProShares|Direxion|Invesco|Global X|BlackRock|Index`, its fixed list SPY, QQQ, VOO, VTI, VT, TQQQ, SQQQ, and Massive ticker types ETF, ETN, ETV, ETS, FUND) and without word-like tickers whose mentions are mostly not about the stock (its `JARGON` list and every ticker of 1 or 2 letters, except its `WHITELIST`; both lists are copied at the top of the script).
2. **Market cap, point-in-time**: only data stored before the run is used. It is the newest known share count times the newest unadjusted close before today (`price_daily`, at most 5 trading days old; normally yesterday's close, like the evaluation, which took all size figures from the close of the day before):
   - share count: the newest `shares_snapshot` count (Massive, as of its `Date`) or the newest SEC EDGAR cover-page count of `edgar_shares` filed before today (as of its `period_end`), whichever is newer (EDGAR on a tie, as in the evaluation). EDGAR counts of foreign filers (20-F/40-F) are not used, and when both exist and differ by more than 2.5x (typically ADRs, where EDGAR counts ordinary shares) Massive's is used. Counts older than 400 days are not used.
   - split-safe: the count is carried across the splits in `corporate_action` between its as-of date and the close's date, so a count from before a 1-for-10 reverse split is divided by 10. A Massive count is taken to include a split executed on its own `Date`.
   - a ticker without a known share count or recent close (for example one collected for the first time today) is **left out, not guessed**; the run remark names it, and it joins on a later day once the nightly jobs have its data. Results below $1M are taken as data errors.
3. **Below $50M only** (`MCAP_LIMIT` at the top of the script): every stock of the list has a market cap below $50M.
4. **New**: a ticker that was in no list sent on the 20 trading days before. A list that was not sent (nothing new on it, or Telegram failed) does not count, so a stock stays new until a message has named it, and one that stays on the list becomes new again once the last message naming it is more than 20 trading days old. A message is sent only when the list has at least one new ticker; it shows the whole list, new tickers marked with 🆕.
5. **Borrow data** per ticker from the 16:05 `borrow_snapshot` (Interactive Brokers): "borrowable, x % p.a.", "not borrowable" (not in the IBKR file, or no shares available) or "no borrow data" (no 16:05 row, or IBKR gives no availability for it: unknown is never shown as not borrowable). The last line names the stocks that are **shortable at IBKR now** (in the 16:05 file with shares available, with their fee), "none" if there are none, with the stocks without borrow data named after it, or "borrow data not available today" when there is none for any stock (for example because the 16:05 snapshot is missing or failed). The borrow values are stored with the warning.

Timing: the run is scheduled at 16:15 and waits (checking every 2 minutes, up to 40 minutes) until today's collection and the `borrow_1605` run are logged (only runs since their latest scheduled start count, so the 18:15 run waits for the 18:00 fallback although the failed 16:00 run is logged already); without the borrow snapshot after that it goes on without borrow data. A run started before 16:00 does not wait. If today's collection failed, no list is built (run status `partial`) and the 18:15 run (after the 18:00 fallback collection) builds it; tickers collected by the fallback have no 16:05 borrow rows.

### Messages: never twice, retried when they fail
Every message Telegram accepted is stored in `hype_warning_message`; a list with a row there is not sent again, so a second run on the same day (cron, the Pi-Cockpit button or a terminal) sends nothing (run status `skipped`). If Telegram does not take the message, the run is `partial` (exit status 1, shown in the Pi-Cockpit) and a later run of the same day (18:15) sends it. If Telegram took the message but it could not be stored (database down), the run is `partial` too, with the remark "sent but not recorded": a later run that day sends it again, and without one the list counts as not sent, so its stocks stay new and are not checked. A list is never sent on a later day: its stocks stay new, so the next day's list names them again. The warning is a normal message with a sound; the backup file is sent silently (see [backup.md](backup.md)), and failure messages of all jobs keep their sound. A failed run sends a failure message.

### The check after 20 trading days, and the monthly message
Every new warning (`is_new` = 1) of a list that was sent is checked once its 20 trading days are over (`hype_warning_eval`): entry at the close of the warning day, exit at the close 20 trading days later, the price return with the splits of `corporate_action` taken out, compared with SPY (the S&P 500) over the same days (`excess_pct`), the same comparison as the look back in the daily message. Dividends are not included. Whether a stock was borrowable at the warning, and at what fee, stays stored with the warning in `hype_warning`.

So that every check has its prices and borrow rows even when the ticker is no longer collected, the nightly prices job (`market_data.py`) stores the prices of the tickers whose check is still open, taken from the same Grouped Daily download, and the borrow job (`borrow.py`, both slots) stores their IBKR rows from the same file (no extra download or API call; both work as before while the hype warning tables do not exist).

Extreme outcomes are not dropped, and missing data is never counted as a hit. If the exit close or SPY's close is still missing, the check waits up to 5 trading days after the exit day for a late price, then:
- **counted** (`ok`): the exit close is there. A big jump from one available close to the next (a factor of 1.8 or more, split-corrected) counts as a real move, for example a squeeze;
- **counted with the last close** (`last_close`): the stock has no close on the exit day because it stopped trading or was delisted; its last close is the exit (named in the monthly message with that day);
- **not counted** (`missing_split`): a jump that looks like a split missing in `corporate_action`: a ratio within 10 % of a usual split factor (2, 3, 4, 5, 10, 20, 50, ...) and no jump in dollar volume (at most 3 times the median of the up to 10 closes before it; a real squeeze multiplies the volume, a missing split leaves the dollar volume about the same). The constants are at the top of the script;
- **not counted** (`no_price`, `no_benchmark`): no close on the warning day or none after it, or no SPY close.

Every stock that is not counted is named in the monthly message with its reason.

On the first trading day of a month (or one of the 4 trading days after it, if that run failed) the run sends the check of the warnings whose exit day was in the month before: how many finished and how many are counted, how many of those did worse than the S&P 500, the median and mean difference, the stocks counted with their last close and the ones not counted, by name. A warning that got its result only after the message of its month (for example a stock that stopped trading, known 5 trading days after the exit day), or whose monthly message was never sent, is included in the next monthly message, which says how many these are. With fewer than 20 counted warnings the message says that this is too few to conclude anything. No message is sent if there is nothing to report.

The run writes one `collector_run` row (job `hype_warning`, `collection_date` = the Berlin day): `ok` when it stored or sent something, `skipped` when there was nothing to do (no US trading, nothing new, or another run of the job was active), `partial` when a message was not sent, was sent but not recorded, or, from 16:00 on, the list could not be built because the day's collection is missing, `failed` on an error.

### Deploying on the Pi
1. Update the project folder (e.g. `git pull`).
2. Import the schema again; it only adds the missing tables `hype_warning`, `hype_warning_eval` and `hype_warning_message` (see [setup.md](setup.md#1-database-configuration)). The database user needs nothing beyond `SELECT` and `INSERT`.
3. Add the two hype warning crontab lines (16:15 and 18:15) from [setup.md](setup.md#4-automation-cronjob).
4. Restart the Pi-Cockpit (`sudo systemctl restart cockpit@<user>`) so it shows the job and its button.
5. Optional, to check it: `venv/bin/python3 -m collectors.hype_warning` from the project root after 16:05 on a trading day; a second run sends nothing. The first list after deployment marks every ticker as new, since no earlier list was sent yet.
