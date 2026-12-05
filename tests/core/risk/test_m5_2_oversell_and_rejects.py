"""Tests for M5-2 CP1: oversell_guard and honest OMS/venue reject counting."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from algodesk.api.market import Instrument, InstrumentId, Quote
from algodesk.api.protocols import Clock
from algodesk.api.trading import (
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    Position,
    Product,
    Side,
    VenueAck,
    VenueEvent,
)
from algodesk.oms.manager import OrderManager
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy
from algodesk.risk.view import RiskViewContext


class _FakeClock(Clock):
    def __init__(self, now_dt: datetime) -> None:
        self._now = now_dt

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class _DummyJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any], durable: bool = True) -> None:
        self.events.append((kind, payload))


class _DummyEntryOnlyRule:
    name = "max_open_positions"

    def check(self, intent: Any, view: Any) -> Any:
        raise AssertionError("Entry-only rule should be bypassed for reducing SELL")


def _make_view(
    clock: Clock,
    *,
    held_qty: int = 2,
    open_orders: list[Order] | None = None,
    oversell_guard: bool = True,
    strategy: str = "strat_a",
) -> RiskViewContext:
    inst = InstrumentId("NSE:EQ:ICICIBANK")
    pos = Position(
        instrument=inst,
        product=Product.MIS,
        qty=held_qty,
        avg_price=Decimal("1600.00"),
    )
    q = Quote(
        instrument=inst,
        exch_ts=clock.now(),
        recv_ts=clock.now(),
        bids=(),
        asks=(),
        ltp=Decimal("1610.00"),
        volume=1000,
    )
    return RiskViewContext(
        positions={f"{inst}:MIS": pos} if held_qty != 0 else {},
        open_orders=open_orders or [],
        latest_quotes={inst: q},
        params={
            "risk.conservative.stale_data_seconds": 5.0,
            "risk.conservative.oversell_guard": oversell_guard,
        },
        clock=clock,
        instruments={
            inst: Instrument(
                id=inst,
                exchange="NSE",
                segment="EQ",
                symbol="ICICIBANK",
                lot_size=1,
                tick_size=Decimal("0.05"),
            )
        },
        strategy=strategy,
    )


def test_oversell_guard_allows_reducing_sell_and_bypasses_entry_rules(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 45, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    engine = RiskEngine(killswitch=ks, rules=[_DummyEntryOnlyRule()])
    inst = InstrumentId("NSE:EQ:ICICIBANK")
    intent = PlaceOrder(
        intent_id="sell-1",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=1, type=OrderType.MARKET, product=Product.MIS
        ),
    )
    dec = engine.evaluate(intent, _make_view(clock, held_qty=1))
    assert dec.allow is True


def test_oversell_guard_rejects_second_sell_when_first_pending(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 45, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    engine = RiskEngine(killswitch=ks)
    inst = InstrumentId("NSE:EQ:ICICIBANK")
    pending_sell = Order(
        client_ref="ref-1",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=1, type=OrderType.MARKET, product=Product.MIS
        ),
        state=OrderState.SUBMITTED,
        created_ts=clock.now(),
    )
    intent = PlaceOrder(
        intent_id="sell-2",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=1, type=OrderType.MARKET, product=Product.MIS
        ),
    )
    dec = engine.evaluate(intent, _make_view(clock, held_qty=1, open_orders=[pending_sell]))
    assert dec.allow is False
    assert dec.rule == "oversell_guard"
    assert dec.values["held_qty"] == 1
    assert dec.values["pending_sell_qty"] == 1
    assert dec.values["available_qty"] == 0
    assert engine.rejects_by_rule.get("oversell_guard") == 1


def test_oversell_guard_two_pending_sells_partial_remaining(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 45, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    engine = RiskEngine(killswitch=ks)
    inst = InstrumentId("NSE:EQ:ICICIBANK")
    pending_1 = Order(
        client_ref="ref-1",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=2, type=OrderType.MARKET, product=Product.MIS
        ),
        state=OrderState.ACKNOWLEDGED,
        created_ts=clock.now(),
        filled_qty=1,  # 1 remaining
    )
    pending_2 = Order(
        client_ref="ref-2",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=1, type=OrderType.MARKET, product=Product.MIS
        ),
        state=OrderState.SUBMITTED,
        created_ts=clock.now(),
    )
    # Held 3, pending remaining = 1 + 1 = 2, available = 1
    view = _make_view(clock, held_qty=3, open_orders=[pending_1, pending_2])
    ok_intent = PlaceOrder(
        intent_id="sell-ok",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=1, type=OrderType.MARKET, product=Product.MIS
        ),
    )
    assert engine.evaluate(ok_intent, view).allow is True

    bad_intent = PlaceOrder(
        intent_id="sell-bad",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=2, type=OrderType.MARKET, product=Product.MIS
        ),
    )
    dec = engine.evaluate(bad_intent, view)
    assert dec.allow is False
    assert dec.rule == "oversell_guard"
    assert dec.values["available_qty"] == 1


def test_oversell_guard_killswitch_and_blocks_keep_priority(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 45, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    ks.trip(reason="test trip", by="test")
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(scope=Scope.GLOBAL, action=TripAction.KILL, reset=ResetRule.MANUAL),
        rule="drawdown_halt",
        reason="dd",
    )
    engine = RiskEngine(killswitch=ks, risk_state=rs)
    inst = InstrumentId("NSE:EQ:ICICIBANK")
    intent = PlaceOrder(
        intent_id="sell-ks",
        spec=OrderSpec(
            instrument=inst, side=Side.SELL, qty=5, type=OrderType.MARKET, product=Product.MIS
        ),
    )
    dec = engine.evaluate(intent, _make_view(clock, held_qty=1))
    assert dec.allow is False
    assert dec.rule == "killswitch"


def test_oms_records_venue_reject_reasons(tmp_path: Path) -> None:
    async def _run() -> None:
        clock = _FakeClock(datetime(2026, 11, 26, 9, 45, tzinfo=UTC))
        journal = _DummyJournal()

        class _FakeVenue:
            def place(self, spec: OrderSpec, client_ref: str) -> VenueAck:
                return VenueAck(
                    client_ref=client_ref,
                    venue_ref="v1",
                    accepted=False,
                    reason="sell beyond position",
                    ts=clock.now(),
                )

            def cancel(self, client_ref: str) -> None:
                return None

        oms = OrderManager(
            venue=_FakeVenue(),
            journal=journal,
            bus=None,
            fee_engine=None,
            schedule=None,
            params={},
            clock=clock,
            run_id="test_run",
        )
        inst = InstrumentId("NSE:EQ:ICICIBANK")
        intent = PlaceOrder(
            intent_id="i-1",
            spec=OrderSpec(
                instrument=inst, side=Side.SELL, qty=1, type=OrderType.MARKET, product=Product.MIS
            ),
        )
        from algodesk.api.trading import RiskDecision

        order = await oms.submit(
            intent, RiskDecision(allow=True, rule="ok", reason="ok", values={})
        )
        assert order.state == OrderState.REJECTED
        assert oms.rejects_by_reason == {"venue_reject:sell beyond position": 1}

        class _AckVenue:
            def place(self, spec: OrderSpec, client_ref: str) -> VenueAck:
                return VenueAck(
                    client_ref=client_ref, venue_ref="v2", accepted=True, ts=clock.now()
                )

            def cancel(self, client_ref: str) -> None:
                return None

        oms2 = OrderManager(
            venue=_AckVenue(),
            journal=journal,
            bus=None,
            fee_engine=None,
            schedule=None,
            params={},
            clock=clock,
            run_id="test_run2",
        )
        order2 = await oms2.submit(
            intent, RiskDecision(allow=True, rule="ok", reason="ok", values={})
        )
        oms2.apply_venue_event(
            VenueEvent(
                client_ref=order2.client_ref,
                kind="reject",
                reason="insufficient margin",
                ts=clock.now(),
            )
        )
        assert order2.state == OrderState.REJECTED
        assert oms2.rejects_by_reason == {"venue_reject:insufficient margin": 1}

    asyncio.run(_run())
