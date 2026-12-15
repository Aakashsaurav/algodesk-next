"""Tests for M7-7 CP1: instrument segment -> market session mapping and bar building."""

from __future__ import annotations

import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from plugins.calendars.exchange.plugin import ExchangeCalendarPlugin

from algodesk.api.market import Bar, InstrumentId, Tick, parse_id
from algodesk.engine.bars import BarBuilder
from algodesk.engine.clock import SimClock
from algodesk.engine.market_mapping import (
    _SEGMENT_TO_MARKET,
    KNOWN_SEGMENTS,
    market_param_prefix,
    resolve_instrument_market,
    resolve_market_segment,
)
from algodesk.engine.scheduler import Scheduler
from algodesk.engine.sessions import SessionManager

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeManifest:
    name = "exchange"
    version = "0.1.0"


class _FakeParams:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def get(self, key: str) -> Any:
        return self._data.get(key)


class _FakeCtx:
    def __init__(self, params: dict[str, Any]) -> None:
        self.params = _FakeParams(params)


def _load_market_params(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    with open(REPO_ROOT / "config" / "params" / "markets.toml", "rb") as f:
        data = tomllib.load(f)
    params = {p["name"]: p["default"] for p in data.get("param", [])}
    if overrides:
        params.update(overrides)
    return params


def _make_cal(exchange: str, overrides: dict[str, Any] | None = None) -> ExchangeCalendarPlugin:
    params = _load_market_params(overrides)
    return ExchangeCalendarPlugin(_FakeManifest(), {"exchange": exchange}, _FakeCtx(params))


def _utc(year: int, month: int, day: int, hour: int, minute: int, sec: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, sec, tzinfo=IST).astimezone(UTC)


def _tick(inst: str, ts: datetime, price: float, vol: int) -> Tick:
    return Tick(
        instrument=InstrumentId(inst),
        exch_ts=ts,
        recv_ts=ts,
        ltp=price,
        ltq=1,
        volume=vol,
    )


class _FakeStrategy:
    def __init__(self) -> None:
        self.bars: list[Bar] = []

    def on_bar(self, bar: Bar) -> None:
        self.bars.append(bar)


def test_every_known_segment_has_explicit_mapping_or_no_market_decision() -> None:
    """Every segment parse_id/Instrument can produce has an explicit entry for NSE, BSE, MCX."""
    for exch in ("NSE", "BSE", "MCX"):
        for seg in KNOWN_SEGMENTS:
            assert (exch, seg) in _SEGMENT_TO_MARKET, f"Missing mapping for {(exch, seg)}"


@pytest.mark.parametrize(
    ("inst", "expected_exch", "expected_seg", "expected_key", "expected_prefix"),
    [
        ("MCX:FUT:GOLD:2027-02-05", "MCX", "com", "MCX:COM", "market.mcx.com"),
        ("MCX:OPT:SILVER:2027-05-26:226000:PE", "MCX", "com", "MCX:COM", "market.mcx.com"),
        ("MCX:COM:GOLD", "MCX", "com", "MCX:COM", "market.mcx.com"),
        ("NSE:FUT:RELIANCE:2026-12-29", "NSE", "fno", "NSE:FNO", "market.nse.fno"),
        ("NSE:OPT:RELIANCE:2026-12-29:1700:PE", "NSE", "fno", "NSE:FNO", "market.nse.fno"),
        ("NSE:EQ:RELIANCE", "NSE", "eq", "NSE:EQ", "market.nse.eq"),
        ("NSE:IDX:NIFTY", "NSE", "eq", "NSE:EQ", "market.nse.eq"),
        ("NSE:INDEX:NIFTY 50", "NSE", "eq", "NSE:EQ", "market.nse.eq"),
    ],
)
def test_real_id_shapes_map_to_expected_market_and_param_prefix(
    inst: str,
    expected_exch: str,
    expected_seg: str,
    expected_key: str,
    expected_prefix: str,
) -> None:
    parts = parse_id(inst)
    exch, seg = resolve_instrument_market(inst)
    assert exch == expected_exch
    assert seg == expected_seg
    assert market_param_prefix(parts.exchange, parts.segment) == expected_prefix
    sm = SessionManager(calendars={})
    assert sm.market_key(inst) == expected_key


def test_explicit_no_market_decisions() -> None:
    assert resolve_market_segment("MCX", "EQ") is None
    assert resolve_market_segment("NSE", "COM") is None
    assert market_param_prefix("MCX", "EQ") is None
    sm = SessionManager(calendars={"MCX": _make_cal("mcx")})
    assert sm.session_for("MCX:EQ:FAKE", _utc(2026, 12, 14, 10, 0)) is None
    assert sm.has_market_session("MCX:EQ:FAKE") is False


def test_mcx_fut_sessions_morning_evening_and_registry_override() -> None:
    """MCX FUT resolves both morning and evening sessions and honours registry overrides."""
    mcx_cal = _make_cal("mcx", overrides={"market.mcx.com.evening.close": "23:55"})
    sm = SessionManager(calendars={"MCX": mcx_cal})
    gold = "MCX:FUT:GOLD:2027-02-05"

    morning = sm.session_for(gold, _utc(2026, 12, 14, 9, 30))
    assert morning is not None
    assert morning.name == "morning"
    assert morning.tradable is True

    evening = sm.session_for(gold, _utc(2026, 12, 14, 17, 25))
    assert evening is not None
    assert evening.name == "evening"
    assert evening.tradable is True

    # 23:45 IST is open because registry override extended evening.close to 23:55
    extended = sm.session_for(gold, _utc(2026, 12, 14, 23, 45))
    assert extended is not None
    assert extended.name == "evening"

    # 23:56 IST is closed
    assert sm.session_for(gold, _utc(2026, 12, 14, 23, 56)) is None


def test_mcx_fut_builds_1m_bars_across_morning_and_evening_and_calls_on_bar() -> None:
    """MCX FUT builds 1m bars in morning and evening, handles gaps and boundary close."""
    mcx_cal = _make_cal("mcx")
    clock = SimClock(initial_time=_utc(2026, 12, 14, 9, 0))
    sched = Scheduler(clock=clock)
    sm = SessionManager(calendars={"MCX": mcx_cal}, scheduler=sched, clock=clock)
    strat = _FakeStrategy()
    bb = BarBuilder(
        timeframes=("1m",), session_manager=sm, scheduler=sched, on_bar_closed=strat.on_bar
    )

    gold = "MCX:FUT:GOLD:2027-02-05"
    goldm = "MCX:FUT:GOLDM:2027-01-05"

    # Morning ticks at 09:00 and 09:02 (gap at 09:01 -> empty bar synthesized)
    bb.on_tick(_tick(gold, _utc(2026, 12, 14, 9, 0, 10), 75000.0, 10))
    bb.on_tick(_tick(gold, _utc(2026, 12, 14, 9, 2, 10), 75010.0, 20))
    # Evening ticks at 17:23..17:26 for both MCX futures
    for m in range(23, 27):
        ts = _utc(2026, 12, 14, 17, m, 5)
        bb.on_tick(_tick(gold, ts, 75100.0 + m, 100 * m))
        bb.on_tick(_tick(goldm, ts, 75200.0 + m, 50 * m))
    # Advance scheduler past 17:27 + grace so boundary timers close the last bars
    sched.advance_to(_utc(2026, 12, 14, 17, 28))

    assert bb.dropped_outside_count == 0
    gold_bars = [b for b in strat.bars if str(b.instrument) == gold]
    goldm_bars = [b for b in strat.bars if str(b.instrument) == goldm]
    assert len(gold_bars) >= 7
    assert any(b.synthetic for b in gold_bars)
    assert len(goldm_bars) == 4


def test_nse_fut_opt_and_eq_idx_bars_and_trading_allowed() -> None:
    """NSE FUT/OPT build bars in 09:15-15:30; EQ/IDX unchanged; trading_allowed works."""
    nse_cal = _make_cal("nse")
    clock = SimClock(initial_time=_utc(2026, 12, 14, 9, 0))
    sched = Scheduler(clock=clock)
    sm = SessionManager(calendars={"NSE": nse_cal}, scheduler=sched, clock=clock)
    sm.schedule_market_timers(_utc(2026, 12, 14, 9, 15).astimezone(IST).date(), sched)

    # Advance scheduler to 09:16 IST so regular sessions transition to RUNNING
    sched.advance_to(_utc(2026, 12, 14, 9, 16))
    fut = "NSE:FUT:RELIANCE:2026-12-29"
    opt = "NSE:OPT:RELIANCE:2026-12-29:1700:PE"
    eq = "NSE:EQ:RELIANCE"
    idx = "NSE:IDX:NIFTY"

    # Pre-open (09:05 IST): none of them are tradable
    assert sm.session_for(fut, _utc(2026, 12, 14, 9, 5)) is None
    assert sm.session_for(opt, _utc(2026, 12, 14, 9, 5)) is None
    eq_pre = sm.session_for(eq, _utc(2026, 12, 14, 9, 5))
    idx_pre = sm.session_for(idx, _utc(2026, 12, 14, 9, 5))
    assert eq_pre is not None and eq_pre.tradable is False
    assert idx_pre is not None and idx_pre.tradable is False

    # Regular session (09:20 IST): all four are tradable and RUNNING
    for inst in (fut, opt, eq, idx):
        assert sm.trading_allowed(inst, _utc(2026, 12, 14, 9, 20)) is True

    strat = _FakeStrategy()
    bb = BarBuilder(
        timeframes=("1m",), session_manager=sm, scheduler=sched, on_bar_closed=strat.on_bar
    )
    for inst in (fut, opt, eq, idx):
        bb.on_tick(_tick(inst, _utc(2026, 12, 14, 9, 15, 10), 1300.0, 10))
        bb.on_tick(_tick(inst, _utc(2026, 12, 14, 9, 16, 10), 1302.0, 20))
    sched.advance_to(_utc(2026, 12, 14, 9, 18))

    assert bb.dropped_outside_count == 0
    for inst in (fut, opt, eq, idx):
        assert len([b for b in strat.bars if str(b.instrument) == inst]) == 2
