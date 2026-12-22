-- Schema for the apewisdom_database (MariaDB / MySQL).
--
-- Safe to re-run against an existing database: it only creates tables that
-- are missing and never drops or changes stored data.
--
--   mysql -u <user> -p apewisdom_database < schema.sql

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
--   job:     'apewisdom' (ApeWisdom.py), 'leihe_1605' / 'leihe_2145' (leihe.py)
--   datum:   the collection day (Berlin), as in daten_sammlung.Date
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
