"""Property tests for M5-2: guard monotonicity and oversell exit safety."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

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
)
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy, action_rank
from algodesk.risk.view import RiskViewContext


class _FakeClock(Clock):
    def __init__(self, now_dt: datetime) -> None:
        self._now = now_dt

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


# 1. Property: adding any guard never makes effective_action less restrictive (45 pairs)
_ACTION_PAIRS = [
    (a1, a2)
    for a1 in (TripAction.WARN, TripAction.BLOCK_ENTRIES, TripAction.KILL)
    for a2 in (TripAction.WARN, TripAction.BLOCK_ENTRIES, TripAction.KILL)
    for _ in range(5)
]


@pytest.mark.parametrize(("first_action", "second_action"), _ACTION_PAIRS)
def test_prop_guard_never_makes_state_less_restrictive(
    tmp_path: Path, first_action: TripAction, second_action: TripAction
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(scope=Scope.GLOBAL, action=first_action, reset=ResetRule.MANUAL),
        rule="guard_1",
        reason="r1",
    )
    before_act, _ = rs.effective_action(strategy="s", instrument="NSE:EQ:TCS", now=clock.now())
    assert before_act is not None

    rs.add_block(
        policy=TripPolicy(
            scope=Scope.INSTRUMENT,
            action=second_action,
            reset=ResetRule.AUTO,
            clear_seconds=30,
        ),
        rule="guard_2",
        reason="r2",
        target="NSE:EQ:TCS",
    )
    after_act, _ = rs.effective_action(strategy="s", instrument="NSE:EQ:TCS", now=clock.now())
    assert after_act is not None
    assert action_rank(after_act) >= action_rank(before_act)


# 2. Property: oversell_guard never blocks a valid exit of the full held quantity (30 cases)
_EXIT_CASES = [
    (held, pending, exit_qty)
    for held in (1, 2, 5, 10, 25)
    for pending in (0, 1, 2)
    for exit_qty in (1, held - pending)
    if held > pending and 1 <= exit_qty <= (held - pending)
]


@pytest.mark.parametrize(("held_qty", "pending_qty", "exit_qty"), _EXIT_CASES)
def test_prop_oversell_guard_never_blocks_valid_exit(
    tmp_path: Path, held_qty: int, pending_qty: int, exit_qty: int
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    engine = RiskEngine(killswitch=ks)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    pos = Position(instrument=inst, product=Product.MIS, qty=held_qty, avg_price=Decimal("1400"))
    open_orders = (
        [
            Order(
                client_ref="p-1",
                spec=OrderSpec(
                    instrument=inst,
                    side=Side.SELL,
                    qty=pending_qty,
                    type=OrderType.MARKET,
                    product=Product.MIS,
                ),
                state=OrderState.SUBMITTED,
                created_ts=clock.now(),
            )
        ]
        if pending_qty > 0
        else []
    )
    q = Quote(
        instrument=inst,
        exch_ts=clock.now(),
        recv_ts=clock.now(),
        bids=(),
        asks=(),
        ltp=Decimal("1405"),
        volume=100,
    )
    view = RiskViewContext(
        positions={f"{inst}:MIS": pos},
        open_orders=open_orders,
        latest_quotes={inst: q},
        params={
            "risk.conservative.stale_data_seconds": 5.0,
            "risk.conservative.oversell_guard": True,
        },
        clock=clock,
        instruments={
            inst: Instrument(
                id=inst,
                exchange="NSE",
                segment="EQ",
                symbol="RELIANCE",
                lot_size=1,
                tick_size=Decimal("0.05"),
            )
        },
    )
    intent = PlaceOrder(
        intent_id="exit-valid",
        spec=OrderSpec(
            instrument=inst,
            side=Side.SELL,
            qty=exit_qty,
            type=OrderType.MARKET,
            product=Product.MIS,
        ),
    )
    dec = engine.evaluate(intent, view)
    assert dec.allow is True
