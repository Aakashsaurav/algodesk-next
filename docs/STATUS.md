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
| M8 | Extended paper campaigns | In progress: M8-1..M8-4b (ADR-128..133) |

## M4, M5 & M6 Evidence

- **M4, M5 & M6**: Paper/replay equal `True`; M5 failure suite passes; Zerodha & shadow suite pass (`MockTransport`); 8 Dec probe 0 parse problems; 100x250 1d 18–20 s; 19 Nov calibration 1.86 bps; NSE guards 4 s, MCX 235 s (`Proposed`).
- **M7-1..M7-2c**: `secrets/file`, `runner` profile/init/doctor, `SIGTERM`/`SIGHUP` parity, `instruments.tick_diff`, `universe.expiry`, `secrets_live.toml`, `LoginCeremony`, Telegram HTML escaping, `operator_tool` allow-list (ADR-116..124).
- **M7-5..M7-7**: Post-close heartbeat, `runner status` checks, report/compare fixes, `BatchMode`, backup timer, `RUNNER.md`, session-scoped guards, derivative mapping, `universe.sessions`, `feed.no_session` (ADR-125..127).
- **M8-1..M8-2**: Lifecycle store (`strategies.db`), `strategy`/`campaign plan` CLI, `machinery_test` (ADR-128); M8-1b real-run evidence identity (ADR-133); replay halts/guards, snapshots, corp-action holds, 73 tests (ADR-129).
- **M8-3**: `screen_rotation` paper/shadow (`rotation.open_trigger_time`, two-step `on_fill`), cache-only `ctx.screen`, morning prep, 75 tests (ADR-130).
- **M8-4/M8-4b**: Campaign registry (`campaign.json`, `days/*.json`), `campaign start|status|pause|resume|report`, pauses, daily summary, sync allow-list, drift report, `live_candidate` promote, 78 tests; registered all `src/algodesk` journal kinds (`campaign.start|pause|resume`) + AST/CLI verify tests, 5 tests (ADR-132).
- **M7-8**: Reboot resume (`OnBootSec=3min`), restart notice, Muhurat 2026 (`NSE/CMTR/76941`), 25 tests (ADR-131).

## Known Limits

1. Survivorship bias; split-adjusted prices; Dividends not credited; declared historical/MCX fees; slow 1m backtests; flat-bar `exit_time` diffs; Paper fills optimistic.
2. Monitor/guard thresholds are `Proposed`; MCX gold delay cause is not verified.
3. Halted backtests stay halted by design (`swing_nohalt` is for research comparisons only).
4. **Zerodha M6 limits**: REST polling for order updates (no WebSocket on free plan); GTT translator-only (`gtt_orders = false`); MCX IOC, TTL, GTT, and derivative symbols **Not verified**; static IP not whitelisted; one-login-per-day opt-in (`zerodha.token_storage = "none"`).

## Backlog
- Extract shared loopback helper between `brokers/upstox` and `venues/zerodha`.

