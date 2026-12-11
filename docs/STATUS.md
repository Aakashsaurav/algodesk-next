# Status

Owner: Aakash · Version: 1.6 · Date: 11 December 2026

## Summary

Milestones M0–M6 are complete; M7-1..M7-1c and M7-4 (`runner` profile, `secrets/file`, `ALGODESK_PROFILE`, tracked fixtures, tick-diff policy, secrets-store scan skip, `instruments find`, `universe.expiry`, `runner manifest/backup-db/pull/merge/probe`) are done. Core + plugins cover config, params, journal, engine, data, indicators/screens, backtester, M5 risk/control, M6 Zerodha, and M7-1..M7-4. Next: server soak, M7-2.

## Milestones

| M | Name | State |
|---|---|---|
| M0 | Foundations | Done |
| M1 | Walking skeleton | Done |
| M2 | Data layer | Done |
| M3 | Indicators and screens | Done |
| M4 | Backtester and reports | Done |
| M5 | Risk and control | Done |
| M6 | Zerodha plugin and shadow | Done (M6-1..M6-6b, ADR-107..115) |
| M7 to M9 | Remote, extended paper, live | In progress (M7-1c, M7-4 done, ADR-116..119) |

## M4, M5 & M6 Evidence

- **Paper/Replay & Equivalence**: 25–26 Nov paper vs replay equal `True`; M5 failure session replays equal `True` (`tests/core/failure/test_replay_and_proofs.py`).
- **M5 failure-injection suite**: `tests/core/failure/` passes (M5-5 quiet guards, Risk block, Telegram digest, operator `STOPPED`, ADR-108).
- **M6 Zerodha & shadow suite**: `tests/core/translators/`, `tests/core/venues/`, `tests/core/oms/`, `tests/core/engine/test_m6_3_session_drills.py`, `tests/core/engine/test_m6_4_shadow_probe.py`, `tests/core/data/test_m6_6_zerodha_map_fetch.py` pass with `MockTransport` (zero network calls); 8 Dec read-only probe (`results/probe_20261208_140231.json`) verified 0 parse problems across orders, trades, positions, 22 holdings, margins, and `/instruments` HTTP 200.
- **Rotation baseline (`rotation_1d_bt`, `swing` 15% halt)**: drawdown halt 2025-03-07 at 16.03%, net 353,623.78, 21 round trips, OOS net -57,762.30.
- **Backtest & guards**: 100x250 1d 18–20 s; 19 Nov calibration median 1.86 bps; NSE `stale_exchange`/`feed_delay_p95` 4 s, MCX 235 s (`Proposed`).
- **M7-1..M7-1c**: `secrets/file`, `runner` profile + `ALGODESK_PROFILE`, `runner init`, runner doctor checks, `SIGTERM` parity, Linux gating, tracked fixtures, `instruments.tick_diff`, secrets-store scan skip, `instruments find`, `universe.expiry` (ADR-116..118).

## Known Limits

1. Survivorship bias; split-adjusted prices; Dividends not credited; declared historical/MCX fees; slow 1m backtests; flat-bar `exit_time` diffs; Paper fills optimistic.
2. Monitor/guard thresholds are `Proposed`; MCX gold delay cause is not verified.
3. Halted backtests stay halted by design (`swing_nohalt` is for research comparisons only).
4. **Zerodha M6 limits**: order updates use REST polling (no WebSocket on the free plan); GTT is translator-only (`gtt_orders = false`); MCX IOC, TTL, GTT behaviour, and derivative symbols are **Not verified**; static IP is not yet whitelisted; one-login-per-day storage is opt-in (`zerodha.token_storage = "none"` default).

## Backlog
- Extract shared loopback helper between `brokers/upstox` and `venues/zerodha`.

