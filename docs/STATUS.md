# Status

Owner: Aakash · Version: 1.7 · Date: 14 December 2026

## Summary

Milestones M0–M7 built (M7-1..M7-8: `runner`, login, sync/probe, guards, MCX mapping, reboot resume). Next: server drills & M8.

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
| M7 | Remote, extended paper, live | Build complete, drills pending (M7-1..M7-7, ADR-116..127) |
| M8 | Extended paper campaigns | In progress: M8-1..M8-13 (ADR-128..143) |

## M4, M5 & M6 Evidence

- **M4–M6**: Paper/replay equal `True`; M5 failure suite, Zerodha & shadow (`MockTransport`) pass; 8 Dec probe 0 parse errors; 100x250 1d 18–20 s; calibration 1.86 bps; NSE guards 4 s, MCX 235 s (`Proposed`).
- **M7-1..M7-8**: `runner` profile/init/doctor/morning/heartbeat/status, `SIGTERM`/`SIGHUP` parity, `secrets_live.toml`, `LoginCeremony`, Telegram escaping, `operator_tool`, backup timer, `RUNNER.md`, session-scoped guards, derivative mapping, `universe.sessions`, `feed.no_session`, reboot resume, Muhurat 2026 (ADR-116..127, 131).
- **M8-1..M8-4b**: Lifecycle store, `strategy`/`campaign` CLI, `machinery_test`, replay halts/guards, snapshots, corp-action holds, `screen_rotation` paper/shadow, campaign registry, drift report, `live_candidate` promote, journal kinds tests (ADR-128..130, 132..133).
- **M8-5..M8-8**: `lag=k` + `sepa_trend_py` (49 tests, ADR-134); `campaign report --replay`, config diffs, session-scoped coverage (ADR-135); session-scoped `feed.gap` (16 tests, ADR-136); non-blocking actions refresh + safe NSE redirects (14 tests, ADR-137).
- **M8-9..M8-13**: `campaign start` parity/`--dry-run` (ADR-138); SEPA configs (ADR-139); `runner morning` calendar-first check, daily accumulate, exit 1 on empty (ADR-140); columnar bar cache (ADR-141); bulk readiness + `--verbose` CLI (13 tests, ADR-142); stale-bar wait/journal, campaign replay parser fix, `runner status` filtering & `end_run("error")` fix (19 tests, ADR-143).

## Known Limits

1. Survivorship bias; split-adjusted prices; Dividends not credited; declared historical/MCX fees; slow 1m backtests; flat-bar `exit_time` diffs; Paper fills optimistic.
2. Monitor/guard thresholds are `Proposed`; MCX gold delay cause is not verified.
3. Halted backtests stay halted by design (`swing_nohalt` is for research comparisons only).
4. **Zerodha M6 limits**: REST polling for order updates (no WebSocket on free plan); GTT translator-only (`gtt_orders = false`); MCX IOC, TTL, GTT, and derivative symbols **Not verified**; static IP not whitelisted; one-login-per-day opt-in (`zerodha.token_storage = "none"`).

## Backlog
- Extract shared loopback helper between `brokers/upstox` and `venues/zerodha`.

