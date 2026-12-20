-- Schema for the apewisdom_database (MariaDB / MySQL).
--
-- Safe to re-run against an existing database: it only creates the table
-- when it is missing and never drops or changes stored data.
--
--   mysql -u <user> -p apewisdom_database < schema.sql

-- One row per ticker per day: the daily apewisdom.io snapshot written by
-- ApeWisdom.py. (Date, Ticker) is the primary key.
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
