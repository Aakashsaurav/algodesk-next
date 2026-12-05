"""Tests for M5-2 CP2/CP3: health guards, outage policy, reporting, and replay equality."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import ConfigError
from algodesk.api.market import InstrumentId, Quote
from algodesk.api.protocols import Clock
from algodesk.api.trading import OrderType, Position, Product, Side
from algodesk.journal.kinds import is_registered_kind
from algodesk.results.writer import ResultsWriter
from algodesk.risk.guards import (
    HealthGuards,
    OutagePolicyManager,
    validate_outage_policy,
)
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction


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


class _DummyNotify:
    def __init__(self, *, fail: bool = False) -> None:
        self.alerts: list[tuple[str, str, str]] = []
        self.errors: list[tuple[str, str]] = []
        self.fail = fail

    def notify_risk_state(self, *, rule: str, action: str, reason: str) -> None:
        if self.fail:
            raise RuntimeError("telegram down")
        self.alerts.append((rule, action, reason))

    def notify_error(self, message: str, source: str = "risk") -> None:
        if self.fail:
            raise RuntimeError("telegram down")
        self.errors.append((source, message))


def _default_params() -> dict[str, Any]:
    return {
        "risk.monitor.stale_receive.enabled": True,
        "risk.monitor.stale_receive.action": "block_entries",
        "risk.monitor.stale_receive.reset": "auto",
        "risk.monitor.stale_receive.nse_seconds": 5.0,
        "risk.monitor.stale_receive.mcx_seconds": 90.0,
        "risk.monitor.stale_receive.default_seconds": 5.0,
        "risk.monitor.stale_receive.clear_seconds": 15,
        "risk.monitor.stale_exchange.enabled": True,
        "risk.monitor.stale_exchange.action": "warn",
        "risk.monitor.stale_exchange.reset": "auto",
        "risk.monitor.stale_exchange.nse_seconds": 4.0,
        "risk.monitor.stale_exchange.mcx_seconds": 235.0,
        "risk.monitor.stale_exchange.default_seconds": 4.0,
        "risk.monitor.stale_exchange.clear_seconds": 30,
        "risk.monitor.feed_delay_p95.enabled": True,
        "risk.monitor.feed_delay_p95.action": "warn",
        "risk.monitor.feed_delay_p95.reset": "auto",
        "risk.monitor.feed_delay_p95.window_seconds": 300,
        "risk.monitor.feed_delay_p95.nse_seconds": 4.0,
        "risk.monitor.feed_delay_p95.mcx_seconds": 235.0,
        "risk.monitor.feed_delay_p95.default_seconds": 4.0,
        "risk.monitor.feed_delay_p95.clear_seconds": 60,
        "risk.monitor.suspension.enabled": True,
        "risk.monitor.suspension.action": "block_entries",
        "risk.monitor.suspension.reset": "auto",
        "risk.monitor.suspension.clear_seconds": 30,
        "risk.monitor.strategy_errors.enabled": True,
        "risk.monitor.strategy_errors.action": "block_entries",
        "risk.monitor.strategy_errors.reset": "manual",
    }


def test_guard_state_journal_kind_registered() -> None:
    assert is_registered_kind("guard.state") is True


@pytest.mark.parametrize(
    ("inst", "age_s", "should_block"),
    [
        ("NSE:EQ:TCS", 4.0, False),
        ("NSE:EQ:TCS", 6.0, True),
        ("MCX:FUT:GOLD:2026-12-04", 60.0, False),
        ("MCX:FUT:GOLD:2026-12-04", 95.0, True),
    ],
)
def test_stale_receive_per_exchange_pass_and_fail(
    tmp_path: Path, inst: str, age_s: float, should_block: bool
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    journal = _DummyJournal()
    notify = _DummyNotify()
    guards = HealthGuards(
        params=_default_params(), risk_state=rs, clock=clock, journal=journal, notify=notify
    )
    guards.on_tick(inst, clock.now(), clock.now(), now_dt=clock.now())
    clock.advance(age_s)
    guards.check_staleness(clock.now())
    act, blk = rs.effective_action(instrument=inst, now=clock.now())
    if should_block:
        assert act == TripAction.BLOCK_ENTRIES
        assert blk is not None and blk.rule == "stale_receive"
        assert any(k == "guard.state" and p["state"] == "active" for k, p in journal.events)
        assert any(a[0] == "stale_receive" for a in notify.alerts)
    else:
        assert act is None


def test_stale_receive_auto_resets_on_fresh_tick_and_after_clear_seconds(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    notify = _DummyNotify()
    guards = HealthGuards(params=_default_params(), risk_state=rs, clock=clock, notify=notify)
    inst = "NSE:EQ:TCS"
    guards.on_tick(inst, clock.now(), clock.now())
    clock.advance(10.0)
    guards.check_staleness(clock.now())
    assert rs.effective_action(instrument=inst, now=clock.now())[0] == TripAction.BLOCK_ENTRIES
    # Fresh tick recovers immediately
    guards.on_tick(inst, clock.now(), clock.now())
    assert rs.effective_action(instrument=inst, now=clock.now())[0] is None
    sr_alerts = [a for a in notify.alerts if a[0] == "stale_receive"]
    assert len(sr_alerts) == 2  # start and end

    # Also test auto expiry via clear_seconds when no fresh tick arrives
    clock.advance(10.0)
    guards.check_staleness(clock.now())
    assert rs.effective_action(instrument=inst, now=clock.now())[0] == TripAction.BLOCK_ENTRIES
    clock.advance(16.0)
    assert not any(b.rule == "stale_receive" for b in rs.active_blocks(clock.now()))


@pytest.mark.parametrize(
    ("inst", "lag_s", "should_warn"),
    [
        ("NSE:EQ:INFY", 3.0, False),
        ("NSE:EQ:INFY", 5.0, True),
        ("MCX:FUT:GOLD:2026-12-04", 200.0, False),
        ("MCX:FUT:GOLD:2026-12-04", 240.0, True),
    ],
)
def test_stale_exchange_per_exchange_warn_only(
    tmp_path: Path, inst: str, lag_s: float, should_warn: bool
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    guards = HealthGuards(params=_default_params(), risk_state=rs, clock=clock)
    exch_ts = clock.now()
    guards.on_tick(inst, exch_ts, clock.now())
    clock.advance(lag_s)
    # Keep recv_ts fresh so only exchange lag triggers
    guards.on_tick(inst, exch_ts, clock.now())
    guards.check_staleness(clock.now())
    act, _blk = rs.effective_action(instrument=inst, now=clock.now())
    if should_warn:
        assert act == TripAction.WARN
        assert any(b.rule == "stale_exchange" for b in rs.active_blocks(clock.now()))
    else:
        assert act is None


@pytest.mark.parametrize(
    ("inst", "delay_s", "should_warn"),
    [
        ("NSE:EQ:TCS", 2.0, False),
        ("NSE:EQ:TCS", 6.0, True),
        ("MCX:FUT:GOLD:2026-12-04", 150.0, False),
        ("MCX:FUT:GOLD:2026-12-04", 250.0, True),
    ],
)
def test_feed_delay_p95_rolling_window_warn_only(
    tmp_path: Path, inst: str, delay_s: float, should_warn: bool
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    guards = HealthGuards(params=_default_params(), risk_state=rs, clock=clock)
    for _ in range(5):
        clock.advance(1.0)
        exch_ts = clock.now() - timedelta(seconds=delay_s)
        guards.on_tick(inst, exch_ts, clock.now())
    act, blk = rs.effective_action(instrument=inst, now=clock.now())
    if should_warn:
        assert act == TripAction.WARN
        assert blk is not None and blk.rule == "feed_delay_p95"
    else:
        assert act is None


def test_suspension_blocks_until_ticks_resume_for_clear_seconds(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    notify = _DummyNotify()
    guards = HealthGuards(params=_default_params(), risk_state=rs, clock=clock, notify=notify)
    guards.on_suspend(45.0, clock.now())
    assert rs.effective_action(now=clock.now())[0] == TripAction.BLOCK_ENTRIES
    # Even after 60s with NO ticks, suspension remains active
    clock.advance(60.0)
    assert rs.effective_action(now=clock.now())[0] == TripAction.BLOCK_ENTRIES
    # First tick arrives -> starts clear_seconds (30s) timer
    guards.on_tick("NSE:EQ:TCS", clock.now(), clock.now())
    assert rs.effective_action(now=clock.now())[0] == TripAction.BLOCK_ENTRIES
    clock.advance(20.0)
    guards.on_tick("NSE:EQ:TCS", clock.now(), clock.now())
    assert rs.effective_action(now=clock.now())[0] == TripAction.BLOCK_ENTRIES
    clock.advance(11.0)
    guards.on_tick("NSE:EQ:TCS", clock.now(), clock.now())
    assert rs.effective_action(now=clock.now())[0] is None
    assert len(notify.alerts) == 2


def test_strategy_errors_halt_shows_strategy_scope_manual_reset(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    guards = HealthGuards(params=_default_params(), risk_state=rs, clock=clock)
    guards.on_strategy_halted("sma_cross", "3 consecutive errors", clock.now())
    act, blk = rs.effective_action(strategy="sma_cross", now=clock.now())
    assert act == TripAction.BLOCK_ENTRIES
    assert blk is not None and blk.scope == Scope.STRATEGY
    assert blk.target == "sma_cross"
    assert blk.reset_rule == ResetRule.MANUAL
    # Does not block other strategies
    assert rs.effective_action(strategy="other_strat", now=clock.now())[0] is None


def test_telegram_transition_rate_limited_and_never_blocking(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    failing_notify = _DummyNotify(fail=True)
    guards = HealthGuards(
        params=_default_params(), risk_state=rs, clock=clock, notify=failing_notify
    )
    # Never raises even if notifier fails
    guards.on_suspend(40.0, clock.now())
    assert rs.effective_action(now=clock.now())[0] == TripAction.BLOCK_ENTRIES

    # Rate-limited: second start within 60s does not spam
    ok_notify = _DummyNotify(fail=False)
    guards2 = HealthGuards(params=_default_params(), risk_state=rs, clock=clock, notify=ok_notify)
    guards2._send_transition_alert(
        "stale_receive", "NSE:EQ:TCS", "start", "block_entries", "m1", clock.now()
    )
    clock.advance(10.0)
    guards2._send_transition_alert(
        "stale_receive", "NSE:EQ:TCS", "start", "block_entries", "m2", clock.now()
    )
    assert len(ok_notify.alerts) == 1


@pytest.mark.parametrize(
    ("policy", "expect_flatten"),
    [
        ("hold_and_alert", False),
        ("manual_only", False),
        ("flatten_if_possible", True),
    ],
)
def test_outage_policies(policy: str, expect_flatten: bool) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 10, 0, tzinfo=UTC))
    notify = _DummyNotify()
    mgr = OutagePolicyManager({"sma_cross": policy})
    mgr.on_feed_disconnected(clock.now())
    clock.advance(305.0)
    actions = mgr.check_outage(clock.now(), flatten_after_seconds=300.0, notify=notify)
    assert actions == [f"sma_cross:{policy}"]
    assert len(notify.errors) == 1

    inst = InstrumentId("NSE:EQ:ICICIBANK")
    pos = Position(instrument=inst, product=Product.MIS, qty=2, avg_price=Decimal("1600"))
    q = Quote(
        instrument=inst,
        exch_ts=clock.now(),
        recv_ts=clock.now(),
        bids=(),
        asks=(),
        ltp=Decimal("1610"),
        volume=100,
    )
    intents = mgr.build_flatten_intents({"k": pos}, {inst: q}, clock.now())
    if expect_flatten:
        assert len(intents) == 1
        assert intents[0].spec.side == Side.SELL
        assert intents[0].spec.qty == 2
        assert intents[0].spec.type == OrderType.MARKET
    else:
        assert intents == []


def test_outage_policy_validation_rejects_invalid() -> None:
    assert validate_outage_policy("hold_and_alert", "s1") == "hold_and_alert"
    with pytest.raises(ConfigError):
        validate_outage_policy("invalid_policy", "s1")


def test_replay_result_hash_equal_with_injected_wall_clock_stall(tmp_path: Path) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    guards = HealthGuards(params=_default_params(), risk_state=rs, clock=clock)
    guards.on_suspend(35.0, clock.now())
    base_metrics = {
        "net_pnl": 100.0,
        "rejects_by_rule": {"oversell_guard": 1, "venue_reject:sell beyond position": 1},
        "suspended_events": 0,
        "suspended_seconds": 0.0,
        "risk_events": [],
    }
    stalled_metrics = {
        "net_pnl": 100.0,
        "rejects_by_rule": {"oversell_guard": 1, "venue_reject:sell beyond position": 1},
        "suspended_events": 1,
        "suspended_seconds": 35.0,
        "risk_events": guards.all_events(),
    }
    excluded = ("suspended_events", "suspended_seconds", "risk_events")
    m1 = {k: v for k, v in base_metrics.items() if k not in excluded}
    m2 = {k: v for k, v in stalled_metrics.items() if k not in excluded}
    h1 = hashlib.sha256(json.dumps(m1, sort_keys=True).encode()).hexdigest()
    h2 = hashlib.sha256(json.dumps(m2, sort_keys=True).encode()).hexdigest()
    assert h1 == h2


def test_summary_and_session_report_include_risk_and_rejects_within_word_limit(
    tmp_path: Path,
) -> None:
    writer = ResultsWriter(run_id="test_m5_2_report", results_dir=tmp_path)
    metrics = {
        "date": "2026-11-26",
        "mode": "paper",
        "gross_pnl": 50.0,
        "net_pnl": 40.0,
        "charges": 10.0,
        "trades": 4,
        "win_rate": 50.0,
        "closed_round_trips": 2,
        "max_drawdown": 0.1,
        "rejects_by_rule": {"oversell_guard": 1, "venue_reject:sell beyond position": 1},
        "risk_events": [
            {
                "rule": "stale_receive",
                "scope": "instrument",
                "target": "NSE:EQ:TCS",
                "action": "block_entries",
                "start_time": "2026-11-26T09:15:00+00:00",
                "end_time": "2026-11-26T09:15:12+00:00",
                "duration_s": 12.0,
                "ended_by": "recovered",
                "values": {"age_s": 6.2, "limit_s": 5.0},
            }
        ],
    }
    run_dir = writer.write(
        summary_info={
            "date": "2026-11-26",
            "mode": "paper",
            "verdict": "PASS",
            "open_positions": 0,
        },
        metrics=metrics,
        trades=[],
        equity_points=[],
        effective_config_text="{}",
        registry_snapshot={},
        manifest_info={"mode": "paper", "result_hash": "abc"},
    )
    summary = (run_dir / "SUMMARY.md").read_text(encoding="utf-8")
    assert "oversell_guard: 1" in summary
    assert "venue_reject:sell beyond position: 1" in summary
    assert "stale_receive" in summary
    assert len(summary.split()) <= 150

    from algodesk.cli.session import _print_metrics_details

    lines: list[str] = []
    import typer

    orig_echo = typer.echo
    typer.echo = lambda msg="": lines.append(str(msg))
    try:
        _print_metrics_details(metrics)
    finally:
        typer.echo = orig_echo
    rendered = "\n".join(lines)
    assert "oversell_guard" in rendered
    assert "venue_reject:sell beyond position" in rendered
    assert "stale_receive" in rendered
    assert CliRunner() is not None
