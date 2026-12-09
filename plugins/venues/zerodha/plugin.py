"""Zerodha Kite Connect v3 live-only, order-capable ExecutionVenue plugin."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from algodesk.api import (
    AlgoDeskError,
    ConfigError,
    Funds,
    Instrument,
    InstrumentId,
    NotSupported,
    OrderSpec,
    OrderState,
    OrderStatus,
    OrderType,
    PluginBase,
    PluginContext,
    PluginError,
    PluginManifest,
    Position,
    Product,
    Quote,
    Side,
    Validity,
    VenueAck,
    VenueEvent,
    resolve_secret_ref,
)
from algodesk.api.translator import (
    AuthorisationRequired,
    GeneralError,
    HoldingError,
    InputError,
    MarginError,
    NetworkError,
    OrderError,
    RateLimited,
    TokenError,
)

from .auth import ZerodhaAuthFlow
from .config_schema import ZerodhaVenueConfig
from .poller import PollingOrderUpdateSource
from .transport import KiteTransport, LocalLimitExceeded

_IST = ZoneInfo("Asia/Kolkata")
_TERMINAL_STATES = frozenset({OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED})


class _BiTagMap:
    """Bidirectional client_ref <-> tag mapping compatible with ZerodhaTranslator."""

    def __init__(self) -> None:
        self._ref_to_tag: dict[str, str] = {}
        self._tag_to_ref: dict[str, str] = {}

    def register(self, client_ref: str, tag: str) -> str:
        existing = self._tag_to_ref.get(tag)
        if existing is not None and existing != client_ref:
            raise ValueError(f"Duplicate tag '{tag}' already assigned to '{existing}'")
        self._ref_to_tag[client_ref] = tag
        self._tag_to_ref[tag] = client_ref
        return tag

    def to_tag(self, client_ref: str) -> str | None:
        return self._ref_to_tag.get(client_ref)

    def to_client_ref(self, tag: str) -> str | None:
        return self._tag_to_ref.get(tag)


class ZerodhaVenuePlugin(PluginBase):
    """Live-only ExecutionVenue for Zerodha Kite Connect v3."""

    def __init__(
        self,
        manifest: PluginManifest,
        config: Mapping[str, object] | None = None,
        ctx: PluginContext | None = None,
        *,
        http_transport: httpx.BaseTransport | None = None,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(manifest, config or {}, ctx)  # type: ignore[arg-type]
        self._cfg = ZerodhaVenueConfig.model_validate(dict(config) if config else {})
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._sleep_fn = sleep_fn or asyncio.sleep

        if ctx is None or getattr(ctx, "translator", None) is None:
            raise PluginError(
                what="venues/zerodha requires an injected OrderTranslator on PluginContext",
                where="venues/zerodha:__init__",
                fix="Instantiate via PluginRegistry.create('venue', 'zerodha', ...)",
            )
        self._translator: Any = ctx.translator

        self._http_transport = http_transport or getattr(ctx, "http_transport", None)
        self._auth = ZerodhaAuthFlow(
            self._cfg,
            ctx,
            http_transport=self._http_transport,
            now_fn=self._now_fn,
        )

        api_key = resolve_secret_ref(self._cfg.api_key, ctx.secrets)
        access_token = resolve_secret_ref(self._cfg.access_token, ctx.secrets)
        state_dir = (
            Path(ctx.state_dir)
            if getattr(ctx, "state_dir", None) is not None
            else Path("data/state")
        )

        self._transport = KiteTransport(
            base_url=self._cfg.base_url,
            api_key=api_key,
            access_token=access_token,
            translator=self._translator,
            ctx=ctx,
            http_transport=self._http_transport,
            state_dir=state_dir,
            now_fn=self._now_fn,
        )

        self._tag_map = _BiTagMap()
        self._order_map_path = state_dir / "zerodha_order_map.json"
        self._orders: dict[str, dict[str, Any]] = {}
        self._open_orders: set[str] = set()
        self._instruments: dict[str, Instrument] = {}
        self._pending_events: list[VenueEvent] = []
        self._alerts: list[str] = []
        self._auth_lost: bool = False
        self._load_order_map()

        self._poller = PollingOrderUpdateSource(
            transport=self._transport,
            translator=self._translator,
            tag_map=self._tag_map,
            has_open_orders=lambda: bool(self._open_orders),
            poll_interval_s=lambda: float(self._param("venue.poll_interval_s", 1.0)),
            poll_max_interval_s=lambda: float(self._param("venue.poll_max_interval_s", 5.0)),
            on_token_error=self._handle_auth_lost,
        )

        # Validate stored session on start when token_storage == "day"
        if self._auth.token_storage_mode() == "day":
            valid_local, sess = self._auth.is_stored_session_valid_locally()
            if not valid_local or sess is None:
                raise ConfigError(
                    what="Zerodha access token is missing or expired",
                    where="venues/zerodha:__init__",
                    fix="Run 'algodesk login zerodha' to authenticate",
                )
            self._auth.validate_session(sess)

    def _param(self, name: str, default: Any) -> Any:
        if self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                val = self.ctx.params.get(name)
                return val if val is not None else default
            except Exception:
                return default
        return default

    def _journal(self, kind: str, payload: Mapping[str, object]) -> None:
        if self.ctx is not None and getattr(self.ctx, "journal", None) is not None:
            try:
                self.ctx.journal.append(kind, payload)
            except Exception:
                pass

    def _emit_alert(self, message: str) -> None:
        self._alerts.append(message)
        if self.ctx is not None:
            cb = getattr(self.ctx, "on_alert", None)
            if callable(cb):
                try:
                    cb(message)
                except Exception:
                    pass

    def _handle_auth_lost(self, exc: Exception) -> None:
        if self._auth_lost:
            return
        self._auth_lost = True
        instruction = "Run 'algodesk login zerodha' to re-authenticate"
        reason = f"Zerodha session invalid or expired (403 TokenException): {exc}"
        self._journal(
            "venue.auth",
            {
                "venue": "zerodha",
                "status": "auth_lost",
                "reason": reason,
                "instruction": instruction,
            },
        )
        self._emit_alert(f"Zerodha auth lost: {reason}. {instruction}")
        if self.ctx is not None:
            cb = getattr(self.ctx, "on_auth_lost", None)
            if callable(cb):
                cb(reason, exc)

    def _today_ist(self) -> str:
        return self._now_fn().astimezone(_IST).date().isoformat()

    def _load_order_map(self) -> None:
        today = self._today_ist()
        if not self._order_map_path.exists():
            return
        try:
            data = json.loads(self._order_map_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("date") == today:
                entries = data.get("orders", {})
                if isinstance(entries, dict):
                    for ref, rec in entries.items():
                        if isinstance(rec, dict):
                            self._orders[ref] = dict(rec)
                            tag = rec.get("tag")
                            if isinstance(tag, str) and tag:
                                self._tag_map.register(ref, tag)
        except Exception:
            pass

    def _save_order_map(self) -> None:
        self._order_map_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._order_map_path.with_suffix(".tmp")
        payload = json.dumps({"date": self._today_ist(), "orders": self._orders}, sort_keys=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self._order_map_path)

    def _resolve_instrument(self, inst_id: InstrumentId) -> Instrument:
        key = str(inst_id)
        if key in self._instruments:
            return self._instruments[key]
        parts = key.split(":")
        exch = parts[0] if len(parts) >= 1 else "NSE"
        seg = parts[1] if len(parts) >= 2 else "EQ"
        sym = parts[2] if len(parts) >= 3 else key
        return Instrument(id=inst_id, exchange=exch, segment=seg, symbol=sym)

    def configure(self, instruments: Sequence[InstrumentId | Instrument]) -> None:
        """Register tradeable instruments for this session."""
        for item in instruments:
            if isinstance(item, Instrument):
                self._instruments[str(item.id)] = item
            else:
                self._instruments[str(item)] = self._resolve_instrument(item)

    async def _resolve_unknown_order(self, client_ref: str, tag: str) -> VenueAck:
        attempts = int(self._param("venue.resolve_attempts", 3))
        interval = float(self._param("venue.resolve_interval_s", 2.0))
        now = self._now_fn()

        for attempt in range(1, attempts + 1):
            try:
                orders_raw = self._transport.request("GET", "/orders", is_order=False, is_read=True)
            except TokenError as exc:
                self._handle_auth_lost(exc)
                return VenueAck(
                    client_ref=client_ref,
                    venue_ref="",
                    ts=now,
                    accepted=False,
                    reason=f"TokenError: {exc.what}",
                )
            except Exception:
                orders_raw = None

            if isinstance(orders_raw, list):
                for raw in orders_raw:
                    if isinstance(raw, Mapping) and str(raw.get("tag") or "").strip() == tag:
                        order_id = str(raw.get("order_id") or "")
                        parsed = self._translator.parse_order(raw, tag_map=self._tag_map)
                        self._orders[client_ref] = {
                            "tag": tag,
                            "order_id": order_id,
                            "variety": str(raw.get("variety") or "regular"),
                            "mod_count": 0,
                        }
                        if parsed.state not in _TERMINAL_STATES:
                            self._open_orders.add(client_ref)
                        self._save_order_map()
                        self._pending_events.append(parsed)
                        self._journal(
                            "venue.resolve",
                            {
                                "venue": "zerodha",
                                "client_ref": client_ref,
                                "tag": tag,
                                "order_id": order_id,
                                "attempt": attempt,
                                "outcome": "found",
                            },
                        )
                        return VenueAck(
                            client_ref=client_ref,
                            venue_ref=order_id,
                            ts=now,
                            accepted=True,
                        )

            if attempt < attempts:
                await self._sleep_fn(interval)

        self._journal(
            "venue.resolve",
            {
                "venue": "zerodha",
                "client_ref": client_ref,
                "tag": tag,
                "attempt": attempts,
                "outcome": "not_found",
            },
        )
        self._emit_alert(
            f"Order {client_ref} (tag={tag}) unknown outcome unresolved "
            f"after {attempts} attempts: not at broker"
        )
        return VenueAck(
            client_ref=client_ref,
            venue_ref="",
            ts=now,
            accepted=False,
            reason="not at broker",
        )

    async def place(self, spec: OrderSpec, client_ref: str) -> VenueAck:
        """Place an order on Zerodha Kite Connect v3 through the translator."""
        now = self._now_fn()
        if self._auth_lost:
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason="TokenError: Zerodha auth lost; run 'algodesk login zerodha'",
            )

        inst = self._resolve_instrument(spec.instrument)
        wire_req = self._translator.build(spec, client_ref, inst, tag_map=self._tag_map)
        tag = str(wire_req.form.get("tag") or "")
        variety = str(wire_req.form.get("variety") or "regular")

        try:
            data = self._transport.request(
                wire_req.method,
                wire_req.path,
                form=wire_req.form,
                is_order=True,
                is_read=False,
            )
        except LocalLimitExceeded as exc:
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason=exc.reason,
            )
        except TokenError as exc:
            self._handle_auth_lost(exc)
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason=f"TokenError: {exc.what}",
            )
        except NetworkError:
            return await self._resolve_unknown_order(client_ref, tag)
        except AuthorisationRequired as exc:
            msg = f"Authorisation required (HTTP 428) for {spec.instrument}: {exc.what}. {exc.fix}"
            self._journal(
                "venue.authorisation_required",
                {
                    "venue": "zerodha",
                    "client_ref": client_ref,
                    "instrument": str(spec.instrument),
                    "reason": exc.what,
                    "instruction": exc.fix,
                },
            )
            self._emit_alert(msg)
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason=f"venue_reject:authorisation: {exc.what}",
            )
        except (
            InputError,
            OrderError,
            MarginError,
            HoldingError,
            RateLimited,
            GeneralError,
        ) as exc:
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason=exc.what,
            )

        if isinstance(data, Mapping) and isinstance(data.get("children"), list):
            parsed_slice = self._translator.parse_autoslice(data, client_ref=client_ref, ts=now)
            if not parsed_slice.succeeded_ids:
                reasons = [
                    s.error_message for s in parsed_slice.slices if not s.ok and s.error_message
                ]
                return VenueAck(
                    client_ref=client_ref,
                    venue_ref="",
                    ts=now,
                    accepted=False,
                    reason="; ".join(reasons) or "All autoslice legs failed",
                )
            primary_id = parsed_slice.succeeded_ids[0]
            self._orders[client_ref] = {
                "tag": tag,
                "order_id": primary_id,
                "child_order_ids": list(parsed_slice.succeeded_ids),
                "variety": variety,
                "mod_count": 0,
            }
            self._open_orders.add(client_ref)
            for ev in parsed_slice.events:
                if ev.state == OrderState.REJECTED:
                    self._pending_events.append(ev)
            self._save_order_map()
            return VenueAck(
                client_ref=client_ref,
                venue_ref=primary_id,
                ts=now,
                accepted=True,
            )

        order_id = str(data.get("order_id") or "") if isinstance(data, Mapping) else ""
        if not order_id:
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason="Zerodha /orders response missing order_id",
            )

        self._orders[client_ref] = {
            "tag": tag,
            "order_id": order_id,
            "variety": variety,
            "mod_count": 0,
        }
        self._open_orders.add(client_ref)
        self._save_order_map()

        return VenueAck(
            client_ref=client_ref,
            venue_ref=order_id,
            ts=now,
            accepted=True,
        )

    async def modify(
        self,
        client_ref: str,
        *,
        quantity: int | None = None,
        price: Decimal | None = None,
        trigger_price: Decimal | None = None,
        order_type: OrderType | None = None,
        validity: Validity | None = None,
    ) -> VenueAck:
        """Modify an open order on Zerodha Kite Connect v3."""
        now = self._now_fn()
        if self._auth_lost:
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason="TokenError: Zerodha auth lost; run 'algodesk login zerodha'",
            )
        rec = self._orders.get(client_ref)
        if rec is None or not rec.get("order_id"):
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason=f"Unknown order '{client_ref}' for modify",
            )

        max_mods = int(self._param("zerodha.modifications_per_order", 20))
        mod_count = int(rec.get("mod_count") or 0)
        if mod_count >= max_mods:
            return VenueAck(
                client_ref=client_ref,
                venue_ref=str(rec["order_id"]),
                ts=now,
                accepted=False,
                reason=f"Modification limit reached ({mod_count}/{max_mods}); cancel and re-place",
            )

        variety = str(rec.get("variety") or "regular")
        if variety == "auction":
            raise NotSupported(
                what=(
                    "Modifying 'auction' variety orders is not documented/supported "
                    "in Kite Connect v3"
                ),
                where="venues/zerodha:modify",
                fix="Cancel and re-place the auction order instead",
            )
        if variety == "co" and (
            quantity is not None or order_type is not None or validity is not None
        ):
            raise NotSupported(
                what=(
                    "Cover order (co) modify only supports price and trigger_price "
                    "in Kite Connect v3"
                ),
                where="venues/zerodha:modify",
                fix="Pass only price and/or trigger_price when modifying a cover order",
            )
        order_id = str(rec["order_id"])
        form: dict[str, str] = {"variety": variety}
        if quantity is not None:
            form["quantity"] = str(quantity)
        if price is not None:
            form["price"] = str(price)
        if trigger_price is not None:
            form["trigger_price"] = str(trigger_price)
        if order_type is not None:
            ot_str = order_type.value if hasattr(order_type, "value") else str(order_type)
            form["order_type"] = {"STOP": "SL", "STOP_MARKET": "SL-M"}.get(
                ot_str.upper(), ot_str.upper()
            )
        if validity is not None:
            form["validity"] = validity.value if hasattr(validity, "value") else str(validity)

        try:
            self._transport.request(
                "PUT",
                f"/orders/{variety}/{order_id}",
                form=form,
                is_order=True,
                is_read=False,
            )
        except LocalLimitExceeded as exc:
            return VenueAck(
                client_ref=client_ref,
                venue_ref=order_id,
                ts=now,
                accepted=False,
                reason=exc.reason,
            )
        except TokenError as exc:
            self._handle_auth_lost(exc)
            return VenueAck(
                client_ref=client_ref,
                venue_ref=order_id,
                ts=now,
                accepted=False,
                reason=f"TokenError: {exc.what}",
            )
        except AlgoDeskError as exc:
            return VenueAck(
                client_ref=client_ref,
                venue_ref=order_id,
                ts=now,
                accepted=False,
                reason=exc.what,
            )

        rec["mod_count"] = mod_count + 1
        self._save_order_map()
        return VenueAck(
            client_ref=client_ref,
            venue_ref=order_id,
            ts=now,
            accepted=True,
        )

    async def cancel(self, client_ref: str) -> VenueAck:
        """Cancel an open order on Zerodha Kite Connect v3."""
        now = self._now_fn()
        if self._auth_lost:
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason="TokenError: Zerodha auth lost; run 'algodesk login zerodha'",
            )
        rec = self._orders.get(client_ref)
        if rec is None or not rec.get("order_id"):
            return VenueAck(
                client_ref=client_ref,
                venue_ref="",
                ts=now,
                accepted=False,
                reason=f"Unknown order '{client_ref}' for cancel",
            )
        variety = str(rec.get("variety") or "regular")
        order_id = str(rec["order_id"])

        try:
            self._transport.request(
                "DELETE",
                f"/orders/{variety}/{order_id}",
                form={"variety": variety},
                is_order=True,
                is_read=False,
            )
        except TokenError as exc:
            self._handle_auth_lost(exc)
            return VenueAck(
                client_ref=client_ref,
                venue_ref=order_id,
                ts=now,
                accepted=False,
                reason=f"TokenError: {exc.what}",
            )
        except AlgoDeskError as exc:
            return VenueAck(
                client_ref=client_ref,
                venue_ref=order_id,
                ts=now,
                accepted=False,
                reason=exc.what,
            )

        return VenueAck(
            client_ref=client_ref,
            venue_ref=order_id,
            ts=now,
            accepted=True,
        )

    def _update_open_orders(self, events: Sequence[VenueEvent]) -> None:
        for ev in events:
            if ev.state in _TERMINAL_STATES:
                self._open_orders.discard(ev.client_ref)

    def drain_events(self, *, force_poll: bool = False) -> list[VenueEvent]:
        """Drain pending events and poll GET /orders if due."""
        out = list(self._pending_events)
        self._pending_events.clear()
        try:
            polled = self._poller.poll_once(force=force_poll)
            out.extend(polled)
        except TokenError as exc:
            self._handle_auth_lost(exc)
        except AlgoDeskError:
            pass
        self._update_open_orders(out)
        return out

    async def events(self) -> AsyncIterator[VenueEvent]:
        """Yield VenueEvents from pending queue and adaptive REST poller."""
        for ev in self._pending_events:
            yield ev
        self._pending_events.clear()
        async for ev in self._poller.events():
            self._update_open_orders([ev])
            yield ev

    def order_status(self, client_ref: str) -> OrderStatus | None:
        """Query current order status from stored mapping (live reconciliation in M6-3)."""
        rec = self._orders.get(client_ref)
        if rec is None:
            return None
        state = OrderState.ACKNOWLEDGED if client_ref in self._open_orders else OrderState.UNKNOWN
        return OrderStatus(
            client_ref=client_ref,
            state=state,
            venue_ref=str(rec.get("order_id") or "") or None,
        )

    def end_of_day(self) -> None:
        """Clear in-memory open orders at end of day."""
        self._open_orders.clear()

    def on_quote(self, quote: Quote) -> None:
        """No-op for live broker venue (broker matches on exchange)."""
        _ = quote

    def place_gtt(self, *args: Any, **kwargs: Any) -> Any:
        """GTT venue lifecycle is not supported in this stage (translator-only)."""
        _ = (args, kwargs)
        self.require("gtt_orders")

    def modify_gtt(self, *args: Any, **kwargs: Any) -> Any:
        """GTT venue lifecycle is not supported in this stage (translator-only)."""
        _ = (args, kwargs)
        self.require("gtt_orders")

    def cancel_gtt(self, *args: Any, **kwargs: Any) -> Any:
        """GTT venue lifecycle is not supported in this stage (translator-only)."""
        _ = (args, kwargs)
        self.require("gtt_orders")

    def gtts(self) -> Any:
        """GTT venue lifecycle is not supported in this stage (translator-only)."""
        self.require("gtt_orders")

    def _resolve_instrument_from_broker(self, exchange: str, tradingsymbol: str) -> InstrumentId:
        """Resolve Kite exchange + tradingsymbol back to a registered InstrumentId."""
        ex_u = exchange.strip().upper()
        sym_u = tradingsymbol.strip().upper()
        for inst in self._instruments.values():
            if inst.exchange.upper() == ex_u and inst.symbol.upper() == sym_u:
                return inst.id
            bkeys = getattr(inst, "broker_keys", None) or {}
            if str(bkeys.get("zerodha", "")).upper() == sym_u:
                return inst.id
        seg = "FUT" if ex_u in ("NFO", "MCX", "BFO", "CDS") else "EQ"
        return InstrumentId(f"{ex_u}:{seg}:{sym_u}")

    def broker_orders(self) -> Sequence[dict[str, Any]]:
        """Fetch full order book from GET /orders for reconciliation."""
        try:
            raw_list = self._transport.request("GET", "/orders", is_order=False, is_read=True)
        except TokenError as exc:
            self._handle_auth_lost(exc)
            raise
        if not isinstance(raw_list, list):
            return ()

        out: list[dict[str, Any]] = []
        for raw in raw_list:
            if not isinstance(raw, Mapping):
                continue
            parsed = self._translator.parse_order(raw, tag_map=self._tag_map)
            tag = str(raw.get("tag") or "").strip()
            mapped_ref = self._tag_map.to_client_ref(tag) if tag else None
            is_ours = bool((mapped_ref is not None) or (parsed.client_ref in self._orders))
            exch = str(raw.get("exchange") or "NSE")
            tsym = str(raw.get("tradingsymbol") or "")
            inst_id = self._resolve_instrument_from_broker(exch, tsym)
            side_raw = str(raw.get("transaction_type") or "").upper()
            side = Side(side_raw) if side_raw in ("BUY", "SELL") else None
            prod_raw = str(raw.get("product") or "").upper()
            product = Product(prod_raw) if prod_raw in ("CNC", "MIS", "NRML") else None
            out.append(
                {
                    "order_id": str(raw.get("order_id") or ""),
                    "tag": tag,
                    "client_ref": mapped_ref or (parsed.client_ref if is_ours else None),
                    "is_ours": is_ours,
                    "instrument": inst_id,
                    "side": side,
                    "product": product,
                    "qty": int(raw.get("quantity") or 0),
                    "filled_qty": parsed.filled_qty,
                    "pending_qty": parsed.pending_qty,
                    "cancelled_qty": parsed.cancelled_qty,
                    "state": parsed.state,
                    "avg_price": parsed.avg_price,
                }
            )
        return out

    def positions(self) -> Sequence[Position]:
        """Fetch net and day positions from GET /portfolio/positions."""
        try:
            data = self._transport.request(
                "GET", "/portfolio/positions", is_order=False, is_read=True
            )
        except TokenError as exc:
            self._handle_auth_lost(exc)
            raise
        if not isinstance(data, Mapping):
            return ()

        seen: dict[tuple[str, str], Position] = {}
        for book in ("net", "day"):
            rows = data.get(book)
            if not isinstance(rows, list):
                continue
            for raw in rows:
                if not isinstance(raw, Mapping):
                    continue
                qty = int(raw.get("quantity") or 0)
                if qty == 0:
                    continue
                exch = str(raw.get("exchange") or "NSE")
                tsym = str(raw.get("tradingsymbol") or "")
                inst_id = self._resolve_instrument_from_broker(exch, tsym)
                prod_raw = str(raw.get("product") or "CNC").upper()
                product = Product(prod_raw) if prod_raw in ("CNC", "MIS", "NRML") else Product.CNC
                key = (str(inst_id), product.value)
                if key in seen:
                    continue
                avg_price = abs(Decimal(str(raw.get("average_price") or 0)))
                realized = Decimal(str(raw.get("realised") or raw.get("realized") or 0))
                unrealized = Decimal(str(raw.get("unrealised") or raw.get("unrealized") or 0))
                seen[key] = Position(
                    instrument=inst_id,
                    product=product,
                    qty=qty,
                    avg_price=avg_price,
                    realized=realized,
                    unrealized=unrealized,
                )
        return tuple(seen.values())

    def funds(self) -> Funds:
        """Fetch available funds from GET /user/margins."""
        try:
            data = self._transport.request("GET", "/user/margins", is_order=False, is_read=True)
        except TokenError as exc:
            self._handle_auth_lost(exc)
            raise
        eq = data.get("equity", {}) if isinstance(data, Mapping) else {}
        avail = eq.get("available", {}) if isinstance(eq, Mapping) else {}
        util = eq.get("utilised", {}) if isinstance(eq, Mapping) else {}
        cash = Decimal(str(avail.get("cash") or 0))
        live_bal = Decimal(str(avail.get("live_balance") or cash))
        used = Decimal(str(util.get("debits") or 0))
        return Funds(available=live_bal, used=used)
