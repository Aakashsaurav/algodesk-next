"""Comprehensive tests for M6-1: translator kind, OrderTranslator, and translators/zerodha."""

from __future__ import annotations

import itertools
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from algodesk.api.conformance import kind_problems, translator_problems
from algodesk.api.errors import ManifestError, NotSupported, SafetyViolation
from algodesk.api.kinds import API_VERSION, Mode, PluginKind
from algodesk.api.manifest import parse_manifest
from algodesk.api.market import Instrument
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
    OrderTranslator,
    RateLimited,
    TokenError,
    TranslationError,
    WireRequest,
)
from algodesk.registry.registry import PluginRegistry
from algodesk.registry.scaffold import scaffold_plugin

REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeParams:
    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self._values = values or {
            "zerodha.market_protection": -1,
            "zerodha.mcx_ioc_allowed": False,
        }

    def get(self, name: str, scope: str | None = None) -> Any:
        if name not in self._values:
            raise KeyError(name)
        return self._values[name]


class _FakeJournal:
    def append(self, kind: str, payload: Any, *, durable: bool = False) -> int:
        return 1


class _FakeSecrets:
    def get(self, name: str) -> str:
        raise KeyError(name)


def _ctx(mode: Mode = Mode.PAPER, params: dict[str, Any] | None = None) -> PluginContext:
    return PluginContext(
        mode=mode,
        run_id="test_m6_1",
        params=_FakeParams(params),
        journal=_FakeJournal(),
        secrets=_FakeSecrets(),
    )


def _load_zerodha(tmp_path: Path, mode: Mode = Mode.PAPER, params: dict[str, Any] | None = None):
    reg = PluginRegistry(
        root=REPO_ROOT,
        plugin_dirs=[REPO_ROOT / "plugins"],
        state_dir=tmp_path / "state",
    )
    reg.record_conformance(PluginKind.TRANSLATOR, "zerodha", suite="test")
    return reg.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=_ctx(mode, params))


def _eq_inst(symbol: str = "SBIN") -> Instrument:
    return Instrument(
        exchange="NSE",
        segment="EQ",
        symbol=symbol,
        lot_size=1,
        tick_size=Decimal("0.05"),
    )


# ---------------------------------------------------------------------------
# 1. Stage 1 matrix: 4 types x 3 products x 2 validities = 24 tests
# ---------------------------------------------------------------------------

_STAGE1_COMBOS = list(
    itertools.product(
        [OrderType.MARKET, OrderType.LIMIT, OrderType.STOP, OrderType.STOP_MARKET],
        [Product.CNC, Product.MIS, Product.NRML],
        [Validity.DAY, Validity.IOC],
    )
)


@pytest.mark.parametrize(("order_type", "product", "validity"), _STAGE1_COMBOS)
def test_stage1_order_matrix(
    tmp_path: Path,
    order_type: OrderType,
    product: Product,
    validity: Validity,
) -> None:
    tr = _load_zerodha(tmp_path)
    assert tr.supports(order_type, validity, product) is True
    inst = _eq_inst()
    price = Decimal("420.50") if order_type in (OrderType.LIMIT, OrderType.STOP) else None
    trigger = Decimal("419.00") if order_type in (OrderType.STOP, OrderType.STOP_MARKET) else None
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=2,
        type=order_type,
        price=price,
        trigger_price=trigger,
        product=product,
        validity=validity,
    )
    req = tr.build(spec, "run1-7", inst)
    assert isinstance(req, WireRequest)
    assert req.method == "POST"
    assert req.path == "/orders/regular"
    assert req.form["variety"] == "regular"
    assert req.form["exchange"] == "NSE"
    assert req.form["tradingsymbol"] == "SBIN"
    assert req.form["product"] == product.value
    assert req.form["validity"] == validity.value
    assert req.form["quantity"] == "2"
    assert len(req.form["tag"]) <= 20
    assert req.form["tag"].isalnum()
    if order_type in (OrderType.MARKET, OrderType.STOP_MARKET):
        assert req.form["market_protection"] == "-1"
    else:
        assert "market_protection" not in req.form


# ---------------------------------------------------------------------------
# 2. Unsupported combinations -> NotSupported
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_type", "bad_product", "bad_validity"),
    [
        ("ICEBERG", "CNC", "DAY"),
        ("COVER", "MIS", "DAY"),
        ("GTT", "CNC", "DAY"),
        ("MARKET", "MTF", "DAY"),
        ("MARKET", "BO", "DAY"),
        ("LIMIT", "CNC", "TTL"),
    ],
)
def test_unsupported_combinations_raise_not_supported(
    tmp_path: Path,
    bad_type: str,
    bad_product: str,
    bad_validity: str,
) -> None:
    tr = _load_zerodha(tmp_path)
    assert tr.supports(bad_type, bad_validity, bad_product) is False
    inst = _eq_inst()
    fake_spec = SimpleNamespace(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=bad_type,
        price=Decimal("100.00"),
        trigger_price=Decimal("99.00"),
        product=bad_product,
        validity=bad_validity,
        tag="",
        extensions={},
    )
    with pytest.raises(NotSupported):
        tr.build(fake_spec, "run1-1", inst)


# ---------------------------------------------------------------------------
# 3. Validation, tick/lot, derivative broker_keys, MCX IOC, market_protection
# ---------------------------------------------------------------------------


def test_tick_and_lot_failures_collected_together(tmp_path: Path) -> None:
    tr = _load_zerodha(tmp_path)
    inst = Instrument(
        exchange="NFO",
        segment="FUT",
        symbol="NIFTY",
        lot_size=25,
        tick_size=Decimal("0.05"),
        broker_keys={},  # missing zerodha key!
    )
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=10,  # not a multiple of 25!
        type=OrderType.STOP,
        price=Decimal("24000.03"),  # off tick grid!
        trigger_price=Decimal("23999.02"),  # off tick grid!
        product=Product.NRML,
        validity=Validity.DAY,
    )
    with pytest.raises(TranslationError) as exc_info:
        tr.build(spec, "run1-2", inst)
    probs = exc_info.value.problems
    assert len(probs) == 4
    joined = " | ".join(probs)
    assert "broker_keys" in joined
    assert "lot_size" in joined
    assert "price" in joined
    assert "trigger_price" in joined


def test_mcx_ioc_rejected_by_default_and_allowed_when_enabled(tmp_path: Path) -> None:
    inst = Instrument(
        exchange="MCX",
        segment="COM",
        symbol="GOLD",
        lot_size=1,
        tick_size=Decimal("1"),
        broker_keys={"zerodha": "GOLD26DECFUT"},
    )
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.MARKET,
        product=Product.NRML,
        validity=Validity.IOC,
    )
    tr_default = _load_zerodha(tmp_path)
    with pytest.raises(TranslationError) as exc_info:
        tr_default.build(spec, "run1-3", inst)
    assert any("MCX" in p and "IOC" in p for p in exc_info.value.problems)

    tr_allowed = _load_zerodha(
        tmp_path,
        params={"zerodha.market_protection": -1, "zerodha.mcx_ioc_allowed": True},
    )
    req = tr_allowed.build(spec, "run1-3", inst)
    assert req.form["exchange"] == "MCX"
    assert req.form["validity"] == "IOC"


@pytest.mark.parametrize("mp", [-1, 1, 5, 100])
def test_market_protection_valid_values(tmp_path: Path, mp: int) -> None:
    tr = _load_zerodha(
        tmp_path,
        params={"zerodha.market_protection": mp, "zerodha.mcx_ioc_allowed": False},
    )
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.SELL,
        qty=1,
        type=OrderType.STOP_MARKET,
        trigger_price=Decimal("410.00"),
        product=Product.MIS,
        validity=Validity.DAY,
    )
    req = tr.build(spec, "run1-4", inst)
    assert req.form["order_type"] == "SL-M"
    assert req.form["market_protection"] == str(mp)


@pytest.mark.parametrize("bad_mp", [-2, 0, 101])
def test_market_protection_invalid_values_raise(tmp_path: Path, bad_mp: int) -> None:
    tr = _load_zerodha(
        tmp_path,
        params={"zerodha.market_protection": bad_mp, "zerodha.mcx_ioc_allowed": False},
    )
    inst = _eq_inst()
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.MARKET,
        product=Product.CNC,
        validity=Validity.DAY,
    )
    with pytest.raises(TranslationError):
        tr.build(spec, "run1-5", inst)


@pytest.mark.parametrize(
    ("exchange", "segment", "broker_keys", "expected_exch", "expected_sym"),
    [
        ("NSE", "EQ", {}, "NSE", "RELIANCE"),
        ("BSE", "EQ", {}, "BSE", "RELIANCE"),
        ("NSE", "FUT", {"zerodha": "NIFTY26DECFUT"}, "NFO", "NIFTY26DECFUT"),
        ("BSE", "OPT", {"zerodha": "SENSEX26DEC80000CE"}, "BFO", "SENSEX26DEC80000CE"),
        ("NSE", "CDS", {"zerodha": "USDINR26DECFUT"}, "CDS", "USDINR26DECFUT"),
        ("BCD", "CUR", {"zerodha": "USDINR26DECFUT"}, "BCD", "USDINR26DECFUT"),
        ("MCX", "COM", {"zerodha": "CRUDEOIL26DECFUT"}, "MCX", "CRUDEOIL26DECFUT"),
    ],
)
def test_exchange_and_symbol_mapping(
    tmp_path: Path,
    exchange: str,
    segment: str,
    broker_keys: dict[str, str],
    expected_exch: str,
    expected_sym: str,
) -> None:
    tr = _load_zerodha(tmp_path)
    inst = Instrument(
        exchange=exchange,
        segment=segment,
        symbol="RELIANCE" if segment == "EQ" else "DERIV",
        lot_size=1,
        tick_size=Decimal("0.05"),
        broker_keys=broker_keys,
    )
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.MARKET,
        product=Product.NRML if segment != "EQ" else Product.CNC,
        validity=Validity.DAY,
    )
    req = tr.build(spec, "run1-6", inst)
    assert req.form["exchange"] == expected_exch
    assert req.form["tradingsymbol"] == expected_sym


# ---------------------------------------------------------------------------
# 4. Tag scheme property tests
# ---------------------------------------------------------------------------


@given(
    run_id=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="_"),
        min_size=1,
        max_size=30,
    ),
    counter=st.integers(min_value=0, max_value=10_000_000),
)
def test_tag_properties_length_charset_determinism(run_id: str, counter: int) -> None:
    from plugins.translators.zerodha.plugin import derive_tag

    client_ref = f"{run_id}-{counter}"
    tag1 = derive_tag(client_ref)
    tag2 = derive_tag(client_ref)
    assert tag1 == tag2
    assert tag1.startswith("A")
    assert 1 <= len(tag1) <= 20
    assert tag1.isalnum()


@given(
    run_num=st.integers(min_value=0, max_value=36**8),
    c1=st.integers(min_value=0, max_value=1_000_000),
    c2=st.integers(min_value=0, max_value=1_000_000),
)
def test_tag_uniqueness_across_counters(run_num: int, c1: int, c2: int) -> None:
    from plugins.translators.zerodha.plugin import derive_tag

    t1 = derive_tag(f"{run_num}-{c1}", run_number=run_num, counter=c1)
    t2 = derive_tag(f"{run_num}-{c2}", run_number=run_num, counter=c2)
    if c1 != c2:
        assert t1 != t2
    else:
        assert t1 == t2


def test_tag_map_bidirectional_and_collision(tmp_path: Path) -> None:
    from plugins.translators.zerodha.plugin import TagMap

    tr = _load_zerodha(tmp_path)
    inst = _eq_inst()
    spec = OrderSpec(instrument=inst.id, side=Side.BUY, qty=1, type=OrderType.MARKET)
    tmap = TagMap()
    req = tr.build(spec, "demo_run-42", inst, tag_map=tmap)
    tag = req.form["tag"]
    assert tmap.to_tag("demo_run-42") == tag
    assert tmap.to_client_ref(tag) == "demo_run-42"
    with pytest.raises(ValueError, match="Tag collision"):
        tmap.register("other_run-99", tag=tag)


# ---------------------------------------------------------------------------
# 5. Status map total + official samples
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "filled", "pending", "expected_state", "expected_modify"),
    [
        ("PUT ORDER REQ RECEIVED", 0, 1, OrderState.SUBMITTED, False),
        ("VALIDATION PENDING", 0, 1, OrderState.SUBMITTED, False),
        ("OPEN PENDING", 0, 1, OrderState.SUBMITTED, False),
        ("AMO REQ RECEIVED", 0, 1, OrderState.SUBMITTED, False),
        ("OPEN", 0, 1, OrderState.ACKNOWLEDGED, False),
        ("TRIGGER PENDING", 0, 1, OrderState.ACKNOWLEDGED, False),
        ("OPEN", 1, 1, OrderState.PARTIALLY_FILLED, False),
        ("COMPLETE", 2, 0, OrderState.FILLED, False),
        ("CANCEL PENDING", 0, 1, OrderState.CANCEL_REQUESTED, False),
        ("CANCELLED", 0, 0, OrderState.CANCELLED, False),
        ("REJECTED", 0, 0, OrderState.REJECTED, False),
        ("MODIFY VALIDATION PENDING", 0, 1, None, True),
        ("MODIFY PENDING", 0, 1, None, True),
        ("SOME_FUTURE_KITE_STATUS", 0, 1, OrderState.UNKNOWN, False),
    ],
)
def test_parse_order_status_map_total(
    tmp_path: Path,
    status: str,
    filled: int,
    pending: int,
    expected_state: OrderState | None,
    expected_modify: bool,
) -> None:
    tr = _load_zerodha(tmp_path)
    payload = {
        "order_id": "151220000000000",
        "status": status,
        "status_message": "reason msg" if status == "REJECTED" else None,
        "order_timestamp": "2021-05-31 15:20:28",
        "filled_quantity": filled,
        "pending_quantity": pending,
        "cancelled_quantity": 2 if status == "CANCELLED" else 0,
        "average_price": 420.65,
        "tag": "A00000000011",
    }
    ev = tr.parse_order(payload)
    assert isinstance(ev, VenueEvent)
    assert ev.state == expected_state
    assert ev.modify_pending is expected_modify
    if status == "REJECTED":
        assert ev.reason == "reason msg"
    if status == "CANCELLED":
        assert ev.cancelled_qty == 2


def test_official_samples_parsed(tmp_path: Path) -> None:
    from plugins.translators.zerodha.fixtures import (
        SAMPLE_COMPLETE_ORDER,
        SAMPLE_REJECTED_ORDER,
        SAMPLE_TRADE,
    )

    tr = _load_zerodha(tmp_path)
    ev_complete = tr.parse_order(SAMPLE_COMPLETE_ORDER)
    assert ev_complete.state == OrderState.FILLED
    assert ev_complete.venue_ref == "151220000000000"
    assert ev_complete.filled_qty == 1
    assert ev_complete.avg_price == Decimal("420.65")

    ev_rej = tr.parse_order(SAMPLE_REJECTED_ORDER)
    assert ev_rej.state == OrderState.REJECTED
    assert "Insufficient funds" in ev_rej.reason

    fill = tr.parse_trade(SAMPLE_TRADE)
    assert isinstance(fill, Fill)
    assert fill.fill_id == "10000000"
    assert fill.qty == 1
    assert fill.price == Decimal("420.65")
    assert fill.charges == Charges()


# ---------------------------------------------------------------------------
# 6. Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("http_status", "error_type", "is_read", "expected_cls", "expected_retryable"),
    [
        (403, "TokenException", False, TokenError, False),
        (400, "TokenException", False, TokenError, False),
        (428, "OrderException", False, AuthorisationRequired, False),
        (429, "GeneralException", False, RateLimited, True),
        (502, "NetworkException", False, NetworkError, False),
        (503, "NetworkException", True, NetworkError, True),
        (504, "GeneralException", True, NetworkError, True),
        (400, "MarginException", False, MarginError, False),
        (400, "HoldingException", False, HoldingError, False),
        (400, "InputException", False, InputError, False),
        (400, "OrderException", False, OrderError, False),
        (400, "SomeUnknownException", False, GeneralError, False),
    ],
)
def test_map_error_matrix(
    tmp_path: Path,
    http_status: int,
    error_type: str,
    is_read: bool,
    expected_cls: type[Exception],
    expected_retryable: bool,
) -> None:
    tr = _load_zerodha(tmp_path)
    err = tr.map_error(
        http_status,
        {"status": "error", "message": "msg", "error_type": error_type},
        is_read=is_read,
    )
    assert isinstance(err, expected_cls)
    assert err.retryable is expected_retryable


# ---------------------------------------------------------------------------
# 7. Purity, conformance, registry mode gating, and scaffold
# ---------------------------------------------------------------------------


def test_registry_loads_translator_in_paper_and_backtest_and_blocks_order_capable(
    tmp_path: Path,
) -> None:
    # Create an order-capable fake venue in a temp plugin dir
    fake_venue_dir = tmp_path / "plugins" / "venues" / "fake_live"
    (fake_venue_dir / "tests").mkdir(parents=True)
    (fake_venue_dir / "README.md").write_text("# fake\n\n## Summary\nFake.\n", encoding="utf-8")
    (fake_venue_dir / "plugin.toml").write_text(
        'name = "fake_live"\nkind = "venue"\nversion = "0.1.0"\napi_version = 1\n'
        'entry = "plugin:FakeVenue"\nmodes_allowed = ["live"]\norder_capable = true\n'
        "[capabilities]\ndefault = true\n",
        encoding="utf-8",
    )
    (fake_venue_dir / "plugin.py").write_text(
        "from algodesk.api.plugin import PluginBase\nclass FakeVenue(PluginBase):\n    pass\n",
        encoding="utf-8",
    )

    reg = PluginRegistry(
        root=REPO_ROOT,
        plugin_dirs=[REPO_ROOT / "plugins", tmp_path / "plugins"],
        state_dir=tmp_path / "state",
    )
    reg.record_conformance(PluginKind.TRANSLATOR, "zerodha", suite="test")

    tr_paper = reg.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=_ctx(Mode.PAPER))
    tr_bt = reg.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=_ctx(Mode.BACKTEST))
    assert isinstance(tr_paper, OrderTranslator)
    assert isinstance(tr_bt, OrderTranslator)

    with pytest.raises(SafetyViolation):
        reg.create(PluginKind.VENUE, "fake_live", config={}, ctx=_ctx(Mode.PAPER))
    with pytest.raises(SafetyViolation):
        reg.create(PluginKind.VENUE, "fake_live", config={}, ctx=_ctx(Mode.BACKTEST))


def test_translator_conformance_passes_real_and_fails_impure_fake(tmp_path: Path) -> None:
    tr = _load_zerodha(tmp_path)
    assert kind_problems(tr) == []

    # Manifest must forbid order_capable=True for translator
    with pytest.raises(ManifestError):
        parse_manifest(
            {
                "name": "bad_tr",
                "kind": "translator",
                "version": "0.1.0",
                "api_version": API_VERSION,
                "entry": "plugin:BadTr",
                "capabilities": {"default": True},
                "modes_allowed": ["live"],
                "order_capable": True,
            },
            "bad.toml",
        )

    # Deliberately impure translator importing socket
    impure_dir = tmp_path / "impure_tr"
    impure_dir.mkdir()
    impure_py = impure_dir / "plugin.py"
    impure_py.write_text(
        "import socket\n"
        "from algodesk.api.plugin import PluginBase\n"
        "class ImpureTranslator(PluginBase):\n"
        "    def build(self, spec, client_ref, instrument): pass\n"
        "    def parse_order(self, payload): pass\n"
        "    def parse_trade(self, payload): pass\n"
        "    def map_error(self, http_status, body): pass\n"
        "    def supports(self, order_type, validity=None, product=None): return False\n",
        encoding="utf-8",
    )
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("_impure_tr_mod", impure_py)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    manifest = parse_manifest(
        {
            "name": "impure_tr",
            "kind": "translator",
            "version": "0.1.0",
            "api_version": API_VERSION,
            "entry": "plugin:ImpureTranslator",
            "capabilities": {"default": True},
            "modes_allowed": ["research", "backtest", "paper", "live"],
            "order_capable": False,
        },
        "impure.toml",
    )
    impure_obj = mod.ImpureTranslator(manifest, {}, _ctx())
    probs = translator_problems(impure_obj)
    assert any("Forbidden import 'socket'" in p for p in probs)


def test_scaffold_translator_produces_valid_plugin(tmp_path: Path) -> None:
    target = scaffold_plugin(tmp_path, PluginKind.TRANSLATOR, "sample_tr")
    assert (target / "plugin.toml").is_file()
    assert (target / "plugin.py").is_file()
    assert (target / "README.md").is_file()
    assert (target / "tests" / "test_sample_tr.py").is_file()
