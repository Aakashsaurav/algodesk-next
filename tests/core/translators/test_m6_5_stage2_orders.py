"""M6-5 tests: Stage 2 Zerodha order types, GTT translator, venue routing, and capability matrix."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from algodesk.api import (
    AutosliceResult,
    GttEvent,
    GttLegSpec,
    GttSpec,
    Instrument,
    Mode,
    NotSupported,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    PluginContext,
    Product,
    RiskDecision,
    Side,
    SystemClock,
    TranslationError,
    Validity,
)
from algodesk.api.manifest import parse_manifest
from algodesk.oms.manager import OrderManager


class _FakeSecrets:
    def get(self, name: str) -> str:
        return os.environ[f"ALGODESK_SECRET_{name}"]

    def set(self, name: str, value: str) -> None:
        os.environ[f"ALGODESK_SECRET_{name}"] = value

    def names(self) -> list[str]:
        return []


try:
    import tomllib
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]


REPO_ROOT = Path(__file__).resolve().parents[3]
TRANSLATOR_DIR = REPO_ROOT / "plugins" / "translators" / "zerodha"
VENUE_DIR = REPO_ROOT / "plugins" / "venues" / "zerodha"
SIM_DIR = REPO_ROOT / "plugins" / "venues" / "sim"
ZERODHA_PARAMS_TOML = REPO_ROOT / "config" / "params" / "zerodha.toml"


class _TomlParams:
    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values

    def get(self, name: str, scope: str | None = None) -> Any:
        _ = scope
        return self._values.get(name)


def _make_params(overrides: dict[str, Any] | None = None) -> _TomlParams:
    raw = tomllib.loads(ZERODHA_PARAMS_TOML.read_text(encoding="utf-8"))
    values: dict[str, Any] = {
        item["name"]: item["default"] for item in raw.get("param", []) if "name" in item
    }
    if overrides:
        values.update(overrides)
    return _TomlParams(values)


def _load_translator(params: dict[str, Any] | None = None) -> Any:
    import importlib.util
    import sys

    pkg_name = "_test_m6_5_zerodha_translator"
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            TRANSLATOR_DIR / "plugin.py",
            submodule_search_locations=[str(TRANSLATOR_DIR)],
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = pkg_name
        sys.modules[pkg_name] = mod
        spec.loader.exec_module(mod)
    else:
        mod = sys.modules[pkg_name]
    manifest = parse_manifest(
        tomllib.loads((TRANSLATOR_DIR / "plugin.toml").read_text(encoding="utf-8")),
        source=str(TRANSLATOR_DIR / "plugin.toml"),
    )
    ctx = PluginContext(
        run_id="test",
        mode=Mode.PAPER,
        params=_make_params(params),
        journal=_MemJournal(),
        secrets=_FakeSecrets(),
    )
    return mod.ZerodhaTranslator(manifest, {}, ctx)


def _load_sim(tmp_path: Path) -> Any:
    import importlib.util
    import sys

    pkg_name = "_test_m6_5_sim_venue"
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            SIM_DIR / "__init__.py"
            if (SIM_DIR / "__init__.py").exists()
            else SIM_DIR / "plugin.py",
            submodule_search_locations=[str(SIM_DIR)],
        )
        assert spec is not None and spec.loader is not None
        pkg_mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg_mod
        spec.loader.exec_module(pkg_mod)
    plugin_mod = importlib.import_module(f"{pkg_name}.plugin")
    manifest = parse_manifest(
        tomllib.loads((SIM_DIR / "plugin.toml").read_text(encoding="utf-8")),
        source=str(SIM_DIR / "plugin.toml"),
    )
    ctx = PluginContext(
        run_id="test",
        mode=Mode.PAPER,
        params=_make_params(),
        journal=_MemJournal(),
        secrets=_FakeSecrets(),
        state_dir=tmp_path,
    )
    return plugin_mod.SimVenuePlugin(manifest, {}, ctx)


def _eq_inst(symbol: str = "SBIN", lot_size: int = 1, tick: str = "0.05") -> Instrument:
    return Instrument(
        exchange="NSE",
        segment="EQ",
        symbol=symbol,
        lot_size=lot_size,
        tick_size=Decimal(tick),
        trading_symbol=symbol,
    )


def _make_zerodha_venue(
    tmp_path: Path,
    handler: Any,
    *,
    params: dict[str, Any] | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> Any:
    if monkeypatch is not None:
        monkeypatch.setenv("ALGODESK_SECRET_ZERODHA_API_KEY", "test_key_123")
        monkeypatch.setenv("ALGODESK_SECRET_ZERODHA_ACCESS_TOKEN", "test_tok_456")
    translator = _load_translator(params)

    manifest = parse_manifest(
        tomllib.loads((VENUE_DIR / "plugin.toml").read_text(encoding="utf-8")),
        source=str(VENUE_DIR / "plugin.toml"),
    )
    import importlib.util
    import sys

    pkg_name = "_test_m6_5_zerodha_venue"
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            VENUE_DIR / "__init__.py",
            submodule_search_locations=[str(VENUE_DIR)],
        )
        assert spec is not None and spec.loader is not None
        pkg_mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg_mod
        spec.loader.exec_module(pkg_mod)
    plugin_mod = importlib.import_module(f"{pkg_name}.plugin")
    venue_cls = plugin_mod.ZerodhaVenuePlugin

    ctx = PluginContext(
        run_id="test",
        mode=Mode.LIVE,
        params=_make_params(params),
        journal=_MemJournal(),
        secrets=_FakeSecrets(),
        translator=translator,
        state_dir=tmp_path,
    )
    return venue_cls(
        manifest,
        {
            "api_key": "secret:ZERODHA_API_KEY",
            "access_token": "secret:ZERODHA_ACCESS_TOKEN",
            "base_url": "https://api.kite.trade",
        },
        ctx,
        http_transport=httpx.MockTransport(handler),
    )


class _MemJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any], *, durable: bool = False) -> int:
        _ = durable
        self.events.append((kind, dict(payload)))
        return len(self.events)


# ---------------------------------------------------------------------------
# 1. TTL validity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ttl_minutes", [1, 2, 15, 60, 375])
def test_ttl_valid_builds_expected_form(ttl_minutes: int) -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        product=Product.CNC,
        validity=Validity.TTL,
        extensions={"zerodha.validity_ttl": ttl_minutes},
    )
    req = tr.build(spec, "run1-1", inst)
    assert req.path == "/orders/regular"
    assert req.form["validity"] == "TTL"
    assert req.form["validity_ttl"] == str(ttl_minutes)


@pytest.mark.parametrize("bad_ttl", [0, -1, -100, True, False, "5", 1.5, None])
def test_ttl_invalid_minutes_rejected(bad_ttl: Any) -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        validity=Validity.TTL,
        extensions={"zerodha.validity_ttl": bad_ttl},
    )
    with pytest.raises(TranslationError, match="validity_ttl"):
        tr.build(spec, "run1-1", inst)


def test_ttl_missing_extension_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        validity=Validity.TTL,
    )
    with pytest.raises(TranslationError, match="validity_ttl"):
        tr.build(spec, "run1-1", inst)


def test_validity_ttl_extension_with_day_validity_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        validity=Validity.DAY,
        extensions={"zerodha.validity_ttl": 5},
    )
    with pytest.raises(TranslationError, match="only valid when validity is TTL"):
        tr.build(spec, "run1-1", inst)


# ---------------------------------------------------------------------------
# 2. Iceberg orders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("legs", "leg_qty", "total_qty"),
    [(2, 50, 100), (5, 200, 1000), (10, 10, 100), (50, 2, 100)],
)
def test_iceberg_valid_builds_expected_form(legs: int, leg_qty: int, total_qty: int) -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=total_qty,
        type=OrderType.LIMIT,
        price=Decimal("463.00"),
        product=Product.CNC,
        validity=Validity.TTL,
        extensions={
            "zerodha.validity_ttl": 2,
            "zerodha.iceberg_legs": legs,
            "zerodha.iceberg_quantity": leg_qty,
        },
    )
    req = tr.build(spec, "run1-1", inst)
    assert req.method == "POST"
    assert req.path == "/orders/iceberg"
    assert req.form["variety"] == "iceberg"
    assert req.form["iceberg_legs"] == str(legs)
    assert req.form["iceberg_quantity"] == str(leg_qty)
    assert req.form["quantity"] == str(total_qty)
    assert req.form["validity"] == "TTL"
    assert req.form["validity_ttl"] == "2"


@pytest.mark.parametrize("bad_legs", [0, 1, 51, 100, -2, True, "5"])
def test_iceberg_invalid_legs_bounds_rejected(bad_legs: Any) -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=100,
        type=OrderType.LIMIT,
        price=Decimal("463.00"),
        extensions={"zerodha.iceberg_legs": bad_legs, "zerodha.iceberg_quantity": 20},
    )
    with pytest.raises(TranslationError, match="iceberg_legs"):
        tr.build(spec, "run1-1", inst)


def test_iceberg_legs_times_qty_mismatch_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1000,
        type=OrderType.LIMIT,
        price=Decimal("463.00"),
        extensions={"zerodha.iceberg_legs": 5, "zerodha.iceberg_quantity": 100},
    )
    with pytest.raises(TranslationError, match="must equal total quantity"):
        tr.build(spec, "run1-1", inst)


def test_iceberg_leg_qty_not_multiple_of_lot_size_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst(lot_size=25)
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=100,
        type=OrderType.LIMIT,
        price=Decimal("463.00"),
        extensions={"zerodha.iceberg_legs": 5, "zerodha.iceberg_quantity": 20},
    )
    with pytest.raises(TranslationError, match="multiple of lot_size"):
        tr.build(spec, "run1-1", inst)


def test_iceberg_missing_one_field_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    for ext in ({"zerodha.iceberg_legs": 5}, {"zerodha.iceberg_quantity": 20}):
        spec = OrderSpec(
            instrument=inst.id,
            side=Side.BUY,
            qty=100,
            type=OrderType.LIMIT,
            price=Decimal("463.00"),
            extensions=ext,
        )
        with pytest.raises(TranslationError, match="requires both"):
            tr.build(spec, "run1-1", inst)


# ---------------------------------------------------------------------------
# 3. Cover orders (CO), AMO, Auction, Conflicts, Unknown extensions
# ---------------------------------------------------------------------------


def test_cover_order_valid_limit_and_market() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec_limit = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        trigger_price=Decimal("495.00"),
        product=Product.MIS,
        extensions={"zerodha.cover": True},
    )
    req = tr.build(spec_limit, "run1-1", inst)
    assert req.path == "/orders/co"
    assert req.form["variety"] == "co"
    assert req.form["price"] == "500"
    assert req.form["trigger_price"] == "495"

    spec_mkt = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.MARKET,
        trigger_price=Decimal("495.00"),
        product=Product.MIS,
        extensions={"zerodha.cover": {"trigger_price": "495.00"}},
    )
    req_m = tr.build(spec_mkt, "run1-2", inst)
    assert req_m.path == "/orders/co"
    assert req_m.form["trigger_price"] == "495"
    assert req_m.form["market_protection"] == "-1"


def test_cover_order_missing_trigger_price_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        product=Product.MIS,
        extensions={"zerodha.cover": True},
    )
    with pytest.raises(TranslationError, match="trigger_price"):
        tr.build(spec, "run1-1", inst)


def test_cover_order_unknown_subkey_rejected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        trigger_price=Decimal("495.00"),
        extensions={"zerodha.cover": {"bogus": 1}},
    )
    with pytest.raises(TranslationError, match="Unknown keys in zerodha.cover"):
        tr.build(spec, "run1-1", inst)


def test_amo_valid_and_invalid() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=5,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        extensions={"zerodha.amo": True},
    )
    req = tr.build(spec, "run1-1", inst)
    assert req.path == "/orders/amo"
    assert req.form["variety"] == "amo"

    bad = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=5,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        extensions={"zerodha.amo": "yes"},
    )
    with pytest.raises(TranslationError, match="zerodha.amo must be a bool"):
        tr.build(bad, "run1-2", inst)


def test_auction_valid_and_invalid() -> None:
    tr = _load_translator()
    inst = _eq_inst("BHEL")
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.SELL,
        qty=60,
        type=OrderType.LIMIT,
        price=Decimal("85.00"),
        product=Product.CNC,
        extensions={"zerodha.auction_number": "22"},
    )
    req = tr.build(spec, "run1-1", inst)
    assert req.path == "/orders/auction"
    assert req.form["variety"] == "auction"
    assert req.form["auction_number"] == "22"

    for bad_num in ("", "   ", 22, None):
        bad = OrderSpec(
            instrument=inst.id,
            side=Side.SELL,
            qty=60,
            type=OrderType.LIMIT,
            price=Decimal("85.00"),
            extensions={"zerodha.auction_number": bad_num},
        )
        with pytest.raises(TranslationError, match="auction_number"):
            tr.build(bad, "run1-2", inst)


def test_conflicting_varieties_and_unknown_extensions_collected() -> None:
    tr = _load_translator()
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=100,
        type=OrderType.LIMIT,
        price=Decimal("500.00"),
        extensions={
            "zerodha.amo": True,
            "zerodha.auction_number": "22",
            "zerodha.unknown_key": 123,
        },
    )
    with pytest.raises(TranslationError) as exc_info:
        tr.build(spec, "run1-1", inst)
    msg = str(exc_info.value)
    assert "Conflicting order varieties" in msg
    assert "Unknown extension key 'zerodha.unknown_key'" in msg


# ---------------------------------------------------------------------------
# 4. Autoslice build & parse_autoslice
# ---------------------------------------------------------------------------


def test_autoslice_default_off_and_extension_override() -> None:
    tr_off = _load_translator()
    inst = _eq_inst()
    spec_default = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.MARKET,
    )
    assert "autoslice" not in tr_off.build(spec_default, "run1-1", inst).form

    spec_on = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.MARKET,
        extensions={"zerodha.autoslice": True},
    )
    tr_on_req = tr_off.build(spec_on, "run1-2", inst)
    assert tr_on_req.form["autoslice"] == "true"

    tr_param_on = _load_translator({"zerodha.autoslice": True})
    assert tr_param_on.build(spec_default, "run1-3", inst).form["autoslice"] == "true"


def test_parse_autoslice_partial_failure_and_all_failed() -> None:
    tr = _load_translator()
    from plugins.translators.zerodha.fixtures import SAMPLE_AUTOSLICE_PARTIAL_RESPONSE

    res: AutosliceResult = tr.parse_autoslice(
        SAMPLE_AUTOSLICE_PARTIAL_RESPONSE, client_ref="run1-1"
    )
    assert res.parent_order_id == "1914227164488687616"
    assert len(res.slices) == 4
    assert len(res.events) == 4
    assert res.succeeded_ids == (
        "1914227164534824960",
        "1914227164580962304",
        "1914227164681625600",
    )
    assert res.failed_count == 1
    assert res.partial_failure is True
    assert res.all_failed is False
    assert res.events[2].state == OrderState.REJECTED
    assert "Insufficient funds" in res.events[2].reason

    all_fail = tr.parse_autoslice(
        {"order_id": "1", "children": [{"error": {"code": 400, "message": "Rejected"}}]},
        client_ref="run1-2",
    )
    assert all_fail.all_failed is True
    assert all_fail.partial_failure is False


@pytest.mark.parametrize(
    ("raw_status", "expected_state"),
    [
        ("AMO REQ RECEIVED", OrderState.SUBMITTED),
        ("MODIFIED", OrderState.ACKNOWLEDGED),
        ("TRIGGER PENDING", OrderState.ACKNOWLEDGED),
        ("UNKNOWN_NEW_STATUS", OrderState.UNKNOWN),
    ],
)
def test_parse_order_stage2_and_interim_statuses(
    raw_status: str, expected_state: OrderState
) -> None:
    tr = _load_translator()
    ev = tr.parse_order(
        {
            "order_id": "123",
            "variety": "amo",
            "status": raw_status,
            "filled_quantity": 0,
            "pending_quantity": 1,
            "cancelled_quantity": 0,
            "average_price": 0,
        }
    )
    assert ev.state == expected_state


# ---------------------------------------------------------------------------
# 5. GTT (translator only)
# ---------------------------------------------------------------------------


def test_build_gtt_single_and_two_leg_limit() -> None:
    tr = _load_translator()
    single = GttSpec(
        gtt_type="single",
        exchange="NSE",
        tradingsymbol="INFY",
        trigger_values=(Decimal("702.0"),),
        last_price=Decimal("798.0"),
        orders=(
            GttLegSpec(
                exchange="NSE",
                tradingsymbol="INFY",
                side=Side.BUY,
                qty=1,
                order_type=OrderType.LIMIT,
                product=Product.CNC,
                price=Decimal("702.5"),
            ),
        ),
    )
    req1 = tr.build_gtt(single)
    assert req1.method == "POST"
    assert req1.path == "/gtt/triggers"
    assert req1.form["type"] == "single"
    assert json.loads(req1.form["condition"])["trigger_values"] == [702.0]
    assert len(json.loads(req1.form["orders"])) == 1

    two_leg = GttSpec(
        gtt_type="two-leg",
        exchange="NSE",
        tradingsymbol="INFY",
        trigger_values=(Decimal("702.0"), Decimal("798.0")),
        last_price=Decimal("742.0"),
        orders=(
            GttLegSpec("NSE", "INFY", Side.SELL, 1, OrderType.LIMIT, Product.CNC, Decimal("702.5")),
            GttLegSpec("NSE", "INFY", Side.SELL, 1, OrderType.LIMIT, Product.CNC, Decimal("798.5")),
        ),
        trigger_id=123,
    )
    req2 = tr.build_gtt(two_leg)
    assert req2.method == "PUT"
    assert req2.path == "/gtt/triggers/123"
    assert req2.form["type"] == "two-leg"
    assert len(json.loads(req2.form["orders"])) == 2


@pytest.mark.parametrize("bad_ot", [OrderType.MARKET, OrderType.STOP_MARKET, "MARKET", "SL-M"])
def test_build_gtt_market_leg_raises_not_supported(bad_ot: Any) -> None:
    tr = _load_translator()
    spec = GttSpec(
        gtt_type="single",
        exchange="NSE",
        tradingsymbol="INFY",
        trigger_values=(Decimal("702.0"),),
        last_price=Decimal("798.0"),
        orders=(GttLegSpec("NSE", "INFY", Side.SELL, 1, bad_ot, Product.CNC, Decimal("702.5")),),
    )
    with pytest.raises(NotSupported, match="only LIMIT is documented"):
        tr.build_gtt(spec)


def test_build_gtt_invalid_inputs_collected() -> None:
    tr = _load_translator()
    spec = GttSpec(
        gtt_type="two-leg",
        exchange="BADEX",
        tradingsymbol="",
        trigger_values=(Decimal("702.0"),),  # wrong count for two-leg
        last_price=None,
        orders=(GttLegSpec("NSE", "INFY", Side.BUY, 0, OrderType.LIMIT, "MTF", None),),
    )
    with pytest.raises(TranslationError) as exc_info:
        tr.build_gtt(spec)
    msg = str(exc_info.value)
    assert "last_price" in msg
    assert "requires 2 trigger_values" in msg
    assert "requires 2 order(s)" in msg


def test_parse_gtt_single_and_two_leg_triggered() -> None:
    tr = _load_translator()
    from plugins.translators.zerodha.fixtures import SAMPLE_GTT_SINGLE, SAMPLE_GTT_TWO_LEG_TRIGGERED

    ev1: GttEvent = tr.parse_gtt(SAMPLE_GTT_SINGLE)
    assert ev1.trigger_id == 112127
    assert ev1.gtt_type == "single"
    assert ev1.status == "active"
    assert ev1.trigger_values == (Decimal("702"),)
    assert ev1.orders[0].order_result is None

    ev2: GttEvent = tr.parse_gtt(SAMPLE_GTT_TWO_LEG_TRIGGERED)
    assert ev2.trigger_id == 105099
    assert ev2.status == "triggered"
    assert ev2.orders[1].triggered_at == Decimal("103.7")
    assert ev2.orders[1].order_result is not None
    assert ev2.orders[1].order_result.status == "failed"


@pytest.mark.parametrize(
    "status", ["active", "triggered", "disabled", "expired", "cancelled", "rejected", "deleted"]
)
def test_parse_gtt_all_documented_statuses(status: str) -> None:
    tr = _load_translator()
    from plugins.translators.zerodha.fixtures import SAMPLE_GTT_SINGLE

    payload = dict(SAMPLE_GTT_SINGLE)
    payload["status"] = status
    assert tr.parse_gtt(payload).status == status


# ---------------------------------------------------------------------------
# 6. Venue Stage 2 routing, modify/cancel rules, GTT NotSupported, SessionRunner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ext", "expected_path"),
    [
        ({"zerodha.amo": True}, "/orders/amo"),
        ({"zerodha.iceberg_legs": 2, "zerodha.iceberg_quantity": 5}, "/orders/iceberg"),
        ({"zerodha.cover": True}, "/orders/co"),
        ({"zerodha.auction_number": "22"}, "/orders/auction"),
    ],
)
def test_venue_places_and_cancels_by_stored_variety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ext: dict[str, Any],
    expected_path: str,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "OID-99"}})
        if req.method == "DELETE":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "OID-99"}})
        return httpx.Response(404, json={"status": "error", "message": "not found"})

    venue = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    inst = _eq_inst()
    venue.configure([inst])
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.LIMIT,
        price=Decimal("100.00"),
        trigger_price=Decimal("95.00") if "zerodha.cover" in ext else None,
        extensions=ext,
    )
    ack = asyncio.run(venue.place(spec, "run1-1"))
    assert ack.accepted is True
    c_ack = asyncio.run(venue.cancel("run1-1"))
    assert c_ack.accepted is True
    assert calls == [("POST", expected_path), ("DELETE", f"{expected_path}/OID-99")]


def test_venue_modify_rules_for_co_and_auction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "OID-1"}})

    venue = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    inst = _eq_inst()
    venue.configure([inst])

    co_spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=5,
        type=OrderType.LIMIT,
        price=Decimal("100.00"),
        trigger_price=Decimal("95.00"),
        extensions={"zerodha.cover": True},
    )
    asyncio.run(venue.place(co_spec, "run1-1"))
    ok_mod = asyncio.run(venue.modify("run1-1", price=Decimal("101.00")))
    assert ok_mod.accepted is True
    with pytest.raises(NotSupported, match="Cover order"):
        asyncio.run(venue.modify("run1-1", quantity=10))

    auc_spec = OrderSpec(
        instrument=inst.id,
        side=Side.SELL,
        qty=5,
        type=OrderType.LIMIT,
        price=Decimal("100.00"),
        extensions={"zerodha.auction_number": "22"},
    )
    asyncio.run(venue.place(auc_spec, "run1-2"))
    with pytest.raises(NotSupported, match="auction"):
        asyncio.run(venue.modify("run1-2", price=Decimal("101.00")))


def test_venue_autoslice_partial_failure_persists_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from plugins.translators.zerodha.fixtures import SAMPLE_AUTOSLICE_PARTIAL_RESPONSE

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"status": "success", "data": SAMPLE_AUTOSLICE_PARTIAL_RESPONSE}
        )

    venue = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    inst = _eq_inst()
    venue.configure([inst])
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=100,
        type=OrderType.MARKET,
        extensions={"zerodha.autoslice": True},
    )
    ack = asyncio.run(venue.place(spec, "run1-1"))
    assert ack.accepted is True
    assert ack.venue_ref == "1914227164534824960"
    assert len(venue._orders["run1-1"]["child_order_ids"]) == 3
    events = venue.drain_events(force_poll=False)
    assert any(e.state == OrderState.REJECTED for e in events)


def test_venue_gtt_methods_raise_not_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {}})

    venue = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    assert venue.supports("gtt_orders") is False
    for fn in (venue.place_gtt, venue.modify_gtt, venue.cancel_gtt, venue.gtts):
        with pytest.raises(NotSupported, match="gtt_orders"):
            fn()


def test_live_order_manager_iceberg_and_amo_against_fake_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_connect(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Real network socket connection attempted during test")

    monkeypatch.setattr(socket.socket, "connect", _no_connect)
    monkeypatch.setattr(socket, "create_connection", _no_connect)

    placed_paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            placed_paths.append(req.url.path)
            return httpx.Response(
                200, json={"status": "success", "data": {"order_id": f"OID-{len(placed_paths)}"}}
            )
        if req.method == "GET" and req.url.path == "/orders":
            return httpx.Response(200, json={"status": "success", "data": []})
        return httpx.Response(200, json={"status": "success", "data": {}})

    venue = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    inst = _eq_inst()
    venue.configure([inst])
    journal = _MemJournal()
    oms = OrderManager(
        bus=None,
        journal=journal,
        clock=SystemClock(),
        venue=venue,
        fee_engine=None,
        schedule=None,
        params=_make_params(),
        run_id="live-m65",
    )
    allow = RiskDecision(allow=True, reason="ok", rule="test")

    iceberg_spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=100,
        type=OrderType.LIMIT,
        price=Decimal("463.00"),
        validity=Validity.TTL,
        extensions={
            "zerodha.validity_ttl": 2,
            "zerodha.iceberg_legs": 5,
            "zerodha.iceberg_quantity": 20,
        },
    )
    amo_spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.LIMIT,
        price=Decimal("463.00"),
        extensions={"zerodha.amo": True},
    )
    o1 = asyncio.run(oms.submit(PlaceOrder(spec=iceberg_spec), allow))
    o2 = asyncio.run(oms.submit(PlaceOrder(spec=amo_spec), allow))
    assert o1.venue_ref == "OID-1"
    assert o2.venue_ref == "OID-2"
    assert placed_paths == ["/orders/iceberg", "/orders/amo"]


# ---------------------------------------------------------------------------
# 7. Sim rejects every Stage 2 type loudly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("validity", "extensions"),
    [
        (Validity.TTL, {"zerodha.validity_ttl": 5}),
        (Validity.DAY, {"zerodha.iceberg_legs": 2, "zerodha.iceberg_quantity": 5}),
        (Validity.DAY, {"zerodha.cover": True}),
        (Validity.DAY, {"zerodha.amo": True}),
        (Validity.DAY, {"zerodha.auction_number": "22"}),
        (Validity.DAY, {"zerodha.autoslice": True}),
        (Validity.DAY, {"custom.unknown": True}),
    ],
)
def test_sim_rejects_stage2_types_loudly(
    tmp_path: Path, validity: Validity, extensions: dict[str, Any]
) -> None:
    sim = _load_sim(tmp_path)
    inst = _eq_inst()
    sim.configure([inst.id])
    oms = OrderManager(
        bus=None,
        journal=_MemJournal(),
        clock=SystemClock(),
        venue=sim,
        fee_engine=None,
        schedule=None,
        params=_make_params(),
        run_id="sim-m65",
    )
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,
        type=OrderType.LIMIT,
        price=Decimal("100.00"),
        validity=validity,
        extensions=extensions,
    )
    with pytest.raises(NotSupported):
        asyncio.run(
            oms.submit(PlaceOrder(spec=spec), RiskDecision(allow=True, reason="ok", rule="test"))
        )


# ---------------------------------------------------------------------------
# 8. Capability manifest vs docs matrix consistency
# ---------------------------------------------------------------------------


def test_capability_manifests_match_docs_matrix() -> None:
    tr_manifest = tomllib.loads((TRANSLATOR_DIR / "plugin.toml").read_text(encoding="utf-8"))
    vn_manifest = tomllib.loads((VENUE_DIR / "plugin.toml").read_text(encoding="utf-8"))
    plugins_md = (REPO_ROOT / "docs" / "PLUGINS.md").read_text(encoding="utf-8")

    expected_true = (
        "validity_ttl",
        "iceberg_orders",
        "cover_orders",
        "amo_orders",
        "auction_orders",
        "autoslice",
    )
    for cap in expected_true:
        assert tr_manifest["capabilities"][cap] is True, f"translator missing {cap}=true"
        assert vn_manifest["capabilities"][cap] is True, f"venue missing {cap}=true"
        assert cap in plugins_md, f"docs/PLUGINS.md missing {cap}"

    for cap in ("gtt_orders", "bracket_orders", "product_mtf"):
        assert tr_manifest["capabilities"][cap] is False
        assert vn_manifest["capabilities"][cap] is False


def test_venue_stage2_variety_persists_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "OID-AMO-1"}})

    v1 = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    inst = _eq_inst()
    v1.configure([inst])
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=5,
        type=OrderType.LIMIT,
        price=Decimal("100.00"),
        extensions={"zerodha.amo": True},
    )
    assert asyncio.run(v1.place(spec, "run1-1")).accepted is True

    v2 = _make_zerodha_venue(
        tmp_path, handler, params={"zerodha.token_storage": "none"}, monkeypatch=monkeypatch
    )
    assert asyncio.run(v2.cancel("run1-1")).accepted is True
    assert calls == [("POST", "/orders/amo"), ("DELETE", "/orders/amo/OID-AMO-1")]
