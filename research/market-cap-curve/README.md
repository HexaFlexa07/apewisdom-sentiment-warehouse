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

1. **Signal.** A ticker counts as a new entry on a US trading day D if it is in the top 100 on D and was not in the top 100 on any of the 20 trading days before D. Every day in the top 100 counts, also one on which the ticker's market cap was not known; the market cap is only needed on D itself. Word-like tickers (for example `ALL`, `NOW`, most one- and two-letter symbols) and ETFs are left out, as in the project's daily hype warning. Foreign filers (every company with a 20-F or 40-F filing in `edgar_shares`) are left out because their EDGAR share count is often not the traded line. The first 20 trading days of the history are skipped: without earlier days, every stock would look new.
2. **Size.** Market cap = newest share count known before D × newest close of the 5 trading days before D, adjusted for splits. Values below $1M are treated as errors.
3. **Outcome.** Buy at the close of D, sell at the close 20 trading days later. The stock's total return (splits removed, dividends included) minus the SPY total return over the same days, in percentage points. A stock without a close on the exit day (halted, delisted or taken over) is sold at its last close inside the 20 days, while SPY still runs to the exit day. A signal without a close on D, or without any close after it, has no usable price and is only counted.
4. **Curve.** A Gaussian kernel on log10(market cap) with a width of 0.2 decades gives a smoothed mean, a smoothed median and a smoothed share of stocks that did worse than SPY.
5. **Uncertainty.** 95 % ranges from 2,000 bootstrap draws that resample signal dates and tickers independently (a two-way cluster bootstrap). Several signals on one day share the market's move, and some stocks return several times. This bootstrap is on the cautious side, so its ranges are wide.

## Results

875 signals from 466 stocks on 228 days. In this run every signal had a close on its exit day: in each size group, 0 signals use an earlier last close and 0 have no usable price (columns `last_close` and `no_price` in `results/groups.csv`).

![Return minus S&P 500 by market cap](figures/curve.png)

![Share that did worse than the S&P 500](figures/hitrate.png)

| Market cap | Signals | Mean (pp) | Median (pp) | Did worse than SPY |
|---|---|---|---|---|
| < $10M | 47 | −26.3 | −36.9 | 85 % |
| $10M – 25M | 24 | −27.3 | −28.1 | 79 % |
| $25M – 50M | 21 | −10.1 | −17.9 | 76 % |
| $50M – 100M | 19 | −11.4 | −11.5 | 68 % |
| $100M – 200M | 22 | +11.3 | +3.0 | 41 % |
| $200M – 300M | 20 | −2.9 | −0.4 | 50 % |
| $300M – 1B | 76 | −3.5 | −6.8 | 64 % |
| $1B – 10B | 240 | +0.3 | −2.2 | 56 % |
| > $10B | 406 | +1.6 | +1.2 | 47 % |

95 % ranges and the number of different stocks and signal days for every row are in `results/groups.csv`. The smoothed curve is in `results/curve.csv`, and the results for every cut-off from $25M to $300M are in `results/limits.csv`. The checks quoted below are in `results/robustness.csv`.

What the numbers say. They describe an association in past data: they do not show that Reddit attention causes these moves.

- **Below about $50M, most new entries did clearly worse than the S&P 500.** Of 92 signals below $50M, 82 % did worse, with a median of 30 points worse over 20 trading days. The 95 % range of the smoothed mean stays below zero up to about $25M, and the range of the median up to about $35M.
- **From about $100M up there is no pattern.** Over all 764 signals from $100M up, the mean (+0.8) and the median (−0.6) sit near zero, and 51 % did worse.
- **Between $50M and $100M the data cannot decide.** 19 signals, 68 % did worse, but the range runs from 28 % to 100 %. This group cannot be told apart from either the smaller or the larger stocks.
- **The pattern below $50M holds in every check.**
  - Halves of the period: 80 % did worse up to 2026-06-02 (56 signals) and 83 % after it (36 signals), with medians of −28.8 and −31.7 points. The 95 % range of the mean reaches just above zero in each half alone.
  - IWM (small caps) instead of SPY as the benchmark: 82 % did worse, median −31.4 points.
  - Without the 10 best and the 10 worst of all signals: 83 % did worse, median −26.6 points.
  - Kernel widths of 0.12 and 0.35 instead of 0.2 decades: at the median market cap of these signals (about $10M) the smoothed median is −27.7 and −29.8 points, and the ranges of the mean and the median stay below zero.
  - From $100M up, the mean and the median stay within 4 points of zero in all of these checks, and every range includes zero. Between $50M and $100M every range includes zero as well.

## Limitations

- **Small sample at the small end.** There are only 111 signals below $100M, from 80 stocks: some are the same stocks returning. One year of data cannot separate cut-offs such as $25M, $50M and $100M.
- **Survivors only.** The SEC ticker list used to find share counts is from December 2026, so companies that disappeared before then are missing. This likely makes the small end look better, not worse.
- **Companies without a share count (counted once, not recomputed by the script).** About 60 more tickers have no EDGAR share count in the database (for example META, MSTR, RDDT) and can give no signal. Most of them are mid-sized or large, but a few small companies are among them.
- **Partly just size (not recomputed here).** In a comparison done once for an earlier version of this study, with data that is not in this repository and that the script does not recompute, stocks never seen in the Reddit top 100 but similar in price, trading volume, recent run-up and volatility also fell behind SPY below $50M, by about 9 points on average against 21 for the Reddit stocks, and the extra gap of about 12 points (median 17) was not clear of zero.
- **Not a trading result.** Costs and borrowing are not included.
- **One market period.** December 2025 to November 2026 only.

## Reproduce

Needs Python 3.11 or later with the project's `requirements.txt` plus this folder's `requirements.txt` (`pandas`, `numpy`, `matplotlib`), and the project database filled by the collectors and backfills (see [docs/setup.md](../../docs/setup.md)):

- `apewisdom_daily`, `ticker_cik`, `edgar_shares` (from `backfill/backfill_mcap.py`), `shares_snapshot`, `corporate_action`
- `price_daily` covering **every top-100 ticker from 5 trading days before to 20 trading days after each day it was in the list**, plus SPY and IWM on every day. The nightly prices job and the price backfill store exactly this ([price coverage of the top 100](../../docs/collectors.md#price-coverage-of-the-top-100)). A database backfilled before that rule needs [one more run of the price backfill](../../docs/backfills.md#rerun-once-for-the-top-100-price-coverage).

```bash
pip install -r requirements.txt -r research/market-cap-curve/requirements.txt
python3 research/market-cap-curve/build_capcurve.py                     # MariaDB/MySQL configured in .env
python3 research/market-cap-curve/build_capcurve.py --sqlite copy.db    # a SQLite copy with the same tables
python3 -m unittest discover -s research/market-cap-curve               # offline tests with made-up data
```

The script only reads: it opens a SQLite copy read-only and sets the MariaDB/MySQL session to read only, and it fetches nothing from the internet. It prints how many 20-day windows end at an earlier last close or have no usable price, and how many new entries (after the warm-up, with a closed 20-day window) lack a close in the 5 trading days before, so that they have no market cap and cannot become signals. When more than 5 % of the windows have no usable price, or more than 5 % of these new entries lack that earlier close, it says so, names the fix and stops without writing anything. Otherwise it writes `results/*.csv` and `figures/*.png` next to itself within a minute. Every number under Results comes from these files. Only these aggregated results and charts belong in the repository: no prices, no per-signal tables.
