# Zerodha Live Venue (`venues/zerodha`)

## Summary

Live-only, order-capable `ExecutionVenue` plugin for Zerodha Kite Connect v3 (`order_capable = true`, `modes_allowed = ["live"]`). Uses `translators/zerodha` (injected via `PluginContext.translator`) to build requests and parse replies, enforces self-imposed rate and daily limits, polls `GET /orders` adaptively while orders are open (`GET /trades` only on filled quantity change), resolves unknown `place` outcomes by tag, and locks entries on 403 `TokenException`.

## Verified Facts (2026-12-09)

Sources: Kite Connect v3 docs (`user`, `orders`, `gtt`, `exceptions`, `portfolio`) saved on **2026-12-09**.

- **Auth & Session**: Login URL `https://kite.zerodha.com/connect/login?v=3&api_key=...&redirect_params=...`; exchange `request_token` at `POST /session/token` with `checksum = SHA-256(api_key + request_token + api_secret)`. `access_token` expires at **06:00 IST** next day.
- **Orders & Stage 2 Varieties**: `POST /orders/{variety}`, `PUT /orders/{variety}/{order_id}`, `DELETE /orders/{variety}/{order_id}` (`regular`, `iceberg`, `co`, `amo`, `auction`; `TTL` validity; `zerodha.autoslice` default `false`; max 25 modifications/order; `co` modify only `price`/`trigger_price`; `auction` modify raises `NotSupported`).
- **GTT & Bracket**: `gtt_orders = false` (translator-only in M6-5; venue raises `NotSupported`); `bracket_orders = false` (emulated, later).
- **Polling**: `GET /orders` (current day) and `GET /trades` (`trade_id` deduplicated fills).
- **Limits**: 10 order req/s, 400/min, 5,000/day, 10 other req/s; internal defaults sit below (`8/s`, `300/min`, `4,000/day`, `8/s`, `20` mods).

## Not Verified (2026-12-09)

- Whether a second login invalidates the first `access_token` (only happens with `--force`).
- Whether `http://127.0.0.1:5010/` loopback redirect is accepted in the Kite developer console.
- Free Personal plan WebSocket availability (polling is used; `OrderUpdateSource` interface kept for drop-in replacement).
- Whether Zerodha's 5,000/day order counter counts `iceberg` legs / `autoslice` children individually or per parent request (local counter counts per HTTP request).
- MCX IOC for algo orders (`zerodha.mcx_ioc_allowed = false`).
