"""Order update source interface and adaptive REST poller for venues/zerodha."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from algodesk.api.trading import GrossFill, OrderState, VenueEvent


@runtime_checkable
class OrderUpdateSource(Protocol):
    """Internal interface for order updates (polling today, WebSocket later)."""

    def poll_once(self) -> list[VenueEvent]:
        """Poll or drain available order and fill events."""
        ...

    def events(self) -> AsyncIterator[VenueEvent]:
        """Async iterator yielding order and fill events."""
        ...


class PollingOrderUpdateSource:
    """Adaptive REST poller using GET /orders and on-demand GET /trades.

    Polls GET /orders only while at least one local order is open.
    Calls GET /trades once per poll cycle only when an order's filled_quantity increases.
    """

    def __init__(
        self,
        *,
        transport: Any,
        translator: Any,
        tag_map: Any,
        has_open_orders: Callable[[], bool],
        poll_interval_s: Callable[[], float],
        poll_max_interval_s: Callable[[], float],
        mono_fn: Callable[[], float] | None = None,
        on_token_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._transport = transport
        self._translator = translator
        self._tag_map = tag_map
        self._has_open_orders = has_open_orders
        self._poll_interval_s = poll_interval_s
        self._poll_max_interval_s = poll_max_interval_s
        self._mono_fn = mono_fn or time.monotonic
        self._on_token_error = on_token_error

        self._last_snapshot: dict[str, tuple[str, int]] = {}
        self._seen_trade_ids: set[str] = set()
        self._current_interval: float | None = None
        self._last_poll_ts: float | None = None

    @property
    def current_interval(self) -> float:
        """Current adaptive polling interval in seconds."""
        if self._current_interval is None:
            return float(self._poll_interval_s())
        return self._current_interval

    def is_due(self) -> bool:
        """Return True if a poll is due based on the adaptive interval."""
        if not self._has_open_orders():
            return False
        if self._last_poll_ts is None:
            return True
        return (self._mono_fn() - self._last_poll_ts) >= self.current_interval

    def reset_interval(self) -> None:
        """Snap adaptive interval back to poll_interval_s."""
        self._current_interval = float(self._poll_interval_s())

    def poll_once(self, *, force: bool = False) -> list[VenueEvent]:
        """Poll GET /orders if open orders exist (and due, unless force=True)."""
        if not self._has_open_orders():
            return []
        if not force and not self.is_due():
            return []

        base_interval = float(self._poll_interval_s())
        max_interval = float(self._poll_max_interval_s())
        if self._current_interval is None:
            self._current_interval = base_interval

        self._last_poll_ts = self._mono_fn()

        try:
            orders_raw = self._transport.request("GET", "/orders", is_order=False, is_read=True)
        except Exception as exc:
            if type(exc).__name__ == "TokenError" and self._on_token_error is not None:
                self._on_token_error(exc)
            raise

        if not isinstance(orders_raw, list):
            orders_raw = []

        events: list[VenueEvent] = []
        changed = False
        filled_changed_order_ids: set[str] = set()
        order_states_by_id: dict[str, OrderState | None] = {}
        order_client_refs: dict[str, str] = {}

        for raw in orders_raw:
            if not isinstance(raw, Mapping):
                continue
            order_id = str(raw.get("order_id") or "")
            if not order_id:
                continue
            status = str(raw.get("status") or "").strip().upper()
            filled_qty = int(raw.get("filled_quantity") or 0)
            prev = self._last_snapshot.get(order_id)
            if prev == (status, filled_qty):
                continue

            changed = True
            self._last_snapshot[order_id] = (status, filled_qty)
            parsed = self._translator.parse_order(raw, tag_map=self._tag_map)
            order_states_by_id[order_id] = parsed.state
            order_client_refs[order_id] = parsed.client_ref

            prev_filled = prev[1] if prev is not None else 0
            if filled_qty > prev_filled:
                filled_changed_order_ids.add(order_id)

            # Emit ack before first fill if order jumped straight to PARTIALLY_FILLED/FILLED
            if prev is None and parsed.state in (OrderState.PARTIALLY_FILLED, OrderState.FILLED):
                events.append(
                    VenueEvent(
                        kind="ack",
                        client_ref=parsed.client_ref,
                        ts=parsed.ts,
                        venue_ref=parsed.venue_ref,
                        state=OrderState.ACKNOWLEDGED,
                    )
                )

            # Emit non-fill order state transitions directly; fills come from GET /trades
            if parsed.state not in (OrderState.PARTIALLY_FILLED, OrderState.FILLED):
                events.append(parsed)

        if filled_changed_order_ids:
            try:
                trades_raw = self._transport.request("GET", "/trades", is_order=False, is_read=True)
            except Exception as exc:
                if type(exc).__name__ == "TokenError" and self._on_token_error is not None:
                    self._on_token_error(exc)
                raise

            if isinstance(trades_raw, list):
                for t_raw in trades_raw:
                    if not isinstance(t_raw, Mapping):
                        continue
                    trade_id = str(t_raw.get("trade_id") or "")
                    if not trade_id or trade_id in self._seen_trade_ids:
                        continue
                    t_oid = str(t_raw.get("order_id") or "")
                    if t_oid and t_oid not in filled_changed_order_ids:
                        continue
                    self._seen_trade_ids.add(trade_id)
                    fill = self._translator.parse_trade(t_raw, tag_map=self._tag_map)
                    resolved_ref = order_client_refs.get(t_oid) or fill.client_ref
                    target_state = order_states_by_id.get(t_oid)
                    kind = "fill" if target_state == OrderState.FILLED else "partial"
                    gf = GrossFill(
                        client_ref=resolved_ref,
                        qty=fill.qty,
                        price=fill.price,
                        ts=fill.ts,
                        venue_fill_id=fill.fill_id,
                    )
                    events.append(
                        VenueEvent(
                            kind=kind,
                            client_ref=resolved_ref,
                            ts=fill.ts,
                            venue_ref=t_oid or None,
                            gross_fill=gf,
                            state=target_state,
                        )
                    )

        if changed:
            self._current_interval = base_interval
        else:
            self._current_interval = min(max_interval, self._current_interval * 2.0)

        return events

    async def events(self) -> AsyncIterator[VenueEvent]:
        """Async iterator polling at the adaptive interval while open orders exist."""
        while self._has_open_orders():
            for ev in self.poll_once():
                yield ev
            await asyncio.sleep(self.current_interval)
