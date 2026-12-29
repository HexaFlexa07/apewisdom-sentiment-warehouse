# Research

Small studies built on the data this project collects. Each folder holds the question, the data and method, the results with charts, the limitations, and one script that recomputes its result files and charts from the project's own database tables. A number that the script does not recompute is marked as such in the write-up. Only aggregated results and charts are stored here: no prices, no per-signal tables and no raw third-party data.

The studies look back at past data. They describe associations, not causes, and they are not forecasts or investment advice.

| Study | Question | Status |
| --- | --- | --- |
| [market-cap-curve](market-cap-curve/README.md) | How do new Reddit top-100 stocks do over the next 20 trading days compared with the S&P 500, by company size? | First version, signals from 2025-12-10 to 2026-11-24 |

A new study goes into its own folder with a `README.md` (question, data, method, results, limitations, reproduce), its script, a `requirements.txt` for packages beyond the project's, offline tests, and its `results/` and `figures/`.
