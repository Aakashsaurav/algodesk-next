# Zerodha Translator (`translators/zerodha`)

## Summary

Pure Stage 1 + Stage 2 wire-format translator for Zerodha Kite Connect v3. Translates neutral `OrderSpec` objects (`regular`, `iceberg`, `co`, `amo`, `auction`, `TTL`, `autoslice`) and `GttSpec` (`single`, `two-leg` `LIMIT` legs) into `WireRequest` forms, parses Kite order, autoslice, trade, and GTT payloads, maps HTTP/Kite errors into typed `VenueError` exceptions, and derives deterministic alphanumeric order tags (`<= 20` chars). Holds no network code, no credentials, and is never `order_capable` (`order_capable = false`).

## Verified Facts (2026-12-09)

Sources: Kite Connect v3 documentation (`orders`, `gtt`, `user`, `exceptions`, `postbacks`, `portfolio`) saved on **2026-12-09**.

- **Stage 1 & Stage 2 Order Types / Varieties**: `MARKET`, `LIMIT`, `SL` (`STOP`), `SL-M` (`STOP_MARKET`); varieties `regular`, `amo`, `co`, `iceberg` (`iceberg_legs` 2..50, `iceberg_quantity = quantity / iceberg_legs`), `auction` (`auction_number`). No native `bracket` variety.
- **Products**: `CNC`, `MIS`, `NRML` (`MTF` deferred).
- **Validity**: `DAY`, `IOC`, `TTL` (`validity_ttl` in minutes).
- **Autoslice**: `autoslice` (`true`/`false`, default `false`); max 10 slices; response `data.children` may mix `{order_id}` and `{error}`.
- **GTT**: `POST /gtt/triggers` (`single` 1 trigger/order, `two-leg` 2 triggers/orders), `LIMIT` legs documented; statuses `active`, `triggered`, `disabled`, `expired`, `cancelled`, `rejected`, `deleted`.
- **Market Protection**: Sent only for `MARKET` and `SL-M` (`-1` automatic or `1..100` percent, via `zerodha.market_protection`).
- **Tag**: Optional alphanumeric string, max 20 characters (`A` + base-36 run + base-36 counter).
- **Limits**: 10 orders/sec, 400 orders/min, 5,000 orders/day, 25 modifications/order.
- **Errors**: `TokenException` (403), `AuthorisationRequired` (428), `RateLimited` (429), `NetworkException` (502/503/504), `MarginException`, `HoldingException`, `InputException`, `OrderException`, `GeneralException`.

## Not Verified (2026-12-09)

- **Derivative `tradingsymbol` format**: Not verified on those pages; derivatives require `Instrument.broker_keys["zerodha"]` and never guess.
- **MCX IOC**: Forum note (17 Oct) stated no IOC on MCX for algo orders; gated by `zerodha.mcx_ioc_allowed = false`.
- **GTT `MARKET` legs & min trigger-price difference**: Not documented in `gtt.md` (forum reports rejection); `MARKET` GTT legs raise `NotSupported`.
- **Upper bound on `validity_ttl` & `auction`/`co` product restrictions**: Not stated in `orders.md`; not guessed.
