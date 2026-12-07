# Zerodha Translator (`translators/zerodha`)

## Summary

Pure Stage 1 wire-format translator for Zerodha Kite Connect v3. Translates neutral `OrderSpec` objects into `WireRequest` forms, parses Kite order and trade payloads into `VenueEvent` and `Fill` objects, maps HTTP/Kite errors into typed `VenueError` exceptions, and derives deterministic alphanumeric order tags (`<= 20` chars). Holds no network code, no credentials, and is never `order_capable` (`order_capable = false`).

## Verified Facts (2026-12-06)

Sources: Kite Connect v3 documentation (`orders`, `user`, `exceptions`, `postbacks`, `portfolio`) read on **2026-12-06**.

- **Stage 1 Order Types**: `MARKET`, `LIMIT`, `SL` (`STOP`), `SL-M` (`STOP_MARKET`) on `regular` variety.
- **Products**: `CNC`, `MIS`, `NRML` (`MTF` and others raise `NotSupported` in Stage 1).
- **Validity**: `DAY`, `IOC` (`TTL` raises `NotSupported` in Stage 1).
- **Market Protection**: Sent only for `MARKET` and `SL-M` (`-1` automatic or `1..100` percent, via `zerodha.market_protection`).
- **Tag**: Optional alphanumeric string, max 20 characters (`A` + base-36 run + base-36 counter).
- **Limits**: 10 orders/sec, 400 orders/min, 5,000 orders/day, 25 modifications/order.
- **Errors**: `TokenException` (403), `AuthorisationRequired` (428), `RateLimited` (429), `NetworkException` (502/503/504), `MarginException`, `HoldingException`, `InputException`, `OrderException`, `GeneralException`.

## Not Verified (2026-12-06)

- **Derivative `tradingsymbol` format**: Not verified on those pages; derivatives require `Instrument.broker_keys["zerodha"]` and never guess.
- **MCX IOC**: Forum note (17 Oct) stated no IOC on MCX for algo orders; gated by `zerodha.mcx_ioc_allowed = false` (Proposed, to re-check).
- **TTL validity**: Stage 2.
- **GTT endpoints**: Page not read yet; Stage 2 (M6-5).
