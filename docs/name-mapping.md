# Old (German) to new (English) names

The project first used German names for its tables, columns, stored values and
scripts. Everything now has an English name. This page lists every rename, so
older analysis notes and queries can be translated. `migrate_to_english.py`
applies the database part to an existing installation (see the README's
[Upgrading from the German names](../README.md#upgrading-from-the-german-names)).

## Tables

| Old table | New table |
|---|---|
| `daten_sammlung` | `apewisdom_daily` |
| `sammel_lauf` | `collector_run` |
| `leihe_snapshot` | `borrow_snapshot` |
| `kurs_taeglich` | `price_daily` |
| `kapitalmassnahme` | `corporate_action` |
| `aktien_snapshot` | `shares_snapshot` |
| `edgar_aktien` | `edgar_shares` |
| `mcap_rekonstruiert` | `mcap_reconstructed` |
| `finra_short_volumen` | `finra_short_volume` |
| `ticker_cik` | `ticker_cik` (unchanged) |
| `finra_short_interest` | `finra_short_interest` (unchanged) |

## Columns

Columns not listed kept their name (for example `Date`, `Ticker`, `Name`,
`Mentions`, `Upvotes`, `open_` ... `close_`, `market_cap`, `cik`, `accn`).

| Table (new name) | Old column | New column |
|---|---|---|
| `apewisdom_daily` | `Rang` | `Rank` |
| `collector_run` | `datum` | `collection_date` |
| `collector_run` | `ende_utc` | `end_utc` |
| `collector_run` | `seiten_ok` | `pages_ok` |
| `collector_run` | `zeilen` | `rows_written` |
| `collector_run` | `quelle_stand` | `source_timestamp` |
| `collector_run` | `bemerkung` | `remark` |
| `borrow_snapshot` | `datei_stand_et` | `file_time_et` |
| `borrow_snapshot` | `in_datei` | `in_file` |
| `borrow_snapshot` | `verfuegbar` | `available` |
| `borrow_snapshot` | `verfuegbar_mehr` | `available_capped` |
| `borrow_snapshot` | `gebuehr_pct` | `fee_pct` |
| `borrow_snapshot` | `abgerufen_utc` | `fetched_utc` |
| `price_daily` | `quelle` | `source` |
| `price_daily` | `abgerufen_utc` | `fetched_utc` |
| `price_daily` | `rekonstruiert` | `reconstructed` |
| `corporate_action` | `art` | `kind` |
| `corporate_action` | `stichtag` | `effective_date` |
| `corporate_action` | `quelle` | `source` |
| `corporate_action` | `split_von` | `split_from` |
| `corporate_action` | `split_zu` | `split_to` |
| `corporate_action` | `betrag` | `amount` |
| `corporate_action` | `waehrung` | `currency` |
| `corporate_action` | `abgerufen_utc` | `fetched_utc` |
| `corporate_action` | `rekonstruiert` | `reconstructed` |
| `shares_snapshot` | `quelle` | `source` |
| `shares_snapshot` | `aktien` | `shares` |
| `shares_snapshot` | `aktien_gewichtet` | `shares_weighted` |
| `shares_snapshot` | `gelistet_seit` | `list_date` |
| `shares_snapshot` | `typ` | `ticker_type` |
| `shares_snapshot` | `abgerufen_utc` | `fetched_utc` |
| `shares_snapshot` | `rekonstruiert` | `reconstructed` |
| `edgar_shares` | `konzept` | `concept` |
| `edgar_shares` | `stichtag` | `period_end` |
| `edgar_shares` | `wert` | `shares` |
| `edgar_shares` | `eingereicht` | `filed` |
| `edgar_shares` | `formular` | `form` |
| `edgar_shares` | `abgerufen_utc` | `fetched_utc` |
| `ticker_cik` | `gueltig_ab` | `valid_from` |
| `mcap_reconstructed` | `methode` | `method` |
| `mcap_reconstructed` | `aktien` | `shares` |
| `mcap_reconstructed` | `aktien_quelle` | `shares_source` |
| `mcap_reconstructed` | `aktien_bekannt_ab` | `shares_known_from` |
| `mcap_reconstructed` | `split_korrigiert` | `split_corrected` |
| `mcap_reconstructed` | `kurs` | `close_price` |
| `mcap_reconstructed` | `erzeugt_utc` | `created_utc` |
| `finra_short_volume` | `short_volumen` | `short_volume` |
| `finra_short_volume` | `short_exempt_volumen` | `short_exempt_volume` |
| `finra_short_volume` | `gesamt_volumen` | `total_volume` |
| `finra_short_volume` | `markt` | `market` |
| `finra_short_volume` | `abgerufen_utc` | `fetched_utc` |
| `finra_short_volume` | `rekonstruiert` | `reconstructed` |
| `finra_short_interest` | `stichtag` | `settlement_date` |
| `finra_short_interest` | `short_interest_vorher` | `short_interest_prev` |
| `finra_short_interest` | `avg_tagesvolumen` | `avg_daily_volume` |
| `finra_short_interest` | `markt` | `market` |
| `finra_short_interest` | `revidiert` | `revised` |
| `finra_short_interest` | `veroeffentlicht` | `published` |
| `finra_short_interest` | `datei_stand_utc` | `file_time_utc` |
| `finra_short_interest` | `abgerufen_utc` | `fetched_utc` |
| `finra_short_interest` | `rekonstruiert` | `reconstructed` |

Index: `collector_run.job_datum` is now `collector_run.job_date`.

`Rank` is a reserved word in MySQL 8 (not in MariaDB): write it as `` `Rank` ``
there, for example ``WHERE `Rank` <= 100``.

## Stored values

| Table.column (new names) | Old value | New value |
|---|---|---|
| `collector_run.status` | `teilweise` | `partial` |
| `collector_run.status` | `fehler` | `failed` |
| `collector_run.status` | `uebersprungen` | `skipped` |
| `collector_run.status` | `ok` | `ok` (unchanged) |
| `collector_run.job` | `leihe_1605` | `borrow_1605` |
| `collector_run.job` | `leihe_2145` | `borrow_2145` |
| `collector_run.job` | `kurse` | `prices` |
| `collector_run.job` | `aktien` | `shares` |
| `collector_run.job` | `backfill_kurse` | `backfill_prices` |
| `collector_run.job` | `apewisdom`, `edgar`, `finra`, `backfill_mcap`, `backfill_finra` | unchanged |
| `corporate_action.kind` | `dividende` | `dividend` |
| `corporate_action.kind` | `split` | `split` (unchanged) |
| `mcap_reconstructed.method` | `runde2_edgar_v1` | `round2_edgar_v1` |

Unchanged values: `source` (`massive`, `massive_backfill`), `shares_source`
(`edgar`), `borrow_snapshot.slot` (`1605`, `2145`).

The free-text `collector_run.remark` of runs logged before the switch keeps the
German text it was written with; new runs write English remarks.

## Scripts and files

| Old | New |
|---|---|
| `leihe.py` | `borrow.py` |
| `marktdaten.py` | `market_data.py` |
| `aktien.py` | `shares.py` |
| `marktquellen.py` | `market_sources.py` |
| `sammel_common.py` | `collector_common.py` |
| `backfill_kurse.py` | `backfill_prices.py` |
| `test_leihe.py` | `test_borrow.py` |
| `test_marktdaten.py` | `test_market_data.py` |
| `test_aktien.py` | `test_shares.py` |
| `cockpit_laeufe/` (output of jobs started from the Pi-Cockpit) | `cockpit_runs/` |

Unchanged: `ApeWisdom.py`, `finra.py`, `backfill_mcap.py`, `backfill_finra.py`,
`backup.py`, `api.py`, the `cockpit*` files, `mac_app/`. The project folder on
the existing Pi keeps its name (`~/projekt`, which `cockpit@.service` expects);
the Mac app keeps its bundle id and settings (`local.apewisdom.pi-cockpit`).

## Interfaces

- FastAPI (`api.py`): the URL paths are unchanged. `/ticker/{symbol}/all-data`
  returns the columns of `apewisdom_daily`, so its JSON field `Rang` is now
  `Rank`; `/ticker/{symbol}/range` is unchanged (`Date`, `Mentions`).
- Grafana (`Grafana_Dashboard.json`): the queries read `apewisdom_daily`
  instead of `daten_sammlung`; the mentions series is labelled `Mentions`
  (was `Anzahl`).
- Pi-Cockpit: the jobs `leihe_1605`, `leihe_2145`, `marktdaten`, `aktien` are
  now `borrow_1605`, `borrow_2145`, `market_data`, `shares`; the table filter
  for empty values is `empty` / `!empty` (was `leer` / `!leer`); the UI and the
  Mac app are in English.
- Telegram messages and run-log remarks are in English, for example
  `Update done: 529 rows stored in MySQL! (6/6 pages, count 529)` (was
  `Update durchgeführt: 529 Datensätze erfolgreich in MYSQL gespeichert! (6/6 Seiten, count 529)`).
