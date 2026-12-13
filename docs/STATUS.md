# Status

Owner: Aakash · Version: 1.7 · Date: 12 December 2026

## Summary

Milestones M0–M6 are complete; M7-1..M7-4b (`runner` profile, `secrets/file`, `secrets_live.toml`, Zerodha Telegram login, runner sync/probe, `runner morning`, `runner heartbeat`, systemd units) are done. Next: server soak and M7-2 drill.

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
| M7 to M9 | Remote, extended paper, live | In progress (M7-1c, M7-3, M7-4, M7-4b done, ADR-116..121) |

## M4, M5 & M6 Evidence

- **Paper/Replay & Equivalence**: 25–26 Nov paper vs replay equal `True`; M5 failure session replays equal `True` (`tests/core/failure/test_replay_and_proofs.py`).
- **M5 failure-injection suite**: `tests/core/failure/` passes (M5-5 quiet guards, Risk block, Telegram digest, operator `STOPPED`, ADR-108).
- **M6 Zerodha & shadow suite**: `translators`, `venues`, `oms`, `tests/core/engine/test_m6_3_session_drills.py`, `tests/core/engine/test_m6_4_shadow_probe.py`, `tests/core/data/test_m6_6_zerodha_map_fetch.py` pass with `MockTransport`; 8 Dec read-only probe (`results/probe_20261208_140231.json`) verified 0 parse problems across orders, trades, positions, holdings, margins, and `/instruments`.
- **Rotation baseline (`rotation_1d_bt`, `swing` 15% halt)**: drawdown halt 2025-03-07 at 16.03%, net 353,623.78, 21 round trips, OOS net -57,762.30.
- **Backtest & guards**: 100x250 1d 18–20 s; 19 Nov calibration median 1.86 bps; NSE `stale_exchange`/`feed_delay_p95` 4 s, MCX 235 s (`Proposed`).
- **M7-1..M7-1c**: `secrets/file`, `runner` profile, `runner init`, runner doctor checks, `SIGTERM` parity, Linux gating, `instruments.tick_diff`, scan skip, `instruments find`, `universe.expiry` (ADR-116..118).
- **M7-2**: `secrets_live.toml` live-only store + `--store live`, `LoginCeremony` + `runner login zerodha` + `ControlService` `/login` routing/redaction, probe umask/profile fix (ADR-122).

## Known Limits

1. Survivorship bias; split-adjusted prices; Dividends not credited; declared historical/MCX fees; slow 1m backtests; flat-bar `exit_time` diffs; Paper fills optimistic.
2. Monitor/guard thresholds are `Proposed`; MCX gold delay cause is not verified.
3. Halted backtests stay halted by design (`swing_nohalt` is for research comparisons only).
4. **Zerodha M6 limits**: order updates use REST polling (no WebSocket on the free plan); GTT is translator-only (`gtt_orders = false`); MCX IOC, TTL, GTT behaviour, and derivative symbols are **Not verified**; static IP is not yet whitelisted; one-login-per-day storage is opt-in (`zerodha.token_storage = "none"` default).

## Backlog
- Extract shared loopback helper between `brokers/upstox` and `venues/zerodha`.

