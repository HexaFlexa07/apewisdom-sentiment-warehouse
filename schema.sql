-- Schema for the apewisdom_database (MariaDB / MySQL).
--
-- Safe to re-run against an existing database: it only creates tables that
-- are missing and never drops or changes stored data.
--
--   mysql -u <user> -p apewisdom_database < schema.sql
--
-- Collation utf8mb4_0900_ai_ci: MySQL 8's default; MariaDB accepts it since
-- 11.4.5 as an alias of utf8mb4_uca1400_nopad_ai_ci (so also on 11.8).

-- One row per ticker per day: the daily apewisdom.io snapshot written by
-- ApeWisdom.py. (Date, Ticker) is the primary key. Since sammel_lauf exists
-- (its first 'apewisdom' entry), all API pages are stored, not only the top
-- 100; the top 100 of a day are the rows with Rang <= 100.
CREATE TABLE IF NOT EXISTS `daten_sammlung` (
  `Date` date NOT NULL,
  `Rang` int(11) DEFAULT NULL,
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
--   job:     'apewisdom' (ApeWisdom.py), 'leihe_1605' / 'leihe_2145' (leihe.py),
--            'kurse' / 'edgar' (marktdaten.py), 'aktien' (aktien.py),
--            'finra' (finra.py), 'backfill_kurse' / 'backfill_mcap' /
--            'backfill_finra' (the one-time backfills)
--   datum:   the collection day (Berlin), as in daten_sammlung.Date; for
--            'kurse', 'aktien' and 'finra' the US trading/fetch day, for
--            'edgar' the EDGAR index day, for the backfills the last day of
--            the range
--   status:  ok, teilweise (stored, but API pages are missing or invalid
--            results were dropped), fehler (nothing stored), uebersprungen
--            (already stored, nothing to do)
--   api_count / api_pages / seiten_ok: the API's 'count' and 'pages' and the
--            pages fetched with results; zeilen: rows inserted by the run
--   quelle_stand: the source's own timestamp, e.g. the IBKR '#BOF|...' header
CREATE TABLE IF NOT EXISTS `sammel_lauf` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `job` varchar(20) NOT NULL,
  `datum` date NOT NULL,
  `start_utc` datetime(3) NOT NULL,
  `ende_utc` datetime(3) DEFAULT NULL,
  `status` enum('ok','teilweise','fehler','uebersprungen') NOT NULL,
  `api_count` int DEFAULT NULL,
  `api_pages` int DEFAULT NULL,
  `seiten_ok` int DEFAULT NULL,
  `zeilen` int DEFAULT NULL,
  `quelle_stand` varchar(40) DEFAULT NULL,
  `bemerkung` varchar(300) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `job_datum` (`job`,`datum`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Interactive Brokers borrow snapshot (usa.txt) written by leihe.py: one row
-- per ticker collected that day in daten_sammlung (plus SPY and IWM) and slot
-- ('1605' / '2145', Berlin time). Rows are never updated.
--   datei_stand_et:  the file's '#BOF|YYYY.MM.DD|HH:MM:SS' time (New York)
--   in_datei:        0 = not in the file, i.e. not borrowable or not listed at IBKR
--   verfuegbar:      shares available; '>10000000' is stored as 10000000 with
--                    verfuegbar_mehr = 1
--   gebuehr_pct / rebate_pct: FEERATE / REBATERATE in % p.a. ('NA' -> NULL)
CREATE TABLE IF NOT EXISTS `leihe_snapshot` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `slot` enum('1605','2145') NOT NULL,
  `datei_stand_et` datetime DEFAULT NULL,
  `in_datei` tinyint(1) NOT NULL,
  `verfuegbar` bigint DEFAULT NULL,
  `verfuegbar_mehr` tinyint(1) NOT NULL DEFAULT 0,
  `gebuehr_pct` decimal(10,4) DEFAULT NULL,
  `rebate_pct` decimal(10,4) DEFAULT NULL,
  `ibkr_conid` bigint DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  PRIMARY KEY (`Date`,`Ticker`,`slot`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- Market data (phase 2): prices, corporate actions, share counts.
-- Rows are never updated: a stored key means "already stored" and is skipped.
-- Live and backfilled rows sit side by side, told apart by `quelle` (part of
-- the key, so a backfill never collides with or replaces a live row) and
-- `rekonstruiert` (1 = fetched afterwards, 0 = collected on the day itself).
-- ---------------------------------------------------------------------------

-- Unadjusted day prices from Massive Grouped Daily (adjusted=false), one row
-- per US trading day and ticker collected that day in daten_sammlung, plus
-- SPY and IWM. Written by marktdaten.py (quelle 'massive') and
-- backfill_kurse.py (quelle 'massive_backfill', rekonstruiert = 1). Ticker is
-- in the ApeWisdom spelling (BRK.B).
CREATE TABLE IF NOT EXISTS `kurs_taeglich` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `quelle` varchar(20) NOT NULL,
  `open_` decimal(18,6) DEFAULT NULL,
  `high_` decimal(18,6) DEFAULT NULL,
  `low_` decimal(18,6) DEFAULT NULL,
  `close_` decimal(18,6) DEFAULT NULL,
  `volume` decimal(20,4) DEFAULT NULL,
  `vwap` decimal(18,6) DEFAULT NULL,
  `trades` int DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  `rekonstruiert` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Date`,`Ticker`,`quelle`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Splits and dividends from Massive for every ticker ever collected (plus SPY
-- and IWM). stichtag: execution date of a split, ex-dividend date of a
-- dividend. A split turns split_von old shares into split_zu new ones; betrag
-- is the cash dividend per share in waehrung (several dividends of a ticker
-- on the same ex-date in one currency are summed).
CREATE TABLE IF NOT EXISTS `kapitalmassnahme` (
  `Ticker` varchar(10) NOT NULL,
  `art` enum('split','dividende') NOT NULL,
  `stichtag` date NOT NULL,
  `quelle` varchar(20) NOT NULL,
  `split_von` decimal(18,6) DEFAULT NULL,
  `split_zu` decimal(18,6) DEFAULT NULL,
  `betrag` decimal(18,6) DEFAULT NULL,
  `waehrung` char(3) DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  `rekonstruiert` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Ticker`,`art`,`stichtag`,`quelle`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Share count and market cap as Massive's Ticker Overview reported them on
-- the fetch day (aktien.py, rotating). Date is the US (New York) date of the
-- fetch, so it lines up with that evening's kurs_taeglich row. A row with
-- empty values means Massive had no share data that day (ETF, fund, unknown
-- ticker). Point-in-time only in the sense "what the vendor knew that day".
--   aktien:           share_class_shares_outstanding
--   aktien_gewichtet: weighted_shares_outstanding
--   market_cap:       the vendor's own figure, for checks only
--   gelistet_seit:    list_date (recent listings are fetched daily)
--   typ:              the vendor's ticker type (CS = common stock, ETF, ADRC, ...)
CREATE TABLE IF NOT EXISTS `aktien_snapshot` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `quelle` varchar(20) NOT NULL,
  `aktien` bigint DEFAULT NULL,
  `aktien_gewichtet` bigint DEFAULT NULL,
  `market_cap` decimal(22,2) DEFAULT NULL,
  `gelistet_seit` date DEFAULT NULL,
  `typ` varchar(10) DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  `rekonstruiert` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Date`,`Ticker`,`quelle`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- SEC EDGAR XBRL share counts (companyfacts) with their filing date: strictly
-- point-in-time, a value is known from the day after `eingereicht`.
--   konzept:  'dei:EntityCommonStockSharesOutstanding' (cover page) or
--             'us-gaap:CommonStockSharesOutstanding' (balance sheet); counts of
--             several share classes in the same filing and date are summed
--   stichtag: the fact's 'end' date; eingereicht: its 'filed' date
CREATE TABLE IF NOT EXISTS `edgar_aktien` (
  `cik` int NOT NULL,
  `accn` varchar(25) NOT NULL,
  `konzept` varchar(60) NOT NULL,
  `stichtag` date NOT NULL,
  `wert` bigint NOT NULL,
  `eingereicht` date NOT NULL,
  `formular` varchar(10) DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  PRIMARY KEY (`cik`,`accn`,`konzept`,`stichtag`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Ticker -> SEC CIK from SEC's company ticker list, for collected tickers. A
-- new row is added when a ticker first appears or its CIK changes; gueltig_ab
-- is the day the mapping was first seen.
CREATE TABLE IF NOT EXISTS `ticker_cik` (
  `Ticker` varchar(10) NOT NULL,
  `cik` int NOT NULL,
  `gueltig_ab` date NOT NULL,
  PRIMARY KEY (`Ticker`,`gueltig_ab`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Backfill only: market cap COMPUTED afterwards (backfill_mcap.py), not
-- observed. Never mixed with the live tables above.
--   methode:           method and version, e.g. 'runde2_edgar_v1'
--   aktien:            point-in-time share count on Date (EDGAR value known
--                      then, carried across later splits)
--   aktien_quelle:     where the share count comes from ('edgar')
--   aktien_bekannt_ab: the day the count became public (day after filing)
--   split_korrigiert:  1 = the count's split basis was corrected using
--                      neighbouring (also later) share counts
--   kurs:              unadjusted close from kurs_taeglich
CREATE TABLE IF NOT EXISTS `mcap_rekonstruiert` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `methode` varchar(30) NOT NULL,
  `aktien` bigint DEFAULT NULL,
  `aktien_quelle` varchar(10) DEFAULT NULL,
  `aktien_bekannt_ab` date DEFAULT NULL,
  `split_korrigiert` tinyint(1) NOT NULL DEFAULT 0,
  `kurs` decimal(18,6) DEFAULT NULL,
  `market_cap` decimal(22,2) DEFAULT NULL,
  `erzeugt_utc` datetime NOT NULL,
  PRIMARY KEY (`Date`,`Ticker`,`methode`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------------------
-- FINRA short data (finra.py nightly, backfill_finra.py once). Free, without
-- an account, for own non-commercial use under FINRA's terms. Trading and
-- position data, NOT borrow data: neither says what borrowing costs or how
-- many shares are available (that is leihe_snapshot). Ticker in the ApeWisdom
-- spelling (BRK.B). Rows are never updated; rekonstruiert = 1 marks rows
-- fetched afterwards (backfill, or a catch-up of a missed day).
-- ---------------------------------------------------------------------------

-- Reg SHO daily short sale volume, one row per US trading day and ticker
-- collected that day in daten_sammlung (plus SPY and IWM), from FINRA's CNMS
-- (exchange-listed) and FORF (OTC) files. Only trades reported to FINRA's
-- facilities (off-exchange trading), not the whole market volume.
--   short_volumen:        shares sold short in those trades (FINRA reports
--                         fractional shares)
--   short_exempt_volumen: part of short_volumen marked short exempt
--   gesamt_volumen:       all shares traded in those trades
--   markt:                the reporting facilities, e.g. 'B,Q,N' (CNMS) or 'O' (OTC)
CREATE TABLE IF NOT EXISTS `finra_short_volumen` (
  `Date` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `short_volumen` decimal(20,6) NOT NULL,
  `short_exempt_volumen` decimal(20,6) NOT NULL,
  `gesamt_volumen` decimal(20,6) NOT NULL,
  `markt` varchar(20) DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  `rekonstruiert` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`Date`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Consolidated short interest (exchange-listed and OTC) per settlement date
-- (`stichtag`, twice a month) for the tickers collected up to the time the
-- file was fetched (plus SPY and IWM); a ticker collected for the first time
-- later is added for the newest published stichtag by the nightly run and for
-- older ones by a rerun of backfill_finra.py (rekonstruiert = 1). As FINRA
-- delivers it. Point-in-time: a value is public only from
-- `veroeffentlicht` on.
--   short_interest / short_interest_vorher: open short position in shares at
--                    this and at the previous settlement date
--   avg_tagesvolumen: FINRA's average daily volume; days_to_cover: FINRA's
--                    short_interest / avg_tagesvolumen (999.99 = no volume)
--   markt:           FINRA's market class (NYSE, NNM, SC, ARCA, BZX, AMEX, OTC, ...)
--   revidiert:       1 = the previous cycle's position was revised (flag R)
--   split:           1 = a split took place in this cycle (flag S)
--   veroeffentlicht: FINRA's publication date (7 trading days after stichtag)
--   datei_stand_utc: the CDN file's Last-Modified time (available by then at the latest)
CREATE TABLE IF NOT EXISTS `finra_short_interest` (
  `stichtag` date NOT NULL,
  `Ticker` varchar(10) NOT NULL,
  `short_interest` bigint NOT NULL,
  `short_interest_vorher` bigint DEFAULT NULL,
  `avg_tagesvolumen` bigint DEFAULT NULL,
  `days_to_cover` decimal(10,2) DEFAULT NULL,
  `markt` varchar(10) DEFAULT NULL,
  `revidiert` tinyint(1) NOT NULL DEFAULT 0,
  `split` tinyint(1) NOT NULL DEFAULT 0,
  `veroeffentlicht` date NOT NULL,
  `datei_stand_utc` datetime DEFAULT NULL,
  `abgerufen_utc` datetime NOT NULL,
  `rekonstruiert` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`stichtag`,`Ticker`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
