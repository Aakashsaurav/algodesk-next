# Runbook

Owner: Aakash · Version: 1.1 · Date: 26 November 2026

## Summary

Checklists for operating AlgoDesk Next from the terminal. Always start with `source scripts/env.sh` so Python, caches, and state stay inside the project folder. Before committing, run `bash scripts/check.sh` and expect `CHECK: PASS`. Run `algodesk doctor` for environment health (exit 0 OK, 1 warn, 2 critical). Change adjustable numbers only via `algodesk param set` with a reason. Never run backtest, replay, data, or kill-switch commands as an AI agent on the real repository; the owner runs them.

## Terminal & Dev Loop

1. `cd` into the project root and run `source scripts/env.sh` (prints `ENV: isolated at <folder>`).
2. Prefix `uv` commands with `source scripts/env.sh &&` when unsure.
3. Targeted tests: `bash scripts/t.sh [paths]` (maps `git diff` to tests, runs `pytest -x -q --tb=short`).
4. Foreground timeout wrapper: `bash scripts/run.sh [--timeout <seconds>] <command...>`.
5. Fast gates: `bash scripts/check.sh --quick` (`--summary` for failures only); full gates before commit: `bash scripts/check.sh`.
6. Health & parameters:
   - `algodesk doctor` (`--verbose`, `--only <id>`, `--json`)
   - `algodesk param show <prefix>` | `algodesk param set <name> <value> --reason "<why>"` (`--confirm "LOOSEN <name>"` if loosening while armed) | `algodesk param history <name>` | `algodesk param reset <name> --reason "<why>"`
7. Journal & indexes:
   - `algodesk journal verify` | `algodesk journal tail -n 20` | `algodesk journal runs`
   - `algodesk api index` (updates `_workbench/API_INDEX.md`); `graphify update .` (AST-only graph update); `bash scripts/handoff.sh add "<CPn done | next | files>"`
8. Before commit: `bash scripts/check.sh` -> `CHECK: PASS`; `git status --short` clean of `data/`, `logs/`, `.local/`, `_workbench/`. Agents never run `git add/commit/push`.

## Daily Session Routine (Paper & Replay)

1. **Auth**: `algodesk login status`; `algodesk secrets set upstox_analytics_token` (or `upstox_client_id` + `upstox_client_secret`, then `algodesk login upstox` / `--manual` if port 5000 is used by macOS AirPlay Receiver).
2. **Prepare**: `algodesk run demo_paper --prepare` (runs conformance, refreshes daily IST-cached master in `.local/cache/instruments/`—use `--refresh-master` to force—and runs doctor). Or `algodesk plugins test --all --run demo_paper` (`--force` to bypass hash cache).
3. **Observe (no risk)**: `algodesk run demo_paper --observe`.
4. **Execute before 09:10 IST**:
   - Inspect plan: `algodesk run demo_paper --dry-run`; quiet mode: `algodesk run demo_paper --quiet`.
   - Start on AC power: `caffeinate -i uv run algodesk run demo_paper_fast`. Do not `Ctrl-C`; let scheduled close (~15:35 IST) finish cleanly.
   - Monitor in second terminal: `tail -f logs/algodesk.log`, `algodesk journal tail -n 20`, `algodesk session report [RUN_ID]`.
   - HTTP 401 on feed halts new entries, cancels open orders, and exits 1 with `algodesk login upstox`.
   - `Ctrl-C` (`SIGINT`) flushes recorder parts, compacts `day.parquet`, cancels open orders, marks to market, and writes `verdict = STOPPED`, `stop_reason = interrupt`.
5. **Post-session**:
   - `uv run algodesk session report <run_id>` (check `Open at stop`, `Feed Gaps`, `Suspended:`, `platform_p95_ms`, `bar_close_delay_p95_ms`).
   - `algodesk replay --session <paper_run_id>` (or `algodesk replay --dates YYYY-MM-DD --run demo_paper [--twice]`; multi-session dates require `--session`).
   - `algodesk results compare <paper_run_id> <replay_run_id>` (expects `equal: True`).
   - `algodesk telegram test`.

## Backtest Routine

1. **Readiness**: `algodesk backtest check <run>` (`--json`, `--start YYYY-MM-DD --end YYYY-MM-DD`). Checks coverage, `backtest.max_missing_pct` (10%), and targeted fee components.
2. **Dry-run & Execute**: `algodesk backtest run sma_1d_bt --dry-run`, then `algodesk backtest run sma_1d_bt`.
3. **Verify determinism**: Run twice and `algodesk results compare <run_1> <run_2>` (`equal: True`, hashes match).
4. **Tick fidelity**: `algodesk backtest run demo_tick_bt --fidelity tick --session <paper_run_id>`.

## Backtest Readiness and Fees

- **Series resolution**: `resolve_backtest_series` prefers `raw` when `adjust = "splits"` (default) or `"none"`, and `adjusted` when `adjust = "total"`. Alternate partitions emit non-blocking warnings.
- **Universe**: `universe.membership = "at_start"` (default) resolves constituents as of start date; `"union"` includes all historical members.
- **Fees (`zerodha_nse`)**:
  - Inspect: `algodesk fees show zerodha_nse --as-of YYYY-MM-DD [--json]`.
  - NSE `exchange_txn`: `0.00325%` (2023-04-01..2024-03-31), `0.00322%` (2024-04-01..2024-09-30), `0.00297%` (2024-10-01..2026-10-29), `0.00307%` (2026-10-30+).
  - Delivery DP: ₹13.00 (₹15.34 with 18% GST) from 2024-10-01.
  - MCX non-agri commodity futures (`com:NRML`/`com:MIS`, declared 2020-01-01, copied 2026-11-21): brokerage 0.03% cap ₹20, CTT 0.01% sell, MCX txn 0.0021%, SEBI ₹10/cr, stamp 0.002% buy, 18% GST.
  - Pre-verified dates fail closed with `FeeScheduleError` unless `[fees] fallback = "earliest"` (recorded in `metrics.json` `fees.fallback_used` and `SUMMARY.md`).

## Quote Path and Fills

- **Quote path**: `BarQuoteSynth` emits 4 quotes per bar: `O -> L -> H -> C` ($C \ge O$) or `O -> H -> L -> C` ($C < O$), depth = `backtest.participation_pct` × volume. Daily bars align to 09:15–15:30 IST; intraday closing quotes sit at `end_ts - 1ms` so boundary timers see $\le 1\text{ms}$ quote age (within `stale_data_seconds = 5.0s`).
- **Open-quote fill rule**: Orders decided on bar $t$ arrive at the Open quote of bar $t+1$ (`backtest.delay_bars >= 1`, `backtest.sim_latency_ms = 0`, `quote.recv_ts >= order.arrival`). Market orders fill at `round_to_tick(open(t+1) +/- backtest.slippage_bps)` (default 5 bps), independent of bar $t+1$ direction. Resting `STOP`/`STOP_MARKET` orders crossed at open fill at open; limit orders rest until traded through.
- **Errors & watchdog**: `backtest.max_idle_seconds` (60s) trips `BacktestWatchdogError` (`verdict = FAIL`); unhandled errors finalize results cleanly with 3-line error output.

## Equivalence

Verify paper vs reconstructed 1m bar-fidelity backtest:
```bash
algodesk backtest equivalence --session <paper_run_id>
algodesk backtest equivalence --session <paper_run_id> --explain <instrument> <HH:MM>
```
- **Signals**: Multiset `(ts_floored_s, instrument, side)`. Classified into 7 causes: `bar content differs`, `bar missing in paper`, `bar missing in backtest`, `timer close differs`, `session start`, `warm-up`, `unknown`.
- **Orders/Fills**: Paired by `(instrument, side, decision_ts_floored)` and classified into 5 causes: `rejected in backtest (rule)`, `no signal`, `fill model (backtest unfilled or filled differently)`, `session end`, `unknown`.
- `--explain` prints a $\le 25$-line minute-level diagnosis (ticks in $M-1..M+1$, bars, timer-closed flags, signals).

## Calibration and Benchmark

- **Slippage calibration**: `algodesk backtest calibrate --session <paper_run_id>` pairs bar vs tick fills by order identity (requires $\ge 10$ pairs), writes `calibration.json`, and prints `SUGGESTED backtest.slippage_bps` (advisory only).
- **Benchmark**: `algodesk backtest benchmark --symbols 100 --sessions 250 --timeframe 1d --no-profile` (or `--symbols 20 --sessions 20 --timeframe 1m`). Bounded by `backtest.benchmark_max_seconds` (300s); `Ctrl-C` halts within 5s.
- **M4 optimisations (byte-identical)**: `KillSwitch(in_memory=True)` in backtest, skipping L/H quotes when flat with no resting orders, filtered batch journaling (`backtest.journal_events`, `backtest.journal_batch_size`), `PortfolioLedger` held-instrument mark/cache, O(1) `DrawdownTracker`, unchecked synthetic quotes, and UTC/IST fast-paths.

## Trials and Out-of-Sample

- Configure `study = "<name>"` and `oos_from = "YYYY-MM-DD"` under `[backtest]` in `config/runs/<run>.toml`.
- `SessionRunner` increments `trial_number` from `ResultsIndex.count_study_trials(study)` (read-only commands do not increment).
- `metrics.json` splits `in_sample` and `out_of_sample` from `oos_from`; `SUMMARY.md` ($\le 150$ words) leads with OOS metrics and includes `trial n of study S` in the assumptions line.
- Daily-loss baseline (`_start_of_day_equity`) resets on date change before opening fills in backtest mode.

## Rotation Backtest

```bash
algodesk backtest check rotation_1d_bt
algodesk backtest run rotation_1d_bt
head -n 10 results/<run_id>/rebalances.csv
```
- **Two-step rebalance**: Sells departing symbols at session close; emits replacement BUYs on the first bar after sell fills settle, sized from free cash (`max(0, cash - min_cash_buffer)`). Reducing orders bypass entry-only risk rules.
- **What is not modelled**: Intra-cycle weight drift rebalancing, historical index constituent changes (uses current list), dividends, and rights/spin-offs/tenders.

## Data Routine

1. **Fetch & Accumulate**:
   - `algodesk data get RELIANCE 1d 2026-10-01 2026-10-20 [--download raw] [--fill-only]`
   - `algodesk data get RELIANCE 1m 2026-10-20T09:15:00 2026-10-20T15:30:00 --source upstox`
   - `algodesk data accumulate --group demo5 --source upstox --days 5 [--dry-run]` (`data.fetch_max_workers = 1`; same-day Upstox 1m defers as `PENDING`).
   - `algodesk data synth --symbols NSE:EQ:HDFCBANK,NSE:EQ:SBIN --days 3 --rows 2000 --seed 1`
2. **Coverage & Verify**:
   - `algodesk data list [--group-by exchange] [--group demo5] [--json]`
   - `algodesk data status [--group] [--json]` | `algodesk data gaps NSE:EQ:INFY --from 2026-10-01 --to 2026-10-26 [--source upstox] [--adj raw]`
   - `algodesk data verify [--only bars] [--adopt] [--fix] [--json]`
   - `algodesk data coverage reset-empty --source upstox --timeframe 1m [--dry-run] [--verbose]`
   - `algodesk data coverage repair --source upstox --timeframe 1m [--dry-run]` | `algodesk data coverage prune [--dry-run]`
   - `algodesk data compare --date 2026-11-09 --symbols RELIANCE,TCS --source yfinance` (if multiple `session_id`s were merged into the day's tick partition, pass `--session RUN`, or `--all-sessions` to combine with double-count warning).
   - `algodesk data smoke --symbols RELIANCE,TCS` (owner-run, network)
3. **Actions, Closures & Maintenance**:
   - `algodesk data actions refresh @demo5` (or `RELIANCE --source upstox`; Upstox requires OAuth token)
   - `algodesk data actions compare RELIANCE` | `algodesk data actions list RELIANCE [--raw]` | `algodesk data actions check @demo5 [--raw]`
   - `algodesk data actions override add --symbol RELIANCE --ex-date 2024-10-28 --type bonus --ratio 2.0 --reason "..."`
   - `algodesk data actions verify-prices RELIANCE --from 2024-01-01 --to 2024-12-31` | `algodesk data actions audit RELIANCE --from 2024-01-01 --to 2024-12-31`
   - `algodesk data closures infer --exchange NSE --from 2026-10-01 --to 2026-10-31 [--dry-run]` | `algodesk data closures check --exchange NSE` | `algodesk data closures list --exchange NSE` | `algodesk data closures clear --inferred`
   - `algodesk data compact [--date YYYY-MM-DD]` | `algodesk data session-bars purge [--days 3]`
   - `algodesk data delete HDFCBANK --reason "..." [--dry-run] [--yes] [--purge]` (`--purge` forbidden on `--kind ticks`) | `algodesk data trash list` | `algodesk data trash purge --yes`
   - `algodesk data import <file> --mapping <toml>` | `algodesk data migrate-ids --dry-run` (`--apply`, `--finalize`)
   - `algodesk groups list` | `algodesk groups show <name> [--as-of YYYY-MM-DD] [--resolved] [--json]`
   - `algodesk instruments diff [DATE_A] [DATE_B]` | `algodesk instruments feasibility --group <name> --capital <INR>`
   - `algodesk spike upstox-history` | `algodesk spike yfinance-history` | `algodesk spike upstox-actions` | `algodesk spike compare-adjustment`

## Screens

1. Run cache-only screen (redirect long output to file, never pipe to `head`):
   `uv run algodesk screen run sma_trend_test --group nifty50 --as-of 2026-11-12 --timing > _workbench/screen.log 2>&1`
   `uv run algodesk screen run sepa_trend_py --group nifty500 --as-of DATE --timing > _workbench/sepa.log 2>&1`
2. Read screen outputs under `results/<run_id>/`:
   - `table.csv`: one row per evaluated symbol with `symbol`, `passed` (`True`/`False`), `score` (e.g. `roc_126_pct`), indicator values (`close`, `sma_50`, `sma_150`, `sma_200`, `sma_200_lag`, `low_52w`, `high_52w`, `roc_126`, `roc_126_pct`), and per-condition flags (`cond_1`..`cond_8`: 1.0 pass, 0.0 fail).
   - `skipped.csv`: symbols not evaluated with `symbol`, `reason` (`no_data`, `insufficient_history`, `gap_in_window`, etc.), and `detail` (including exact `missing <count>` for insufficient history).
2. Import index lists / history:
   - `algodesk groups import data/vendor/nifty50_current_nse.csv --name nifty50 [--accept-unmapped]`
   - `algodesk groups import-history data/vendor/nifty500_history_constituents.csv --name nifty500_history --index Nifty500 [--strict]`

## Results

- `algodesk results index rebuild`
- `algodesk results list [--type backtest] [--study <name>] [--limit 20]` (auto-indexes new runs)
- `algodesk results show <run_id>` | `algodesk results compare <run_a> <run_b>` (values truncated to <=80 chars with secrets scrubbed; reports `configuration text differs (new fields: ...)` when only new default config fields differ, and `equal: True (metrics and trades equal; hashes differ)` when outputs match despite differing hashes)
- `algodesk results delete <run_id> --reason "<why>" [--dry-run] [--yes]` (moves to `results/.trash/`)

## Kill-Switch

- `algodesk killswitch on --reason "<why>"` | `algodesk killswitch status [--json]` | `algodesk killswitch off --reason "<why>"`
- Backtests isolate state in `results/<run_id>/killswitch.json` and never touch `data/state/killswitch.json`.
- `backtest.on_kill_switch = "continue"` (default) blocks new entries after breach while allowing reducing exits; `"stop"` halts immediately.
- Swing strategies use `risk_profile = "swing"` (`daily_loss_limit_pct = 4.0`, `weekly_loss_limit_pct = 8.0`, `drawdown_halt_pct = 15.0`).
- **Unhalted research comparison (`swing_nohalt`)**: Use `risk_profile = "swing_nohalt"` (exact copy of `swing` with `drawdown_halt_pct = 100.0`) only in exploratory backtests to compare signal behavior without a permanent drawdown halt; **the halted `swing` run is always the honest baseline**, and `swing_nohalt` must never be used for paper/live runs or acceptance decisions.

## Risk state and monitors

- `algodesk risk status [--json]` | `algodesk doctor --only risk.state` (warns on active blocks, critical on corrupt `data/state/risk_state.json`).
- Daily loss (`daily_loss`) now sets `block_entries` in `RiskState` and **resets on the next session** (IST); weekly loss (`weekly_loss`) resets on the first session of the next ISO week; `order_rate` auto-clears after 60 s; only `drawdown_halt` and manual `killswitch on` persist across sessions until cleared.
- Backtests that previously tripped daily loss now resume entries on the next session, so their results change relative to pre-M5 baselines.
- Unfilled `MARKET` orders warn at 30 s (`order.unfilled_warn`, Telegram) and cancel at 120 s (`order.unfilled_cancel` via `CANCEL_REQUESTED`).

## Power and Sleep

1. Before paper/live: `uv run algodesk doctor --only ops.power`; plug in charger if on battery or below `ops.min_battery_pct` (50%).
2. Enable `ops.keep_awake = true` (spawns `caffeinate -i -w <pid>`) or run via `caffeinate -i`.
3. `SuspendWatcher` checks wall vs monotonic clock every 1s; jumps $> \text{engine.suspend\_detect\_seconds}$ (30s) journal `system.suspended`, alert Telegram, and record `Suspended:` in `session report`.

## Feed Outages

On tick inactivity (`feed.stale_seconds`) while at least one instrument is inside its tradable exchange session and past `risk.monitor.session_grace_seconds` (ADR-136; silent pre-open, post-close, weekends, and holidays), or on disconnect, the engine journals `feed.gap`/`feed.disconnected`, alerts Telegram, halts strategy bar dispatch (`_feed_halted = True`), resumes on reconnect, catches up overdue timers in order, and collapses repeating stats timers. Check `algodesk session report <run_id>` and `algodesk journal tail -n 20` (`feed.gap`, `feed.connected`, `strategy.stats`).

## Health guards and outage policy

1. **Guards (`config/params/risk_monitors.toml`)**: `stale_receive` (`block_entries` per instrument, auto reset; NSE 5s, MCX 90s), `stale_exchange` (`warn` only; NSE 4s, MCX 235s), `feed_delay_p95` (5-min rolling `warn` only; NSE 4s, MCX 235s), `suspension` (global `block_entries` until ticks resume for `clear_seconds`), `strategy_errors` (strategy-scoped `block_entries`, `manual` reset). Transitions emit `guard.state` and rate-limited Telegram alerts.
2. **Inspect & clear**: Run `algodesk risk status` and `algodesk doctor --only risk.state`.
3. **Outage policy**: Strategy param `outage_policy` = `hold_and_alert` (default) | `flatten_if_possible` | `manual_only`, triggered after `outage.flatten_after_seconds` (300s). `flatten_if_possible` submits reducing `MARKET` orders via `RiskEngine` -> `OrderManager` once quotes return. Open positions at session end stay listed.

## Known Limits

1. **Survivorship bias**: Backtests use current index constituent lists rather than historical point-in-time membership.
2. **Split-adjusted prices**: Stored historical prices are split-adjusted at source, not raw unadjusted prices.
3. **Dividends not credited**: Dividends are not added to the cash ledger in backtests.
4. **Historical fee rates**: Rates verified on 2026-11-20/21 are declared constant for earlier dates via `fees.fallback = "earliest"`, not independently verified per historical date.
5. **MCX charges**: Commodity futures charges are declared from `zerodha.com/charges` (2026-11-21), not independently verified against historical contract notes.
6. **1m backtest speed**: 1-minute backtests are slow (~11 minutes for 10 symbols x 1 year, ~1.8 hours for 100 symbols x 1 year, calculated from 20x20 at ~707 us/bar).
7. **Flat-bar equivalence**: Bar-fidelity equivalence is not exact on flat zero-volume bars at `exit_time` (e.g., 25 Nov 1/123 signals, 19 Nov 4 signals).
8. **Drawdown halt**: `drawdown_halt` and manual `killswitch on` persist until explicitly cleared (`daily_loss` now resets next session).
9. **Paper fills optimistic**: `venues/sim` models trade-through without queue priority or market impact.

## If Something Fails

| Symptom | Likely cause | Fix |
|---|---|---|
| `ISOLATION` / `env.isolated` fails | Terminal missing `env.sh` | `source scripts/env.sh`; rebuild `.venv` with `uv sync` if needed |
| `DOCTOR` critical on `config.valid` | Bad key or value in TOML | Read the three error lines (file, key, fix) |
| `lint` error `hard_coded_limit` | Number assigned to limit-like name | Move to `config/params/*.toml` |
| `docs check` error | Missing/long Summary or stale `INDEX.md` | Fix Summary ($\le 150$ words); run `algodesk docs index` |
| `secrets scan` finding | Secret-like text in file | Replace with `secret:<name>`; never commit secrets |
| `budget` FAIL | Too many dependencies | Remove dependency or approve change |
| Agent ran out of tokens | Stopped mid-card | Read `tail -n 25 _workbench/handoff.md` and resume |


## Telegram control
- Configure `telegram_bot_token` and `telegram_chat_id` via `algodesk telegram setup`, then verify `algodesk doctor --only control.telegram` (effective state is enabled when `control.enabled=true`, both secrets exist, and mode is `paper` or `live`).
- Supported commands: `/status`, `/positions`, `/report`, `/pause [strategy]`, `/resume [strategy]` (follow with `/confirm` within `control.confirm_seconds`), `/killswitch on`, `/param show <prefix>`, `/param set <name> <value>` (tighten only).
- Turn off remote control: `algodesk param set control.enabled false --reason "disable telegram control"`.
- Loosening parameters and clearing the kill-switch are CLI-only (`algodesk param set`, `algodesk killswitch off`).
- `session report` and `SUMMARY.md` display `Feed Delay <EX> (p95)` per exchange (NSE and MCX) when recorded.

## Reading the Risk block
- `session report` prints an aggregated `Risk:` block (at most 10 rule lines plus `see journal for full events`): each row shows `[action] rule: events=N, instruments=K, total=Xs, max=Ys, first=..., last=...`.
- Full per-event `guard.state` transitions remain in the session journal (`events.jsonl` / SQLite) for drill-down.
- `Verdict: STOPPED` with `Stop Reason: kill switch (operator)` indicates a manual `/killswitch on` or CLI `killswitch on` stop (no Fail Reason). A risk-rule kill (`drawdown_halt`, `daily_loss`) reports `Verdict: FAIL` and names the rule and values.
- `Timer Latency (p95)` in `session report` is labelled `(scheduled-exit gap, not platform latency)` and is omitted from the Telegram daily summary.

## Zerodha checklist
- **Login & token**:
  - Set `zerodha_api_key` and `zerodha_api_secret` via `algodesk secrets set`; never whitelist a non-live home IP in the Kite developer console.
  - Ephemeral check (`zerodha.token_storage=none` default): `algodesk login zerodha --check-only` (add `--revoke` to invalidate).
  - Daily token (`zerodha.token_storage=day`, valid until `06:00 IST`): `algodesk login zerodha` (`--manual` to paste redirect URL/`request_token`, `--force` to re-login).
  - Diagnostics: `algodesk login status`, `algodesk doctor --only zerodha.redirect`, `algodesk doctor --only zerodha.token`.
- **Probe & instrument map**:
  - Read-only account probe: `uv run algodesk zerodha probe` (writes sanitized shapes to `results/probe_<timestamp>.json`; HTTP 403 instructs `algodesk login zerodha --force`).
  - Fetch dump & propose missing derivatives: `uv run algodesk instruments zerodha-map --fetch` (loads stored master without aborting, writes non-conflicting proposals + `# TICK_DIFF:`/`# LOT_DIFF:`/`# AMBIGUOUS:`/`# MISSING:` comments to `config/instruments/zerodha_map.proposed.toml`, prints summary counts `verified`, `proposed`, `tick differences`, `lot differences`, `ambiguous`, `missing`, exits 0 with warning on tick-only diffs; never overwrites `config/instruments/zerodha_map.toml`).
  - Check mapping coverage & tick policy: `uv run algodesk instruments zerodha-map --check` (prints coverage counts, tick-size policy `Upstox master stored in rupees (paise/100); Zerodha map validated on load.`, and known tick differences from the last fetch).
- **Shadow mode**:
  - Run paper with Zerodha translation: `uv run algodesk run demo_shadow` (uses `sim` venue; never loads `venues/zerodha`).
  - Inspect shadow report: `uv run algodesk shadow report <run>` or `uv run algodesk session report <run>`.
- **Reconciliation & flatten**:
  - Inspect status: `algodesk recon status` (`scope`, `ignored_other_orders`, `ignored_other_pos`, `baseline`; `not applicable` in paper/sim).
  - Acknowledge foreign order on a universe instrument: `algodesk recon ack <order_id> --reason "placed manually"`.
  - Emergency reducing-only flatten (works under active kill-switch, INV-12): `algodesk flatten [--strategy S] [--instrument X] --reason "..."` (or Telegram `/flatten [instrument]` + `/confirm`). HTTP 428 requires CDSL TPIN authorisation before retrying.
- **Kill-switch pre-start**: Status line shows `killswitch=CLEAR` or `killswitch=TRIPPED`; `doctor`, `run --prepare`, and `run` flag an ACTIVE kill-switch (`--allow-killed` overrides; `--observe` is exempt).

## Runner: daily commands
On `SERVER`, set `export ALGODESK_PROFILE=runner` in `~/.bashrc` (printed by `algodesk runner init` on Linux) so every command uses the `runner` profile without passing `--profile runner`; explicit `--profile` still overrides.
- **First setup**:
  - `MAC`: `git add -A && git commit -m "M7-1b: fixtures, runner profile selection, tick policy" && git push`
  - `SERVER`: `cd ~/algodesk-next && git pull && uv sync`
  - `SERVER`: `uv run algodesk runner init` (prints `export ALGODESK_PROFILE=runner` for `~/.bashrc`; never edits files outside the project)
  - `SERVER`: `uv run algodesk plugins test --all --run demo_shadow > ~/pt.log 2>&1; tail -12 ~/pt.log`
  - `SERVER`: `uv run algodesk secrets set telegram_bot_token` (repeat for `telegram_chat_id`, `upstox_analytics_token`; never set Zerodha or Upstox order/OAuth secrets on the server)
  - `SERVER`: `uv run algodesk secrets list` and `ls -la .algodesk` (verify `700` dir, `600` `secrets.toml`)
- **Daily checks & observe session**:
  - `SERVER`: `uv run algodesk doctor > ~/doc_server.log 2>&1; tail -30 ~/doc_server.log`
  - `SERVER`: `uv run algodesk run demo_shadow --prepare > ~/prep.log 2>&1; tail -8 ~/prep.log`
  - `SERVER`: `uv run algodesk run demo_shadow --observe` (stop cleanly with `kill -TERM <pid>`, verify `Verdict: STOPPED` and `terminated (SIGTERM)`)
  - `MAC`: `uv run algodesk backtest run rotation_1d_bt --dry-run > _workbench/rot.log 2>&1; tail -8 _workbench/rot.log`
  - `MAC`: `uv run algodesk run demo_paper_fast` (regression check: replay equal `True`, no duplicate BUY, `killswitch status` CLEARED, `risk status` CLEAR)

## Runner: doctor, secrets store, finding contracts
- `SERVER`: `uv run algodesk doctor > ~/doc_server.log 2>&1; tail -12 ~/doc_server.log` (expect 0 critical; `.algodesk/secrets.toml` skipped only when mode `600`, owner-only, non-symlink, and gitignored)
- `SERVER`: `uv run algodesk doctor --only secrets.scan --verbose > ~/scan.log 2>&1; tail -6 ~/scan.log` (verifies `secrets store: skipped (owner-only, N names)` without printing values)
- `MAC`: `uv run algodesk instruments find GOLD --exchange MCX --kind fut --limit 10 > _workbench/find.log 2>&1; tail -15 _workbench/find.log` (read-only lookup of canonical `[universe] symbols` ids from the latest stored master)
- `MAC` / `SERVER`: `uv run algodesk run <run> --prepare` refuses expired contracts (`universe.expiry` critical, prints exact `algodesk instruments find` command); contracts expiring within `instruments.expiry_warn_days` (default 3) warn and still start.

## Runner: how remote commands run
Non-interactive `ssh` shells do not load `~/.bashrc`, so `uv` under `~/.local/bin` is not on `PATH`. All remote `algodesk` commands run via `scripts/runner_exec.sh` (which sources `scripts/env.sh` quietly, defaults `ALGODESK_PROFILE=runner` if unset, and locates `$HOME/.local/bin/uv` or `uv` on `PATH`).
- `SERVER`: `bash scripts/runner_exec.sh --selftest` (verifies `uv` and `ALGODESK_PROFILE` without running `algodesk`)
- `SERVER`: `bash scripts/runner_exec.sh <args>` (runs any `algodesk` command on the server without any interactive shell setup, e.g. `bash scripts/runner_exec.sh runner backup-db`)
- `MAC`: `uv run algodesk runner pull --check` (runs 6 ordered SSH preflight checks: reachability, remote dir, wrapper present, wrapper `--selftest`, `rsync`, and `runner manifest`; prints exact fix per failure)

## Runner: pull, merge, backups, probe
- `SERVER`: `bash scripts/runner_exec.sh runner backup-db > ~/bk.log 2>&1; tail -8 ~/bk.log` (online SQLite backup of journal, data manifest, and results index DBs into `data/backup/<IST date>/` with `PRAGMA integrity_check` and SHA-256 sidecars; safe mid-run)
- `SERVER`: `bash scripts/runner_exec.sh runner manifest [--since YYYY-MM-DD] [--json] > ~/mf.log 2>&1; tail -8 ~/mf.log` (lists only allow-listed `results/<run_id>/**`, `data/ticks/**`, `data/backup/**`)
- `MAC`: `uv run algodesk runner pull [--since YYYY-MM-DD] [--what ticks,results,backup] [--dry-run] [--check]` (runs preflight first, fetches via `ssh`/`rsync --partial` into `data/runner_inbox/<host>/`, verifies SHA-256 with one retry, journals the pull event)
- `MAC`: `uv run algodesk runner merge [--dry-run]` (merges inbox ticks into `data/ticks` by `(session_id, seq)` idempotently, copies absent `results/<run_id>` into `results/` and `results_index.db`, leaves backups in inbox)
- `MAC`: `uv run algodesk replay --session <server run id> --run demo_shadow` and `uv run algodesk results compare <server run id> <replay run id>` (expect `equal: True`)
- `SERVER` / `MAC`: `bash scripts/runner_exec.sh runner probe [--samples 10] [--overhead] [--session RUN] [--json PATH]` (unauthenticated HTTPS GET timings, memory/RSS, SNTP offset, optional `--overhead` offline `SessionRunner` benchmark, optional session feed delay; no IP/hostname/tokens)
- `MAC`: `uv run algodesk runner probe --compare _workbench/probe_mac.json <server_probe.json>` (side-by-side ratios; `n/a` for `null`; read timings only, not order timings)

## Runner: unattended day
- **Install & enable (SERVER)**:
  - `SERVER`: `bash scripts/runner_exec.sh secrets set healthchecks_ping_url` (paste the Healthchecks ping URL at the prompt only; never commit or paste into logs)
  - `SERVER`: `bash scripts/runner_exec.sh runner morning --dry-run > ~/morning.log 2>&1; tail -15 ~/morning.log`
  - `SERVER`: `bash scripts/runner_exec.sh runner heartbeat --dry-run > ~/hb.log 2>&1; tail -8 ~/hb.log`
  - `SERVER`: `sudo cp /home/ubuntu/algodesk-next/deploy/runner/algodesk-*.service /home/ubuntu/algodesk-next/deploy/runner/algodesk-*.timer /etc/systemd/system/`
  - `SERVER`: `sudo systemctl daemon-reload`
  - `SERVER`: `sudo systemctl enable --now algodesk-heartbeat.timer`
  - `SERVER`: `sudo systemctl enable --now algodesk-runner.timer` (enable after verifying manual session)
- **Inspect & stop / rollback (SERVER)**:
  - `SERVER`: `bash scripts/runner_exec.sh runner status > ~/status.log 2>&1; tail -20 ~/status.log`
  - `SERVER`: `sudo systemctl stop algodesk-runner.service algodesk-heartbeat.service`
  - `SERVER`: `sudo systemctl disable --now algodesk-runner.timer algodesk-heartbeat.timer`
  - `SERVER`: `sudo rm -f /etc/systemd/system/algodesk-runner.service /etc/systemd/system/algodesk-runner.timer /etc/systemd/system/algodesk-heartbeat.service /etc/systemd/system/algodesk-heartbeat.timer && sudo systemctl daemon-reload`
- **What each alert means**:
  - `Runner waiting for login` (at `09:10` IST) / `Runner login reminder` (every `15m`): data-source token is missing or expired; update token on `SERVER` via `secrets set` before `15:00` IST.
  - `Runner latest start missed` (after `15:00` IST): token remained invalid past `runner.latest_start`; no session was started today.
  - `Runner crash-loop guard`: `runner.max_restarts_per_day` (`3`) was reached or `data/state/runner_restarts.json` is corrupt; inspect logs before clearing `data/state/runner_restarts.json`.
  - Healthchecks `/fail` (`stale stats`, `no run yet`, `no stats`): during an active session window (after `300s` open grace), `tick.stats`/`proc.stats` is older than `180s` or missing; check `runner status` and session logs on `SERVER`.
  - Healthchecks `Down` (missed ping): `algodesk-heartbeat.timer` stopped, host is offline, or `network-online` failed.

## Runner: Zerodha daily login from the phone
- **One-time Mac SSH keepalive (`MAC`)**:
  - `MAC`: `printf 'Host runner\n    ServerAliveInterval 30\n    ServerAliveCountMax 10\n' >> ~/.ssh/config` (keeps SSH sessions alive during waits; a second `Host runner` block is valid).
- **After every `git pull` on SERVER**:
  - `SERVER`: `cd ~/algodesk-next && source scripts/env.sh && git pull && uv sync`
  - `SERVER`: `bash scripts/runner_exec.sh plugins test --all --run demo_shadow > ~/pt.log 2>&1; tail -12 ~/pt.log` (after every git pull run `plugins test --all` so plugin conformance records stay current)
- **One-time live store & `tmux` setup (SERVER)**:
  - `SERVER`: `sudo apt -y install tmux`
  - `SERVER`: `bash scripts/runner_exec.sh secrets set --store live zerodha_api_key` (typed at the prompt only)
  - `SERVER`: `bash scripts/runner_exec.sh secrets set --store live zerodha_api_secret` (typed at the prompt only)
  - `SERVER`: `bash scripts/runner_exec.sh doctor > ~/doc_live.log 2>&1; tail -14 ~/doc_live.log` (expect 0 critical; `runner.live_secrets` reports present, mode 600)
  - `SERVER`: `bash scripts/runner_exec.sh run demo_shadow --prepare > ~/prep_live.log 2>&1; tail -6 ~/prep_live.log` (paper/shadow still passes with live store populated)
- **Daily login / drill (MAC + SERVER + PHONE)**:
  - `MAC`: `uv run algodesk telegram test` (verify normal alerts arrive on the phone)
  - `SERVER`: `bash scripts/runner_exec.sh login status` (must show `Zerodha: keys: stored in live store`)
  - `SERVER`: `bash scripts/runner_exec.sh param set zerodha.token_storage day --reason "daily login"` (default is `none`; enable `day` only when storing today's token)
  - `SERVER`: Run the wait inside `tmux` so an SSH drop does not interrupt it:
    `tmux new -s login` then inside it: `cd ~/algodesk-next && source scripts/env.sh && bash scripts/runner_exec.sh runner login zerodha --timeout-minutes 10` (detach with `Ctrl-b` then `d`; reattach with `tmux attach -t login`). Prints `login: waiting, ... left` every `runner.login_status_seconds` (`30s`).
  - `PHONE`: Open the Kite login link sent by the Telegram bot (must load Kite's login page with the real `api_key`), complete 2FA (the `127.0.0.1` redirect page will not load), copy the full address from the browser bar, and send `/login zerodha <address>` to the bot. To restart, send `/login zerodha` again; to abort, send `/login cancel`; to check expiry, send `/login status`.
  - `PHONE` (cleanup): Delete the Telegram chat messages containing the login link, redirect URL, or `request_token` afterwards (long-press message -> Delete -> Also delete for bot/chat).
  - `SERVER`: `bash scripts/runner_exec.sh login status` (must show valid until `06:00 IST`) and `bash scripts/runner_exec.sh zerodha probe > ~/zprobe.log 2>&1; tail -8 ~/zprobe.log` (read-only GETs)
- **Switch back / revoke (SERVER)**:
  - `SERVER`: `bash scripts/runner_exec.sh param set zerodha.token_storage none --reason "drill finished"`
  - `SERVER`: `bash scripts/runner_exec.sh login zerodha --check-only --revoke`
- **What each error message means**:
  - `Plugin conformance missing or stale for: ...`: plugin code changed after `git pull`; run `bash scripts/runner_exec.sh plugins test --all --run <run>`.
  - `Failed to send Zerodha login message via Telegram` (exits 1 immediately): check `telegram_bot_token` / `telegram_chat_id` and run `algodesk telegram test`.
  - `Zerodha rejected the login (...) Start again with /login zerodha`: wrong or already-used `request_token` (tokens are single-use); send `/login zerodha` for a fresh link.
  - `No active login attempt. Send /login zerodha to start.`: sent a redirect URL/token after the attempt already ended or before starting one.
  - `login: not applicable in paper mode (live only)`: `/login` was sent to a non-live session's Telegram control bot; `/login` is only active in live mode or via `runner login zerodha`.
  - **Session-scoped health guards (ADR-126)**: `stale_receive`, `stale_exchange`, and `feed_delay_p95` evaluate only while the instrument's exchange session is `RUNNING` and after `risk.monitor.session_grace_seconds` (`60 s`), clearing automatically at session close.
  - `No request_token found in that text. Start again with /login zerodha`: pasted text had no `request_token`; start again with `/login zerodha`.
  - `login cancelled` (exit `130` on `Ctrl-C`, `0` on `SIGTERM`) / `login cancelled (terminal closed)` (exit `0` on `SIGHUP`): Telegram update offset was confirmed so the next poller will not replay old `/login` messages.
  - `Order-capable secret '...' is restricted to live mode`: a non-allow-listed command (e.g. `run`, `replay`, `backtest`) tried to read `secrets_live.toml`; this is blocked by design.
  - `zerodha.token_storage is 'none'`: run `bash scripts/runner_exec.sh param set zerodha.token_storage day --reason "..."` before storing a daily token.

## Market sessions and calendars per run file
- Every instrument in `[universe]` is mapped from its structured `InstrumentId` segment (`EQ`, `IDX`, `FUT`, `OPT`, `COM`, `CDS`) to its exchange calendar segment (`eq`, `fno`, `cds`, `com`) and `config/params/markets.toml` keys (`market.<exchange>.<segment>.*`) via `src/algodesk/engine/market_mapping.py` (ADR-127).
- Each run file in `config/runs/*.toml` must declare a `[[calendars]]` block for every exchange present in its `[universe]` (for example `demo_mcx_observe.toml` declares `[[calendars]] plugin = "exchange" exchange = "mcx"` for `MCX:FUT:GOLD:2027-02-05` and `MCX:FUT:GOLDM:2027-01-05`, covering both `09:00–17:00` morning and `17:00–23:30` evening IST sessions).
- In `paper`, `shadow`, `observe`, and `live` modes, `universe.sessions` fails closed before start (`run`, `run --prepare`, `runner morning`) if any universe instrument has no session mapping, missing `[[calendars]]`, or missing `market.<exchange>.<segment>.*` keys.
- If a no-session tick ever arrives during a run, `feed.no_session` is journaled once per instrument, `no_session_instruments` is recorded in `metrics.json`, and `session report` prints a `No session:` line.

## Strategy lifecycle and campaign plans (M8-1)
- **Inspect state and missing evidence**:
  - `uv run algodesk strategy status [NAME]` — shows stored state, effective state (`needs re-promotion` if plugin `code_hash` changed), and `(machinery_only)` marker.
  - `uv run algodesk strategy evidence NAME [--run RUN_ID] [--plan FILE]` — lists present and missing evidence per transition.
- **Promote, demote, retire**:
  - `uv run algodesk strategy promote NAME --to backtested --run RUN_ID --note "..." [--ack-low-trades "..."] [--accept-fee-fallback]`
  - `uv run algodesk strategy promote NAME --to paper --plan config/campaigns/<name>.toml --note "..."`
  - `uv run algodesk strategy promote NAME --to live_candidate --note "..." --override "<reason>"` (requires typing `OVERRIDE NAME`, journals `lifecycle.override`, sends best-effort Telegram notice; without `--override`, refuses until M8-4). Promotion to `live` is always refused (`M9 gates, PRD 8.5`).
  - `uv run algodesk strategy demote NAME --reason "..."` / `uv run algodesk strategy retire NAME --reason "..."`
- **Campaign plan validation**:
  - `uv run algodesk campaign plan check config/campaigns/rotation_nifty50_c1.toml` — validates the strict TOML schema, prints the canonical sha256 hash, and warns if the target run file does not exist yet.
- **Machinery-only runs (`sma_cross`)**:
  - `sma_cross` is listed in `lifecycle.machinery_only` and cannot be promoted. Paper/shadow runs using it set `machinery_test = true` under `[[strategies]]` and print `machinery test, no lifecycle claim` in `run --prepare`, `run --dry-run`, `SUMMARY.md`, and `session.md`.

## Campaign state snapshots, corporate-action holds, and replay of halts (M8-2)
- **Campaign state commands**:
  - `uv run algodesk campaign state show <name>` — inspect the latest daily snapshot under `data/campaigns/<name>/state/<IST date>.json` (hash, previous hash, cash, positions, active risk blocks).
  - `uv run algodesk campaign state verify <name> [--plan FILE]` — verify the full SHA-256 hash chain across all daily snapshots and optional plan hash.
  - On any missing, corrupt, or mismatched snapshot at session start, `SessionRunner` refuses to start with a 3-line error, Telegram alert, and `state.mismatch` journal event. First day starts from `allocated_capital`.
  - Each session stores a copy of its restored `state_in.json` in `results/<run_id>/`; `algodesk replay --session <run_id>` restores it first.
- **Corporate-action hold-block**:
  - At start, held instruments with `confirmed`, `unverified`, `conflict`, or `manual_required` actions on that IST day's `ex_date` receive an instrument-scoped manual `corp_action.hold_block`, alert, and `corp_action.hold_block` journal event.
  - Acknowledge and clear: `uv run algodesk campaign ack-action <INSTRUMENT> --reason "..."`.
- **Replay of halts and guard blocks**:
  - Recordings with `seq` on `feed.disconnected`, `feed.connected`, `feed.gap`, `system.suspended`, and `guard.state` replay those transitions at the exact recorded `seq` with wall-clock guard evaluation switched off.
  - Legacy recordings without `seq` on halt/guard events (including sessions recorded before M8-2) keep legacy replay behaviour.

## Campaign morning flow and deferred days (`campaign_rotation`, M8-3)
- **Campaign morning flow (`runner morning --run campaign_rotation`)**:
  - Only runs for configs with a `[campaign]` section (other runs skip these steps).
  - After readiness passes: on rebalance days (day 1, `sessions_seen % rebalance_every == 0`, or when a deferred rebalance/buy is pending), runs `1d` `data accumulate` for the strategy's screen group (`nifty50`), retrying on the readiness poll schedule until `runner.latest_start`.
  - For held instruments from the latest campaign snapshot, refreshes corporate actions via `nse_actions` (no OAuth needed). If a held instrument's actions are missing or older than `data.actions_ttl_hours`, the M8-2 `corp_action.hold_block` applies at session start with reason `"actions unknown"` (exits remain allowed).
  - At start, `SessionRunner` freezes the universe to `holdings | top_n` (only 5 targets + current holdings).
- **What to do when a day is deferred or skipped**:
  - **Late start (`> campaign.latest_rebalance_start`, Proposed `10:30` IST)**: the whole rebalance defers one day (`rebalance_deferred = true` in `metrics.json` and strategy state); no action needed — the next morning's `runner morning` will accumulate `1d` bars and run the rebalance at `09:16` IST.
  - **Unplaced replacement buys (`> rotation.latest_buy_time`, Proposed `10:30` IST)**: remaining buys defer to the next morning (`buys_deferred = true`); verify sell fills in `trades.csv` and let the next session place them at `09:16` IST.
  - **Stale screen / missing daily bar (`rebalance_skipped`)**: run `uv run algodesk data accumulate --group nifty50 --source upstox --timeframe 1d` (and `uv run algodesk campaign ack-action <INSTRUMENT> --reason "..."` if an entry hold-block was added) before the next session.

## Runner reboot resume and restart notice (M7-8)
- **Reboot behaviour (`algodesk-runner.timer`)**:
  - `algodesk-runner.timer` triggers at `08:30 IST` (`03:00 UTC`) on weekdays **and** 3 minutes after boot (`OnBootSec=3min`, `Persistent=true`).
  - `runner morning` is idempotent:
    - Market closed → exits `0` (`market_closed`).
    - Today's run already running → exits `0` (`already_running`, `"session already running today"`).
    - Today's run completed normally at or after session close → exits `0` (`already_completed`, `"session already completed today"`).
    - Today's run crashed or stopped early (SIGTERM, SIGKILL, reboot, or ended before close) and current time ≤ `runner.latest_start` → resumes a late session (subject to `runner.max_restarts_per_day`).
    - Today's run crashed or stopped early and current time > `runner.latest_start` → sends one critical alert and exits `0` (`latest_start_missed`).
- **Restart notice (Telegram)**:
  - Whenever `runner morning` starts a session after a prior crashed or stopped-early run on the same IST date, it sends one best-effort Telegram notice (`"Runner restarted"`) with restart count `n/max`, prior run id, end time (IST), and status/stop reason.
  - Notification failure never blocks session startup.
- **After pulling M7-8 on SERVER** (after the day's session ends):
  - Copy updated unit files: `sudo cp deploy/runner/algodesk-*.service deploy/runner/algodesk-*.timer /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl restart algodesk-runner.timer`
  - Re-verify plugin conformance after the NSE Muhurat 2026 calendar update: `bash scripts/runner_exec.sh plugins test --all --run demo_shadow`





## Campaign commands and weekly routine (M8-4)
- **Start a campaign (SERVER, after backtest evidence and `strategy promote --to paper`)**:
  - Preflight dry run (writes nothing): `uv run algodesk campaign start config/campaigns/rotation_nifty50_c1.toml --dry-run`
  - Real start: `uv run algodesk campaign start config/campaigns/rotation_nifty50_c1.toml`
  - Preflight verifies plan validity, strategy lifecycle is current `paper`, run file carries matching `[campaign].name`, state directory is empty, calendar lookahead (`campaign.calendar_lookahead_sessions`, warns if short), and cached daily bars for every member of the screen group using the same series resolution and cache-only reader as the screen adapter (up to the last completed session and >= screen warm-up count; failures list up to 5 symbols with series, bars found, last bar date, and the one fix command). Plan file is immutable afterwards (plan hash verified on every start/report).
- **Daily status / pause / resume**:
  - `uv run algodesk campaign status [NAME]`
  - `uv run algodesk campaign pause NAME --reason "<why>"`
  - `uv run algodesk campaign resume NAME --note "<resolution>"`
  - Calendar edge (lists end before next session) pauses the campaign automatically with an alert; load updated lists and run `campaign resume --note "..."`.
  - A `block_entries` trip, kill, or hard-limit breach sets `review_required` until resumed with `--note`. A corp-action hold-block flags the day without pausing.
- **Weekly & final routine (MAC)**:
  - Pull & merge allow-listed results, ticks, backups, and `data/campaigns/<name>/{campaign.json,days/**}`: `uv run algodesk runner pull && uv run algodesk runner merge`
  - Weekly report: `uv run algodesk campaign report rotation_nifty50_c1 --week YYYY-Www [--replay]`
  - Final report: `uv run algodesk campaign report rotation_nifty50_c1 --final [--replay]`
  - With `--replay`, each pulled session in the window is replayed in-process (restoring `state_in.json`, progress to `stderr` every `cli.progress_every` sessions) and compared against its paper run; `days.csv` (`replay_checked`, `replay_equal`, `replay_diff`) and `criteria.json` record outcomes, and un-replayable sessions (missing ticks or `state_in.json`) are marked not checked.
  - Outputs under `results/campaign_<name>_<period>/`: `SUMMARY.md` (<=150 words, mandatory caveats), `criteria.json`, `days.csv`, `drift.csv`, `manifest.json`.
- **Promote to `live_candidate`**:
  - `uv run algodesk strategy promote screen_rotation --to live_candidate --campaign rotation_nifty50_c1 --note "<reason>"`
  - Requires matching `--final` report plan hash and all passing criteria (or `--accept-campaign-failures "<reason>"`). Never implies live permission (M9 gates).

## Corporate actions on the server (M8-8)
- **Why:** Some server IPs receive HTTP redirects or non-JSON blocks from NSE. A failed morning refresh never blocks `runner morning` or the session: failures are caught per instrument, reported in one Telegram alert per morning, and journaled under data.actions (`phase="runner_morning"`, `status="refresh_failed"`).
- **Weekly Mac refresh and rsync to server** (outside live sessions):
  1. On **Mac**, refresh actions for the campaign universe (or specific symbols):
     ```bash
     source scripts/env.sh && uv run algodesk data actions refresh @nifty50 --source nse
     ```
  2. Verify freshness locally:
     ```bash
     source scripts/env.sh && uv run algodesk data actions check @nifty50
     ```
  3. Sync `data/actions/` to the server (replace `<user>@<server>` and `<repo>` with your runner target):
     ```bash
     rsync -avz --delete data/actions/ <user>@<server>:<repo>/data/actions/
     ```
- **Check freshness on the server**:
  ```bash
  bash scripts/runner_exec.sh data actions check @nifty50
  ```
  Actions are considered stale when missing or older than `data.actions_ttl_hours` (default `24` hours).
- **What the hold-block means**:
  - When a held instrument's actions are missing or stale at session start, `SessionRunner` applies the M8-2 `corp_action.hold_block` with reason `"actions unknown"`.
  - New **entries** on that held instrument are blocked; **exits** remain allowed; **non-held** instruments are unaffected.
  - Refresh/rsync actions before the next session to clear stale-action blocks.

## SEPA rotation research: the commands in order (M8-10, ADR-139)
- **Plan:** `config/research/sepa_plan.toml` (SHA-256 frozen; warm-up 274 sessions before `2024-01-02`, earliest bar `2022-11-24`).
- **Caveats:** static `nifty500` list (survivorship), split-adjusted prices, dividends not credited, trial counts for `sepa_rot_is`/`sepa_rot_oos`, few dozen round trips prove nothing about future returns.
- **Commands on Mac:**
  1. Baseline: `bash scripts/check.sh > _workbench/check_own.log 2>&1; tail -2 _workbench/check_own.log`
  2. Readiness (all six): `for r in 5 10 21; do for n in 5 10; do uv run algodesk backtest check sepa_is_r${r}_n${n} > _workbench/chk_${r}_${n}.log 2>&1; tail -4 _workbench/chk_${r}_${n}.log; done; done`
  3. Phase 1 probe (262 total 500-symbol evals across all six): `uv run algodesk backtest run sepa_is_r5_n5 > _workbench/p1.log 2>&1; tail -6 _workbench/p1.log`, then run the other five the same way if timing is acceptable.
  4. Results: `uv run algodesk results list --type backtest --study sepa_rot_is --limit 10 > _workbench/rl.log 2>&1; tail -12 _workbench/rl.log` and `uv run algodesk results show <run_id>`.
  5. Select (>=20 IS round trips, highest IS Sharpe, ties to fewer trades) into the sepa_rot_choice TOML under `config/research/`.
  6. Fill `config/runs/sepa_oos_template.toml` from that choice file and run Phase 2 **once** (`study = "sepa_rot_oos"`, `oos_from = "2025-07-01"`); disclose any re-run.

## Runner morning for screen-universe runs (M8-11, M8-13, M8-14, ADR-140, ADR-143, ADR-144)
Open/closed uses `[[calendars]]` only (weekends/holidays exit `0`, `market closed today`). For `[campaign]` or `[universe] screen` runs, `1d` accumulate runs first and checks every group member has a bar for the last completed session (`DataServiceScreenAdapter`, cache-only, matching `start_ts` in IST since Upstox daily bars are half-open `[D 00:00 IST, (D+1) 00:00 IST)`). Stale bars with no holdings retry every `runner.ready_poll_seconds` until `runner.latest_start` (alert on first miss, reminders every `runner.login_reminder_minutes`, no restart counted; journals `data.accumulate` `bars_fresh` once). With holdings, waiting stops at `runner.login_wait_until` (skip-rebalance start). Fresh bars + empty screen + no holdings alerts once, journals `universe.frozen`, exits `0`. `runner status` ignores maintenance/`morning_*`/`universe_empty` records. Any runtime screen failure, `FAIL` verdict, stale date, or missing daily bar journals a screen-failed event (with first 5 skips), logs one error line, alerts once, and raises. `replay --session` skips lifecycle checks (ADR-128), uses recorded `universe.frozen` instruments from `events.jsonl`, and resolves `09:16` `ctx.screen` from the replay clock's prior trading day. Check: `bash scripts/runner_exec.sh runner morning --dry-run > ~/morning.log 2>&1; tail -12 ~/morning.log`.
