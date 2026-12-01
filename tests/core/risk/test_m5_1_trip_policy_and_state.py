"""Tests for M5-1 CP1: TripPolicy, RiskState, RiskEngine integration, and risk_monitors.toml."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algodesk.api.errors import ParamError
from algodesk.api.kinds import Mode
from algodesk.api.market import InstrumentId, Level, Quote
from algodesk.api.trading import (
    OrderSpec,
    OrderType,
    PlaceOrder,
    Position,
    Product,
    Side,
)
from algodesk.params.registry import ParamRegistry
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy
from algodesk.risk.view import RiskViewContext


class FakeClock:
    def __init__(self, ts: datetime | None = None) -> None:
        self._ts = ts or datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)  # 09:30 IST

    def now(self) -> datetime:
        return self._ts

    def advance(self, seconds: float) -> datetime:
        self._ts = self._ts + timedelta(seconds=seconds)
        return self._ts


class FakeJournal:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def append(self, kind: str, payload: dict[str, Any], durable: bool = False) -> None:
        self.events.append({"kind": kind, "payload": payload, "durable": durable})


def _make_view(clock: FakeClock, positions: dict[Any, Position] | None = None) -> RiskViewContext:
    inst = InstrumentId("NSE:EQ:RELIANCE")
    now = clock.now()
    q = Quote(
        instrument=inst,
        exch_ts=now,
        recv_ts=now,
        bids=(Level(price=Decimal("2500"), qty=10, orders=1),),
        asks=(Level(price=Decimal("2501"), qty=10, orders=1),),
        ltp=Decimal("2500.5"),
        volume=1000,
    )
    return RiskViewContext(
        portfolio=None,
        positions=positions or {},
        open_orders=[],
        daily_pnl=Decimal("0"),
        latest_quotes={inst: q},
        params={"risk.conservative.stale_data_seconds": 5.0},
        clock=clock,
        instruments={},
        profile="conservative",
    )


def _buy_intent(inst: str = "NSE:EQ:RELIANCE") -> PlaceOrder:
    return PlaceOrder(
        intent_id="buy-1",
        spec=OrderSpec(
            instrument=InstrumentId(inst),
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        ),
    )


def _sell_intent(inst: str = "NSE:EQ:RELIANCE") -> PlaceOrder:
    return PlaceOrder(
        intent_id="sell-1",
        spec=OrderSpec(
            instrument=InstrumentId(inst),
            side=Side.SELL,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        ),
    )


def test_risk_state_missing_and_corrupt(tmp_path: Path) -> None:
    sf = tmp_path / "data" / "state" / "risk_state.json"
    clock = FakeClock()
    rs = RiskState(state_file=sf, clock=clock)
    assert rs.is_corrupt is False
    assert rs.active_blocks() == []
    assert rs.effective_action() == (None, None)

    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text("{not valid json", encoding="utf-8")
    rs2 = RiskState(state_file=sf, clock=clock)
    assert rs2.is_corrupt is True
    action, blk = rs2.effective_action()
    assert action == TripAction.BLOCK_ENTRIES
    assert blk is not None
    assert blk.scope == Scope.GLOBAL
    assert blk.rule == "risk_state.corrupt"


def test_risk_state_persistence_most_restrictive_and_resets(tmp_path: Path) -> None:
    sf = tmp_path / "risk_state.json"
    clock = FakeClock(datetime(2026, 11, 26, 5, 0, 0, tzinfo=UTC))  # Thu 2026-11-26 10:30 IST
    journal = FakeJournal()
    rs = RiskState(state_file=sf, journal=journal, clock=clock)

    rs.add_block(
        policy=TripPolicy(
            scope=Scope.INSTRUMENT, action=TripAction.WARN, reset=ResetRule.NEXT_SESSION
        ),
        rule="warn_inst",
        reason="Warn on RELIANCE",
        target="NSE:EQ:RELIANCE",
        values={"x": 1},
    )
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.NEXT_SESSION
        ),
        rule="daily_loss",
        reason="Daily loss breached",
        values={"loss": 1500.0},
    )
    rs.add_block(
        policy=TripPolicy(scope=Scope.STRATEGY, action=TripAction.KILL, reset=ResetRule.NEXT_WEEK),
        rule="strat_kill",
        reason="Strategy kill",
        target="sma_cross",
    )

    # Same-day restart restores blocks
    rs_restarted = RiskState(state_file=sf, clock=clock)
    assert len(rs_restarted.active_blocks()) == 3
    act_global, _ = rs_restarted.effective_action(instrument="NSE:EQ:RELIANCE")
    assert act_global == TripAction.BLOCK_ENTRIES
    act_strat, _ = rs_restarted.effective_action(strategy="sma_cross", instrument="NSE:EQ:RELIANCE")
    assert act_strat == TripAction.KILL  # most restrictive wins

    # Next session in same ISO week (Fri 2026-11-27): next_session clears, next_week remains
    cleared = rs_restarted.advance_session("2026-11-27")
    assert {b.rule for b in cleared} == {"warn_inst", "daily_loss"}
    assert [b.rule for b in rs_restarted.active_blocks()] == ["strat_kill"]

    # Advance to Monday next ISO week (2026-11-30): next_week clears
    cleared2 = rs_restarted.advance_session("2026-11-30")
    assert [b.rule for b in cleared2] == ["strat_kill"]
    assert rs_restarted.active_blocks() == []


def test_risk_state_auto_expiry(tmp_path: Path) -> None:
    sf = tmp_path / "risk_state.json"
    clock = FakeClock()
    rs = RiskState(state_file=sf, clock=clock)
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL,
            action=TripAction.BLOCK_ENTRIES,
            reset=ResetRule.AUTO,
            clear_seconds=60.0,
        ),
        rule="order_rate",
        reason="Too many orders",
    )
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES
    clock.advance(59.0)
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES
    clock.advance(2.0)
    assert rs.effective_action() == (None, None)


def test_risk_engine_order_and_reducing_bypass(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = FakeJournal()
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    rs = RiskState(state_file=tmp_path / "rs.json", journal=journal, clock=clock, in_memory=True)
    engine = RiskEngine(killswitch=ks, journal=journal, risk_state=rs)

    inst = InstrumentId("NSE:EQ:RELIANCE")
    pos = Position(
        instrument=inst,
        product=Product.MIS,
        qty=5,
        avg_price=Decimal("2500"),
    )
    view = _make_view(clock, positions={(inst, Product.MIS): pos})

    # 1. block_entries rejects BUY entry with rule & values, allows SELL reducing
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.NEXT_SESSION
        ),
        rule="daily_loss",
        reason="Daily loss breached",
        values={"loss": 2000.0, "limit": 1500.0},
    )
    dec_buy = engine.evaluate(_buy_intent(), view)
    assert dec_buy.allow is False
    assert dec_buy.rule == "daily_loss"
    assert dec_buy.values["loss"] == 2000.0

    dec_sell = engine.evaluate(_sell_intent(), view)
    assert dec_sell.allow is True
    assert journal.events[-1]["kind"] == "risk.decision"

    # 2. kill in RiskState blocks even reducing orders
    rs.add_block(
        policy=TripPolicy(scope=Scope.GLOBAL, action=TripAction.KILL, reset=ResetRule.MANUAL),
        rule="drawdown_halt",
        reason="Drawdown halt",
        values={"drawdown_pct": 6.5},
    )
    dec_sell_killed = engine.evaluate(_sell_intent(), view)
    assert dec_sell_killed.allow is False
    assert dec_sell_killed.rule == "drawdown_halt"

    # 3. KillSwitch takes precedence over RiskState
    ks.trip("Manual emergency", by="test")
    dec_ks = engine.evaluate(_sell_intent(), view)
    assert dec_ks.allow is False
    assert dec_ks.rule == "killswitch"


def test_risk_monitors_toml_and_adr010_loosening(tmp_path: Path) -> None:
    reg = ParamRegistry(tmp_path / "params.db", mode=Mode.LIVE, armed=lambda: True)
    reg.load_defaults(Path("config/params"))

    assert reg.get("risk.monitor.daily_loss.action") == "block_entries"
    assert reg.get("risk.monitor.daily_loss.reset") == "next_session"
    assert reg.get("risk.monitor.weekly_loss.reset") == "next_week"
    assert reg.get("risk.monitor.drawdown_halt.action") == "kill"
    assert reg.get("risk.monitor.drawdown_halt.reset") == "manual"
    assert reg.get("risk.monitor.order_rate.window_seconds") == 60
    assert reg.get("risk.monitor.order_rate.clear_seconds") == 60
    assert reg.get("risk.monitor.unfilled_order.warn_seconds") == 30
    assert reg.get("risk.monitor.unfilled_order.cancel_seconds") == 120

    # Bounds and enum validation
    with pytest.raises(ParamError):
        reg.set("risk.monitor.daily_loss.action", "invalid_action", by="test", reason="test")
    with pytest.raises(ParamError):
        reg.set("risk.monitor.unfilled_order.warn_seconds", 0, by="test", reason="test")

    # ADR-010: changing action toward warn counts as loosening and requires confirmation when armed
    with pytest.raises(ParamError):
        reg.set("risk.monitor.daily_loss.action", "warn", by="test", reason="loosen")
    res = reg.set(
        "risk.monitor.daily_loss.action",
        "warn",
        by="test",
        reason="loosen",
        confirm="LOOSEN risk.monitor.daily_loss.action",
    )
    assert res.direction == "loosen"
    assert res.status == "pending"

    # Changing toward kill counts as tightening (applied immediately)
    res_tight = reg.set("risk.monitor.daily_loss.action", "kill", by="test", reason="tighten")
    assert res_tight.direction == "tighten"
    assert res_tight.status == "applied"
