-- Schema for the apewisdom_database (MariaDB / MySQL).
--
-- Safe to re-run against an existing database: it only creates tables that
-- are missing and never drops or changes stored data.
--
--   mysql -u <user> -p apewisdom_database < schema.sql
--
-- Collation utf8mb4_0900_ai_ci: MySQL 8's default; MariaDB accepts it since
-- 11.4.5 as an alias of utf8mb4_uca1400_nopad_ai_ci (so also on 11.8).
-- `Rank` is a reserved word in MySQL 8 (not in MariaDB): quote it there.

-- One row per ticker per day: the daily apewisdom.io snapshot written by
-- ApeWisdom.py. (Date, Ticker) is the primary key. Since collector_run exists
-- (its first 'apewisdom' entry), all API pages are stored, not only the top
-- 100; the top 100 of a day are the rows with `Rank` <= 100.
CREATE TABLE IF NOT EXISTS `apewisdom_daily` (
  `Date` date NOT NULL,
  `Rank` int(11) DEFAULT NULL,
  `Ticker` varchar(10) NOT NULL,
  `Name` varchar(100) DEFAULT NULL,
  `Mentions` int(11) DEFAULT NULL,
  `Upvotes` int(11) DEFAULT NULL,
  `rank_24h_ago` int(11) DEFAULT NULL,
  `mentions_24h_ago` int(11) DEFAULT NULL,
  PRIMARY KEY (`Date`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- One row per run of a collector job, also failed and skipped runs. Times in
-- UTC. Written with a single INSERT at the end of the run (no UPDATE needed).
--   job:     'apewisdom' (ApeWisdom.py), 'borrow_1605' / 'borrow_2145' (borrow.py),
--            'prices' / 'edgar' (market_data.py), 'shares' (shares.py),
--            'finra' (finra.py), 'hype_warning' (hype_warning.py),
--            'backfill_prices' / 'backfill_mcap' / 'backfill_finra' (the
--            one-time backfills)
--   collection_date: the collection day (Berlin), as in apewisdom_daily.Date;
--            for 'prices', 'shares' and 'finra' the US trading/fetch day, for
--            'edgar' the EDGAR index day, for the backfills the last day of
--            the range
--   status:  ok, partial (stored, but API pages are missing or invalid
--            results were dropped), failed (nothing stored), skipped
--            (already stored, nothing to do)
--   api_count / api_pages / pages_ok: the API's 'count' and 'pages' and the
--            pages fetched with results; rows_written: rows inserted by the run
--   source_timestamp: the source's own timestamp, e.g. the IBKR '#BOF|...' header
--   remark:  free text
CREATE TABLE IF NOT EXISTS `collector_run` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `job` varchar(20) NOT NULL,
  `collection_date` date NOT NULL,
  `start_utc` datetime(3) NOT NULL,
  `end_utc` datetime(3) DEFAULT NULL,
  `status` enum('ok','partial','failed','skipped') NOT NULL,
  `api_count` int DEFAULT NULL,
  `api_pages` int DEFAULT NULL,
  `pages_ok` int DEFAULT NULL,
  `rows_written` int DEFAULT NULL,
  `source_timestamp` varchar(40) DEFAULT NULL,
  `remark` varchar(300) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `job_date` (`job`,`collection_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Interactive Brokers borrow snapshot (usa.txt) written by borrow.py: one row
-- per ticker collected that day in apewisdom_daily (plus SPY and IWM and the
-- tickers of hype warnings still being checked) and slot
-- ('1605' / '2145', Berlin time). Rows are never updated.
--   file_time_et:     the file's '#BOF|YYYY.MM.DD|HH:MM:SS' time (New York)
--   in_file:          0 = not in the file, i.e. not borrowable or not listed at IBKR
--   available:        shares available; '>10000000' is stored as 10000000 with
--                     available_capped = 1
--   fee_pct / rebate_pct: FEERATE / REBATERATE in % p.a. ('NA' -> NULL)
CREATE TABLE IF NOT EXISTS `borrow_snapshot` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `slot` enum('1605','2145') NOT NULL,
  `file_time_et` datetime DEFAULT NULL,
  `in_file` tinyint(1) NOT NULL,
  `available` bigint DEFAULT NULL,
  `available_capped` tinyint(1) NOT NULL DEFAULT 0,
  `fee_pct` decimal(10,4) DEFAULT NULL,
  `rebate_pct` decimal(10,4) DEFAULT NULL,
  `ibkr_conid` bigint DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  PRIMARY KEY (`Date`,`Ticker`,`slot`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- Market data (phase 2): prices, corporate actions, share counts.
-- Rows are never updated: a stored key means "already stored" and is skipped.
-- Live and backfilled rows sit side by side, told apart by `source` (part of
-- the key, so a backfill never collides with or replaces a live row) and
-- `reconstructed` (1 = fetched afterwards, 0 = collected on the day itself).
-- ---------------------------------------------------------------------------

-- Unadjusted day prices from Massive Grouped Daily (adjusted=false), one row
-- per US trading day and ticker collected that day in apewisdom_daily, plus
-- SPY and IWM, the tickers of the top 100 from 5 trading days before to 20
-- trading days after each day they were in it, and the tickers of hype
-- warnings still being checked (hype_warning_eval). Written by market_data.py
-- (source 'massive') and backfill_prices.py (source 'massive_backfill',
-- reconstructed = 1). Ticker is in the ApeWisdom spelling (BRK.B).
CREATE TABLE IF NOT EXISTS `price_daily` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `source` varchar(20) NOT NULL,
  `open_` decimal(18,6) DEFAULT NULL,
  `high_` decimal(18,6) DEFAULT NULL,
  `low_` decimal(18,6) DEFAULT NULL,
  `close_` decimal(18,6) DEFAULT NULL,
  `volume` decimal(20,4) DEFAULT NULL,
  `vwap` decimal(18,6) DEFAULT NULL,
  `trades` int DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  `reconstructed` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Date`,`Ticker`,`source`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Splits and dividends from Massive for every ticker ever collected (plus SPY
-- and IWM). effective_date: execution date of a split, ex-dividend date of a
-- dividend. A split turns split_from old shares into split_to new ones; amount
-- is the cash dividend per share in currency (several dividends of a ticker
-- on the same ex-date in one currency are summed).
CREATE TABLE IF NOT EXISTS `corporate_action` (
  `Ticker` varchar(10) NOT NULL,
  `kind` enum('split','dividend') NOT NULL,
  `effective_date` date NOT NULL,
  `source` varchar(20) NOT NULL,
  `split_from` decimal(18,6) DEFAULT NULL,
  `split_to` decimal(18,6) DEFAULT NULL,
  `amount` decimal(18,6) DEFAULT NULL,
  `currency` char(3) DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  `reconstructed` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Ticker`,`kind`,`effective_date`,`source`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Share count and market cap as Massive's Ticker Overview reported them on
-- the fetch day (shares.py, rotating). Date is the US (New York) date of the
-- fetch, so it lines up with that evening's price_daily row. A row with
-- empty values means Massive had no share data that day (ETF, fund, unknown
-- ticker). Point-in-time only in the sense "what the vendor knew that day".
--   shares:          share_class_shares_outstanding
--   shares_weighted: weighted_shares_outstanding
--   market_cap:      the vendor's own figure, for checks only
--   list_date:       list_date (recent listings are fetched daily)
--   ticker_type:     the vendor's ticker type (CS = common stock, ETF, ADRC, ...)
CREATE TABLE IF NOT EXISTS `shares_snapshot` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `source` varchar(20) NOT NULL,
  `shares` bigint DEFAULT NULL,
  `shares_weighted` bigint DEFAULT NULL,
  `market_cap` decimal(22,2) DEFAULT NULL,
  `list_date` date DEFAULT NULL,
  `ticker_type` varchar(10) DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  `reconstructed` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Date`,`Ticker`,`source`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- SEC EDGAR XBRL share counts (companyfacts) with their filing date: strictly
-- point-in-time, a value is known from the day after `filed`.
--   concept:    'dei:EntityCommonStockSharesOutstanding' (cover page) or
--               'us-gaap:CommonStockSharesOutstanding' (balance sheet); counts of
--               several share classes in the same filing and date are summed
--   period_end: the fact's 'end' date; shares: its value; filed: its 'filed'
--               date; form: the form of the filing (10-Q, 10-K, 20-F, ...)
CREATE TABLE IF NOT EXISTS `edgar_shares` (
  `cik` int NOT NULL,
  `accn` varchar(25) NOT NULL,
  `concept` varchar(60) NOT NULL,
  `period_end` date NOT NULL,
  `shares` bigint NOT NULL,
  `filed` date NOT NULL,
  `form` varchar(10) DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  PRIMARY KEY (`cik`,`accn`,`concept`,`period_end`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Ticker -> SEC CIK from SEC's company ticker list, for collected tickers. A
-- new row is added when a ticker first appears or its CIK changes; valid_from
-- is the day the mapping was first seen.
CREATE TABLE IF NOT EXISTS `ticker_cik` (
  `Ticker` varchar(10) NOT NULL,
  `cik` int NOT NULL,
  `valid_from` date NOT NULL,
  PRIMARY KEY (`Ticker`,`valid_from`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Backfill only: market cap COMPUTED afterwards (backfill_mcap.py), not
-- observed. Never mixed with the live tables above.
--   method:            method and version, e.g. 'round2_edgar_v1'
--   shares:            point-in-time share count on Date (EDGAR value known
--                      then, carried across later splits)
--   shares_source:     where the share count comes from ('edgar')
--   shares_known_from: the day the count became public (day after filing)
--   split_corrected:   1 = the count's split basis was corrected using
--                      neighbouring (also later) share counts
--   close_price:       unadjusted close from price_daily
CREATE TABLE IF NOT EXISTS `mcap_reconstructed` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `method` varchar(30) NOT NULL,
  `shares` bigint DEFAULT NULL,
  `shares_source` varchar(10) DEFAULT NULL,
  `shares_known_from` date DEFAULT NULL,
  `split_corrected` tinyint(1) NOT NULL DEFAULT 0,
  `close_price` decimal(18,6) DEFAULT NULL,
  `market_cap` decimal(22,2) DEFAULT NULL,
  `created_utc` datetime NOT NULL,
  PRIMARY KEY (`Date`,`Ticker`,`method`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- FINRA short data (finra.py nightly, backfill_finra.py once). Free, without
-- an account, for own non-commercial use under FINRA's terms. Trading and
-- position data, NOT borrow data: neither says what borrowing costs or how
-- many shares are available (that is borrow_snapshot). Ticker in the ApeWisdom
-- spelling (BRK.B). Rows are never updated; reconstructed = 1 marks rows
-- fetched afterwards (backfill, or a catch-up of a missed day).
-- ---------------------------------------------------------------------------

-- Reg SHO daily short sale volume, one row per US trading day and ticker
-- collected that day in apewisdom_daily (plus SPY and IWM), from FINRA's CNMS
-- (exchange-listed) and FORF (OTC) files. Only trades reported to FINRA's
-- facilities (off-exchange trading), not the whole market volume.
--   short_volume:        shares sold short in those trades (FINRA reports
--                        fractional shares)
--   short_exempt_volume: part of short_volume marked short exempt
--   total_volume:        all shares traded in those trades
--   market:              the reporting facilities, e.g. 'B,Q,N' (CNMS) or 'O' (OTC)
CREATE TABLE IF NOT EXISTS `finra_short_volume` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `short_volume` decimal(20,6) NOT NULL,
  `short_exempt_volume` decimal(20,6) NOT NULL,
  `total_volume` decimal(20,6) NOT NULL,
  `market` varchar(20) DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  `reconstructed` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Date`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Consolidated short interest (exchange-listed and OTC) per settlement date
-- (`settlement_date`, twice a month) for the tickers collected up to the time
-- the file was fetched (plus SPY and IWM); a ticker collected for the first
-- time later is added for the newest published settlement date by the nightly
-- run and for older ones by a rerun of backfill_finra.py (reconstructed = 1).
-- As FINRA delivers it. Point-in-time: a value is public only from
-- `published` on.
--   short_interest / short_interest_prev: open short position in shares at
--                    this and at the previous settlement date
--   avg_daily_volume: FINRA's average daily volume; days_to_cover: FINRA's
--                    short_interest / avg_daily_volume (999.99 = no volume)
--   market:          FINRA's market class (NYSE, NNM, SC, ARCA, BZX, AMEX, OTC, ...)
--   revised:         1 = the previous cycle's position was revised (flag R)
--   split:           1 = a split took place in this cycle (flag S)
--   published:       FINRA's publication date (7 trading days after settlement_date)
--   file_time_utc:   the CDN file's Last-Modified time (available by then at the latest)
CREATE TABLE IF NOT EXISTS `finra_short_interest` (
  `settlement_date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `short_interest` bigint NOT NULL,
  `short_interest_prev` bigint DEFAULT NULL,
  `avg_daily_volume` bigint DEFAULT NULL,
  `days_to_cover` decimal(10,2) DEFAULT NULL,
  `market` varchar(10) DEFAULT NULL,
  `revised` tinyint(1) NOT NULL DEFAULT 0,
  `split` tinyint(1) NOT NULL DEFAULT 0,
  `published` date NOT NULL,
  `file_time_utc` datetime DEFAULT NULL,
  `fetched_utc` datetime NOT NULL,
  `reconstructed` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`settlement_date`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- Reddit hype warning (collectors/hype_warning.py): the daily list of Reddit
-- top-100 stocks below $50M market cap sent to Telegram, its check 20 trading
-- days later and the messages sent. Rows are never updated.
-- ---------------------------------------------------------------------------

-- The daily list: one row per collection day (Berlin, as apewisdom_daily.Date,
-- always a US trading day) and listed ticker. Only data stored before the run
-- is used (point-in-time).
--   market_cap:    shares x close_price, below $50M
--   shares:        the newest known share count (shares_source 'massive' =
--                  shares_snapshot, 'edgar' = edgar_shares, as of shares_asof),
--                  corrected for the splits between shares_asof and close_date
--   close_price / close_date: the newest unadjusted close before Date
--   is_new:        1 = in no list sent on the 20 trading days before (a day
--                  whose list was sent has a 'daily' hype_warning_message);
--                  only these rows of sent lists are checked
--   borrow_known:  1 = a 16:05 borrow_snapshot row of the ticker existed; then
--                  borrow_in_file / borrow_available / borrow_available_capped /
--                  borrow_fee_pct are copied from it (whether the stock was
--                  borrowable at the warning, and at what fee)
CREATE TABLE IF NOT EXISTS `hype_warning` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `Name` varchar(100) DEFAULT NULL,
  `Rank` int DEFAULT NULL,
  `Mentions` int DEFAULT NULL,
  `market_cap` decimal(22,2) NOT NULL,
  `shares` bigint NOT NULL,
  `shares_source` enum('massive','edgar') NOT NULL,
  `shares_asof` date NOT NULL,
  `close_price` decimal(18,6) NOT NULL,
  `close_date` date NOT NULL,
  `is_new` tinyint(1) NOT NULL,
  `borrow_known` tinyint(1) NOT NULL,
  `borrow_in_file` tinyint(1) DEFAULT NULL,
  `borrow_available` bigint DEFAULT NULL,
  `borrow_available_capped` tinyint(1) DEFAULT NULL,
  `borrow_fee_pct` decimal(10,4) DEFAULT NULL,
  `created_utc` datetime NOT NULL,
  PRIMARY KEY (`Date`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- The check of a new warning (hype_warning.is_new = 1, list sent) after 20
-- trading days: entry at the close of the warning day (Date), exit at the
-- close of exit_date, price return without dividends, splits from
-- corporate_action taken out (split_factor = new shares per old share in
-- between), compared with SPY (the S&P 500) from Date to exit_date.
--   outcome:        counted: ok, or last_close (no close on exit_date: its
--                   last close before it, on last_close_date, is the exit;
--                   remark says whether the stock stopped trading or was
--                   delisted, i.e. has no close after exit_date, or traded
--                   again later); not counted: missing_split (an upward jump
--                   of x1.8 or more without a known split, on a dollar volume
--                   of at most the price ratio times the median of the up to
--                   10 closes before it, or unknown: a reverse split missing
--                   in corporate_action; falls, and jumps on more dollar
--                   volume, e.g. a squeeze, are real moves), no_price (no
--                   close on the warning day, or none after it; remark says
--                   which),
--                   no_benchmark (SPY close missing)
--   exit_close:     the close used as exit (on exit_date, or on last_close_date)
--   ret_pct / spy_ret_pct / excess_pct: return of the stock (to exit_close)
--                   and of SPY (to exit_date), and their difference, in %
CREATE TABLE IF NOT EXISTS `hype_warning_eval` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `exit_date` date NOT NULL,
  `outcome` enum('ok','last_close','missing_split','no_price','no_benchmark') NOT NULL,
  `entry_close` decimal(18,6) DEFAULT NULL,
  `exit_close` decimal(18,6) DEFAULT NULL,
  `split_factor` decimal(20,8) NOT NULL DEFAULT 1,
  `last_close_date` date DEFAULT NULL,
  `ret_pct` decimal(14,4) DEFAULT NULL,
  `spy_ret_pct` decimal(14,4) DEFAULT NULL,
  `excess_pct` decimal(14,4) DEFAULT NULL,
  `remark` varchar(200) DEFAULT NULL,
  `evaluated_utc` datetime NOT NULL,
  PRIMARY KEY (`Date`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Every hype warning message Telegram accepted: kind 'daily' (ref_date = the
-- list's day, on which it was sent) or 'monthly' (ref_date = the first trading
-- day of the month it was sent in), with its text. A message with a row here is
-- never sent again.
CREATE TABLE IF NOT EXISTS `hype_warning_message` (
  `kind` enum('daily','monthly') NOT NULL,
  `ref_date` date NOT NULL,
  `sent_utc` datetime NOT NULL,
  `text` text NOT NULL,
  PRIMARY KEY (`kind`,`ref_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
