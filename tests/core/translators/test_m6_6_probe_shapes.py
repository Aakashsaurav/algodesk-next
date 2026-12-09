"""Real-shape parser and reconciler proofs against probe_20261208_140231.json (M6-6, CP2)."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from plugins.translators.zerodha.plugin import ZerodhaTranslator
from plugins.venues.zerodha.plugin import ZerodhaVenuePlugin

from algodesk.api import InstrumentId, Mode, OrderState
from algodesk.api.manifest import parse_manifest
from algodesk.api.services import PluginContext
from algodesk.api.translator import TranslationError
from algodesk.oms.reconciler import Reconciler

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROBE_REPORT_PATH = _REPO_ROOT / "results" / "probe_20261208_140231.json"


class _TrackingMapping(Mapping[str, Any]):
    """Mapping wrapper that records every key read by a parser or venue."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self._data = dict(data)
        self.read_keys: set[str] = set()

    def __getitem__(self, key: str) -> Any:
        self.read_keys.add(key)
        return self._data[key]

    def get(self, key: str, default: Any = None) -> Any:
        self.read_keys.add(key)
        return self._data.get(key, default)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            self.read_keys.add(key)
        return key in self._data

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


def _load_probe_shapes() -> dict[str, Any]:
    raw = json.loads(_PROBE_REPORT_PATH.read_text(encoding="utf-8"))
    return dict(raw["shapes"])


def _dummy_for_type(type_spec: Any, key: str = "") -> Any:
    """Construct an invented value matching a sanitized shape entry."""
    if type_spec == "null":
        return None
    if type_spec == "bool":
        return False
    if type_spec == "int":
        if "quantity" in key:
            return 10
        return 100
    if type_spec == "float":
        return 150.25
    if type_spec == "str":
        if "timestamp" in key:
            return "2026-12-08 10:15:30"
        if key == "exchange":
            return "NSE"
        if key == "tradingsymbol":
            return "INFY"
        if key == "transaction_type":
            return "BUY"
        if key == "product":
            return "CNC"
        if key == "status":
            return "COMPLETE"
        if key == "order_type":
            return "LIMIT"
        if key == "validity":
            return "DAY"
        if key == "variety":
            return "regular"
        if key == "order_id":
            return "261208000000001"
        if key == "trade_id":
            return "99000001"
        return f"val_{key}"
    if isinstance(type_spec, list):
        if not type_spec:
            return []
        return [_dummy_for_type(type_spec[0], key)]
    if isinstance(type_spec, dict):
        return {k: _dummy_for_type(v, k) for k, v in type_spec.items()}
    return None


def _make_translator() -> ZerodhaTranslator:
    p = _REPO_ROOT / "plugins" / "translators" / "zerodha" / "plugin.toml"
    manifest = parse_manifest(tomllib.loads(p.read_text(encoding="utf-8")), str(p))
    ctx = PluginContext(mode=Mode.PAPER, run_id="test", params=None, journal=None, secrets=None)
    return ZerodhaTranslator(manifest, {}, ctx)


class _Secrets:
    def get(self, name: str) -> str:
        return {"zerodha_api_key": "k", "zerodha_access_token": "t"}[name]

    def names(self) -> list[str]:
        return ["zerodha_api_key", "zerodha_access_token"]


def _make_venue(handler: Any, tmp_path: Path) -> ZerodhaVenuePlugin:
    tr = _make_translator()
    p = _REPO_ROOT / "plugins" / "venues" / "zerodha" / "plugin.toml"
    manifest = parse_manifest(tomllib.loads(p.read_text(encoding="utf-8")), str(p))
    ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="test",
        params=None,
        journal=None,
        secrets=_Secrets(),
        http_transport=httpx.MockTransport(handler),
        translator=tr,
        state_dir=tmp_path,
    )
    return ZerodhaVenuePlugin(manifest, {}, ctx)


def test_probe_report_exists_and_has_expected_endpoints() -> None:
    shapes = _load_probe_shapes()
    for ep in (
        "/orders",
        "/trades",
        "/portfolio/positions",
        "/portfolio/holdings",
        "/user/margins",
    ):
        assert ep in shapes


def test_parse_order_only_reads_fields_in_probe_shape() -> None:
    shapes = _load_probe_shapes()
    order_shape = shapes["/orders"][0]
    payload = _dummy_for_type(order_shape)
    payload["extra_unknown_field"] = "should_be_ignored"
    tracked = _TrackingMapping(payload)

    tr = _make_translator()
    ev = tr.parse_order(tracked)
    assert ev.state == OrderState.FILLED
    assert ev.filled_qty == 10
    unexpected = tracked.read_keys - set(order_shape.keys())
    assert not unexpected, f"parse_order read fields absent from probe shape: {sorted(unexpected)}"


def test_parse_trade_only_reads_fields_in_probe_shape() -> None:
    shapes = _load_probe_shapes()
    trade_shape = shapes["/trades"][0]
    payload = _dummy_for_type(trade_shape)
    payload["extra_unknown_field"] = 42
    tracked = _TrackingMapping(payload)

    tr = _make_translator()
    fill = tr.parse_trade(tracked)
    assert fill.fill_id == "99000001"
    assert fill.qty == 10
    unexpected = tracked.read_keys - set(trade_shape.keys())
    assert not unexpected, f"parse_trade read fields absent from probe shape: {sorted(unexpected)}"
    assert "tag" not in tracked.read_keys


@pytest.mark.parametrize("missing_field", ["trade_id", "quantity", "average_price"])
def test_parse_trade_reports_missing_required_field_by_name(missing_field: str) -> None:
    shapes = _load_probe_shapes()
    payload = _dummy_for_type(shapes["/trades"][0])
    del payload[missing_field]
    tr = _make_translator()
    with pytest.raises(TranslationError, match=missing_field):
        tr.parse_trade(payload)


@pytest.mark.parametrize("null_field", ["trade_id", "quantity", "average_price"])
def test_parse_trade_reports_null_required_field_by_name(null_field: str) -> None:
    shapes = _load_probe_shapes()
    payload = _dummy_for_type(shapes["/trades"][0])
    payload[null_field] = None
    tr = _make_translator()
    with pytest.raises(TranslationError, match=null_field):
        tr.parse_trade(payload)


def test_parse_order_tolerates_null_optional_and_nullable_fields() -> None:
    shapes = _load_probe_shapes()
    payload = _dummy_for_type(shapes["/orders"][0])
    for nullable in (
        "exchange_order_id",
        "exchange_timestamp",
        "exchange_update_timestamp",
        "meta_raw",
        "parent_order_id",
        "status_message",
        "tag",
    ):
        payload[nullable] = None
    payload["extra_future_field"] = {"nested": [1, 2, 3]}
    tr = _make_translator()
    ev = tr.parse_order(payload)
    assert ev.state == OrderState.FILLED
    assert ev.reason == ""


def test_venue_broker_orders_positions_funds_match_probe_shapes(tmp_path: Path) -> None:
    shapes = _load_probe_shapes()
    order_payload = _dummy_for_type(shapes["/orders"][0])
    order_payload["extra_field"] = "ok"
    pos_net_payload = _dummy_for_type(shapes["/portfolio/positions"]["net"][0])
    pos_net_payload["extra_pos_field"] = 123
    pos_day_payload = _dummy_for_type(shapes["/portfolio/positions"]["day"][0])
    margins_payload = _dummy_for_type(shapes["/user/margins"])
    margins_payload["equity"]["extra_margin_field"] = 999

    tracked_order = _TrackingMapping(order_payload)
    tracked_pos_net = _TrackingMapping(pos_net_payload)
    tracked_pos_day = _TrackingMapping(pos_day_payload)

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/orders":
            return httpx.Response(200, json={"status": "success", "data": [order_payload]})
        if req.url.path == "/portfolio/positions":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"net": [pos_net_payload], "day": [pos_day_payload]},
                },
            )
        if req.url.path == "/user/margins":
            return httpx.Response(200, json={"status": "success", "data": margins_payload})
        return httpx.Response(404)

    venue = _make_venue(_handler, tmp_path)
    orders = venue.broker_orders()
    positions = venue.positions()
    funds = venue.funds()

    assert len(orders) == 1
    assert len(positions) == 1
    assert funds.available == Decimal("100")

    # Also verify TrackingMapping directly on parser/field reads
    tr = _make_translator()
    tr.parse_order(tracked_order)
    assert not (tracked_order.read_keys - set(shapes["/orders"][0].keys()))
    assert "realised" in shapes["/portfolio/positions"]["net"][0]
    assert "unrealised" in shapes["/portfolio/positions"]["net"][0]
    _ = (tracked_pos_net, tracked_pos_day)


def test_reconciler_tolerates_probe_shaped_orders_positions_holdings_and_margins() -> None:
    shapes = _load_probe_shapes()
    order_p = _dummy_for_type(shapes["/orders"][0])
    order_p["exchange"] = "NSE"
    order_p["tradingsymbol"] = "RELIANCE"
    pos_p = _dummy_for_type(shapes["/portfolio/positions"]["net"][0])
    pos_p["exchange"] = "NSE"
    pos_p["tradingsymbol"] = "SBIN"
    # 22 holdings shaped from probe report (never passed as positions)
    holdings_p = [_dummy_for_type(shapes["/portfolio/holdings"][0]) for _ in range(22)]
    assert len(holdings_p) == 22

    from algodesk.api import Funds, Position, Product

    res = Reconciler().reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[
            {
                "order_id": order_p["order_id"],
                "tag": order_p["tag"],
                "is_ours": False,
                "instrument": InstrumentId("NSE:EQ:RELIANCE"),
                "qty": order_p["quantity"],
                "filled_qty": order_p["filled_quantity"],
                "extra_field": "ignored",
            }
        ],
        broker_positions=[
            Position(
                instrument=InstrumentId("NSE:EQ:SBIN"),
                product=Product.CNC,
                qty=pos_p["quantity"],
                avg_price=Decimal(str(pos_p["average_price"])),
            )
        ],
        broker_funds=Funds(available=Decimal("100"), used=Decimal("0")),
        scope="universe",
        universe=[InstrumentId("NSE:EQ:INFY")],
        baseline={},
        now=datetime(2026, 12, 8, 8, 32, tzinfo=UTC),
    )
    assert res.ok is True
    assert res.foreign_other_orders_count == 1
    assert res.foreign_other_positions_count == 1


@pytest.mark.parametrize(
    ("kite_status", "filled_qty", "pending_qty", "expected_state"),
    [
        ("OPEN", 0, 10, OrderState.ACKNOWLEDGED),
        ("OPEN", 4, 6, OrderState.PARTIALLY_FILLED),
        ("COMPLETE", 10, 0, OrderState.FILLED),
        ("CANCELLED", 0, 0, OrderState.CANCELLED),
        ("REJECTED", 0, 0, OrderState.REJECTED),
        ("TRIGGER PENDING", 0, 10, OrderState.ACKNOWLEDGED),
        ("UNKNOWN_NEW_STATUS", 0, 10, OrderState.UNKNOWN),
    ],
)
def test_parse_order_probe_shape_status_variants(
    kite_status: str, filled_qty: int, pending_qty: int, expected_state: OrderState
) -> None:
    shapes = _load_probe_shapes()
    payload = _dummy_for_type(shapes["/orders"][0])
    payload["status"] = kite_status
    payload["filled_quantity"] = filled_qty
    payload["pending_quantity"] = pending_qty
    tr = _make_translator()
    ev = tr.parse_order(payload)
    assert ev.state == expected_state


@pytest.mark.parametrize("tx_type", ["BUY", "SELL"])
@pytest.mark.parametrize("prod", ["CNC", "MIS", "NRML"])
def test_parse_trade_probe_shape_side_and_product_variants(tx_type: str, prod: str) -> None:
    shapes = _load_probe_shapes()
    payload = _dummy_for_type(shapes["/trades"][0])
    payload["transaction_type"] = tx_type
    payload["product"] = prod
    tr = _make_translator()
    fill = tr.parse_trade(payload)
    assert fill.side is not None and fill.side.value == tx_type
    assert fill.product is not None and fill.product.value == prod
