"""Read-only Zerodha account probe helpers and payload shape sanitizer (M6-4)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from algodesk.api import (
    Funds,
    InstrumentId,
    Position,
    Product,
    SafetyViolation,
    Side,
)

PROBE_GET_ALLOWLIST: frozenset[str] = frozenset(
    {
        "/user/profile",
        "/user/margins",
        "/orders",
        "/trades",
        "/portfolio/positions",
        "/portfolio/holdings",
        "/instruments",
    }
)


class ProbeTransport:
    """Read-only transport wrapper enforcing GET-only calls on PROBE_GET_ALLOWLIST."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Forward only GET requests to paths in PROBE_GET_ALLOWLIST."""
        m = str(method or "").upper()
        if m != "GET":
            raise SafetyViolation(
                what=f"Probe refused non-GET method {m!r} for {path!r}",
                where="venues/zerodha:probe",
                fix="Probe is strictly read-only and only allows GET requests",
            )
        if path not in PROBE_GET_ALLOWLIST:
            raise SafetyViolation(
                what=f"Probe refused path {path!r} outside read-only allow-list",
                where="venues/zerodha:probe",
                fix=f"Allowed paths: {sorted(PROBE_GET_ALLOWLIST)}",
            )
        _ = kwargs
        return self._inner.request("GET", path, is_order=False, is_read=True)

    def get(self, path: str) -> Any:
        """Perform an allow-listed GET request."""
        return self.request("GET", path)


def sanitize_shape(obj: Any) -> Any:
    """Convert a JSON payload into field names and type names only (never values or ids)."""
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, int):
        return "int"
    if isinstance(obj, float):
        return "float"
    if isinstance(obj, str):
        return "str"
    if isinstance(obj, Mapping):
        return {str(k): sanitize_shape(v) for k, v in sorted(obj.items(), key=lambda x: str(x[0]))}
    if isinstance(obj, Sequence):
        if not obj:
            return []
        first = sanitize_shape(obj[0])
        if isinstance(first, dict):
            merged: dict[str, Any] = dict(first)
            for item in obj[1:10]:
                s_item = sanitize_shape(item)
                if isinstance(s_item, dict):
                    for k, v in s_item.items():
                        if k not in merged:
                            merged[k] = v
            return [merged]
        return [first]
    return type(obj).__name__


def _resolve_inst_id(exchange: str, tradingsymbol: str) -> InstrumentId:
    ex_u = (exchange or "NSE").upper()
    ts_u = (tradingsymbol or "UNKNOWN").upper()
    seg = "FUT" if ex_u in ("NFO", "BFO", "CDS", "BCD", "MCX") else "EQ"
    return InstrumentId(f"{ex_u}:{seg}:{ts_u}")


def _parse_positions_payload(data: Any, problems: list[str]) -> tuple[list[Position], int]:
    if not isinstance(data, Mapping):
        if data is not None:
            problems.append(f"positions payload expected mapping, got {type(data).__name__}")
        return [], 0
    seen: dict[tuple[str, str], Position] = {}
    total_rows = 0
    for book in ("net", "day"):
        rows = data.get(book)
        if rows is None:
            continue
        if not isinstance(rows, list):
            problems.append(f"positions.{book} expected list, got {type(rows).__name__}")
            continue
        for idx, raw in enumerate(rows):
            if not isinstance(raw, Mapping):
                problems.append(f"positions.{book}[{idx}] expected mapping")
                continue
            total_rows += 1
            try:
                qty = int(raw.get("quantity") or 0)
                if qty == 0:
                    continue
                exch = str(raw.get("exchange") or "NSE")
                tsym = str(raw.get("tradingsymbol") or "")
                inst_id = _resolve_inst_id(exch, tsym)
                prod_raw = str(raw.get("product") or "CNC").upper()
                product = Product(prod_raw) if prod_raw in ("CNC", "MIS", "NRML") else Product.CNC
                key = (str(inst_id), product.value)
                if key not in seen:
                    seen[key] = Position(
                        instrument=inst_id,
                        product=product,
                        qty=qty,
                        avg_price=Decimal(str(raw.get("average_price") or 0)),
                        realized=Decimal(str(raw.get("realised") or 0)),
                        unrealized=Decimal(str(raw.get("unrealised") or 0)),
                    )
            except Exception as exc:
                problems.append(f"positions.{book}[{idx}] parse error: {type(exc).__name__}")
    return list(seen.values()), total_rows


def _parse_funds_payload(data: Any, problems: list[str]) -> Funds:
    if not isinstance(data, Mapping):
        if data is not None:
            problems.append(f"margins payload expected mapping, got {type(data).__name__}")
        return Funds(available=Decimal("0"), used=Decimal("0"))
    avail_total = Decimal("0")
    util_total = Decimal("0")
    for seg in ("equity", "commodity"):
        block = data.get(seg)
        if not isinstance(block, Mapping):
            continue
        try:
            avail_map = block.get("available")
            if isinstance(avail_map, Mapping):
                avail_total += Decimal(str(avail_map.get("live_balance") or 0))
            util_map = block.get("utilised")
            if isinstance(util_map, Mapping):
                util_total += Decimal(str(util_map.get("debits") or 0))
        except Exception as exc:
            problems.append(f"margins.{seg} parse error: {type(exc).__name__}")
    return Funds(available=avail_total, used=util_total)


def run_zerodha_probe(
    transport: Any,
    translator: Any,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run read-only probe across allow-listed GET endpoints and return sanitized report."""
    probe_tp = ProbeTransport(transport)
    ts = (now_fn or (lambda: datetime.now(UTC)))()
    parse_problems: list[str] = []
    shapes: dict[str, Any] = {}

    profile = probe_tp.get("/user/profile")
    shapes["/user/profile"] = sanitize_shape(profile)

    margins = probe_tp.get("/user/margins")
    shapes["/user/margins"] = sanitize_shape(margins)
    broker_funds = _parse_funds_payload(margins, parse_problems)

    orders_raw = probe_tp.get("/orders")
    shapes["/orders"] = sanitize_shape(orders_raw)
    broker_orders: list[dict[str, Any]] = []
    if isinstance(orders_raw, list):
        for idx, raw in enumerate(orders_raw):
            if not isinstance(raw, Mapping):
                parse_problems.append(f"orders[{idx}] expected mapping")
                continue
            try:
                parsed = translator.parse_order(raw)
                side_raw = str(raw.get("transaction_type") or "").upper()
                side = Side(side_raw) if side_raw in ("BUY", "SELL") else None
                prod_raw = str(raw.get("product") or "").upper()
                product = Product(prod_raw) if prod_raw in ("CNC", "MIS", "NRML") else None
                broker_orders.append(
                    {
                        "order_id": str(raw.get("order_id") or ""),
                        "tag": str(raw.get("tag") or "").strip(),
                        "client_ref": parsed.client_ref,
                        "is_ours": False,
                        "instrument": _resolve_inst_id(
                            str(raw.get("exchange") or "NSE"),
                            str(raw.get("tradingsymbol") or ""),
                        ),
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
            except Exception as exc:
                parse_problems.append(f"orders[{idx}] parse error: {type(exc).__name__}")
    elif orders_raw is not None:
        parse_problems.append(f"orders expected list, got {type(orders_raw).__name__}")

    trades_raw = probe_tp.get("/trades")
    shapes["/trades"] = sanitize_shape(trades_raw)
    trades_count = 0
    if isinstance(trades_raw, list):
        for idx, raw in enumerate(trades_raw):
            if not isinstance(raw, Mapping):
                parse_problems.append(f"trades[{idx}] expected mapping")
                continue
            try:
                translator.parse_trade(raw)
                trades_count += 1
            except Exception as exc:
                parse_problems.append(f"trades[{idx}] parse error: {type(exc).__name__}")
    elif trades_raw is not None:
        parse_problems.append(f"trades expected list, got {type(trades_raw).__name__}")

    positions_raw = probe_tp.get("/portfolio/positions")
    shapes["/portfolio/positions"] = sanitize_shape(positions_raw)
    broker_positions, pos_rows_count = _parse_positions_payload(positions_raw, parse_problems)

    holdings_raw = probe_tp.get("/portfolio/holdings")
    shapes["/portfolio/holdings"] = sanitize_shape(holdings_raw)
    holdings_count = len(holdings_raw) if isinstance(holdings_raw, list) else 0
    if holdings_raw is not None and not isinstance(holdings_raw, list):
        parse_problems.append(f"holdings expected list, got {type(holdings_raw).__name__}")

    inst_dump: dict[str, Any] = {"reachable": False, "status_code": None}
    try:
        probe_tp.get("/instruments")
        inst_dump = {"reachable": True, "status_code": 200}
    except Exception as exc:
        inst_dump = {
            "reachable": False,
            "status_code": getattr(exc, "http_status", None),
            "error_type": getattr(exc, "error_type", type(exc).__name__),
        }

    sanitized_report: dict[str, Any] = {
        "timestamp": ts.isoformat(),
        "counts": {
            "orders": len(broker_orders),
            "trades": trades_count,
            "positions": pos_rows_count,
            "holdings": holdings_count,
        },
        "instruments_dump": inst_dump,
        "parse_problems": parse_problems,
        "shapes": shapes,
    }
    recon_inputs = {
        "broker_orders": broker_orders,
        "broker_positions": broker_positions,
        "broker_funds": broker_funds,
    }
    return sanitized_report, recon_inputs
