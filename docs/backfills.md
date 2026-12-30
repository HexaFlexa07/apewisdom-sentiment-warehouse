# Backfills (run once, by hand)

The scripts in `backfill/` load past data. Run them from the project root (see [setup.md](setup.md#commands-of-every-job)).

## Prices and market cap
Both are idempotent (stored keys are skipped, nothing is overwritten) and log one `collector_run` entry per run. Run them after the market data tables exist, prices first:
```bash
source venv/bin/activate
python3 -m backfill.backfill_prices            # prices from 2025-11-11 to the day before the newest US day
python3 -m backfill.backfill_mcap             # reconstructed market cap for every stored price day
```
- `python3 -m backfill.backfill_prices [--from YYYY-MM-DD] [--to YYYY-MM-DD]`: Grouped Daily for every weekday of the range, filtered to the tickers collected that day plus SPY and IWM, and to every ticker that was in the Reddit top 100 on a day from 20 trading days before to 5 trading days after it (the [price coverage rule](collectors.md#price-coverage-of-the-top-100) shared with the nightly job; without the tickers of open hype warnings, which only the nightly job adds), into `price_daily` with `source` = `massive_backfill` and `reconstructed` = 1. Tickers delisted later are included for the days they traded. Splits (from 400 days before the range, as the market cap reconstruction needs them) and dividends of the range go into `corporate_action`, marked the same way. At 5 calls per minute (one Grouped Daily per day, which already holds every ticker) the ~280 trading days take about an hour; progress and the remaining time are printed. A day on which every wanted ticker already has a backfilled row is skipped without a call; on any other day only the missing tickers are added and stored rows are never written again. To continue an interrupted run (Ctrl-C), start it again with `--from` and the last day it printed: without `--from` it asks Massive again for every earlier day that still has a gap, which is nearly every day (a day keeps a gap as long as one wanted ticker has no price at Massive, for example a ticker that is not US-listed). **Massive's free plan reaches back 2 years: data from November 2025 drops out around November 2027, so run the backfill before then.**
- `python3 -m backfill.backfill_mcap [--from YYYY-MM-DD] [--to YYYY-MM-DD]`: first fetches the EDGAR share-count history (companyfacts) of every collected ticker's company into `edgar_shares` (companies that already have facts are skipped), then computes the market cap of each stored price day into `mcap_reconstructed` only (method `round2_edgar_v1`). **These values are computed, not observed.** The method follows the round-2 research method without its yfinance part:
  - share count: the cover-page count, or for companies without one the balance-sheet count (share classes of one filing summed); a count is used from the day after its filing date (strictly point-in-time), the one with the latest as-of date wins, counts older than 400 days are not used, and the count is carried across the splits between its as-of date and the day;
  - market cap = that count x the unadjusted close of the day; results below $1M are dropped as measurement errors;
  - split basis: a count that lies more than 2x from the median of its 3 neighbours on each side and is brought within 1.5x by the factor of a split within 90 days is corrected and flagged (`split_corrected` = 1). The neighbours include later share counts (never prices), the one known departure from a strict point-in-time view; isolated outliers (more than 40% from both neighbours) are dropped;
  - foreign filers: a company with any share count from a 20-F or 40-F (or an amendment) is skipped, because the basis of its count is unknown (for ADRs EDGAR counts ordinary shares, not the traded ADS). The rule is part of method `round2_edgar_v1` and depends only on the EDGAR facts, so the result does not depend on when the script runs or on other tables. Skipped tickers are listed in the output and the run log.

  Massive's Ticker Overview is not used for the past: asked for a past date it places SEC values by their period end instead of their filing date (look-ahead).

### Rerun once for the top-100 price coverage
A database backfilled before the price coverage rule holds the prices of a ticker only on the days it was collected, so the 20-day outcome of most top-100 entries cannot be computed from it ([research/market-cap-curve](../research/market-cap-curve/README.md) needs it). Run the price backfill once more over the whole range, before November 2027:
```bash
source venv/bin/activate
python3 -m backfill.backfill_prices            # the same command as the first run
```
The rerun adds the missing tickers to the days stored already; stored rows stay as they are and nothing is stored twice. It needs one Grouped Daily call per weekday that still has a gap, which is nearly every day, so it takes about an hour again, paced with the nightly jobs. After an interruption, continue it with `--from` and the last day it printed. The 5 trading days before a top-100 day only come from the backfill (the nightly job cannot know the list of the following days), so rerun it, for example with `--from` a few weeks back, before the study is rebuilt with newer data.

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
