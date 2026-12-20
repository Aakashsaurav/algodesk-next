# Status

Owner: Aakash · Version: 1.7 · Date: 14 December 2026

## Summary

Milestones M0–M7 build is complete (M7-1..M7-7: `runner` profile, Zerodha login, sync/probe, `morning`/`heartbeat`/`status`, backup timer, session-scoped guards, MCX/derivative session mapping). Next: server drills & M8.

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
| M8 | Extended paper campaigns | In progress: M8-1..M8-7 (ADR-128..136) |

## M4, M5 & M6 Evidence

- **M4, M5 & M6**: Paper/replay equal `True`; M5 failure suite, Zerodha & shadow (`MockTransport`) pass; 8 Dec probe 0 parse problems; 100x250 1d 18–20 s; 19 Nov calibration 1.86 bps; NSE guards 4 s, MCX 235 s (`Proposed`).
- **M7-1..M7-8**: `secrets/file`, `runner` profile/init/doctor/morning/heartbeat/status, `SIGTERM`/`SIGHUP` parity, `instruments.tick_diff`, `universe.expiry`, `secrets_live.toml`, `LoginCeremony`, Telegram escaping, `operator_tool` allow-list, backup timer, `RUNNER.md`, session-scoped guards, derivative mapping, `universe.sessions`, `feed.no_session`, reboot resume, Muhurat 2026 (ADR-116..127, 131).
- **M8-1..M8-4b**: Lifecycle store, `strategy`/`campaign` CLI, `machinery_test`, real-run evidence identity, replay halts/guards, snapshots, corp-action holds, `screen_rotation` paper/shadow, campaign registry, drift report, `live_candidate` promote, journal kinds AST/CLI tests (ADR-128..130, 132..133).
- **M8-5**: `FeatureView.get_indicator(..., lag=k)`, `n + lag` warm-up + `missing` count, `sepa_trend_py` (8-condition SEPA), 49 tests incl. 500-symbol timing (<60 s) (ADR-134).
- **M8-6**: `campaign report --replay`, `results compare` unpacked config diffs (<=80 chars), session-scoped tick/coverage normalisation (`n/a` when empty, MCX evening), D1/D2 diagnosis (ADR-135).
- **M8-7**: Session-scoped `feed.gap` check (`is_guard_window_open` + `session_grace_seconds`), silent pre-open/holiday, 16 new tests (ADR-136).

## Known Limits

1. Survivorship bias; split-adjusted prices; Dividends not credited; declared historical/MCX fees; slow 1m backtests; flat-bar `exit_time` diffs; Paper fills optimistic.
2. Monitor/guard thresholds are `Proposed`; MCX gold delay cause is not verified.
3. Halted backtests stay halted by design (`swing_nohalt` is for research comparisons only).
4. **Zerodha M6 limits**: REST polling for order updates (no WebSocket on free plan); GTT translator-only (`gtt_orders = false`); MCX IOC, TTL, GTT, and derivative symbols **Not verified**; static IP not whitelisted; one-login-per-day opt-in (`zerodha.token_storage = "none"`).

## Backlog
- Extract shared loopback helper between `brokers/upstox` and `venues/zerodha`.

