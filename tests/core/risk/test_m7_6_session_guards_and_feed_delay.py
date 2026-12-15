"""Tests for M7-6 session-scoped health guards and feed-delay statistics."""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from algodesk.api.market import InstrumentId, Tick
from algodesk.api.protocols import TradingSession
from algodesk.cli.app import app
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.engine.sessions import MarketState, SessionManager
from algodesk.results.writer import ResultsWriter
from algodesk.risk.guards import HealthGuards
from algodesk.risk.session_window import is_guard_window_open, is_tick_in_session
from algodesk.risk.state import RiskState

_IST = ZoneInfo("Asia/Kolkata")


def _ist_utc(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=_IST).astimezone(UTC)


class _StubCalendar:
    """Configurable exchange calendar for NSE/MCX/special/holiday tests."""

    def __init__(
        self,
        *,
        trading_days: set[date] | None = None,
        sessions_by_seg: dict[str, list[TradingSession]] | None = None,
    ) -> None:
        self._trading_days = trading_days
        self._sessions_by_seg = sessions_by_seg or {}

    def is_trading_day(self, d: date, segment: str = "") -> bool:
        if self._trading_days is not None:
            return d in self._trading_days
        return d.weekday() < 5

    def sessions(self, d: date, segment: str = "") -> list[TradingSession]:
        seg = segment.lower()
        if seg in self._sessions_by_seg:
            return self._sessions_by_seg[seg]
        if seg in ("eq", "fno"):
            return [
                TradingSession(
                    name="pre_open",
                    start=_ist_utc(d.year, d.month, d.day, 9, 0),
                    end=_ist_utc(d.year, d.month, d.day, 9, 15),
                    tradable=False,
                ),
                TradingSession(
                    name="regular",
                    start=_ist_utc(d.year, d.month, d.day, 9, 15),
                    end=_ist_utc(d.year, d.month, d.day, 15, 30),
                    tradable=True,
                ),
            ]
        return [
            TradingSession(
                name="morning",
                start=_ist_utc(d.year, d.month, d.day, 9, 0),
                end=_ist_utc(d.year, d.month, d.day, 16, 30),
                tradable=True,
            ),
            TradingSession(
                name="evening",
                start=_ist_utc(d.year, d.month, d.day, 17, 0),
                end=_ist_utc(d.year, d.month, d.day, 23, 30),
                tradable=True,
            ),
        ]

    def next_session(self, ts: datetime, segment: str = "") -> TradingSession:
        raise NotImplementedError


def _make_session_mgr(
    d: date,
    *,
    nse_running: bool = True,
    mcx_running: bool = True,
    trading_days: set[date] | None = None,
    sessions_by_seg: dict[str, list[TradingSession]] | None = None,
) -> SessionManager:
    cal = _StubCalendar(trading_days=trading_days, sessions_by_seg=sessions_by_seg)
    mgr = SessionManager({"NSE": cal, "MCX": cal})
    if nse_running:
        mgr.transition("NSE:EQ", MarketState.STARTING, "test")
        mgr.transition("NSE:EQ", MarketState.RUNNING, "test")
    if mcx_running:
        mgr.transition("MCX:COM", MarketState.STARTING, "test")
        mgr.transition("MCX:COM", MarketState.RUNNING, "test")
    return mgr


def _guard_params(grace_s: int = 60) -> dict[str, Any]:
    return {
        "risk.monitor.session_grace_seconds": grace_s,
        "risk.monitor.stale_receive.enabled": True,
        "risk.monitor.stale_receive.nse_seconds": 5,
        "risk.monitor.stale_receive.sustained_seconds": 30,
        "risk.monitor.stale_receive.sustained_mcx_seconds": 120,
        "risk.monitor.stale_exchange.enabled": True,
        "risk.monitor.stale_exchange.nse_seconds": 4,
        "risk.monitor.stale_exchange.min_ticks": 3,
        "risk.monitor.feed_delay_p95.enabled": True,
        "risk.monitor.feed_delay_p95.nse_seconds": 4,
        "risk.monitor.feed_delay_p95.window_seconds": 300,
    }


@pytest.mark.parametrize(
    ("case", "inst", "ts", "grace_s", "expected_open"),
    [
        ("pre_open_0850", "NSE:EQ:TCS", _ist_utc(2026, 12, 14, 8, 50), 60, False),
        ("pre_open_auction_0905", "NSE:EQ:TCS", _ist_utc(2026, 12, 14, 9, 5), 60, False),
        ("nse_inside_grace_091530", "NSE:EQ:TCS", _ist_utc(2026, 12, 14, 9, 15, 30), 60, False),
        ("nse_after_grace_091600", "NSE:EQ:TCS", _ist_utc(2026, 12, 14, 9, 16, 0), 60, True),
        ("nse_midday_1200", "NSE:EQ:TCS", _ist_utc(2026, 12, 14, 12, 0), 60, True),
        ("nse_closed_1530", "NSE:EQ:TCS", _ist_utc(2026, 12, 14, 15, 30), 60, False),
        ("mcx_between_sessions_1645", "MCX:COM:GOLD", _ist_utc(2026, 12, 14, 16, 45), 60, False),
        ("mcx_evening_grace_170030", "MCX:COM:GOLD", _ist_utc(2026, 12, 14, 17, 0, 30), 60, False),
        ("mcx_evening_open_1702", "MCX:COM:GOLD", _ist_utc(2026, 12, 14, 17, 2), 60, True),
    ],
)
def test_guard_window_table_driven(
    case: str, inst: str, ts: datetime, grace_s: int, expected_open: bool
) -> None:
    mgr = _make_session_mgr(date(2026, 12, 14))
    assert (
        is_guard_window_open(inst, ts, session_manager=mgr, grace_seconds=grace_s) is expected_open
    )


def test_guards_silent_on_holiday_and_pre_open() -> None:
    d = date(2026, 12, 14)
    holiday_mgr = _make_session_mgr(d, trading_days=set())
    rs = RiskState()
    clk = SimClock(_ist_utc(2026, 12, 14, 10, 0))
    guards = HealthGuards(
        params=_guard_params(), risk_state=rs, clock=clk, session_manager=holiday_mgr
    )
    # Ticks with huge lag on a holiday raise nothing
    for _ in range(5):
        guards.on_tick("NSE:EQ:TCS", _ist_utc(2026, 12, 11, 15, 0), clk.now(), now_dt=clk.now())
    guards.check_staleness(clk.now() + timedelta(seconds=120))
    assert guards.all_events() == []
    assert rs.active_blocks() == []

    # Pre-open silence on trading day raises nothing
    open_mgr = _make_session_mgr(d)
    clk_pre = SimClock(_ist_utc(2026, 12, 14, 8, 50))
    guards_pre = HealthGuards(
        params=_guard_params(), risk_state=rs, clock=clk_pre, session_manager=open_mgr
    )
    guards_pre.on_tick("NSE:EQ:TCS", _ist_utc(2026, 12, 11, 15, 29), clk_pre.now())
    guards_pre.check_staleness(clk_pre.now() + timedelta(seconds=600))
    assert guards_pre.all_events() == []


def test_guards_special_session_muhurat() -> None:
    d = date(2026, 11, 1)
    muhurat = [
        TradingSession(
            name="muhurat",
            start=_ist_utc(2026, 11, 1, 18, 0),
            end=_ist_utc(2026, 11, 1, 19, 0),
            tradable=True,
        )
    ]
    mgr = _make_session_mgr(d, trading_days={d}, sessions_by_seg={"eq": muhurat})
    rs = RiskState()
    t_tick = _ist_utc(2026, 11, 1, 18, 2, 0)
    clk = SimClock(t_tick)
    guards = HealthGuards(
        params=_guard_params(grace_s=60), risk_state=rs, clock=clk, session_manager=mgr
    )
    guards.on_tick("NSE:EQ:TCS", t_tick, t_tick, now_dt=t_tick)
    guards.check_staleness(t_tick + timedelta(seconds=35))
    assert any(
        e["rule"] == "stale_receive" and e["action"] == "block_entries" for e in guards.all_events()
    )

    # Clears at 19:00 close
    guards.check_staleness(_ist_utc(2026, 11, 1, 19, 0, 1))
    assert rs.active_blocks() == []
    assert guards.all_events()[-1]["ended_by"] == "session_closed"


def test_guard_raised_at_1529_clears_at_1530() -> None:
    d = date(2026, 12, 14)
    mgr = _make_session_mgr(d)
    rs = RiskState()
    t_tick = _ist_utc(2026, 12, 14, 15, 28, 20)
    clk = SimClock(t_tick)
    guards = HealthGuards(params=_guard_params(), risk_state=rs, clock=clk, session_manager=mgr)
    # Trigger stale_receive, stale_exchange, and feed_delay_p95 before 15:30
    lag_exch = _ist_utc(2026, 12, 14, 15, 28, 0)
    t_1529 = _ist_utc(2026, 12, 14, 15, 29, 0)
    for i in range(3):
        t_cur = t_1529 + timedelta(seconds=i)
        guards.on_tick("NSE:EQ:TCS", lag_exch, t_cur, now_dt=t_cur)
    t_check = _ist_utc(2026, 12, 14, 15, 29, 45)
    guards.check_staleness(t_check)
    assert len(rs.active_blocks(now=t_check)) >= 1

    # At 15:30:00 session close, all three session-scoped guards clear automatically
    t_close = _ist_utc(2026, 12, 14, 15, 30, 0)
    guards.check_staleness(t_close)
    assert rs.active_blocks(now=t_close) == []
    assert all(ev.get("ended_by") == "session_closed" for ev in guards.all_events())


def test_property_outage_inside_running_session_always_blocks_entries_inv5() -> None:
    """INV-5 property: any sustained receive gap inside a running session blocks entries."""
    rng = random.Random(76)
    d = date(2026, 12, 14)
    mgr = _make_session_mgr(d)
    for _ in range(25):
        minute_offset = rng.randint(5, 350)
        gap_s = rng.randint(30, 180)
        t0 = _ist_utc(2026, 12, 14, 9, 15) + timedelta(minutes=minute_offset)
        if t0 + timedelta(seconds=gap_s) >= _ist_utc(2026, 12, 14, 15, 30):
            continue
        rs = RiskState()
        guards = HealthGuards(
            params=_guard_params(), risk_state=rs, clock=SimClock(t0), session_manager=mgr
        )
        guards.on_tick("NSE:EQ:RELIANCE", t0, t0, now_dt=t0)
        t_check = t0 + timedelta(seconds=gap_s)
        guards.check_staleness(t_check)
        assert any(
            b.rule == "stale_receive" and b.action.value == "block_entries"
            for b in rs.active_blocks(now=t_check)
        )


def test_feed_delay_statistics_exclude_out_of_session_ticks_and_print_na(
    tmp_project: Path,
) -> None:
    d = date(2026, 12, 14)
    mgr = _make_session_mgr(d)
    runner = SessionRunner.__new__(SessionRunner)
    runner._feed_delays = []
    runner._feed_delays_by_inst = {}
    runner._feed_delay_excluded_ticks = 0

    # Snapshot tick from previous trading day (11 Dec) received after-hours on 14 Dec
    snap_tick = Tick(
        instrument=InstrumentId("NSE:EQ:TCS"),
        exch_ts=_ist_utc(2026, 12, 11, 15, 29, 0),
        recv_ts=_ist_utc(2026, 12, 14, 16, 0, 0),
        ltp=3500.0,
        ltq=1,
        volume=100,
    )
    assert (
        is_tick_in_session(
            str(snap_tick.instrument), snap_tick.exch_ts, snap_tick.recv_ts, session_manager=mgr
        )
        is False
    )
    runner._record_feed_delay(snap_tick, mgr)
    assert runner._feed_delays == []
    assert runner._feed_delay_excluded_ticks == 1

    # Eligible tick inside session
    ok_tick = Tick(
        instrument=InstrumentId("NSE:EQ:TCS"),
        exch_ts=_ist_utc(2026, 12, 14, 10, 0, 0),
        recv_ts=_ist_utc(2026, 12, 14, 10, 0, 0) + timedelta(milliseconds=125),
        ltp=3505.0,
        ltq=1,
        volume=101,
    )
    runner._record_feed_delay(ok_tick, mgr)
    assert len(runner._feed_delays) == 1
    assert runner._feed_delays[0] == pytest.approx(125.0)
    assert runner._feed_delay_excluded_ticks == 1

    # When no eligible ticks exist (all excluded), report & digest print "n/a"
    run_dir = tmp_project / "results" / "run_na"
    run_dir.mkdir(parents=True, exist_ok=True)
    import json

    (run_dir / "metrics.json").write_text(
        json.dumps(
            {
                "mode": "paper",
                "verdict": "PASS",
                "trades": 0,
                "net_pnl": 0.0,
                "feed_delay_p95": 0.0,
                "feed_delay_p95_by_exchange": {},
                "feed_delay_excluded_ticks": 5,
            }
        ),
        encoding="utf-8",
    )
    cli_runner = CliRunner()
    res = cli_runner.invoke(app, ["--root", str(tmp_project), "session", "report", "run_na"])
    assert res.exit_code == 0, res.output
    assert "Feed Delay (p95):     n/a" in res.output

    writer = ResultsWriter(run_dir)
    writer._write_summary(
        {"run_name": "run_na", "mode": "paper", "verdict": "PASS"},
        {
            "mode": "paper",
            "verdict": "PASS",
            "trades": 0,
            "net_pnl": 0.0,
            "feed_delay_p95_by_exchange": {},
            "feed_delay_excluded_ticks": 5,
        },
    )
    summary = (run_dir / "SUMMARY.md").read_text(encoding="utf-8")
    assert "Feed Delay (p95): n/a" in summary
