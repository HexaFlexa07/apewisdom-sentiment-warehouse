# Backfills (run once, by hand)

The scripts in `backfill/` load past data. Run them from the project root (see [setup.md](setup.md#commands-of-every-job)).

## Prices and market cap
Both are idempotent and resumable (stored keys are skipped, nothing is overwritten) and log one `collector_run` entry per run. Run them after the market data tables exist, prices first:
```bash
source venv/bin/activate
python3 -m backfill.backfill_prices            # prices from 2025-11-11 to the day before the newest US day
python3 -m backfill.backfill_mcap             # reconstructed market cap for every stored price day
```
- `python3 -m backfill.backfill_prices [--from YYYY-MM-DD] [--to YYYY-MM-DD]`: Grouped Daily for every weekday of the range, filtered to the tickers collected that day plus SPY and IWM (without the tickers of open hype warnings, which only the nightly job adds), into `price_daily` with `source` = `massive_backfill` and `reconstructed` = 1. Tickers delisted later are included for the days they traded. Splits (from 400 days before the range, as the market cap reconstruction needs them) and dividends of the range go into `corporate_action`, marked the same way. At 5 calls per minute the ~280 trading days take about an hour; progress and the remaining time are printed. A day that already has backfilled rows is skipped without a call, so an interrupted run (Ctrl-C) simply continues when started again. **Massive's free plan reaches back 2 years: data from November 2025 drops out around November 2027, so run the backfill before then.**
- `python3 -m backfill.backfill_mcap [--from YYYY-MM-DD] [--to YYYY-MM-DD]`: first fetches the EDGAR share-count history (companyfacts) of every collected ticker's company into `edgar_shares` (companies that already have facts are skipped), then computes the market cap of each stored price day into `mcap_reconstructed` only (method `round2_edgar_v1`). **These values are computed, not observed.** The method follows the round-2 research method without its yfinance part:
  - share count: the cover-page count, or for companies without one the balance-sheet count (share classes of one filing summed); a count is used from the day after its filing date (strictly point-in-time), the one with the latest as-of date wins, counts older than 400 days are not used, and the count is carried across the splits between its as-of date and the day;
  - market cap = that count x the unadjusted close of the day; results below $1M are dropped as measurement errors;
  - split basis: a count that lies more than 2x from the median of its 3 neighbours on each side and is brought within 1.5x by the factor of a split within 90 days is corrected and flagged (`split_corrected` = 1). The neighbours include later share counts (never prices), the one known departure from a strict point-in-time view; isolated outliers (more than 40% from both neighbours) are dropped;
  - foreign filers: a company with any share count from a 20-F or 40-F (or an amendment) is skipped, because the basis of its count is unknown (for ADRs EDGAR counts ordinary shares, not the traded ADS). The rule is part of method `round2_edgar_v1` and depends only on the EDGAR facts, so the result does not depend on when the script runs or on other tables. Skipped tickers are listed in the output and the run log.

  Massive's Ticker Overview is not used for the past: asked for a past date it places SEC values by their period end instead of their filing date (look-ahead).

## FINRA short data: backfill_finra.py
After `schema.sql` has created the FINRA tables:
```bash
source venv/bin/activate
python3 -m backfill.backfill_finra            # 2025-11-11 to the trading day before the newest one
python3 -m backfill.backfill_finra --from 2025-11-11 --to 2026-12-21
```
- Short volume: every trading day of the range, filtered like the nightly job (the tickers collected that day plus SPY and IWM).
- Short interest: every settlement date published from `--from` to today, plus the last one published before `--from` (the value current on that day), for every ticker collected so far plus SPY and IWM, with its publication date.

All rows are marked `reconstructed` = 1. A short-volume day that already has rows, and a settlement date with a row for every wanted ticker, is skipped without a download; a settlement date with wanted tickers missing (collected for the first time after it was stored, or not in FINRA's file) is downloaded again and only those tickers are added, so a rerun fills such gaps. Stored keys are never written again, so rows of the nightly job stay as they are and an interrupted run (Ctrl-C) continues when started again. With the request pacing the ~280 trading days take about 15 minutes; progress is printed. The run is logged as `backfill_finra` in `collector_run`; a file missing on the CDN makes it `partial` (reported via Telegram). FINRA keeps years of history, so there is no deadline. The nightly job only looks 10 days (short volume) and 30 days (short interest) back, so run the backfill once after deploying it.
