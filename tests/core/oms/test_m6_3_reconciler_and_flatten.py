"""Unit, property, and CLI tests for M6-3 Reconciler, Flatten (INV-12), and ControlService."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from algodesk.api import Command, Mode, PluginKind
from algodesk.api.market import Instrument, InstrumentId, Quote
from algodesk.api.trading import (
    Funds,
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    Position,
    Product,
    Side,
    Validity,
)
from algodesk.cli.app import app
from algodesk.engine.clock import SimClock
from algodesk.engine.control import ControlService
from algodesk.engine.flatten import build_flatten_plan
from algodesk.journal.kinds import is_registered_kind
from algodesk.oms.reconciler import Reconciler, ReconState
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy
from algodesk.risk.view import RiskViewContext

T0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)  # 09:30 IST
INFY = InstrumentId("NSE:EQ:INFY")
TCS = InstrumentId("NSE:EQ:TCS")
SBIN = InstrumentId("NSE:EQ:SBIN")


def _inst(iid: InstrumentId) -> Instrument:
    parts = str(iid).split(":")
    return Instrument(
        id=iid,
        exchange=parts[0],
        segment=parts[1],
        symbol=parts[2],
        kind="EQUITY",
        lot_size=1,
        tick_size=Decimal("0.05"),
    )


def _order(
    cref: str,
    iid: InstrumentId = INFY,
    side: Side = Side.BUY,
    qty: int = 10,
    filled: int = 0,
    state: OrderState = OrderState.ACKNOWLEDGED,
    product: Product = Product.CNC,
    venue_ref: str = "OID-1",
) -> Order:
    return Order(
        client_ref=cref,
        spec=OrderSpec(
            instrument=iid,
            side=side,
            qty=qty,
            type=OrderType.MARKET,
            product=product,
            validity=Validity.DAY,
        ),
        state=state,
        created_ts=T0,
        filled_qty=filled,
        avg_price=Decimal("100.00") if filled else Decimal("0.00"),
        venue_ref=venue_ref,
    )


def _view(
    clock: SimClock,
    positions: dict[str, Position] | None = None,
    open_orders: list[Order] | None = None,
    instruments: dict[InstrumentId, Instrument] | None = None,
    quotes: dict[InstrumentId, Quote] | None = None,
    stale_s: float = 30.0,
) -> RiskViewContext:
    insts = instruments if instruments is not None else {INFY: _inst(INFY), TCS: _inst(TCS)}
    now = clock.now()
    q_map = (
        quotes
        if quotes is not None
        else {
            iid: Quote(
                instrument=iid, exch_ts=now, recv_ts=now, bids=(), asks=(), ltp=100.0, volume=0
            )
            for iid in insts
        }
    )
    params = MagicMock()
    params.get.side_effect = lambda k: (
        stale_s if "stale_data_seconds" in k else (True if "oversell_guard" in k else None)
    )
    return RiskViewContext(
        clock=clock,
        profile="conservative",
        instruments=insts,
        latest_quotes=q_map,
        positions=positions or {},
        open_orders=open_orders or [],
        params=params,
    )


# ---------------------------------------------------------------------------
# Journal kinds registration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    [
        "recon.result",
        "recon.mismatch",
        "recon.ack",
        "flatten.request",
        "venue.authorisation_required",
    ],
)
def test_m6_3_journal_kinds_registered(kind: str) -> None:
    assert is_registered_kind(kind)


# ---------------------------------------------------------------------------
# Reconciler pure compare & classify
# ---------------------------------------------------------------------------


def test_reconciler_clean_match() -> None:
    rec = Reconciler()
    o1 = _order("r-1", INFY, Side.BUY, 10, 10, OrderState.FILLED, Product.CNC, "101")
    pos = Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("100.00"))
    res = rec.reconcile(
        local_orders={"r-1": o1},
        local_positions={(INFY, Product.CNC): pos},
        local_reserved_funds=Decimal("1000"),
        broker_orders=[
            {
                "order_id": "101",
                "client_ref": "r-1",
                "is_ours": True,
                "instrument": INFY,
                "product": Product.CNC,
                "qty": 10,
                "filled_qty": 10,
                "state": OrderState.FILLED,
            }
        ],
        broker_positions=[pos],
        broker_funds=Funds(available=Decimal("50000"), used=Decimal("1000")),
        margin_buffer_amount=Decimal("25000"),
        now=T0,
    )
    assert res.ok is True
    assert res.mismatches == []
    assert res.warnings == []


def test_reconciler_missing_at_broker() -> None:
    rec = Reconciler()
    o1 = _order("r-1", INFY, state=OrderState.ACKNOWLEDGED, venue_ref="101")
    res = rec.reconcile(
        local_orders={"r-1": o1},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("50000")),
        now=T0,
    )
    assert res.ok is False
    assert [m.kind for m in res.mismatches] == ["missing_at_broker"]
    assert res.mismatches[0].client_ref == "r-1"


def test_reconciler_skips_local_created_or_rejected_orders() -> None:
    rec = Reconciler()
    o_rej = _order("r-1", INFY, state=OrderState.REJECTED, venue_ref="")
    o_crt = _order("r-2", INFY, state=OrderState.CREATED, venue_ref="")
    res = rec.reconcile(
        local_orders={"r-1": o_rej, "r-2": o_crt},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("50000")),
        now=T0,
    )
    assert res.ok is True


def test_reconciler_unknown_at_broker_and_ack() -> None:
    rec = Reconciler()
    bo = {
        "order_id": "PHONE-99",
        "tag": "",
        "client_ref": None,
        "is_ours": False,
        "instrument": TCS,
        "product": Product.CNC,
        "qty": 5,
        "filled_qty": 5,
        "state": OrderState.FILLED,
    }
    res1 = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[bo],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("50000")),
        now=T0,
    )
    assert res1.ok is False
    assert [m.kind for m in res1.mismatches] == ["unknown_at_broker"]
    assert res1.mismatches[0].order_id == "PHONE-99"

    res2 = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[bo],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("50000")),
        acked_order_ids={"PHONE-99"},
        now=T0,
    )
    assert res2.ok is True


@pytest.mark.parametrize(
    ("bo_patch", "expected_kind"),
    [
        ({"qty": 20}, "quantity_mismatch"),
        ({"filled_qty": 5, "state": OrderState.FILLED}, "quantity_mismatch"),
        ({"state": OrderState.CANCELLED}, "state_mismatch"),
        ({"product": Product.MIS}, "product_mismatch"),
    ],
)
def test_reconciler_order_mismatches(bo_patch: dict[str, Any], expected_kind: str) -> None:
    rec = Reconciler()
    o1 = _order("r-1", INFY, qty=10, filled=0, state=OrderState.ACKNOWLEDGED, product=Product.CNC)
    bo: dict[str, Any] = {
        "order_id": "OID-1",
        "client_ref": "r-1",
        "is_ours": True,
        "instrument": INFY,
        "product": Product.CNC,
        "qty": 10,
        "filled_qty": 0,
        "state": OrderState.ACKNOWLEDGED,
    }
    bo.update(bo_patch)
    res = rec.reconcile(
        local_orders={"r-1": o1},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[bo],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("50000")),
        now=T0,
    )
    assert res.ok is False
    assert expected_kind in [m.kind for m in res.mismatches]


def test_reconciler_position_mismatch_and_product_mismatch() -> None:
    rec = Reconciler()
    lp = Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("100"))
    bp_diff_qty = Position(instrument=INFY, product=Product.CNC, qty=5, avg_price=Decimal("100"))
    res1 = rec.reconcile(
        local_orders={},
        local_positions={(INFY, Product.CNC): lp},
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=[bp_diff_qty],
        broker_funds=Funds(available=Decimal("50000")),
        now=T0,
    )
    assert res1.mismatches[0].kind == "position_mismatch"

    bp_diff_prod = Position(instrument=INFY, product=Product.MIS, qty=10, avg_price=Decimal("100"))
    res2 = rec.reconcile(
        local_orders={},
        local_positions={(INFY, Product.CNC): lp},
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=[bp_diff_prod],
        broker_funds=Funds(available=Decimal("50000")),
        now=T0,
    )
    assert res2.mismatches[0].kind == "product_mismatch"


def test_reconciler_funds_low_warns_without_blocking() -> None:
    rec = Reconciler()
    res = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("1000"),
        broker_orders=[],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("5000")),
        margin_buffer_amount=Decimal("25000"),
        now=T0,
    )
    assert res.ok is True
    assert res.mismatches == []
    assert len(res.warnings) == 1
    assert res.warnings[0].kind == "funds_low"
    assert res.warnings[0].severity == "warn"


def test_recon_state_persists_acks_for_day_and_rolls_over(tmp_path: Path) -> None:
    sf = tmp_path / "recon_state.json"
    now = datetime.now(UTC)
    st = ReconState(sf)
    st.ack_order("ORD-1", reason="manual phone trade", by="cli", now=now)
    assert "ORD-1" in st.acked_order_ids(now)

    # Reload from disk on same day
    st2 = ReconState(sf)
    assert "ORD-1" in st2.acked_order_ids(now)

    # Next IST day clears acks
    next_day = now + timedelta(days=1)
    assert "ORD-1" not in st2.acked_order_ids(next_day)


# ---------------------------------------------------------------------------
# RiskEngine flatten path (INV-12) & property tests
# ---------------------------------------------------------------------------


def test_risk_flatten_bypasses_killswitch_and_risk_blocks_for_reducing_only(tmp_path: Path) -> None:
    clock = SimClock(T0)
    ks = KillSwitch(state_file=tmp_path / "killswitch.json")
    ks.trip(reason="manual kill", by="cli")
    rs = RiskState(state_file=tmp_path / "risk_state.json", clock=clock)
    rs.add_block(
        policy=TripPolicy(action=TripAction.KILL, reset=ResetRule.MANUAL, scope=Scope.GLOBAL),
        rule="drawdown_halt",
        reason="max dd",
        now=T0,
    )
    re = RiskEngine(killswitch=ks, risk_state=rs, allow_reducing_on_killswitch=False)
    pos = Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("100"))
    view = _view(clock, positions={f"{INFY}:CNC": pos})

    sell_intent = PlaceOrder(
        spec=OrderSpec(
            instrument=INFY, side=Side.SELL, qty=10, type=OrderType.MARKET, product=Product.CNC
        )
    )
    # Normal reducing intent is STILL blocked by kill-switch
    dec_normal = re.evaluate(sell_intent, view, flatten=False)
    assert dec_normal.allow is False
    assert dec_normal.rule == "killswitch"

    # Flatten reducing intent is ALLOWED
    dec_flat = re.evaluate(sell_intent, view, flatten=True)
    assert dec_flat.allow is True


def test_risk_flatten_rejects_non_reducing_and_wrong_product(tmp_path: Path) -> None:
    clock = SimClock(T0)
    ks = KillSwitch(state_file=tmp_path / "killswitch.json")
    re = RiskEngine(killswitch=ks, allow_reducing_on_killswitch=False)
    pos = Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("100"))
    view = _view(clock, positions={f"{INFY}:CNC": pos})

    # Increasing BUY is rejected
    buy_intent = PlaceOrder(
        spec=OrderSpec(
            instrument=INFY, side=Side.BUY, qty=5, type=OrderType.MARKET, product=Product.CNC
        )
    )
    assert re.evaluate(buy_intent, view, flatten=True).allow is False

    # Wrong product MIS is rejected
    mis_sell = PlaceOrder(
        spec=OrderSpec(
            instrument=INFY, side=Side.SELL, qty=5, type=OrderType.MARKET, product=Product.MIS
        )
    )
    assert re.evaluate(mis_sell, view, flatten=True).allow is False


def test_risk_flatten_keeps_oversell_and_data_checks_active(tmp_path: Path) -> None:
    clock = SimClock(T0)
    ks = KillSwitch(state_file=tmp_path / "killswitch.json")
    ks.trip(reason="manual", by="cli")
    re = RiskEngine(killswitch=ks, allow_reducing_on_killswitch=False)
    pos = Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("100"))
    pending = _order("r-1", INFY, Side.SELL, qty=4, product=Product.CNC)

    # Oversell: held=10, pending=4 -> sending 7 fails
    view = _view(clock, positions={f"{INFY}:CNC": pos}, open_orders=[pending])
    sell_7 = PlaceOrder(
        spec=OrderSpec(
            instrument=INFY, side=Side.SELL, qty=7, type=OrderType.MARKET, product=Product.CNC
        )
    )
    dec_over = re.evaluate(sell_7, view, flatten=True)
    assert dec_over.allow is False

    # Missing quote fails data check even under flatten=True
    view_no_quote = _view(clock, positions={f"{INFY}:CNC": pos}, quotes={})
    sell_5 = PlaceOrder(
        spec=OrderSpec(
            instrument=INFY, side=Side.SELL, qty=5, type=OrderType.MARKET, product=Product.CNC
        )
    )
    dec_mq = re.evaluate(sell_5, view_no_quote, flatten=True)
    assert dec_mq.allow is False
    assert dec_mq.rule == "data_integrity.missing_quote"

    # Unknown instrument fails even under flatten=True
    view_unk = _view(clock, positions={f"{INFY}:CNC": pos}, instruments={TCS: _inst(TCS)})
    dec_unk = re.evaluate(sell_5, view_unk, flatten=True)
    assert dec_unk.allow is False
    assert dec_unk.rule == "data_integrity.unknown_instrument"


@pytest.mark.parametrize("held_qty", [1, 5, 10, -1, -7])
@pytest.mark.parametrize("pending_qty", [0, 2, 5, 10])
@pytest.mark.parametrize("prod", [Product.CNC, Product.MIS])
def test_prop_flatten_invariants(
    tmp_path: Path, held_qty: int, pending_qty: int, prod: Product
) -> None:
    """Property: flatten never increases |pos|, never changes product, never > held - pending."""
    clock = SimClock(T0)
    ks = KillSwitch(state_file=tmp_path / "killswitch.json")
    ks.trip(reason="prop", by="test")
    re = RiskEngine(killswitch=ks, allow_reducing_on_killswitch=False)

    pos = Position(instrument=INFY, product=prod, qty=held_qty, avg_price=Decimal("100"))
    red_side = Side.SELL if held_qty > 0 else Side.BUY
    open_orders = (
        [_order("r-p", INFY, red_side, qty=min(pending_qty, abs(held_qty)), product=prod)]
        if pending_qty > 0
        else []
    )
    view = _view(clock, positions={f"{INFY}:{prod.value}": pos}, open_orders=open_orders)

    plan = build_flatten_plan([pos])
    assert len(plan) == 1
    assert plan[0].product == prod
    assert plan[0].side == red_side

    # Nothing but flatten may reduce under active killswitch
    normal_try = PlaceOrder(
        spec=OrderSpec(instrument=INFY, side=red_side, qty=1, type=OrderType.MARKET, product=prod)
    )
    assert re.evaluate(normal_try, view, flatten=False).allow is False

    # Sending > held - pending is always rejected even with flatten=True
    avail = max(0, abs(held_qty) - min(pending_qty, abs(held_qty)))
    over_try = PlaceOrder(
        spec=OrderSpec(
            instrument=INFY, side=red_side, qty=avail + 1, type=OrderType.MARKET, product=prod
        )
    )
    assert re.evaluate(over_try, view, flatten=True).allow is False

    # Sending <= avail with flatten=True is allowed and strictly reduces |pos|
    if avail > 0:
        ok_try = PlaceOrder(
            spec=OrderSpec(
                instrument=INFY, side=red_side, qty=avail, type=OrderType.MARKET, product=prod
            )
        )
        assert re.evaluate(ok_try, view, flatten=True).allow is True
        new_qty = held_qty + (-avail if red_side == Side.SELL else avail)
        assert abs(new_qty) < abs(held_qty)


# ---------------------------------------------------------------------------
# ControlService /flatten + /confirm
# ---------------------------------------------------------------------------


def test_control_service_flatten_requires_confirm_within_window() -> None:
    now = [T0]
    executed: list[tuple[str | None, str, str]] = []
    cs = ControlService(
        allowed_chat_id="123",
        mode=Mode.LIVE,
        confirm_seconds=60,
        now_fn=lambda: now[0],
        flatten_plan_fn=lambda inst: [
            {"instrument": "NSE:EQ:INFY", "side": "SELL", "qty": 10, "product": "CNC"}
        ],
        flatten_exec_fn=lambda inst, who, why: (
            executed.append((inst, who, why)) or "Flatten queued."
        ),
    )
    r1 = cs.handle(Command(update_id=1, chat_id="123", text="/flatten", ts=now[0]))
    assert r1 is not None and "/confirm" in r1 and "NSE:EQ:INFY" in r1
    assert executed == []

    # Expired confirm fails
    now[0] = T0 + timedelta(seconds=61)
    r2 = cs.handle(Command(update_id=2, chat_id="123", text="/confirm", ts=now[0]))
    assert r2 is not None and "expired" in r2.lower()
    assert executed == []

    # Valid confirm within window executes
    r3 = cs.handle(Command(update_id=3, chat_id="123", text="/flatten NSE:EQ:INFY", ts=now[0]))
    assert r3 is not None and "/confirm" in r3
    now[0] = now[0] + timedelta(seconds=10)
    r4 = cs.handle(Command(update_id=4, chat_id="123", text="/confirm", ts=now[0]))
    assert r4 == "Flatten queued."
    assert executed == [("NSE:EQ:INFY", "telegram", "telegram /flatten")]


# ---------------------------------------------------------------------------
# CLI recon status, recon ack, flatten (in tmp_path)
# ---------------------------------------------------------------------------


def test_cli_recon_status_not_applicable_in_paper(tmp_project: Path) -> None:
    (tmp_project / "config" / "run.toml").write_text(
        '[execution_venue]\nplugin = "sim"\n', encoding="utf-8"
    )
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_project), "recon", "status"])
    assert res.exit_code == 0
    assert "not applicable" in res.output.lower()


def test_cli_recon_ack_persists_and_clears_block(tmp_project: Path) -> None:
    (tmp_project / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_project / "data" / "journal").mkdir(parents=True, exist_ok=True)
    rs = RiskState(state_file=tmp_project / "data" / "state" / "risk_state.json")
    rs.add_block(
        policy=TripPolicy(
            action=TripAction.BLOCK_ENTRIES, reset=ResetRule.MANUAL, scope=Scope.GLOBAL
        ),
        rule="recon.unknown_at_broker",
        reason="Foreign order PHONE-1",
        now=T0,
    )
    runner = CliRunner()
    res = runner.invoke(
        app, ["--root", str(tmp_project), "recon", "ack", "PHONE-1", "--reason", "placed on phone"]
    )
    assert res.exit_code == 0
    assert "Acknowledged foreign order PHONE-1" in res.output
    acked = ReconState(tmp_project / "data" / "state" / "recon_state.json").acked_order_ids()
    assert "PHONE-1" in acked
    assert rs.status()["blocks"] == []

    st_res = runner.invoke(app, ["--root", str(tmp_project), "recon", "status"])
    assert st_res.exit_code == 0
    assert "PHONE-1" in st_res.output


def test_cli_flatten_confirmation_phrase_and_yes(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    (tmp_project / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_project / "data" / "journal").mkdir(parents=True, exist_ok=True)
    (tmp_project / "config" / "run.toml").write_text(
        """mode = "paper"
allocated_capital = 100000.0
risk_profile = "conservative"
[universe]
symbols = ["NSE:EQ:INFY"]
[execution_venue]
plugin = "sim"
[fees]
schedule = "zerodha_nse"
[[strategies]]
name = "dummy"
""",
        encoding="utf-8",
    )

    class _FakeVenue:
        def __init__(self) -> None:
            self.placed: list[OrderSpec] = []

        def positions(self) -> list[Position]:
            return [Position(instrument=INFY, product=Product.CNC, qty=5, avg_price=Decimal("100"))]

        async def place(self, spec: OrderSpec, client_ref: str) -> Any:
            from algodesk.api.trading import VenueAck

            self.placed.append(spec)
            return VenueAck(client_ref=client_ref, venue_ref="V-1", ts=T0, accepted=True)

        async def cancel(self, client_ref: str) -> Any:
            from algodesk.api.trading import VenueAck

            return VenueAck(client_ref=client_ref, venue_ref="V-1", ts=T0, accepted=True)

    fake_venue = _FakeVenue()
    from algodesk.registry import PluginRegistry

    orig_create = PluginRegistry.create

    def _patched_create(self: Any, kind: Any, name: str, **kwargs: Any) -> Any:
        if kind == PluginKind.VENUE:
            return fake_venue
        return orig_create(self, kind, name, **kwargs)

    monkeypatch.setattr(PluginRegistry, "create", _patched_create)
    runner = CliRunner()

    # Wrong phrase aborts
    res_abort = runner.invoke(
        app,
        ["--root", str(tmp_project), "flatten", "--reason", "eod"],
        input="wrong phrase\n",
    )
    assert res_abort.exit_code != 0
    assert "Aborted" in res_abort.output
    assert fake_venue.placed == []

    # Exact phrase succeeds even with killswitch active
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip(reason="manual", by="cli")
    res_ok = runner.invoke(
        app,
        ["--root", str(tmp_project), "flatten", "--reason", "eod"],
        input="FLATTEN 1 positions\n",
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "Flatten complete: cancelled=0, submitted=1" in res_ok.output
    assert len(fake_venue.placed) == 1
    assert fake_venue.placed[0].side == Side.SELL
    assert fake_venue.placed[0].qty == 5
    assert fake_venue.placed[0].product == Product.CNC
