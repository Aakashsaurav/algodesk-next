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
    AutosliceResult,
    AutosliceSlice,
    GeneralError,
    GttEvent,
    GttOrderResult,
    GttParsedOrder,
    GttSpec,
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
    SAMPLE_AUCTION_ORDER,
    SAMPLE_COMPLETE_ORDER,
    SAMPLE_ERRORS,
    SAMPLE_ICEBERG_ORDER,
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
_SUPPORTED_VALIDITIES = frozenset({"DAY", "IOC", "TTL"})
_DIRECT_EXCHANGES = frozenset({"NSE", "BSE", "NFO", "BFO", "CDS", "BCD", "MCX"})
_KNOWN_EXTENSIONS = frozenset(
    {
        "zerodha.validity_ttl",
        "zerodha.iceberg_legs",
        "zerodha.iceberg_quantity",
        "zerodha.cover",
        "zerodha.amo",
        "zerodha.auction_number",
        "zerodha.autoslice",
    }
)
_GTT_TYPES = frozenset({"single", "two-leg"})
_GTT_STATUSES = frozenset(
    {"active", "triggered", "disabled", "expired", "cancelled", "rejected", "deleted"}
)

_STATUS_MAP: dict[str, tuple[str, OrderState]] = {
    "PUT ORDER REQ RECEIVED": ("submitted", OrderState.SUBMITTED),
    "VALIDATION PENDING": ("submitted", OrderState.SUBMITTED),
    "OPEN PENDING": ("submitted", OrderState.SUBMITTED),
    "AMO REQ RECEIVED": ("submitted", OrderState.SUBMITTED),
    "TRIGGER PENDING": ("ack", OrderState.ACKNOWLEDGED),
    "MODIFIED": ("ack", OrderState.ACKNOWLEDGED),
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
        ext = dict(getattr(spec, "extensions", None) or {})
        for key in sorted(ext):
            if key not in _KNOWN_EXTENSIONS:
                problems.append(f"Unknown extension key '{key}' for Zerodha")

        variety, extra_form = self._apply_stage2_extensions(
            spec, ext, val_raw, instrument, problems
        )

        form: dict[str, str] = {
            "variety": variety,
            "exchange": kite_exch or "",
            "tradingsymbol": tradingsymbol or "",
            "transaction_type": _enum_str(spec.side).upper(),
            "order_type": kite_ot,
            "quantity": str(qty),
            "product": prod_raw,
            "validity": val_raw,
        }
        form.update(extra_form)

        raw_map_tick = instrument.broker_keys.get("zerodha_tick_size")
        eff_tick = Decimal(raw_map_tick) if raw_map_tick is not None else instrument.tick_size

        if kite_ot in ("LIMIT", "SL"):
            p = _validate_tick_price("price", spec.price, eff_tick, problems)
            if p is not None:
                form["price"] = _format_decimal(p)
        if kite_ot in ("SL", "SL-M") or variety == "co":
            tp_val = spec.trigger_price
            if tp_val is None and isinstance(ext.get("zerodha.cover"), Mapping):
                raw_tp = ext["zerodha.cover"].get("trigger_price")
                if raw_tp is not None:
                    tp_val = Decimal(str(raw_tp))
            tp = _validate_tick_price("trigger_price", tp_val, eff_tick, problems)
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

        return WireRequest(method="POST", path=f"/orders/{variety}", form=form)

    def _apply_stage2_extensions(
        self,
        spec: OrderSpec,
        ext: dict[str, Any],
        val_raw: str,
        instrument: Instrument,
        problems: list[str],
    ) -> tuple[str, dict[str, str]]:
        """Validate Stage 2 extensions and return (variety, extra_form_fields)."""
        extra: dict[str, str] = {}

        if val_raw == "TTL":
            if "zerodha.validity_ttl" not in ext:
                problems.append("TTL validity requires 'zerodha.validity_ttl' in extensions")
            else:
                ttl = ext["zerodha.validity_ttl"]
                if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
                    problems.append(
                        f"zerodha.validity_ttl must be a positive integer (minutes), got {ttl!r}"
                    )
                else:
                    extra["validity_ttl"] = str(ttl)
        elif "zerodha.validity_ttl" in ext:
            problems.append("zerodha.validity_ttl is only valid when validity is TTL")

        has_iceberg = "zerodha.iceberg_legs" in ext or "zerodha.iceberg_quantity" in ext
        cover_raw = ext.get("zerodha.cover")
        has_cover = bool(cover_raw)
        if "zerodha.cover" in ext and not isinstance(cover_raw, bool | Mapping):
            problems.append(
                f"zerodha.cover must be bool or mapping, got {type(cover_raw).__name__}"
            )
            has_cover = False
        elif isinstance(cover_raw, Mapping):
            unknown_cov = [k for k in cover_raw if k != "trigger_price"]
            if unknown_cov:
                problems.append(f"Unknown keys in zerodha.cover: {unknown_cov}")
            has_cover = True

        amo_raw = ext.get("zerodha.amo")
        has_amo = bool(amo_raw)
        if "zerodha.amo" in ext and not isinstance(amo_raw, bool):
            problems.append(f"zerodha.amo must be a bool, got {type(amo_raw).__name__}")
            has_amo = False

        has_auction = "zerodha.auction_number" in ext

        varieties_requested = [
            name
            for name, flag in (
                ("iceberg", has_iceberg),
                ("co", has_cover),
                ("amo", has_amo),
                ("auction", has_auction),
            )
            if flag
        ]
        if len(varieties_requested) > 1:
            problems.append(
                f"Conflicting order varieties in extensions: {', '.join(varieties_requested)}"
            )

        variety = "regular"
        if has_iceberg:
            variety = "iceberg"
            legs = ext.get("zerodha.iceberg_legs")
            leg_qty = ext.get("zerodha.iceberg_quantity")
            if legs is None or leg_qty is None:
                problems.append(
                    "Iceberg order requires both 'zerodha.iceberg_legs' and "
                    "'zerodha.iceberg_quantity'"
                )
            else:
                legs_ok = not isinstance(legs, bool) and isinstance(legs, int) and 2 <= legs <= 50
                if not legs_ok:
                    problems.append(f"zerodha.iceberg_legs must be an int in 2..50, got {legs!r}")
                qty_ok = not isinstance(leg_qty, bool) and isinstance(leg_qty, int) and leg_qty > 0
                if not qty_ok:
                    problems.append(
                        f"zerodha.iceberg_quantity must be a positive int, got {leg_qty!r}"
                    )
                if legs_ok and qty_ok:
                    if legs * leg_qty != spec.qty:
                        problems.append(
                            f"iceberg_legs ({legs}) * iceberg_quantity ({leg_qty}) "
                            f"must equal total quantity ({spec.qty})"
                        )
                    if instrument.lot_size <= 0 or leg_qty % instrument.lot_size != 0:
                        problems.append(
                            f"iceberg_quantity ({leg_qty}) is not a multiple of "
                            f"lot_size ({instrument.lot_size})"
                        )
                    extra["iceberg_legs"] = str(legs)
                    extra["iceberg_quantity"] = str(leg_qty)
        elif has_cover:
            variety = "co"
        elif has_amo:
            variety = "amo"
        elif has_auction:
            variety = "auction"
            auc = ext.get("zerodha.auction_number")
            if not isinstance(auc, str) or not auc.strip():
                problems.append(f"zerodha.auction_number must be a non-empty string, got {auc!r}")
            else:
                extra["auction_number"] = auc.strip()

        if "zerodha.autoslice" in ext:
            auto = ext["zerodha.autoslice"]
            if not isinstance(auto, bool):
                problems.append(f"zerodha.autoslice must be a bool, got {type(auto).__name__}")
            elif auto:
                extra["autoslice"] = "true"
        elif bool(self._param("zerodha.autoslice", False)):
            extra["autoslice"] = "true"

        return variety, extra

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
        _ = tag_map  # /trades payload does not carry 'tag'; kept for protocol compatibility
        for req_field in ("trade_id", "quantity", "average_price"):
            if req_field not in payload or payload[req_field] is None:
                raise TranslationError(
                    [f"Missing required field {req_field!r} in trade payload"],
                    where="translators/zerodha:parse_trade",
                    fix=f"Ensure Kite Connect /trades payload includes non-null {req_field!r}",
                )
        trade_id = str(payload["trade_id"])
        order_id = payload.get("order_id")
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

    def parse_autoslice(
        self,
        payload: Mapping[str, Any],
        *,
        client_ref: str = "",
        ts: datetime | None = None,
    ) -> AutosliceResult:
        """Parse an autoslice placement response into slice events and partial-failure state."""
        event_ts = ts or datetime.now(UTC)
        parent_id = str(payload.get("order_id") or "")
        raw_children = payload.get("children")
        if not isinstance(raw_children, list):
            raw_children = [{"order_id": parent_id}] if parent_id else []

        slices: list[AutosliceSlice] = []
        events: list[VenueEvent] = []
        succeeded_ids: list[str] = []
        failed_count = 0

        for idx, entry in enumerate(raw_children, start=1):
            if not isinstance(entry, Mapping):
                failed_count += 1
                slices.append(
                    AutosliceSlice(
                        ok=False,
                        error_type="MalformedSlice",
                        error_message=f"Unexpected slice entry at index {idx}",
                    )
                )
                events.append(
                    VenueEvent(
                        kind="reject",
                        client_ref=client_ref or f"slice-{idx}",
                        ts=event_ts,
                        reason=f"Unexpected slice entry at index {idx}",
                        state=OrderState.REJECTED,
                    )
                )
                continue

            if "order_id" in entry and entry["order_id"]:
                oid = str(entry["order_id"])
                succeeded_ids.append(oid)
                slices.append(AutosliceSlice(ok=True, order_id=oid))
                events.append(
                    VenueEvent(
                        kind="ack",
                        client_ref=client_ref or oid,
                        ts=event_ts,
                        venue_ref=oid,
                        state=OrderState.ACKNOWLEDGED,
                    )
                )
            else:
                failed_count += 1
                err_obj = entry.get("error") if isinstance(entry.get("error"), Mapping) else entry
                code = err_obj.get("code")
                err_type = str(err_obj.get("error_type") or "")
                err_msg = str(err_obj.get("message") or "Slice placement failed")
                slices.append(
                    AutosliceSlice(
                        ok=False,
                        error_code=int(code) if isinstance(code, int) else None,
                        error_type=err_type,
                        error_message=err_msg,
                    )
                )
                events.append(
                    VenueEvent(
                        kind="reject",
                        client_ref=client_ref or f"slice-{idx}",
                        ts=event_ts,
                        reason=err_msg,
                        state=OrderState.REJECTED,
                    )
                )

        return AutosliceResult(
            parent_order_id=parent_id,
            slices=tuple(slices),
            events=tuple(events),
            succeeded_ids=tuple(succeeded_ids),
            failed_count=failed_count,
        )

    def build_gtt(self, spec: GttSpec) -> WireRequest:
        """Translate a neutral GttSpec (single or two-leg, LIMIT legs) into a WireRequest."""
        gtt_type = str(spec.gtt_type).strip()
        if gtt_type not in _GTT_TYPES:
            raise NotSupported(
                what=f"GTT type '{spec.gtt_type}' is not supported",
                where="translators/zerodha:build_gtt",
                fix="Use 'single' or 'two-leg'",
            )

        for idx, leg in enumerate(spec.orders):
            ot = _enum_str(leg.order_type).upper()
            if ot != "LIMIT":
                raise NotSupported(
                    what=(
                        f"GTT leg {idx} order_type '{ot}' is not supported "
                        "(only LIMIT is documented)"
                    ),
                    where="translators/zerodha:build_gtt",
                    fix="Use OrderType.LIMIT for all GTT legs",
                )

        problems: list[str] = []
        exch = str(spec.exchange).strip().upper()
        tsym = str(spec.tradingsymbol).strip()
        if exch not in _DIRECT_EXCHANGES:
            problems.append(f"Unsupported GTT exchange '{spec.exchange}'")
        if not tsym:
            problems.append("GTT condition tradingsymbol cannot be empty")
        if spec.last_price is None or spec.last_price <= Decimal(0):
            problems.append(f"GTT last_price must be positive, got {spec.last_price!r}")

        expected = 1 if gtt_type == "single" else 2
        if len(spec.trigger_values) != expected:
            problems.append(
                f"GTT type '{gtt_type}' requires {expected} trigger_values, "
                f"got {len(spec.trigger_values)}"
            )
        for i, tv in enumerate(spec.trigger_values):
            if tv is None or tv <= Decimal(0):
                problems.append(f"GTT trigger_values[{i}] must be positive, got {tv!r}")

        if len(spec.orders) != expected:
            problems.append(
                f"GTT type '{gtt_type}' requires {expected} order(s), got {len(spec.orders)}"
            )

        orders_json: list[dict[str, Any]] = []
        for idx, leg in enumerate(spec.orders):
            leg_exch = str(leg.exchange).strip().upper()
            leg_sym = str(leg.tradingsymbol).strip()
            leg_side = _enum_str(leg.side).upper()
            leg_prod = _enum_str(leg.product).upper()
            if leg_exch not in _DIRECT_EXCHANGES:
                problems.append(f"GTT leg {idx} unsupported exchange '{leg.exchange}'")
            if not leg_sym:
                problems.append(f"GTT leg {idx} tradingsymbol cannot be empty")
            if leg_side not in ("BUY", "SELL"):
                problems.append(f"GTT leg {idx} invalid transaction_type '{leg_side}'")
            if isinstance(leg.qty, bool) or not isinstance(leg.qty, int) or leg.qty <= 0:
                problems.append(f"GTT leg {idx} quantity must be positive int, got {leg.qty!r}")
            if leg_prod not in _SUPPORTED_PRODUCTS:
                problems.append(f"GTT leg {idx} unsupported product '{leg_prod}'")
            if leg.price is None or leg.price <= Decimal(0):
                problems.append(f"GTT leg {idx} LIMIT price must be positive, got {leg.price!r}")
            else:
                orders_json.append(
                    {
                        "exchange": leg_exch,
                        "tradingsymbol": leg_sym,
                        "transaction_type": leg_side,
                        "quantity": leg.qty,
                        "order_type": "LIMIT",
                        "product": leg_prod,
                        "price": float(leg.price),
                    }
                )

        if problems:
            raise TranslationError(problems, where="translators/zerodha:build_gtt")

        condition_json = {
            "exchange": exch,
            "tradingsymbol": tsym,
            "trigger_values": [float(tv) for tv in spec.trigger_values],
            "last_price": float(spec.last_price),  # type: ignore[arg-type]
        }
        method = "POST" if spec.trigger_id is None else "PUT"
        path = "/gtt/triggers" if spec.trigger_id is None else f"/gtt/triggers/{spec.trigger_id}"
        return WireRequest(
            method=method,
            path=path,
            form={
                "type": gtt_type,
                "condition": json.dumps(condition_json, separators=(",", ":")),
                "orders": json.dumps(orders_json, separators=(",", ":")),
            },
        )

    def parse_gtt(self, payload: Mapping[str, Any]) -> GttEvent:
        """Parse a Kite Connect GTT retrieve response into a GttEvent."""
        trigger_id = payload.get("id")
        if trigger_id is None or isinstance(trigger_id, bool) or not isinstance(trigger_id, int):
            raise TranslationError(
                ["GTT payload missing integer 'id'"], where="translators/zerodha:parse_gtt"
            )
        gtt_type = str(payload.get("type") or "").strip()
        if gtt_type not in _GTT_TYPES:
            raise TranslationError(
                [f"Unsupported GTT type '{gtt_type}' in payload"],
                where="translators/zerodha:parse_gtt",
            )
        status = str(payload.get("status") or "").strip().lower()
        if status not in _GTT_STATUSES:
            raise TranslationError(
                [f"Unknown GTT status '{status}' in payload"],
                where="translators/zerodha:parse_gtt",
            )
        cond = payload.get("condition")
        if not isinstance(cond, Mapping):
            raise TranslationError(
                ["GTT payload missing 'condition' object"], where="translators/zerodha:parse_gtt"
            )

        raw_orders = payload.get("orders")
        if not isinstance(raw_orders, list):
            raise TranslationError(
                ["GTT payload missing 'orders' list"], where="translators/zerodha:parse_gtt"
            )

        parsed_orders: list[GttParsedOrder] = []
        for item in raw_orders:
            if not isinstance(item, Mapping):
                continue
            res_raw = item.get("result")
            triggered_at: Decimal | None = None
            order_res: GttOrderResult | None = None
            if isinstance(res_raw, Mapping):
                if res_raw.get("triggered_at") is not None:
                    triggered_at = Decimal(str(res_raw["triggered_at"]))
                or_raw = res_raw.get("order_result")
                if isinstance(or_raw, Mapping):
                    order_res = GttOrderResult(
                        status=str(or_raw.get("status") or ""),
                        order_id=str(or_raw.get("order_id") or ""),
                        rejection_reason=str(or_raw.get("rejection_reason") or ""),
                    )
            parsed_orders.append(
                GttParsedOrder(
                    exchange=str(item.get("exchange") or ""),
                    tradingsymbol=str(item.get("tradingsymbol") or ""),
                    product=str(item.get("product") or ""),
                    order_type=str(item.get("order_type") or ""),
                    transaction_type=str(item.get("transaction_type") or ""),
                    quantity=int(item.get("quantity") or 0),
                    price=Decimal(str(item.get("price") or 0)),
                    triggered_at=triggered_at,
                    order_result=order_res,
                )
            )

        return GttEvent(
            trigger_id=trigger_id,
            gtt_type=gtt_type,
            status=status,
            exchange=str(cond.get("exchange") or ""),
            tradingsymbol=str(cond.get("tradingsymbol") or ""),
            trigger_values=tuple(Decimal(str(v)) for v in (cond.get("trigger_values") or [])),
            last_price=Decimal(str(cond.get("last_price") or 0)),
            orders=tuple(parsed_orders),
            created_at=_parse_kite_ts(payload["created_at"]) if payload.get("created_at") else None,
            updated_at=_parse_kite_ts(payload["updated_at"]) if payload.get("updated_at") else None,
            expires_at=_parse_kite_ts(payload["expires_at"]) if payload.get("expires_at") else None,
        )

    def conformance_fixtures(self) -> dict[str, Any]:
        """Return official Kite Connect v3 sample payloads for conformance round-trip checks."""
        return {
            "orders": [
                SAMPLE_COMPLETE_ORDER,
                SAMPLE_REJECTED_ORDER,
                SAMPLE_ICEBERG_ORDER,
                SAMPLE_AUCTION_ORDER,
            ],
            "trades": [SAMPLE_TRADE],
            "errors": SAMPLE_ERRORS,
        }
