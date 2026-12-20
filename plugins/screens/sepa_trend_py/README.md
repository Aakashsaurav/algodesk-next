# sepa_trend_py Screen Plugin

## Summary
The `sepa_trend_py` plugin implements our 8-condition SEPA trend template on daily (`1d`) completed bars with `splits` adjustment, without look-ahead bias. It is our definition built from secondary sources read on 2026-12-18 (TradingView scripts, TrendSpider, ChartMill, MQL5) and is **Not verified against Minervini's own text**. Every symbol receives a row with `passed`, `score` (126-session ROC percentile rank), and all indicator and condition columns (`cond_1` through `cond_8`) in `values` so failed symbols show which conditions failed.

## Conditions (all parameters configurable)
1. `close > sma_150` and `close > sma_200`
2. `sma_150 > sma_200`
3. `sma_200 > sma_200` `sma200_lag` (22) completed sessions earlier
4. `sma_50 > sma_150` and `sma_50 > sma_200`
5. `close > sma_50`
6. `close >= low_mult * low_52w` (`1.30 *` lowest low of last 252 completed sessions)
7. `close >= high_mult * high_52w` (`0.75 *` highest high of last 252 completed sessions)
8. `roc_126_pct >= rank_min` (70.0; `count(v <= v_i) / N * 100`)
