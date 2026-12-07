"""Pure Stage 1 Zerodha Kite Connect v3 order translator plugin."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.errors import NotSupported
from algodesk.api.manifest import PluginManifest
from algodesk.api.market import Instrument
from algodesk.api.plugin import PluginBase
from algodesk.api.services import PluginContext
from algodesk.api.trading import (
    Charges,
    Fill,
    OrderSpec,
    OrderState,
    OrderType,
    Product,
    Side,
    Validity,
    VenueEvent,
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
    TranslationError,
    VenueError,
    WireRequest,
)

from .fixtures import (
    SAMPLE_COMPLETE_ORDER,
    SAMPLE_ERRORS,
    SAMPLE_REJECTED_ORDER,
    SAMPLE_TRADE,
)

_IST = ZoneInfo("Asia/Kolkata")
_B36_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_KITE_TAG_WIDTH = 20
_RUN_FIELD_LEN = 10

_ORDER_TYPE_MAP: dict[str, str] = {
    "MARKET": "MARKET",
    "LIMIT": "LIMIT",
    "STOP": "SL",
    "STOP_MARKET": "SL-M",
}
_SUPPORTED_PRODUCTS = frozenset({"CNC", "MIS", "NRML"})
_SUPPORTED_VALIDITIES = frozenset({"DAY", "IOC"})
_DIRECT_EXCHANGES = frozenset({"NSE", "BSE", "NFO", "BFO", "CDS", "BCD", "MCX"})

_STATUS_MAP: dict[str, tuple[str, OrderState]] = {
    "PUT ORDER REQ RECEIVED": ("submitted", OrderState.SUBMITTED),
    "VALIDATION PENDING": ("submitted", OrderState.SUBMITTED),
    "OPEN PENDING": ("submitted", OrderState.SUBMITTED),
    "AMO REQ RECEIVED": ("submitted", OrderState.SUBMITTED),
    "TRIGGER PENDING": ("ack", OrderState.ACKNOWLEDGED),
    "COMPLETE": ("filled", OrderState.FILLED),
    "CANCEL PENDING": ("cancel_requested", OrderState.CANCEL_REQUESTED),
    "CANCELLED": ("cancel", OrderState.CANCELLED),
    "REJECTED": ("reject", OrderState.REJECTED),
}
_MODIFY_PENDING_STATUSES = frozenset({"MODIFY VALIDATION PENDING", "MODIFY PENDING"})


def to_base36(value: int) -> str:
    """Encode a non-negative integer as uppercase base-36."""
    if value < 0:
        raise ValueError(f"Base-36 value must be non-negative, got {value}")
    if value == 0:
        return "0"
    digits: list[str] = []
    n = value
    while n > 0:
        n, rem = divmod(n, 36)
        digits.append(_B36_ALPHABET[rem])
    return "".join(reversed(digits))


def derive_tag(
    client_ref: str,
    *,
    run_number: int | None = None,
    counter: int | None = None,
) -> str:
    """Derive a deterministic, <=20-char alphanumeric Kite tag from client_ref."""
    if not client_ref:
        raise ValueError("client_ref cannot be empty")
    if run_number is None or counter is None:
        if "-" in client_ref:
            run_part, cnt_part = client_ref.rsplit("-", 1)
            if cnt_part.isdigit():
                counter = int(cnt_part) if counter is None else counter
            else:
                run_part = client_ref
                counter = 0 if counter is None else counter
        else:
            run_part = client_ref
            counter = 0 if counter is None else counter

        if run_number is None:
            if run_part.isdigit():
                run_number = int(run_part)
            else:
                digest = hashlib.blake2b(run_part.encode("utf-8"), digest_size=6).digest()
                run_number = int.from_bytes(digest, "big")

    run_b36 = to_base36(run_number)
    if len(run_b36) > _RUN_FIELD_LEN:
        run_b36 = run_b36[-_RUN_FIELD_LEN:]
    run_padded = run_b36.rjust(_RUN_FIELD_LEN, "0")
    cnt_b36 = to_base36(counter)
    tag = f"A{run_padded}{cnt_b36}"
    if len(tag) > _KITE_TAG_WIDTH:
        raise ValueError(f"Derived tag '{tag}' exceeds {_KITE_TAG_WIDTH} characters")
    return tag


class TagMap:
    """Caller-supplied bidirectional mapping between client_ref and Kite tag."""

    def __init__(self) -> None:
        self._ref_to_tag: dict[str, str] = {}
        self._tag_to_ref: dict[str, str] = {}

    def register(self, client_ref: str, tag: str | None = None) -> str:
        """Assign or record a tag for client_ref and return it."""
        resolved = tag if tag is not None else derive_tag(client_ref)
        existing_ref = self._tag_to_ref.get(resolved)
        if existing_ref is not None and existing_ref != client_ref:
            raise ValueError(f"Tag collision: '{resolved}' already mapped to '{existing_ref}'")
        self._ref_to_tag[client_ref] = resolved
        self._tag_to_ref[resolved] = client_ref
        return resolved

    def to_tag(self, client_ref: str) -> str | None:
        """Return stored tag for client_ref, or None."""
        return self._ref_to_tag.get(client_ref)

    def to_client_ref(self, tag: str) -> str | None:
        """Return stored client_ref for tag, or None."""
        return self._tag_to_ref.get(tag)


def _enum_str(val: Any) -> str:
    return str(val.value) if hasattr(val, "value") else str(val)


def _parse_kite_ts(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return (
            raw.astimezone(UTC)
            if raw.tzinfo is not None
            else raw.replace(tzinfo=_IST).astimezone(UTC)
        )
    if isinstance(raw, str) and raw.strip():
        dt = datetime.fromisoformat(raw.strip())
        if dt.tzinfo is None:
            return dt.replace(tzinfo=_IST).astimezone(UTC)
        return dt.astimezone(UTC)
    return datetime.now(UTC)


def _format_decimal(value: Decimal) -> str:
    s = format(value.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _map_exchange(instrument: Instrument) -> str | None:
    exch = instrument.exchange.upper()
    seg = instrument.segment.upper()
    if exch in ("NFO", "BFO", "CDS", "BCD", "MCX"):
        return exch
    if exch == "NSE":
        if seg in ("FUT", "OPT", "FNO"):
            return "NFO"
        if seg in ("CDS", "CUR", "CURRENCY"):
            return "CDS"
        return "NSE"
    if exch == "BSE":
        if seg in ("FUT", "OPT", "FNO"):
            return "BFO"
        if seg in ("BCD", "CUR", "CURRENCY"):
            return "BCD"
        return "BSE"
    return exch if exch in _DIRECT_EXCHANGES else None


def _resolve_tradingsymbol(instrument: Instrument, kite_exchange: str | None) -> str | None:
    seg = instrument.segment.upper()
    is_equity = seg in ("EQ", "EQUITY") and kite_exchange in ("NSE", "BSE", None)
    if is_equity:
        return instrument.trading_symbol or instrument.symbol
    return instrument.broker_keys.get("zerodha")


def _validate_tick_price(
    label: str,
    price: Decimal | None,
    tick_size: Decimal,
    problems: list[str],
) -> Decimal | None:
    if price is None or price <= Decimal(0):
        problems.append(f"{label} must be positive, got {price!r}")
        return None
    if tick_size <= Decimal(0):
        problems.append(f"Instrument tick_size must be positive, got {tick_size!r}")
        return None
    if price % tick_size != Decimal(0):
        problems.append(f"{label} {price} is not on tick grid {tick_size}")
        return None
    return price


class ZerodhaTranslator(PluginBase):
    """Pure Stage 1 Kite Connect v3 OrderTranslator."""

    def __init__(
        self,
        manifest: PluginManifest,
        config: Mapping[str, object] | None = None,
        ctx: PluginContext | None = None,
    ) -> None:
        super().__init__(manifest, config or {}, ctx)  # type: ignore[arg-type]

    def _param(self, name: str, default: Any) -> Any:
        if self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                return self.ctx.params.get(name)
            except Exception:
                return default
        return default

    def supports(  # type: ignore[override]
        self,
        order_type: OrderType | str,
        validity: Validity | str | None = None,
        product: Product | str | None = None,
    ) -> bool:
        """Return True if capability or Stage 1 (order_type, validity, product) is supported."""
        if validity is None and product is None and isinstance(order_type, str):
            if order_type in self.manifest.capabilities:
                return super().supports(order_type)
        ot = _enum_str(order_type).upper()
        if ot not in _ORDER_TYPE_MAP:
            return False
        if validity is not None and _enum_str(validity).upper() not in _SUPPORTED_VALIDITIES:
            return False
        if product is not None and _enum_str(product).upper() not in _SUPPORTED_PRODUCTS:
            return False
        return True

    def build(
        self,
        spec: OrderSpec,
        client_ref: str,
        instrument: Instrument,
        *,
        tag_map: TagMap | MutableMapping[str, str] | None = None,
    ) -> WireRequest:
        """Translate a neutral OrderSpec into a Kite Connect WireRequest."""
        ot_raw = _enum_str(spec.type).upper()
        prod_raw = _enum_str(spec.product).upper()
        val_raw = _enum_str(spec.validity).upper()

        if ot_raw not in _ORDER_TYPE_MAP:
            raise NotSupported(
                what=f"Order type '{ot_raw}' is not supported in Zerodha Stage 1",
                where="translators/zerodha:build",
                fix="Use MARKET, LIMIT, STOP, or STOP_MARKET",
            )
        if prod_raw not in _SUPPORTED_PRODUCTS:
            raise NotSupported(
                what=f"Product '{prod_raw}' is not supported in Zerodha Stage 1",
                where="translators/zerodha:build",
                fix="Use CNC, MIS, or NRML",
            )
        if val_raw not in _SUPPORTED_VALIDITIES:
            raise NotSupported(
                what=f"Validity '{val_raw}' is not supported in Zerodha Stage 1",
                where="translators/zerodha:build",
                fix="Use DAY or IOC",
            )

        problems: list[str] = []
        kite_exch = _map_exchange(instrument)
        if kite_exch is None:
            problems.append(f"Unsupported exchange '{instrument.exchange}' for Zerodha")

        tradingsymbol = _resolve_tradingsymbol(instrument, kite_exch)
        if not tradingsymbol:
            problems.append(
                "Missing instrument.broker_keys['zerodha'] for derivative/non-equity instrument"
            )

        if kite_exch == "MCX" and val_raw == "IOC":
            mcx_ioc_allowed = bool(self._param("zerodha.mcx_ioc_allowed", False))
            if not mcx_ioc_allowed:
                problems.append("IOC validity on MCX is disabled (zerodha.mcx_ioc_allowed=false)")

        qty = spec.qty
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            problems.append(f"Quantity must be a positive int, got {qty!r}")
        elif instrument.lot_size <= 0 or qty % instrument.lot_size != 0:
            problems.append(f"Quantity {qty} is not a multiple of lot_size {instrument.lot_size}")

        kite_ot = _ORDER_TYPE_MAP[ot_raw]
        form: dict[str, str] = {
            "variety": "regular",
            "exchange": kite_exch or "",
            "tradingsymbol": tradingsymbol or "",
            "transaction_type": _enum_str(spec.side).upper(),
            "order_type": kite_ot,
            "quantity": str(qty),
            "product": prod_raw,
            "validity": val_raw,
        }

        if kite_ot in ("LIMIT", "SL"):
            p = _validate_tick_price("price", spec.price, instrument.tick_size, problems)
            if p is not None:
                form["price"] = _format_decimal(p)
        if kite_ot in ("SL", "SL-M"):
            tp = _validate_tick_price(
                "trigger_price", spec.trigger_price, instrument.tick_size, problems
            )
            if tp is not None:
                form["trigger_price"] = _format_decimal(tp)

        if kite_ot in ("MARKET", "SL-M"):
            mp = int(self._param("zerodha.market_protection", -1))
            if mp != -1 and not (1 <= mp <= 100):
                problems.append(f"zerodha.market_protection must be -1 or 1..100, got {mp}")
            else:
                form["market_protection"] = str(mp)

        try:
            tag = derive_tag(client_ref)
        except ValueError as exc:
            problems.append(str(exc))
            tag = ""

        if problems:
            raise TranslationError(problems, where="translators/zerodha:build")

        form["tag"] = tag
        if hasattr(tag_map, "register"):
            tag_map.register(client_ref, tag)
        elif tag_map is not None:
            tag_map[tag] = client_ref

        return WireRequest(method="POST", path="/orders/regular", form=form)

    def parse_order(
        self,
        payload: Mapping[str, Any],
        *,
        tag_map: TagMap | Mapping[str, str] | None = None,
    ) -> VenueEvent:
        """Translate a Kite Connect order payload into a neutral VenueEvent."""
        raw_status = str(payload.get("status") or "").strip().upper()
        filled_qty = int(payload.get("filled_quantity") or 0)
        pending_qty = int(payload.get("pending_quantity") or 0)
        cancelled_qty = int(payload.get("cancelled_quantity") or 0)
        avg_price = Decimal(str(payload.get("average_price") or 0))
        tag = str(payload.get("tag") or "").strip()
        order_id = payload.get("order_id")
        venue_ref = str(order_id) if order_id is not None else None

        client_ref = ""
        if tag:
            if hasattr(tag_map, "to_client_ref"):
                client_ref = tag_map.to_client_ref(tag) or tag
            elif tag_map is not None:
                client_ref = tag_map.get(tag, tag)
            else:
                client_ref = tag
        if not client_ref:
            client_ref = venue_ref or "unknown"

        ts = _parse_kite_ts(payload.get("exchange_timestamp") or payload.get("order_timestamp"))
        reason = str(payload.get("status_message") or "")

        modify_pending = False
        state: OrderState | None
        if raw_status in _MODIFY_PENDING_STATUSES:
            kind = "modify_pending"
            state = None
            modify_pending = True
        elif raw_status == "OPEN":
            if filled_qty > 0 and pending_qty > 0:
                kind = "partially_filled"
                state = OrderState.PARTIALLY_FILLED
            else:
                kind = "ack"
                state = OrderState.ACKNOWLEDGED
        elif raw_status in _STATUS_MAP:
            kind, state = _STATUS_MAP[raw_status]
        else:
            kind = "unknown"
            state = OrderState.UNKNOWN

        return VenueEvent(
            kind=kind,
            client_ref=client_ref,
            ts=ts,
            venue_ref=venue_ref,
            reason=reason,
            state=state,
            modify_pending=modify_pending,
            cancelled_qty=cancelled_qty,
            filled_qty=filled_qty,
            pending_qty=pending_qty,
            avg_price=avg_price,
        )

    def parse_trade(
        self,
        payload: Mapping[str, Any],
        *,
        tag_map: TagMap | Mapping[str, str] | None = None,
    ) -> Fill:
        """Translate a Kite Connect trade payload into a neutral Fill (no broker charges)."""
        trade_id = str(payload["trade_id"])
        tag = str(payload.get("tag") or "").strip()
        order_id = payload.get("order_id")

        client_ref = ""
        if tag:
            if hasattr(tag_map, "to_client_ref"):
                client_ref = tag_map.to_client_ref(tag) or tag
            elif tag_map is not None:
                client_ref = tag_map.get(tag, tag)
            else:
                client_ref = tag
        if not client_ref:
            client_ref = str(order_id) if order_id is not None else trade_id

        qty = int(payload["quantity"])
        price = Decimal(str(payload["average_price"]))
        ts = _parse_kite_ts(payload.get("fill_timestamp"))

        side_raw = payload.get("transaction_type")
        side = Side(str(side_raw).upper()) if side_raw else None
        prod_raw = payload.get("product")
        product = (
            Product(str(prod_raw).upper())
            if prod_raw and str(prod_raw).upper() in _SUPPORTED_PRODUCTS
            else None
        )

        return Fill(
            fill_id=trade_id,
            client_ref=client_ref,
            qty=qty,
            price=price,
            ts=ts,
            charges=Charges(),
            side=side,
            product=product,
        )

    def map_error(
        self,
        http_status: int,
        body: Mapping[str, Any] | str | None,
        *,
        is_read: bool = False,
    ) -> VenueError:
        """Map Kite Connect HTTP status and error body to a typed VenueError."""
        error_type = ""
        message = ""
        if isinstance(body, Mapping):
            error_type = str(body.get("error_type") or "")
            message = str(body.get("message") or "")
        elif isinstance(body, str) and body.strip():
            try:
                parsed = json.loads(body)
                if isinstance(parsed, Mapping):
                    error_type = str(parsed.get("error_type") or "")
                    message = str(parsed.get("message") or "")
                else:
                    message = body
            except Exception:
                message = body

        what = message or f"Kite Connect error ({error_type or f'HTTP {http_status}'})"
        where = f"translators/zerodha:HTTP_{http_status}"

        if http_status == 403 or error_type == "TokenException":
            return TokenError(
                what=what,
                where=where,
                fix="Re-authenticate with Kite Connect (algodesk login zerodha)",
                retryable=False,
                http_status=http_status,
                error_type=error_type,
            )
        if http_status == 428:
            return AuthorisationRequired(
                what=what,
                where=where,
                fix="Complete depository/CDSL sell authorisation before retrying",
                retryable=False,
                http_status=http_status,
                error_type=error_type,
            )
        if http_status == 429:
            return RateLimited(
                what=what,
                where=where,
                fix="Back off and respect Kite Connect rate limits",
                retryable=True,
                http_status=http_status,
                error_type=error_type,
            )
        if http_status in (502, 503, 504) or error_type == "NetworkException":
            return NetworkError(
                what=what,
                where=where,
                fix="Check Kite Connect OMS status; retry only idempotent reads",
                retryable=is_read,
                http_status=http_status,
                error_type=error_type,
            )

        error_cls: type[VenueError]
        fix_hint = "Inspect order parameters and broker message"
        if error_type == "MarginException":
            error_cls = MarginError
            fix_hint = "Check available margin or reduce order size"
        elif error_type == "HoldingException":
            error_cls = HoldingError
            fix_hint = "Verify demat holdings and product type"
        elif error_type == "InputException":
            error_cls = InputError
        elif error_type == "OrderException":
            error_cls = OrderError
        else:
            error_cls = GeneralError

        return error_cls(
            what=what,
            where=where,
            fix=fix_hint,
            retryable=False,
            http_status=http_status,
            error_type=error_type,
        )

    def conformance_fixtures(self) -> dict[str, Any]:
        """Return official Kite Connect v3 sample payloads for conformance round-trip checks."""
        return {
            "orders": [SAMPLE_COMPLETE_ORDER, SAMPLE_REJECTED_ORDER],
            "trades": [SAMPLE_TRADE],
            "errors": SAMPLE_ERRORS,
        }
