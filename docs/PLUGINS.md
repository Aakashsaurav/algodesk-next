# Writing a plugin

Owner: Aakash · Version: 1.1 · Date: 26 November 2026

## Summary

A plugin is a folder `plugins/<kind>/<name>/` with a `plugin.toml` manifest, `plugin.py`, a README that starts with a Summary, and a `tests/` folder. It imports only `algodesk.api` (plus packages named in its manifest), declares every capability it supports, and fails loudly for anything else. `algodesk new plugin <kind> <name>` generates a valid skeleton; `algodesk plugins test <kind> <name>` runs its tests and base-contract checks and records a conformance pass tied to its code hash. Paper and live modes load only plugins with a current pass.

## Kinds

Plugins implement domain protocols defined in `algodesk.api.protocols` (re-exported at `algodesk.api`):

| Kind | Protocol / Interface | Purpose |
|---|---|---|
| `broker` | `AuthFlow`, `DataSource` | Broker authentication and market data ingestion |
| `venue` | `ExecutionVenue` | Order routing, paper execution, or live exchange venue |
| `fees` | `schedule() -> Schedule` | Exchange/broker fee rates and transaction tax schedules |
| `indicator` | `Indicator` | Batch (`compute`) and streaming (`update`) indicators |
| `screen` | `Screen` | Universe filtering and cross-sectional ranking (`evaluate`) |
| `strategy` | `Strategy` | Signal generation and lifecycle (`on_bar`, `on_quote`) |
| `risk_rule` | `RiskRule` | Pre-trade risk assessment (`check`) |
| `notifier` | `Notifier` | Operational messaging and alerts (`send`) |
| `calendar` | `Calendar` | Trading days, sessions, holidays, and special sessions |
| `secrets` | `SecretsProvider` | Secret resolution (`get`, `names`) |
| `translator` | `OrderTranslator` | Pure neutral-to-broker wire request, status, and error mapping |
| `transport` | Transport interface | Low-level network connections |

## Shipped Plugins

| Plugin | Kind | Capabilities | Description |
|---|---|---|---|
| `secrets/keychain` | `secrets` | `get`, `set`, `delete`, `names` | macOS Keychain provider via system `security` CLI; maintains a names-only index under `.algodesk/`. |
| `secrets/file` | `secrets` | `get`, `set`, `delete`, `names` | Owner-only TOML file provider (`.algodesk/secrets.toml`, dir `0o700`, file `0o600`), atomic writes, fail-closed permission/symlink/owner checks, `Scrubber` registration. |
| `secrets/env` | `secrets` | `get`, `names` | Environment variable provider (`ALGODESK_SECRET_<NAME>`); read-only, `set`/`delete` raise `NotSupported`. |
| `brokers/yfinance` | `broker` | `history`, `actions`, `fundamentals`, `info`, `options` | Historical equity data from Yahoo Finance with NSE/BSE mappings, raw/adjusted OHLCV, and rate limits. |
| `brokers/upstox` | `broker` | `auth`, `instruments`, `history`, `stream` | Official Upstox v2/v3 thin client for OAuth/analytics auth, daily instrument master, history, and Protobuf feed. |
| `calendars/exchange` | `calendar` | `holidays`, `sessions`, `special_sessions` | Exchange trading calendar providing market session timing, holiday schedules, and special session handling for NSE, BSE, and MCX. |
| `fees/zerodha_nse` | `fees` | `equity_delivery`, `equity_intraday`, `futures`, `commodity_futures` | Dated fee/tax schedule for Zerodha on NSE/BSE (`verified_on = 2026-11-20`) and MCX commodity futures (`com:NRML`/`com:MIS`, declared `2026-11-21`: brokerage 0.03% cap ₹20, CTT 0.01% sell, MCX txn 0.0021%, SEBI ₹10/cr, stamp 0.002% buy, 18% GST). |
| `indicators/builtin` | `indicator` | `sma`, `ema`, `rsi`, `atr`, `vwap`, `bollinger`, `macd`, `rolling_hl`, `volume_avg`, `roc` | Built-in mathematical indicators supporting batch calculation and streaming updates with golden vectors. |
| `screens/sma_trend_py` | `screen` | `default` | Reference Python screen evaluating SMA(50) > SMA(200) across daily completed bars. |
| `risk_rules/builtin` | `risk_rule` | `pre_trade`, `limits`, `capital_checks` | Pre-trade risk rule plugin evaluating 9 safety controls (cash, exposure, orders/min, daily loss) from registry. |
| `venues/sim` | `venue` | `market_orders`, `limit_orders`, `stop_orders`, `stop_market_orders`, `depth_matching`, `failure_injection` | Simulated venue (`order_capable = false`, `verified_on = 2026-10-27`): depth walking, trade-through limits, `STOP`/`STOP_MARKET` triggers (filling at open if crossed on bar open), bar-mode open-quote fills with `backtest.slippage_bps`, and seeded latency/jitter. |
| `strategies/sma_cross` | `strategy` | `signals`, `lifecycle`, `intraday_exit`, `daily_1d` | Demo dual-SMA crossover strategy (`research`, `backtest`, `paper`; `verified_on = 2026-10-27`) exercising bar processing, warmup, exit timers, stop-loss, and daily `1d` CNC execution. |
| `strategies/screen_rotation` | `strategy` | `screen_rotation`, `rebalances`, `daily_1d`, `ranking` | Long-only screen rotation strategy (`research`, `backtest`; `verified_on = 2026-11-21`): evaluates `ctx.screen()` point-in-time every `rebalance_every` sessions, executes two-step rebalance (sell departing at close, buy top `top_n` from freed cash on next bar), and logs `rebalances.csv`. |
| `notifiers/telegram` | `notifier` | `alerts`, `heartbeats`, `rate_limiting` | Asynchronous Telegram operational notifier with leaky-bucket rate limiting, circuit breaking, and retry jitter. |
| `translators/zerodha` | `translator` | `market_orders`, `limit_orders`, `stop_orders`, `stop_market_orders`, `validity_day`, `validity_ioc`, `validity_ttl`, `iceberg_orders`, `cover_orders`, `amo_orders`, `auction_orders`, `autoslice`, `product_cnc`, `product_mis`, `product_nrml` | Pure Stage 1+2 Kite Connect v3 wire-format translator (`order_capable = false`, `verified_on = 2026-12-09`): request builder, `build_gtt`/`parse_gtt` (translator-only, `LIMIT` legs), `parse_autoslice`, fail-closed order/trade parser, typed error map, and `<= 20`-char base-36 tags (`bracket_orders = false` emulated later; `gtt_orders = false` venue-side). |
| `venues/zerodha` | `venue` | `live_trading`, `reconcilable`, `market_orders`, `limit_orders`, `stop_orders`, `stop_market_orders`, `validity_day`, `validity_ioc`, `validity_ttl`, `iceberg_orders`, `cover_orders`, `amo_orders`, `auction_orders`, `autoslice`, `product_cnc`, `product_mis`, `product_nrml` | Live-only, order-capable Kite Connect v3 execution venue (`order_capable = true`, `modes_allowed = ["live"]`, `verified_on = 2026-12-09`): per-order variety routing, `RateLimiter` + daily counter, adaptive `GET /orders` polling, unknown-outcome resolver, and 403 entry lock (`gtt_orders = false`, `bracket_orders = false`). |

## Manifest (`plugin.toml`)

| Field | Meaning |
|---|---|
| `name`, `kind`, `version` | Identity; folder names must match; semantic version |
| `api_version` | Must equal the core API version |
| `entry` | `"module:Class"`; the module is a file in the plugin folder |
| `capabilities` | Table of capability name to true or false; must not be empty |
| `modes_allowed` | Subset of research, backtest, paper, live |
| `order_capable` | True only for real broker venues; then `modes_allowed` must be exactly live |
| `config_schema` | Optional file defining a pydantic `ConfigSchema`; options given without a schema are rejected |
| `limits`, `requires` | Declared facts (rate limits, static IP, packages) |
| `verified_on`, `sources` | Required whenever the manifest states external facts |

## Rules

1. Import only `algodesk.api`, the standard library, files in your own folder (relative imports) and packages listed in `requires.packages`. Never import another plugin or another core package.
2. Use `PluginBase`; call `require("capability")` before using one; undeclared use raises `NotSupported`.
3. Tunables go through the parameter registry; no numeric limits in code.
4. External facts (limits, fees, quirks) go in the manifest and README with a source and date.
5. Tests never touch the network or real secrets; mark fake secrets with `# fake-secret`.
6. Order-capable plugins are never imported outside live mode; `plugins test` checks them by manifest only.

## Workflow

1. `algodesk new plugin <kind> <name>`
2. Edit `plugin.toml`, `plugin.py`, README Summary, tests.
3. `algodesk plugins check` (discovery problems), then `algodesk plugins test <kind> <name>`.
4. `bash scripts/check.sh` before committing; editing the plugin invalidates its conformance record.
