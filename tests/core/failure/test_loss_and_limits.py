"""Step 2 failure-injection tests: loss monitors, rate limits, unfilled orders, oversell."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algodesk.api.market import InstrumentId, Level, Quote, Tick
from algodesk.api.trading import (
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    Product,
    Side,
    VenueEvent,
)
from algodesk.engine.clock import SimClock
from algodesk.risk.state import TripAction
from tests.core.failure.conftest import (
    TelegramHarness,
    assert_no_order_outside_oms,
    build_crossover_events,
    configure_paper_run,
    install_venue_order_path_guard,
    load_events,
    run_paper_with_stream,
)


def test_daily_loss_blocks_entries_and_resets_next_session(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Realized loss >= daily_loss_limit_pct blocks entries same day, resets next session."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    # 100k cap, 1.5% = 1500. qty=5: buy ~2520, sell ~2100 -> loss ~2100 >= 1500
    configure_paper_run(
        tmp_project,
        allocated_capital=100000.0,
        risk_profile="conservative",
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=5,
        exit_time="15:45",
    )

    # Session 1: Thu 2026-11-26 09:30 IST
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    prices_s1 = [
        2500.0,
        2500.0,
        2500.0,
        2500.0,
        2490.0,
        2480.0,
        2520.0,
        2520.0,
        2100.0,
        2050.0,
        2050.0,
        2350.0,
        2450.0,
        2450.0,
    ]
    evs_s1 = build_crossover_events(inst, t0, prices=prices_s1)
    tg1 = TelegramHarness()

    async def _stream1(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_s1:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res1, comps1, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream1,
        harness=tg1,
        run_id="fail_daily_loss_s1",
        param_overrides={"risk.conservative.daily_loss_limit_pct": 1.5},
    )
    events1 = load_events(res1)
    assert_no_order_outside_oms(venue_calls, events1)

    # Action: daily_loss_limit_pct tripped block_entries (killswitch NOT active), 2nd BUY rejected
    rs_events1 = [e for e in events1 if e.get("kind") == "risk.state"]
    assert any(
        e["payload"].get("rule") == "daily_loss_limit_pct"
        and e["payload"].get("action") == "block_entries"
        for e in rs_events1
    )
    rejected1 = [
        e for e in events1 if e.get("kind") == "risk.decision" and not e["payload"].get("allow")
    ]
    assert any("daily_loss_limit_pct" in str(e["payload"].get("rule")) for e in rejected1)
    assert not comps1["components"]["killswitch"].is_active()
    assert any("daily_loss" in txt for txt in tg1.all_texts())

    # Session 2: Fri 2026-11-27 -> daily_loss block resets at session start, new BUY succeeds
    t1 = datetime(2026, 11, 27, 4, 0, 0, tzinfo=UTC)
    prices_s2 = [2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    evs_s2 = build_crossover_events(inst, t1, prices=prices_s2)
    tg2 = TelegramHarness()

    async def _stream2(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_s2:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res2, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t1,
        stream_fn=_stream2,
        harness=tg2,
        run_id="fail_daily_loss_s2",
    )
    events2 = load_events(res2)
    assert_no_order_outside_oms(venue_calls, events1 + events2)
    cleared2 = [e for e in events2 if e.get("kind") == "risk.cleared"]
    assert any(e["payload"].get("rule") == "daily_loss_limit_pct" for e in cleared2)
    assert any("Cleared" in txt and "daily_loss_limit_pct" in txt for txt in tg2.all_texts())
    fills2 = [e for e in events2 if e.get("kind") == "fill"]
    assert len(fills2) >= 1


def test_weekly_loss_resets_next_iso_week_with_monday_holiday(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Weekly loss blocks entries on Thu & Fri (same ISO week), resets Tue after Monday holiday."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        allocated_capital=100000.0,
        risk_profile="conservative",
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=5,
        exit_time="15:45",
    )

    # Session 1: Thu 2026-11-26 (ISO week 48). Daily limit high (20%), weekly limit 3% (3000)
    t_thu = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    prices_thu = [
        2500.0,
        2500.0,
        2500.0,
        2500.0,
        2490.0,
        2480.0,
        2520.0,
        2520.0,
        1800.0,
        1750.0,
        1750.0,
    ]
    evs_thu = build_crossover_events(inst, t_thu, prices=prices_thu)
    tg_thu = TelegramHarness()

    async def _stream_thu(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_thu:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.05)

    res_thu, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t_thu,
        stream_fn=_stream_thu,
        harness=tg_thu,
        run_id="fail_weekly_thu",
        param_overrides={
            "risk.conservative.daily_loss_limit_pct": 20.0,
            "risk.conservative.weekly_loss_limit_pct": 3.0,
        },
    )
    ev_thu = load_events(res_thu)
    assert_no_order_outside_oms(venue_calls, ev_thu)
    assert any(
        e.get("kind") == "risk.state" and e["payload"].get("rule") == "weekly_loss_limit_pct"
        for e in ev_thu
    )
    assert any("weekly_loss_limit_pct" in txt for txt in tg_thu.all_texts())

    # Session 2: Fri 2026-11-27 (same ISO week 48) -> STILL blocked!
    t_fri = datetime(2026, 11, 27, 4, 0, 0, tzinfo=UTC)
    prices_fri = [2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    evs_fri = build_crossover_events(inst, t_fri, prices=prices_fri)
    tg_fri = TelegramHarness()

    async def _stream_fri(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_fri:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_fri, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t_fri,
        stream_fn=_stream_fri,
        harness=tg_fri,
        run_id="fail_weekly_fri",
    )
    ev_fri = load_events(res_fri)
    assert_no_order_outside_oms(venue_calls, ev_thu + ev_fri)
    assert not any(
        e.get("kind") == "risk.cleared" and e["payload"].get("rule") == "weekly_loss_limit_pct"
        for e in ev_fri
    )
    assert any(
        e.get("kind") == "risk.decision"
        and not e["payload"].get("allow")
        and e["payload"].get("rule") == "weekly_loss_limit_pct"
        for e in ev_fri
    )
    assert [e for e in ev_fri if e.get("kind") == "order.created"] == []

    # Session 3: Mon 2026-11-30 is holiday; Tue 2026-12-01 (ISO week 49) -> clears!
    t_tue = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)
    evs_tue = build_crossover_events(inst, t_tue, prices=prices_fri)
    tg_tue = TelegramHarness()

    async def _stream_tue(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_tue:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_tue, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t_tue,
        stream_fn=_stream_tue,
        harness=tg_tue,
        run_id="fail_weekly_tue",
    )
    ev_tue = load_events(res_tue)
    assert_no_order_outside_oms(venue_calls, ev_thu + ev_fri + ev_tue)
    assert any(
        e.get("kind") == "risk.cleared" and e["payload"].get("rule") == "weekly_loss_limit_pct"
        for e in ev_tue
    )
    assert any("weekly_loss_limit_pct" in txt and "Cleared" in txt for txt in tg_tue.all_texts())
    assert any(e.get("kind") == "fill" for e in ev_tue)


def test_drawdown_halt_kills_and_survives_restart(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drawdown breach >= drawdown_halt_pct trips KillSwitch and survives restart."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        allocated_capital=100000.0,
        risk_profile="conservative",
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=5,
        exit_time="15:45",
    )

    # Buy ~2520 x 5, sell ~1200 x 5 -> loss ~6600 (6.6% >= 6% drawdown halt)
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    prices = [
        2500.0,
        2500.0,
        2500.0,
        2500.0,
        2490.0,
        2480.0,
        2520.0,
        2520.0,
        1200.0,
        1150.0,
        1150.0,
        1150.0,
    ]
    evs1 = build_crossover_events(inst, t0, prices=prices)
    tg1 = TelegramHarness()

    async def _stream1(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs1:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res1, comps1, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream1,
        harness=tg1,
        run_id="fail_dd_s1",
        param_overrides={
            "risk.conservative.daily_loss_limit_pct": 25.0,
            "risk.conservative.weekly_loss_limit_pct": 25.0,
            "risk.conservative.drawdown_halt_pct": 6.0,
        },
    )
    events1 = load_events(res1)
    assert_no_order_outside_oms(venue_calls, events1)
    m1 = json.loads((res1 / "metrics.json").read_text(encoding="utf-8"))
    assert m1["stop_reason"] == "kill switch"
    assert comps1["components"]["killswitch"].is_active()
    assert any(
        e.get("kind") == "killswitch.change" and e["payload"].get("active") is True for e in events1
    )
    assert any(
        e.get("kind") == "risk.state" and e["payload"].get("rule") == "drawdown_halt_pct"
        for e in events1
    )
    assert any("drawdown_halt" in txt or "Kill-switch" in txt for txt in tg1.all_texts())

    # Restart next day: kill-switch AND risk_state survive restart and prevent orders!
    t1 = datetime(2026, 11, 27, 4, 0, 0, tzinfo=UTC)
    evs2 = build_crossover_events(inst, t1, prices=prices[:8])
    tg2 = TelegramHarness()

    async def _stream2(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs2:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res2, comps2, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t1,
        stream_fn=_stream2,
        harness=tg2,
        run_id="fail_dd_s2",
    )
    events2 = load_events(res2)
    assert_no_order_outside_oms(venue_calls, events1 + events2)
    m2 = json.loads((res2 / "metrics.json").read_text(encoding="utf-8"))
    assert m2["stop_reason"] == "kill switch"
    assert comps2["components"]["killswitch"].is_active()
    assert comps2["components"]["risk_engine"].risk_state.effective_action()[0] == TripAction.KILL
    assert [e for e in events2 if e.get("kind") == "order.created"] == []


def test_order_rate_blocks_60s_then_clears(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order rate > max_orders_per_minute blocks entries for 60 s then auto-clears."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    s1 = InstrumentId("NSE:EQ:RELIANCE")
    s2 = InstrumentId("NSE:EQ:TCS")
    s3 = InstrumentId("NSE:EQ:INFY")
    s4 = InstrumentId("NSE:EQ:HDFCBANK")
    configure_paper_run(
        tmp_project,
        allocated_capital=200000.0,
        risk_profile="conservative",
        symbols=[str(s1), str(s2), str(s3), str(s4)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    # Warmup s1..s3 to trigger 3 BUYs at bar 6 (min 7), then s4 at min 8 (blocked), +65s (allowed)
    base_prices = [1000.0, 1000.0, 1000.0, 1000.0, 990.0, 980.0, 1020.0]
    evs: list[Tick | Quote] = []
    # Stagger s1..s3 at min 7; s4 fires at min 7+5s (blocked within 60s)
    evs.extend(build_crossover_events(s1, t0, prices=base_prices))
    evs.extend(build_crossover_events(s2, t0, prices=base_prices))
    evs.extend(build_crossover_events(s3, t0, prices=base_prices))
    # Close bar 6 at t0 + 7m10s
    t_close = t0 + timedelta(minutes=7, seconds=10)
    for sym in (s1, s2, s3):
        evs.extend(
            [
                Tick(
                    instrument=sym, exch_ts=t_close, recv_ts=t_close, ltp=1020.0, ltq=1, volume=500
                ),
                Quote(
                    instrument=sym,
                    exch_ts=t_close,
                    recv_ts=t_close + timedelta(milliseconds=1),
                    bids=(Level(price=1019.0, qty=50, orders=1),),
                    asks=(Level(price=1021.0, qty=50, orders=1),),
                    ltp=1020.0,
                    volume=500,
                ),
            ]
        )
    # s4 rallies at min 7+20s (order_rate blocked), then dips and rallies after +65s (cleared)
    s4_prices = [
        1000.0,
        1000.0,
        1000.0,
        1000.0,
        990.0,
        980.0,
        1020.0,
        1020.0,
        980.0,
        970.0,
        1050.0,
        1050.0,
    ]
    evs.extend(build_crossover_events(s4, t0 + timedelta(seconds=2), prices=s4_prices))
    # Sort events chronologically by recv_ts
    evs.sort(key=lambda e: e.recv_ts)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.05)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_order_rate",
        param_overrides={
            "risk.conservative.max_orders_per_minute": 2,
            "risk.monitor.order_rate.window_seconds": 60,
            "risk.monitor.order_rate.clear_seconds": 60,
            "risk.monitor.stale_receive.nse_seconds": 300.0,
        },
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(
        e.get("kind") == "risk.state" and e["payload"].get("rule") == "order_rate" for e in events
    )
    assert any(
        e.get("kind") == "risk.decision"
        and not e["payload"].get("allow")
        and e["payload"].get("rule") == "order_rate"
        for e in events
    )
    assert any(
        e.get("kind") == "risk.cleared" and e["payload"].get("rule") == "order_rate" for e in events
    )
    assert any("order_rate" in txt for txt in tg.all_texts())
    # 3 orders submitted initially (tripping on 3rd) + 4th allowed after 60s clear = 4 orders total
    created = [e for e in events if e.get("kind") == "order.created"]
    assert len(created) == 4


def test_unfilled_market_order_warns_at_30s_and_cancels_at_120s(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unfilled MARKET order warns at 30s and cancels at 120s through OrderManager."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    tcs = InstrumentId("NSE:EQ:TCS")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst), str(tcs)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
        sim_latency_ms=1000,
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    # Stop RELIANCE events right after m_idx=7 sec=10 so BUY MARKET rests unfilled
    prices = [2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0]
    evs = build_crossover_events(inst, t0, prices=prices)
    t_b7 = t0 + timedelta(minutes=7, seconds=10)
    evs.extend(
        [
            Quote(
                instrument=inst,
                exch_ts=t_b7 - timedelta(milliseconds=5),
                recv_ts=t_b7 - timedelta(milliseconds=1),
                bids=(Level(price=2519.0, qty=50, orders=1),),
                asks=(Level(price=2521.0, qty=50, orders=1),),
                ltp=2520.0,
                volume=400,
            ),
            Tick(instrument=inst, exch_ts=t_b7, recv_ts=t_b7, ltp=2520.0, ltq=1, volume=410),
        ]
    )
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            yield ev
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.01)
        # Advance clock via TCS quotes (RELIANCE quotes stalled -> BUY MARKET stays unfilled!)
        t_warn = t_b7 + timedelta(seconds=35)
        yield Quote(
            instrument=tcs,
            exch_ts=t_warn,
            recv_ts=t_warn,
            bids=(Level(price=3499.0, qty=50, orders=1),),
            asks=(Level(price=3501.0, qty=50, orders=1),),
            ltp=3500.0,
            volume=100,
        )
        await asyncio.sleep(0.01)
        t_cancel = t_b7 + timedelta(seconds=125)
        yield Quote(
            instrument=tcs,
            exch_ts=t_cancel,
            recv_ts=t_cancel,
            bids=(Level(price=3499.0, qty=50, orders=1),),
            asks=(Level(price=3501.0, qty=50, orders=1),),
            ltp=3500.0,
            volume=110,
        )
        await asyncio.sleep(0.01)
        t_drain = t_b7 + timedelta(seconds=126)
        yield Quote(
            instrument=tcs,
            exch_ts=t_drain,
            recv_ts=t_drain,
            bids=(Level(price=3499.0, qty=50, orders=1),),
            asks=(Level(price=3501.0, qty=50, orders=1),),
            ltp=3500.0,
            volume=120,
        )
        await asyncio.sleep(0.05)

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_unfilled_mkt",
        param_overrides={"risk.monitor.stale_receive.nse_seconds": 300.0},
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(e.get("kind") == "order.unfilled_warn" for e in events)
    assert any(e.get("kind") == "order.unfilled_cancel" for e in events)
    assert any("unfilled" in txt.lower() for txt in tg.all_texts())
    oms = comps["components"]["oms"]
    assert len(oms.orders) == 1
    ord_obj = next(iter(oms.orders.values()))
    assert ord_obj.state == OrderState.CANCELLED
    assert any(op == "cancel" for op, _ in venue_calls)


def test_late_fill_after_cancel_applied(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A late fill arriving after CANCEL_REQUESTED is applied normally to OMS & ledger."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    tcs = InstrumentId("NSE:EQ:TCS")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst), str(tcs)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
        sim_latency_ms=1000,
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    prices = [2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0]
    evs = build_crossover_events(inst, t0, prices=prices)
    t_b7 = t0 + timedelta(minutes=7, seconds=10)
    evs.extend(
        [
            Quote(
                instrument=inst,
                exch_ts=t_b7 - timedelta(milliseconds=5),
                recv_ts=t_b7 - timedelta(milliseconds=1),
                bids=(Level(price=2519.0, qty=50, orders=1),),
                asks=(Level(price=2521.0, qty=50, orders=1),),
                ltp=2520.0,
                volume=400,
            ),
            Tick(instrument=inst, exch_ts=t_b7, recv_ts=t_b7, ltp=2520.0, ltq=1, volume=410),
        ]
    )
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        oms = c["oms"]
        venue = c["venue"]
        venue_inner = getattr(venue, "_venue", venue)
        # Suppress venue cancel temporarily so order remains CANCEL_REQUESTED when late fill hits
        orig_cancel = venue_inner.cancel

        async def _delayed_cancel(client_ref: str) -> Any:
            from algodesk.api.trading import VenueAck

            return VenueAck(client_ref=client_ref, venue_ref="SIM-1", ts=clk.now(), accepted=True)

        monkeypatch.setattr(venue_inner, "cancel", _delayed_cancel)
        for ev in evs:
            yield ev
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.01)

        t_cancel = t_b7 + timedelta(seconds=125)
        yield Quote(
            instrument=tcs,
            exch_ts=t_cancel,
            recv_ts=t_cancel,
            bids=(Level(price=3499.0, qty=50, orders=1),),
            asks=(Level(price=3501.0, qty=50, orders=1),),
            ltp=3500.0,
            volume=100,
        )
        for _ in range(100):
            await asyncio.sleep(0.01)
            if len(oms.orders) == 1:
                _ref = next(iter(oms.orders.keys()))
                if oms.orders[_ref].state == OrderState.CANCEL_REQUESTED:
                    break
        # Order is now CANCEL_REQUESTED; inject late fill via venue event queue
        assert len(oms.orders) == 1
        ref = next(iter(oms.orders.keys()))
        assert oms.orders[ref].state == OrderState.CANCEL_REQUESTED
        venue_inner._event_queue.put_nowait(
            VenueEvent(
                kind="fill",
                client_ref=ref,
                qty=1,
                price=Decimal("2520.00"),
                ts=t_cancel,
                venue_fill_id="late-fill-1",
            )
        )
        t_drain = t_b7 + timedelta(seconds=126)
        yield Quote(
            instrument=tcs,
            exch_ts=t_drain,
            recv_ts=t_drain,
            bids=(Level(price=3499.0, qty=50, orders=1),),
            asks=(Level(price=3501.0, qty=50, orders=1),),
            ltp=3500.0,
            volume=110,
        )
        await asyncio.sleep(0.05)
        monkeypatch.setattr(venue_inner, "cancel", orig_cancel)

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_late_fill",
        param_overrides={"risk.monitor.stale_receive.nse_seconds": 300.0},
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(e.get("kind") == "order.unfilled_cancel" for e in events)
    assert any(e.get("kind") == "fill" for e in events)
    assert any("Trade Fill" in txt or "Filled" in txt for txt in tg.all_texts())
    oms = comps["components"]["oms"]
    ord_obj = next(iter(oms.orders.values()))
    assert ord_obj.state == OrderState.FILLED
    ledger = comps["components"]["ledger"]
    assert ledger.positions[(inst, Product.MIS)].qty == 1


def test_oversell_guard_stops_second_sell_and_counts_venue_rejects(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversell guard blocks second SELL while first pending; OMS counts venue rejects."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst,
        t0,
        prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0],
    )
    tg = TelegramHarness()
    extra_decisions: list[Any] = []

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.05)

        # Holding qty=1 MIS: submit resting SELL LIMIT, then 2nd SELL (blocked by oversell_guard)
        oms = c["oms"]
        risk_engine = c["risk_engine"]
        ledger = c["components"]["ledger"] if "components" in c else c["ledger"]
        strat_rt = c["strat_rt"]
        view_fn = strat_rt._risk_view_builder
        sell1 = PlaceOrder(
            intent_id="sell-pending-1",
            spec=OrderSpec(
                instrument=inst,
                side=Side.SELL,
                qty=1,
                type=OrderType.LIMIT,
                price=Decimal("2550.00"),
                product=Product.MIS,
            ),
        )
        d1 = risk_engine.evaluate(sell1, view_fn())
        extra_decisions.append(d1)
        assert d1.allow is True
        await oms.submit(sell1, d1)

        sell2 = PlaceOrder(
            intent_id="sell-oversell-2",
            spec=OrderSpec(
                instrument=inst,
                side=Side.SELL,
                qty=1,
                type=OrderType.MARKET,
                product=Product.MIS,
            ),
        )
        d2 = risk_engine.evaluate(sell2, view_fn())
        extra_decisions.append(d2)
        assert d2.allow is False
        assert d2.rule == "oversell_guard"

        # Test venue reject counting via OMS: submit off-tick LIMIT order that venue rejects
        bad_tick = PlaceOrder(
            intent_id="sell-venue-rej",
            spec=OrderSpec(
                instrument=inst,
                side=Side.BUY,
                qty=1,
                type=OrderType.LIMIT,
                price=Decimal("2520.01"),  # off 0.05 tick grid -> SimVenue rejects
                product=Product.MIS,
            ),
        )
        d3 = risk_engine.evaluate(bad_tick, view_fn())
        extra_decisions.append(d3)
        await oms.submit(bad_tick, d3)
        assert ledger.positions[(inst, Product.MIS)].qty == 1

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_oversell",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["rejects_by_rule"].get("oversell_guard", 0) >= 1
    assert any(k.startswith("venue_reject:") for k in metrics["rejects_by_rule"])
    assert any(
        e.get("kind") == "risk.decision"
        and not e["payload"].get("allow")
        and e["payload"].get("rule") == "oversell_guard"
        for e in events
    )
    assert any(
        e.get("kind") == "order.event" and e["payload"].get("to_state") == "REJECTED"
        for e in events
    )
