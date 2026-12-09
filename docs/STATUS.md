# Status

Owner: Aakash · Version: 1.3 · Date: 6 December 2026

## Summary

Milestones M0–M5 are complete. AlgoDesk Next provides a layered core and plugin workbench with TOML config, SQLite parameter registry, hash-chained journal, scrubbed logging, deterministic execution engine, historical data layer, indicators/screens, reproducible backtester with reporting, and M5 risk/control (`RiskState`, monitors, health guards, Telegram remote control, outage policies, and failure-injection proofs). Next: M6 (Zerodha plugin and shadow).

## Milestones

| M | Name | State |
|---|---|---|
| M0 | Foundations | Done |
| M1 | Walking skeleton | Done |
| M2 | Data layer | Done |
| M3 | Indicators and screens | Done |
| M4 | Backtester and reports | Done |
| M5 | Risk and control | Done |
| M6 | Zerodha plugin and shadow | In progress (M6-1 translator, M6-2 `venues/zerodha`, M6-3 recon/flatten, M6-4 shadow/probe/map, M6-4b probe/isolation/messages, M6-5 Stage 2 orders & GTT translator done) |
| M7 to M9 | Remote, extended paper, live | Planned |

## M4 & M5 Evidence

- **Paper/Replay & Equivalence**: 25–26 Nov paper vs replay equal `True`; M5 failure session (stall, daily loss, `/pause`) replays equal `True` (`tests/core/failure/test_replay_and_proofs.py`).
- **M5 failure-injection suite**: `tests/core/failure/` passes (including M5-5 quiet/meaningful guards, aggregated Risk block & Telegram digest, and operator `STOPPED` verdict, ADR-108; AST & property proofs, replay equality).
- **Rotation baseline (post-M5, `rotation_1d_bt`, `swing` 15% halt)**: drawdown halt tripped 2025-03-07 at 16.03% (peak 1,450,004.06), 86 kill-switch rejects afterwards, net 353,623.78, 21 round trips (42 fills), out-of-sample net -57,762.30 (2 trades). Pre-M5 baseline: net 288,263.43, 117 trades, OOS net -199,159.10 (68 trades).
- **Guard defaults from recordings (`Proposed`)**: NSE `stale_exchange` and `feed_delay_p95` 4 s, MCX 235 s; `stale_receive` NSE 5 s and MCX 90 s.
- **Backtest speed & charges**: 100x250 1d 18–20 s; 19 Nov calibration median 1.86 bps; declared pre-verification/MCX fees.

## Known Limits

1. Survivorship bias (current index list); split-adjusted prices; Dividends not credited; declared historical/MCX fees; slow 1m backtests; flat-bar `exit_time` diffs; Paper fills optimistic.
2. Kill-switch also blocks exits (`flatten` decided in the M6 design).
3. Monitor and guard thresholds are `Proposed` until calibrated across more live sessions.
4. MCX gold delay cause is not verified.
5. A halted backtest stays halted by design (`swing_nohalt` is for unhalted research comparisons only).

## Backlog
- Extract shared loopback helper (consolidate the one-shot 127.0.0.1 redirect capture server duplicated between `brokers/upstox` and `venues/zerodha`).

