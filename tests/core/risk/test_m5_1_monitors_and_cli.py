"""Tests for M5-1 CP2: Monitors (daily, weekly, drawdown, order_rate, unfilled_order), CLI."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from algodesk.api.checks import Severity
from algodesk.api.market import InstrumentId
from algodesk.api.trading import (
    Charges,
    Fill,
    FillEvent,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    Product,
    RiskDecision,
    Side,
    VenueEvent,
)
from algodesk.cli.app import app
from algodesk.engine.notify import NotifyBridge
from algodesk.journal.kinds import is_registered_kind
from algodesk.oms.manager import OrderManager
from algodesk.ops.checks import _check_risk_state
from algodesk.portfolio.ledger import PortfolioLedger
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.monitor import RiskMonitor
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy


class FakeClock:
    def __init__(self, ts: datetime | None = None) -> None:
        self._ts = ts or datetime(2026, 11, 27, 4, 0, 0, tzinfo=UTC)  # Fri 09:30 IST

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


class FakeNotifier:
    def __init__(self, should_fail: bool = False) -> None:
        self.messages: list[Any] = []
        self.should_fail = should_fail

    def send(self, msg: Any) -> None:
        if self.should_fail:
            raise RuntimeError("Telegram down")
        self.messages.append(msg)


class FakeFeeEngine:
    def calculate_trade_charges(self, **kwargs: Any) -> Charges:
        return Charges(items={})


class FakeVenue:
    def __init__(self) -> None:
        self.submitted: list[str] = []
        self.cancelled: list[str] = []

    async def place(self, spec: Any, client_ref: str) -> str:
        self.submitted.append(client_ref)
        return f"v-{client_ref}"

    async def cancel(self, client_ref: str) -> None:
        self.cancelled.append(client_ref)


def _dummy_fill_event(clock: FakeClock) -> FillEvent:
    fill = Fill(
        fill_id="f-1",
        client_ref="ref-1",
        qty=1,
        price=Decimal("100"),
        ts=clock.now(),
        charges=Charges(items={}),
        instrument=InstrumentId("NSE:EQ:RELIANCE"),
        side=Side.BUY,
        product=Product.MIS,
    )
    return FillEvent(fill=fill, order=None)


def test_daily_loss_blocks_entries_and_resets_next_session(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 11, 26, 5, 0, 0, tzinfo=UTC))  # Thu 2026-11-26 IST
    journal = FakeJournal()
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock)
    rs = RiskState(state_file=tmp_path / "rs.json", journal=journal, clock=clock)
    ledger = PortfolioLedger(starting_cash=Decimal("100000.00"))
    notifier = FakeNotifier()
    notify = NotifyBridge([notifier], journal=journal, clock=clock)

    monitor = RiskMonitor(
        killswitch=ks,
        portfolio=ledger,
        params={"risk.conservative.daily_loss_limit_pct": 1.5},
        profile="conservative",
        allocated_capital=Decimal("100000.00"),
        risk_state=rs,
        clock=clock,
        notify=notify,
    )
    monitor.on_session_start("2026-11-26")

    # Drop 2000 (2% >= 1.5%): blocks entries, does NOT trip persistent killswitch
    ledger.starting_cash = Decimal("98000.00")
    assert monitor.on_fill(_dummy_fill_event(clock)) is True
    assert ks.is_active() is False
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES
    assert len(notifier.messages) == 1

    # Next session (2026-11-27): daily_loss block lifts
    monitor.on_session_start("2026-11-27")
    assert rs.effective_action() == (None, None)


def test_weekly_loss_resets_next_iso_week_with_monday_holiday(tmp_path: Path) -> None:
    # Fri 2026-11-27 (ISO week 48). Mon 2026-11-30 holiday; next session Tue 2026-12-01 (week 49).
    clock = FakeClock(datetime(2026, 11, 27, 5, 0, 0, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock)
    ledger = PortfolioLedger(starting_cash=Decimal("100000.00"))
    monitor = RiskMonitor(
        killswitch=ks,
        portfolio=ledger,
        params={
            "risk.conservative.daily_loss_limit_pct": 10.0,
            "risk.conservative.weekly_loss_limit_pct": 3.0,
        },
        profile="conservative",
        allocated_capital=Decimal("100000.00"),
        risk_state=rs,
        clock=clock,
    )
    monitor.on_session_start("2026-11-27")

    # Lose 3500 (3.5% >= 3.0%)
    ledger.starting_cash = Decimal("96500.00")
    assert monitor.check_weekly_loss() is True
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES

    # Same ISO week Saturday special session (2026-11-28): still blocked
    monitor.on_session_start("2026-11-28")
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES

    # Next ISO week Tuesday 2026-12-01 (after Monday holiday): clears!
    monitor.on_session_start("2026-12-01")
    assert rs.effective_action() == (None, None)


def test_drawdown_halt_kills_and_persists(tmp_path: Path) -> None:
    clock = FakeClock()
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock)
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock)
    ledger = PortfolioLedger(starting_cash=Decimal("100000.00"))
    monitor = RiskMonitor(
        killswitch=ks,
        portfolio=ledger,
        params={"risk.conservative.drawdown_halt_pct": 6.0},
        profile="conservative",
        allocated_capital=Decimal("100000.00"),
        risk_state=rs,
        clock=clock,
    )
    ledger.starting_cash = Decimal("93500.00")  # 6.5% drawdown
    assert monitor.check_drawdown() is True
    assert ks.is_active() is True
    # Session advance does NOT clear manual drawdown_halt
    monitor.on_session_start("2026-11-30")
    assert ks.is_active() is True
    assert rs.effective_action()[0] == TripAction.KILL


def test_order_rate_auto_clears_after_60s(tmp_path: Path) -> None:
    clock = FakeClock()
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    ledger = PortfolioLedger(starting_cash=Decimal("100000.00"))
    monitor = RiskMonitor(
        killswitch=ks,
        portfolio=ledger,
        params={
            "risk.conservative.max_orders_per_minute": 3,
            "risk.monitor.order_rate.window_seconds": 60,
            "risk.monitor.order_rate.clear_seconds": 60,
        },
        profile="conservative",
        risk_state=rs,
        clock=clock,
    )
    assert monitor.record_order_submission() is False
    assert monitor.record_order_submission() is False
    assert monitor.record_order_submission() is False
    assert monitor.record_order_submission() is True  # 4th > 3
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES

    clock.advance(61.0)
    assert rs.effective_action() == (None, None)


def test_unfilled_order_timer_market_only_and_late_fill(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = FakeJournal()
    venue = FakeVenue()
    notifier = FakeNotifier(should_fail=True)  # verify never blocking on notifier failure
    notify = NotifyBridge([notifier], journal=journal, clock=clock)
    oms = OrderManager(
        bus=None,
        journal=journal,
        clock=clock,
        venue=venue,
        fee_engine=FakeFeeEngine(),
        schedule=None,
        params={
            "oms.submit_timeout_ms": 5000,
            "risk.monitor.unfilled_order.warn_seconds": 30,
            "risk.monitor.unfilled_order.cancel_seconds": 120,
        },
        run_id="r1",
    )
    oms.notify = notify

    async def _run() -> None:
        allow_dec = RiskDecision(allow=True, rule="ok", reason="ok", values={})
        mkt = await oms.submit(
            PlaceOrder(
                intent_id="int-mkt",
                spec=OrderSpec(
                    instrument=InstrumentId("NSE:EQ:RELIANCE"),
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.MARKET,
                    product=Product.MIS,
                ),
            ),
            allow_dec,
        )
        lmt = await oms.submit(
            PlaceOrder(
                intent_id="int-lmt",
                spec=OrderSpec(
                    instrument=InstrumentId("NSE:EQ:TCS"),
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.LIMIT,
                    price=Decimal("3500"),
                    product=Product.MIS,
                ),
            ),
            allow_dec,
        )
        oms.apply_venue_event(VenueEvent(kind="ack", client_ref=mkt.client_ref, ts=clock.now()))
        oms.apply_venue_event(VenueEvent(kind="ack", client_ref=lmt.client_ref, ts=clock.now()))

        # At 31s: MARKET warns, LIMIT unaffected
        clock.advance(31.0)
        cancelled = await oms.check_unfilled_orders()
        assert cancelled == []
        warn_evs = [e for e in journal.events if e["kind"] == "order.unfilled_warn"]
        assert len(warn_evs) == 1
        assert warn_evs[0]["payload"]["client_ref"] == mkt.client_ref

        # At 121s: MARKET cancels (CANCEL_REQUESTED), no duplicate cancel on next tick
        clock.advance(90.0)
        cancelled2 = await oms.check_unfilled_orders()
        assert cancelled2 == [mkt.client_ref]
        assert mkt.state == OrderState.CANCEL_REQUESTED
        assert lmt.state == OrderState.ACKNOWLEDGED
        assert venue.cancelled == [mkt.client_ref]

        cancelled3 = await oms.check_unfilled_orders()
        assert cancelled3 == []
        assert len([e for e in journal.events if e["kind"] == "order.unfilled_cancel"]) == 1

        # Late fill after CANCEL_REQUESTED is applied normally
        oms.apply_venue_event(
            VenueEvent(
                kind="fill",
                client_ref=mkt.client_ref,
                qty=1,
                price=Decimal("2500"),
                ts=clock.now(),
            )
        )
        assert mkt.state == OrderState.FILLED

    asyncio.run(_run())


def test_journal_kinds_registered() -> None:
    for k in ("risk.state", "risk.cleared", "order.unfilled_warn", "order.unfilled_cancel"):
        assert is_registered_kind(k) is True
    assert is_registered_kind("unknown.bogus_kind") is False


def test_cli_risk_status_and_doctor_check(tmp_path: Path) -> None:
    (tmp_path / "data" / "state").mkdir(parents=True)
    rs_file = tmp_path / "data" / "state" / "risk_state.json"

    class _Paths:
        data = tmp_path / "data"

    class _RT:
        paths = _Paths()

    # 1. Clear state
    res_ok = _check_risk_state(_RT())  # type: ignore[arg-type]
    assert res_ok.ok is True

    runner = CliRunner()
    cli_res = runner.invoke(app, ["--root", str(tmp_path), "risk", "status", "--json"])
    assert cli_res.exit_code == 0
    assert json.loads(cli_res.stdout)["blocks"] == []

    # 2. Active block -> doctor warns, CLI shows block
    rs = RiskState(state_file=rs_file)
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.NEXT_SESSION
        ),
        rule="daily_loss_limit_pct",
        reason="Daily loss breached",
    )
    res_warn = _check_risk_state(_RT())  # type: ignore[arg-type]
    assert res_warn.ok is False
    assert res_warn.severity == Severity.WARNING

    cli_res2 = runner.invoke(app, ["--root", str(tmp_path), "risk", "status"])
    assert cli_res2.exit_code == 0
    assert "daily_loss_limit_pct" in cli_res2.stdout

    # 3. Corrupt file -> doctor critical
    rs_file.write_text("{corrupt", encoding="utf-8")
    res_crit = _check_risk_state(_RT())  # type: ignore[arg-type]
    assert res_crit.ok is False
    assert res_crit.severity == Severity.CRITICAL
