# Risk and Control

Owner: Aakash · Version: 1.0 · Date: 6 December 2026

## Summary

AlgoDesk Next enforces non-bypassable pre-trade rules, post-fill monitors, runtime health guards, and fail-closed Telegram remote control through `RiskEngine`, `RiskMonitor`, `HealthGuards`, `RiskState`, `KillSwitch`, and `ControlService`. All limits live in `config/params/risk_profiles.toml`, `config/params/risk_monitors.toml`, `config/params/runtime.toml`, and `config/params/control.toml`; every rejection, state transition, guard trip, and remote command is journaled with `Decimal` sizing and UTC timestamps. Operational blocks (`warn`, `block_entries`, `kill`) persist in `data/state/risk_state.json` (corrupt files fail closed), separate from the persistent emergency `KillSwitch` (`data/state/killswitch.json`). Telegram commands allow monitoring, `/pause`, `/resume` (with `/confirm`), `/killswitch on`, and tightening `/param set`, while loosening limits and clearing the kill-switch remain CLI-only. Monitor and guard thresholds are `Proposed` until calibrated across live sessions.

## Invariants

- **INV-3 (Single order path)**: Strategies emit intents only; only `OrderManager` calls a venue's `place()` or `cancel()`. Monitors, health guards, and Telegram commands never touch venues directly.
- **INV-4 (Fail closed)**: Unreadable/corrupt `risk_state.json` or `killswitch.json`, critical pre-start doctor failures, or unverified fee schedules block entry execution rather than falling back to permissive state.
- **INV-5 (Audit trail)**: Every `risk.decision`, `risk.state`, `risk.cleared`, `guard.state`, `killswitch.change`, `order.unfilled_warn`, `order.unfilled_cancel`, and `control.command` writes to the hash-chained SQLite journal.
- **INV-8 (Deterministic replay)**: Paper sessions record `control.command` with `seq`, while wall-clock timestamps inside `risk_events` and `feed_delay_p95_by_exchange` are excluded from `result_hash` so `replay` matches `equal: True`.
- **INV-12 (Reducing-only flatten)**: `algodesk flatten` and Telegram `/flatten` + `/confirm` may only cancel open orders and place `MARKET` reducing orders (same product, `qty <= abs(held) - pending_reducing`) through `OrderManager` and `RiskEngine(flatten=True)`. Under an active kill-switch, nothing except `flatten=True` may reduce; oversell, instrument, and data-integrity checks remain active, and every request journals `flatten.request`.

## Reconciliation and Flatten

- **Reconciliation (`Reconciler`)**: Runs at start-up and every `recon.interval_seconds` (Proposed `60`) for `reconcilable` venues (`venues/zerodha`). Compares local orders, positions, and reserved funds against broker `/orders`, `/portfolio/positions` (`net`/`day`), and `/user/margins`; holdings (`/portfolio/holdings`) are never compared as positions.
  - **Scope (`recon.scope`)**: `universe` (default) compares only run-universe instruments and orders with our tag prefix, counting foreign orders/positions on other instruments as info; `account` compares all broker orders and positions.
  - **Daily baseline**: Recorded on the first reconciliation of the IST day in `universe` scope (`expected = baseline + ledger`, journaled as `recon.result` / baseline). Persisted across same-day restarts; if foreign activity changes the broker position between runs, it is reported as `position_mismatch` naming the instrument rather than hidden.
  - **Mismatches & failures**: Mismatches (`missing_at_broker`, `unknown_at_broker`, `quantity_mismatch`, `state_mismatch`, `product_mismatch`, `position_mismatch`) or `recon.max_failures` (Proposed `3`) consecutive read failures raise a persisted global `block_entries` (`ResetRule.MANUAL`) and send a Telegram alert; `funds_low` warns only.
- **Flatten**: Cancels open orders for affected instruments via `OrderManager`, then places `MARKET` reducing orders with the position's product via `RiskEngine(flatten=True)` -> `OrderManager`. HTTP 428 (`AuthorisationRequired`) rejects as `venue_reject:authorisation` without retry and sends one Telegram alert.

## Risk Profiles

Parameters live under `risk.<profile>.*` in `config/params/risk_profiles.toml`.

| Parameter | `conservative` | `swing` | `swing_nohalt` | Tighten |
|---|---|---|---|---|
| `per_trade_risk_pct` | 0.25% | 0.50% | 0.50% | down |
| `max_position_pct` | 5.0% | 20.0% | 20.0% | down |
| `max_open_positions` | 5 | 5 | 5 | down |
| `max_gross_exposure_pct` | 50.0% | 100.0% | 100.0% | down |
| `margin_buffer_pct` | 25.0% | 25.0% | 25.0% | up |
| `daily_loss_limit_pct` | 1.5% | 4.0% | 4.0% | down |
| `weekly_loss_limit_pct` | 3.0% | 8.0% | 8.0% | down |
| `drawdown_halt_pct` | 6.0% | 15.0% | 100.0% | down |
| `max_order_value_pct` | 10.0% | 25.0% | 25.0% | down |
| `price_deviation_pct` | 2.0% | 2.0% | 2.0% | down |
| `max_orders_per_minute` | 20 | 20 | 20 | down |
| `max_daily_trades` | 20 | 20 | 20 | down |
| `stale_data_seconds` | 5.0 s | 5.0 s | 5.0 s | down |
| `max_unhedged_seconds` | 5.0 s | 5.0 s | 5.0 s | down |
| `prevent_duplicate_entry` | true | true | true | up |
| `oversell_guard` | true | true | true | up |

`swing_nohalt` is strictly for exploratory backtest comparisons; the halted `swing` run is always the honest baseline.

## Trip Policy & State Persistence

Every monitor and guard evaluates against `TripPolicy(scope, action, reset, clear_seconds)`:
- **Scopes**: `global`, `strategy`, `instrument`.
- **Actions**: `warn` (journal + alert), `block_entries` (reject new entries; allow reducing exits), `kill` (reject all new/modifying orders and engage `KillSwitch`). Most restrictive active block wins (`kill > block_entries > warn`).
- **Resets**: `auto` (`expires_at = start + clear_seconds` or recovery signal), `next_session` (first session on a new IST date), `next_week` (first session of a new ISO week, handles Monday holidays), `manual` (CLI intervention).
- **Persistence**: Paper and live persist atomically to `data/state/risk_state.json`; backtest and replay use isolated in-memory `RiskState` (plus run-local `results/<run_id>/killswitch.json` in backtests).

## Monitors & Health Guards

Configured in `config/params/risk_monitors.toml`, `config/params/runtime.toml`, and `config/params/engine.toml`.

| Monitor / Guard | Scope | Action | Reset | Default Thresholds | Status |
|---|---|---|---|---|---|
| `daily_loss` | `global` | `block_entries` | `next_session` | Profile `daily_loss_limit_pct` (`1.5%` / `4.0%`) | Proposed |
| `weekly_loss` | `global` | `block_entries` | `next_week` | Profile `weekly_loss_limit_pct` (`3.0%` / `8.0%`) | Proposed |
| `drawdown_halt` | `global` | `kill` | `manual` | Profile `drawdown_halt_pct` (`6.0%` / `15.0%`) | Proposed |
| `order_rate` | `global` | `block_entries` | `auto` | Profile `max_orders_per_minute` (`20`), `window = 60 s`, `clear = 60 s` | Proposed |
| `unfilled_order` (MARKET) | `instrument` | `warn` (+OMS cancel) | `auto` | `warn = 30 s`, `cancel = 120 s` (late fills still applied) | Proposed |
| `oversell_guard` | `instrument` | `block_entries` (reject) | N/A | Reject SELL exceeding `held_qty - pending_sell_qty` | Verified |
| `stale_receive` | `instrument` | `block_entries` | `auto` | Transient NSE `5.0 s` / MCX `90.0 s` (stats only); sustained `30.0 s` / `120.0 s` (`Proposed`), `clear = 15 s` | Proposed |
| `stale_exchange` | `instrument` | `warn` | `auto` | Per-tick `recv - exch`: NSE `4.0 s`, MCX `235.0 s`, default `4.0 s`, `min_ticks = 3` (`Proposed`), `clear = 30 s` | Proposed |
| `feed_delay_p95` | `global` | `warn` | `auto` | Rolling `300 s`, NSE `4.0 s`, MCX `235.0 s`, `clear = 60 s` | Proposed |

**Session window & feed-delay statistics (ADR-126)**:
- `stale_receive`, `stale_exchange`, and `feed_delay_p95` evaluate an instrument only while its exchange session is `RUNNING` and after `risk.monitor.session_grace_seconds` (`60 s`, `Proposed`, bounds `0..600`) from the session open; any active block/warn clears automatically (`ended_by="session_closed"`) at session close. MCX two-session days and special sessions follow the calendar. Suspension, strategy errors, loss monitors, oversell, and intent-time stale-quote checks are unchanged.
- Report and digest feed-delay statistics count only ticks whose `exch_ts` and `recv_ts` are both inside the instrument's tradable session; excluded snapshot/after-hours ticks are counted in `metrics.json` (`feed_delay_excluded_ticks`) and `"n/a"` is printed when no eligible ticks exist.
| `suspension` | `global` | `block_entries` | `auto` | Wall/mono jump `> 30.0 s`, `clear = 30 s` after ticks resume | Proposed |
| `strategy_errors` | `strategy` | `block_entries` | `manual` | `strategy.max_consecutive_errors = 3` | Proposed |
| `clock_skew` | `global` | `block_entries` | `next_session` | `abs(offset_ms) > ops.max_clock_offset_ms` (`500 ms`) | Proposed |

Moving any `risk.monitor.*.action` toward `warn` (`kill -> block_entries -> warn`) counts as loosening (`confirm = "LOOSEN <name>"` required when armed in live mode).

## Outage Policies

Strategy parameter `outage_policy` (validated at session start; `hold_and_alert` default, `flatten_if_possible`, `manual_only`) fires after `outage.flatten_after_seconds` (`300 s`, `Proposed`):
- `hold_and_alert`: Journals and alerts Telegram; holds existing positions.
- `manual_only`: Journals and alerts Telegram; takes no automatic order action.
- `flatten_if_possible`: Queues flatten and submits reducing `MARKET` intents through `RiskEngine -> OrderManager` once quotes return.

## Telegram Remote Control

Configured via `config/params/control.toml` (`control.enabled = true`, `control.confirm_seconds = 60`, `control.max_command_age_seconds = 300`, `control.max_commands_per_minute = 20`) and outbound `getUpdates` long polling (`FR-NTF-4`).
- **Authorized chat only**: Only `secret:telegram_chat_id` is accepted; foreign chat IDs are ignored without reply and journaled as `control.rejected`.
- **Stale commands**: Commands older than `max_command_age_seconds` are dropped and logged.
- **Commands**: `/status`, `/positions`, `/report`, `/pause [strategy]`, `/resume [strategy]` (requires `/confirm` within `confirm_seconds`; clears `manual.pause` only), `/killswitch on`, `/param show <prefix>`, `/param set <name> <value>` (tighten only; loosening refused).
- **Non-blocking**: Telegram delivery failures and poll timeouts never block order routing or strategy execution.
- **Alerting & digest**: `warn`-level guards buffer into a periodic digest every `risk.digest_minutes` (`15 min`, `Proposed`); `block_entries` and `kill` transitions send immediately, rate-limited per `(rule, instrument)` by `risk.alert_cooldown_seconds` (`60 s`, `Proposed`).
- **CLI-only**: Parameter loosening and clearing the kill-switch (`algodesk killswitch off`) are refused over Telegram.
- **Live-only secrets store**: Order-capable credentials (`secrets.order_capable_names`: `zerodha_api_key`, `zerodha_api_secret`, `zerodha_access_token`, `zerodha_access_token_expires`) live in `.algodesk/secrets_live.toml` (`runner.live_secrets_path`) and are unreadable/unwritable/unlisted in `paper`, `shadow`, `backtest`, and `research` modes (`SafetyViolation` + `secrets.refused` journal event); `/login` payloads are redacted in `control.command` and ignored on replay.

## Known Limits

1. **Kill-switch blocks exits too**: While `KillSwitch` is active, reducing exits are also rejected (`allow_reducing_on_killswitch = false`); automated emergency flatten is deferred to the M6 design.
2. **Thresholds are Proposed**: All default monitor/guard thresholds (`daily_loss`, `weekly_loss`, `drawdown_halt`, NSE/MCX `stale_receive`/`stale_exchange`/`feed_delay_p95`, unfilled timers, outage delay) are `Proposed` until calibrated across additional live sessions.
3. **MCX gold delay cause unverified**: MCX `235 s` lag/delay ceiling is derived empirically from recorded `recv_ts - exch_ts`; root exchange/feed cause is not yet verified.
4. **Halted backtest stays halted**: Once `drawdown_halt_pct` triggers `kill` (`ResetRule.MANUAL`) in a backtest, subsequent sessions in that run remain halted by design (use `swing_nohalt` only for unhalted research comparisons).
