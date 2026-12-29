# How do new Reddit top-100 stocks do over the next 20 trading days, by company size?

*A small study built on this project's own tables. A look back, not a forecast and not investment advice.*

## Question

When a stock newly enters the ApeWisdom top 100 (the most-mentioned stocks on Reddit), how does it do over the next 20 trading days compared with the S&P 500? And does the answer depend on the company's size (market cap)?

## Data

- **Reddit attention:** `apewisdom_daily`, the daily ApeWisdom top 100 from 2025-11-11 on (snapshot taken shortly after the US open).
- **Market cap:** share counts from SEC EDGAR filings (`edgar_shares`, cover-page figure, known from the day after filing) and Massive share snapshots where stored (`shares_snapshot`), times the last close before the signal day (`price_daily`). Splits from `corporate_action`.
- **Returns:** unadjusted day closes in `price_daily`, splits and dividends from `corporate_action`, SPY and IWM as benchmarks.

Period studied: signals from 2025-12-10 to 2026-11-24 (the last signal whose 20-day window had closed by 2026-12-23).

## Method

1. **Signal.** A ticker counts as a new entry on a US trading day D if it is in the top 100 on D and was not part of the list in the 20 trading days before. Word-like tickers (for example `ALL`, `NOW`, most one- and two-letter symbols) and ETFs are left out, as in the project's daily hype warning. Foreign filers (20-F/40-F) are left out because their EDGAR share count is often not the traded line. The first 20 trading days of the history are skipped: without earlier days, every stock would look new.
2. **Size.** Market cap = newest share count known before D × newest close of the 5 trading days before D, adjusted for splits. Values below $1M are treated as errors.
3. **Outcome.** Buy at the close of D, sell at the close 20 trading days later. The stock's total return (splits removed, dividends included) minus the SPY total return over the same days, in percentage points.
4. **Curve.** A Gaussian kernel on log10(market cap) with a width of 0.2 decades gives a smoothed mean, a smoothed median and a smoothed share of stocks that did worse than SPY.
5. **Uncertainty.** 95 % ranges from 2,000 bootstrap draws that resample signal dates and tickers independently (a two-way cluster bootstrap). Several signals on one day share the market's move, and some stocks return several times. This bootstrap is on the cautious side, so its ranges are wide.

## Results

881 signals from 467 stocks on 229 days.

![Return minus S&P 500 by market cap](figures/curve.png)

![Share that did worse than the S&P 500](figures/hitrate.png)

| Market cap | Signals | Mean (pp) | Median (pp) | Did worse than SPY |
|---|---|---|---|---|
| < $10M | 49 | −27.1 | −36.9 | 84 % |
| $10M – 25M | 24 | −27.3 | −28.1 | 79 % |
| $25M – 50M | 21 | −10.1 | −17.9 | 76 % |
| $50M – 100M | 19 | −11.4 | −11.5 | 68 % |
| $100M – 200M | 22 | +11.3 | +3.0 | 41 % |
| $200M – 300M | 20 | −2.9 | −0.4 | 50 % |
| $300M – 1B | 77 | −3.4 | −6.7 | 64 % |
| $1B – 10B | 241 | +0.4 | −2.0 | 56 % |
| > $10B | 408 | +1.6 | +1.3 | 46 % |

95 % ranges for every row are in `results/groups.csv`. The smoothed curve is in `results/curve.csv`, and the results for every cut-off from $25M to $300M are in `results/limits.csv`.

What the numbers say. They describe an association in past data: they do not show that Reddit attention causes these moves.

- **Below about $50M, most new entries did clearly worse than the S&P 500.** Of 94 signals below $50M, 81 % did worse, with a median of 30 points worse over 20 trading days. The 95 % range of the smoothed mean stays below zero up to about $25M, and the range of the median up to about $32M.
- **From about $100M up there is no pattern.** The mean and the median sit near zero. The share that did worse moves around 50 %.
- **Between $50M and $100M the data cannot decide.** 19 signals, 68 % did worse, but the range runs from 29 % to 100 %. This group cannot be told apart from either the smaller or the larger stocks.
- **The pattern holds in both halves of the period** (below $50M: 80 % and 82 % did worse) and with IWM (small caps) instead of SPY as the benchmark. It also holds without the 10 best and 10 worst signals, and with kernel widths of 0.12 or 0.35 decades.
- **Part of it is simply size.** Stocks never seen in the Reddit top 100, matched on price, trading volume, recent run-up and volatility, also fell behind SPY below $50M: by about 9 points on average, against 21 points for the Reddit stocks under the same data filter. The extra gap of about 12 points (median 17) that goes with Reddit attention is not clear of zero under the cautious bootstrap.

The checks in the last two points (halves, IWM, trimming, kernel widths, matched stocks) come from the analysis this write-up is based on; the script reproduces the table, the curves and the cut-offs.

## Limitations

- **Small sample at the small end.** There are only 113 signals below $100M, and many of them are the same stocks returning. One year of data cannot separate cut-offs such as $25M, $50M and $100M.
- **Survivors only.** The SEC ticker list used to find share counts is from December 2026, so companies that disappeared before then are missing. This likely makes the small end look better, not worse.
- **Missing large companies.** About 60 tickers have no EDGAR share count in the database (for example META, MSTR, RDDT). This does not touch the small end.
- **Not a trading result.** No costs are included. Whether a stock could be borrowed for a short sale before 2026-12-22, when the project's daily borrow snapshot begins, is not known: an earlier round assumed it from price, market cap and trading volume. Shorting the signals against the index, tested in that round, lost money for the stocks assumed to be borrowable.
- **One market period.** December 2025 to November 2026 only.

## Reproduce

Needs Python 3.11 or later with the project's `requirements.txt` plus this folder's `requirements.txt` (`pandas`, `numpy`, `matplotlib`), and the project database filled by the collectors and backfills (see [docs/setup.md](../../docs/setup.md)):

- `apewisdom_daily`, `ticker_cik`, `edgar_shares` (from `backfill/backfill_mcap.py`), `shares_snapshot`, `corporate_action`
- `price_daily` covering **every top-100 ticker from 5 trading days before to 20 trading days after each day it was in the list**, plus SPY and IWM on every day. The nightly prices job and the price backfill store exactly this ([price coverage of the top 100](../../docs/collectors.md#price-coverage-of-the-top-100)). A database backfilled before that rule needs [one more run of the price backfill](../../docs/backfills.md#rerun-once-for-the-top-100-price-coverage).

```bash
pip install -r requirements.txt -r research/market-cap-curve/requirements.txt
python3 research/market-cap-curve/build_capcurve.py                     # MariaDB/MySQL configured in .env
python3 research/market-cap-curve/build_capcurve.py --sqlite copy.db    # a SQLite copy with the same tables
python3 research/market-cap-curve/build_capcurve.py --lang de           # German chart labels
python3 research/market-cap-curve/build_capcurve.py --max-mcap 300e6 --keep-warmup   # check: the old < $300M rule
python3 -m unittest discover -s research/market-cap-curve               # offline tests with made-up data
```

The script only reads: it opens a SQLite copy read-only and sets the MariaDB/MySQL session to read only, and it fetches nothing from the internet. It prints how many 20-day windows lack the entry or the exit close, and how many top-100 days lack a close in the 5 trading days before. When either is more than 5 %, it says so, names the fix and stops without writing anything (`--allow-gaps` computes the results anyway, without those signals). Otherwise it writes `results/*.csv` and `figures/*.png` next to itself in about 20 seconds. Only these aggregated results and charts belong in the repository: no prices, no per-signal tables.
