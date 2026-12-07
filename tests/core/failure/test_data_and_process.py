"""Step 3 failure-injection tests: data, health guards, feed errors, disk full, 401, clock skew."""

from __future__ import annotations

import asyncio
import json
import struct
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from plugins.brokers.upstox.feed import UpstoxWebSocketFeed
from plugins.brokers.upstox.instruments import UpstoxInstrumentManager
from plugins.brokers.upstox.proto import MarketDataFeedV3_pb2

from algodesk.api import (
    FeedAuthError,
    FeedStatus,
    Instrument,
    InstrumentId,
    Level,
    Mode,
    Quote,
    Tick,
)
from algodesk.api.trading import OrderSpec, OrderState, OrderType, PlaceOrder, Product, Side
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.context import build_context
from algodesk.ops.runtime import open_runtime
from algodesk.risk.state import ResetRule, TripAction
from tests.core.failure.conftest import (
    FakeSecrets,
    TelegramHarness,
    assert_no_order_outside_oms,
    build_crossover_events,
    configure_paper_run,
    install_venue_order_path_guard,
    load_events,
    patch_telegram_transport,
    run_paper_with_stream,
    seed_instrument_cache,
)


def test_stale_receive_per_exchange_nse_and_mcx(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stale_receive blocks entries per exchange (NSE 5s, MCX 90s) and auto-resets on tick."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    nse_inst = InstrumentId("NSE:EQ:RELIANCE")
    mcx_inst = InstrumentId("MCX:FNO:GOLD FUT 04 DEC 26")
    configure_paper_run(
        tmp_project,
        allocated_capital=2000000.0,
        symbols=[str(nse_inst), str(mcx_inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
        extra_calendars=["nse", "mcx"],
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()
    decisions: list[tuple[str, bool, str]] = []

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        re = c["risk_engine"]
        view_fn = c["strat_rt"]._risk_view_builder
        # Both instruments receive initial ticks and quotes at t0
        for inst_id, ltp in ((nse_inst, 2500.0), (mcx_inst, 75000.0)):
            yield Tick(instrument=inst_id, exch_ts=t0, recv_ts=t0, ltp=ltp, ltq=1, volume=10)
            yield Quote(
                instrument=inst_id,
                exch_ts=t0,
                recv_ts=t0,
                bids=(Level(price=ltp - 1.0, qty=10, orders=1),),
                asks=(Level(price=ltp + 1.0, qty=10, orders=1),),
                ltp=ltp,
                volume=10,
            )
        await asyncio.sleep(0.01)

        # Advance +35s: NSE (>=30s sustained) trips stale_receive; MCX (35s < 120s) stays healthy
        t1 = t0 + timedelta(seconds=35)
        clk.set_time(t1)
        yield Tick(instrument=mcx_inst, exch_ts=t1, recv_ts=t1, ltp=75010.0, ltq=1, volume=20)
        yield Quote(
            instrument=mcx_inst,
            exch_ts=t1,
            recv_ts=t1,
            bids=(Level(price=75009.0, qty=10, orders=1),),
            asks=(Level(price=75011.0, qty=10, orders=1),),
            ltp=75010.0,
            volume=20,
        )
        await asyncio.sleep(0.05)

        # NSE BUY blocked by stale_receive; MCX BUY allowed
        d_nse = re.evaluate(
            PlaceOrder(
                intent_id="nse-blocked",
                spec=OrderSpec(
                    instrument=nse_inst,
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.MARKET,
                    product=Product.MIS,
                ),
            ),
            view_fn(),
        )
        decisions.append(("nse_stale", d_nse.allow, d_nse.rule))
        d_mcx = re.evaluate(
            PlaceOrder(
                intent_id="mcx-ok",
                spec=OrderSpec(
                    instrument=mcx_inst,
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.MARKET,
                    product=Product.MIS,
                ),
            ),
            view_fn(),
        )
        decisions.append(("mcx_ok", d_mcx.allow, d_mcx.rule))

        # Fresh NSE tick arrives -> NSE stale_receive clears!
        t2 = t1 + timedelta(seconds=1)
        clk.set_time(t2)
        yield Tick(instrument=nse_inst, exch_ts=t2, recv_ts=t2, ltp=2501.0, ltq=1, volume=20)
        yield Quote(
            instrument=nse_inst,
            exch_ts=t2,
            recv_ts=t2,
            bids=(Level(price=2500.0, qty=10, orders=1),),
            asks=(Level(price=2502.0, qty=10, orders=1),),
            ltp=2501.0,
            volume=20,
        )
        await asyncio.sleep(0.01)
        d_nse_rec = re.evaluate(
            PlaceOrder(
                intent_id="nse-recovered",
                spec=OrderSpec(
                    instrument=nse_inst,
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.MARKET,
                    product=Product.MIS,
                ),
            ),
            view_fn(),
        )
        decisions.append(("nse_recovered", d_nse_rec.allow, d_nse_rec.rule))

        # Advance +125s with NSE ticks only -> MCX (>=120s sustained) trips stale_receive!
        t3 = t2 + timedelta(seconds=125)
        clk.set_time(t3)
        yield Tick(instrument=nse_inst, exch_ts=t3, recv_ts=t3, ltp=2502.0, ltq=1, volume=30)
        await asyncio.sleep(0.05)
        d_mcx_stale = re.evaluate(
            PlaceOrder(
                intent_id="mcx-stale",
                spec=OrderSpec(
                    instrument=mcx_inst,
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.MARKET,
                    product=Product.MIS,
                ),
            ),
            view_fn(),
        )
        decisions.append(("mcx_stale", d_mcx_stale.allow, d_mcx_stale.rule))

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_stale_rx",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert ("nse_stale", False, "stale_receive") in decisions
    assert ("mcx_ok", True, "all_rules_passed") in decisions
    assert ("nse_recovered", True, "all_rules_passed") in decisions
    assert ("mcx_stale", False, "stale_receive") in decisions

    guards = [e for e in events if e.get("kind") == "guard.state"]
    assert any(
        g["payload"]["rule"] == "stale_receive"
        and g["payload"]["target"] == str(nse_inst)
        and g["payload"]["state"] == "active"
        for g in guards
    )
    assert any(
        g["payload"]["rule"] == "stale_receive"
        and g["payload"]["target"] == str(nse_inst)
        and g["payload"]["state"] == "cleared"
        for g in guards
    )
    assert any(
        g["payload"]["rule"] == "stale_receive"
        and g["payload"]["target"] == str(mcx_inst)
        and g["payload"]["state"] == "active"
        for g in guards
    )
    assert any("stale_receive" in txt for txt in tg.all_texts())


def test_exchange_time_lag_and_feed_delay_warn_only(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stale_exchange and feed_delay_p95 warn only, journal guard.state, and allow trades."""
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
    tg = TelegramHarness()
    # Build normal golden cross but inject 6s exchange lag (recv_ts - exch_ts = 6s > 4s NSE limit)
    evs = build_crossover_events(
        inst,
        t0,
        prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0],
        delay_ms=6000,
    )

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)
        # Recover with fresh exch_ts == recv_ts
        t_rec = clk.now() + timedelta(seconds=1)
        clk.set_time(t_rec)
        yield Tick(instrument=inst, exch_ts=t_rec, recv_ts=t_rec, ltp=2520.0, ltq=1, volume=999)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_exch_lag",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    guards = [e for e in events if e.get("kind") == "guard.state"]
    assert any(
        g["payload"]["rule"] == "stale_exchange" and g["payload"]["action"] == "warn"
        for g in guards
    )
    assert any(
        g["payload"]["rule"] == "feed_delay_p95" and g["payload"]["action"] == "warn"
        for g in guards
    )
    assert any(
        g["payload"]["rule"] == "stale_exchange" and g["payload"]["state"] == "cleared"
        for g in guards
    )
    assert any("stale_exchange" in txt or "feed_delay_p95" in txt for txt in tg.all_texts())
    # Warn only: golden cross BUY still executed and filled!
    assert any(e.get("kind") == "fill" for e in events)


def test_suspension_blocks_entries_until_ticks_resume(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OS sleep/suspension blocks entries via HealthGuards until ticks resume for clear_seconds."""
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
    tg = TelegramHarness()

    # Fake non-SimClock wall clock so SessionRunner activates real SuspendWatcher
    class _FakeWallClock:
        def __init__(self, initial: datetime) -> None:
            self._now = initial
            self._mono_ns = 1_000_000_000

        def set_time(self, ts: datetime) -> None:
            self._now = ts

        def now(self) -> datetime:
            return self._now

        def monotonic_ns(self) -> int:
            return self._mono_ns

    seed_instrument_cache(tmp_project)
    patch_telegram_transport(monkeypatch, tg)
    sec = FakeSecrets()
    decisions: list[tuple[str, bool, str]] = []

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast telegram"
        )
        rt.params.set("risk.monitor.suspension.clear_seconds", 30, by="test", reason="test 30s")
        clk = _FakeWallClock(t0)
        runner = SessionRunner(
            rt, mode="paper", clock=clk, secrets=sec, quiet=True, run_id="fail_suspend"
        )

        async def _stream(c: dict[str, Any], clock_obj: Any) -> Any:
            re = c["risk_engine"]
            view_fn = c["strat_rt"]._risk_view_builder
            yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
            yield Quote(
                instrument=inst,
                exch_ts=t0,
                recv_ts=t0,
                bids=(Level(price=2499.0, qty=10, orders=1),),
                asks=(Level(price=2501.0, qty=10, orders=1),),
                ltp=2500.0,
                volume=10,
            )
            await asyncio.sleep(0.01)
            # Simulate 45s OS sleep jump -> SuspendWatcher.check_once() detects suspension!
            t_wake = t0 + timedelta(seconds=45)
            clk.set_time(t_wake)
            assert runner._suspend_watcher is not None
            ev = runner._suspend_watcher.check_once()
            assert ev is not None

            # Immediately after wakeup: BUY blocked by suspension
            d_blk = re.evaluate(
                PlaceOrder(
                    intent_id="buy-during-susp",
                    spec=OrderSpec(
                        instrument=inst,
                        side=Side.BUY,
                        qty=1,
                        type=OrderType.MARKET,
                        product=Product.MIS,
                    ),
                ),
                view_fn(),
            )
            decisions.append(("during_susp", d_blk.allow, d_blk.rule))

            # Ticks resume at t_wake and continue for 15s (< 30s clear_seconds) -> still blocked
            for s in (0, 15):
                t_tk = t_wake + timedelta(seconds=s)
                clk.set_time(t_tk)
                yield Tick(
                    instrument=inst, exch_ts=t_tk, recv_ts=t_tk, ltp=2500.0, ltq=1, volume=20 + s
                )
                yield Quote(
                    instrument=inst,
                    exch_ts=t_tk,
                    recv_ts=t_tk,
                    bids=(Level(price=2499.0, qty=10, orders=1),),
                    asks=(Level(price=2501.0, qty=10, orders=1),),
                    ltp=2500.0,
                    volume=20 + s,
                )
                await asyncio.sleep(0.01)
            d_wait = re.evaluate(
                PlaceOrder(
                    intent_id="buy-wait-clear",
                    spec=OrderSpec(
                        instrument=inst,
                        side=Side.BUY,
                        qty=1,
                        type=OrderType.MARKET,
                        product=Product.MIS,
                    ),
                ),
                view_fn(),
            )
            decisions.append(("wait_clear", d_wait.allow, d_wait.rule))

            # Tick at +31s -> ticks resumed for >= 30s -> suspension clears!
            t_clr = t_wake + timedelta(seconds=31)
            clk.set_time(t_clr)
            yield Tick(instrument=inst, exch_ts=t_clr, recv_ts=t_clr, ltp=2500.0, ltq=1, volume=60)
            yield Quote(
                instrument=inst,
                exch_ts=t_clr,
                recv_ts=t_clr,
                bids=(Level(price=2499.0, qty=10, orders=1),),
                asks=(Level(price=2501.0, qty=10, orders=1),),
                ltp=2500.0,
                volume=60,
            )
            await asyncio.sleep(0.01)
            d_clr = re.evaluate(
                PlaceOrder(
                    intent_id="buy-after-clear",
                    spec=OrderSpec(
                        instrument=inst,
                        side=Side.BUY,
                        qty=1,
                        type=OrderType.MARKET,
                        product=Product.MIS,
                    ),
                ),
                view_fn(),
            )
            decisions.append(("cleared", d_clr.allow, d_clr.rule))

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        res_dir = asyncio.run(runner.run())

    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert ("during_susp", False, "suspension") in decisions
    assert ("wait_clear", False, "suspension") in decisions
    assert ("cleared", True, "all_rules_passed") in decisions
    assert any(e.get("kind") == "system.suspended" for e in events)
    guards = [
        e for e in events if e.get("kind") == "guard.state" and e["payload"]["rule"] == "suspension"
    ]
    assert any(g["payload"]["state"] == "active" for g in guards)
    assert any(g["payload"]["state"] == "cleared" for g in guards)
    assert any("suspended" in txt.lower() or "suspension" in txt.lower() for txt in tg.all_texts())


def test_strategy_error_storm_halts_strategy(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3 consecutive strategy hook errors halt strategy, block strategy scope, journal & alert."""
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
    evs = build_crossover_events(inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2500.0])
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        strat = c["strat_rt"]._strategies["sma_cross"]

        def _boom_instance(ctx: Any, bar: Any) -> Any:
            raise RuntimeError("Injected strategy error storm")

        strat.on_bar = _boom_instance
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_strat_storm",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert sum(1 for e in events if e.get("kind") == "strategy.error") == 3
    assert sum(1 for e in events if e.get("kind") == "strategy.halted") == 1
    assert any(
        e.get("kind") == "guard.state"
        and e["payload"].get("rule") == "strategy_errors"
        and e["payload"].get("scope") == "strategy"
        and e["payload"].get("state") == "active"
        for e in events
    )
    rs = comps["components"]["risk_engine"].risk_state
    act, blk = rs.effective_action(strategy="sma_cross", now=t0 + timedelta(minutes=10))
    assert act == TripAction.BLOCK_ENTRIES
    assert blk is not None and blk.reset_rule == ResetRule.MANUAL
    assert any(
        "Halted" in str(m.get("title", "")) or "strategy_errors" in str(m.get("text", ""))
        for m in tg.sent_messages
    )
    assert [e for e in events if e.get("kind") == "order.created"] == []


def test_feed_disconnect_and_reconnect_with_gap(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Feed disconnect -> gap -> reconnect resumes trading cleanly with journal and Telegram."""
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
    early = build_crossover_events(inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0])
    # 5-minute gap then dip + rally to BUY
    late = build_crossover_events(
        inst,
        t0 + timedelta(minutes=9),
        prices=[2490.0, 2480.0, 2520.0, 2520.0],
    )
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in early:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)
        t_disc = t0 + timedelta(minutes=4, seconds=5)
        clk.set_time(t_disc)
        yield FeedStatus(state="disconnected", ts=t_disc, details="WebSocket dropped")
        t_gap = t0 + timedelta(minutes=8, seconds=55)
        clk.set_time(t_gap)
        yield FeedStatus(
            state="gap",
            ts=t_gap,
            gap_start=t_disc,
            gap_end=t_gap,
            details="Reconnect gap 290s",
        )
        t_conn = t0 + timedelta(minutes=8, seconds=58)
        clk.set_time(t_conn)
        yield FeedStatus(state="connected", ts=t_conn, details="Reconnected")
        for ev in late:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_feed_gap",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(e.get("kind") == "feed.disconnected" for e in events)
    assert any(e.get("kind") == "feed.gap" for e in events)
    assert sum(1 for e in events if e.get("kind") == "feed.connected") >= 2
    assert any(
        "Feed" in str(m.get("title", "")) or "Feed" in str(m.get("text", ""))
        for m in tg.sent_messages
    )
    assert any(e.get("kind") == "fill" for e in events)


def _make_proto_tick_frame(upstox_key: str, price: float, ts_ms: int, vol: int) -> bytes:
    resp = MarketDataFeedV3_pb2.FeedResponse()
    resp.type = MarketDataFeedV3_pb2.Type.initial_feed
    ff = resp.feeds[upstox_key].fullFeed.marketFF
    ff.ltpc.ltp = price
    ff.ltpc.ltt = ts_ms
    ff.ltpc.ltq = 1
    ff.ltpc.cp = price
    ff.vtt = vol
    return resp.SerializeToString()


def test_malformed_message_logged_and_ignored(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed binary frame logs feed.malformed_frame without crashing SessionRunner."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        # Build real UpstoxWebSocketFeed bound to runner's journal via context
        ctx = build_context(Mode.PAPER, run_id="fail_malformed", journal=c["oms"].journal)
        inst_mgr = UpstoxInstrumentManager(
            ctx, cache_dir=tmp_project / ".local" / "cache" / "instruments"
        )
        feed = UpstoxWebSocketFeed(inst_mgr, ctx)
        for ev in feed.decode_frame(b"\xff\xfe\xfd\x00not-a-valid-protobuf-frame"):
            yield ev
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_malformed",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(e.get("kind") == "feed.malformed_frame" for e in events)
    m = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert m["stop_reason"] == "end of session"


def test_protobuf_decode_error_with_feed_continuing(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream protobuf decode error is isolated and subsequent valid frames continue trading."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    upstox_key = "NSE_EQ|INE002A01018"
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        ctx = build_context(Mode.PAPER, run_id="fail_proto_cont", journal=c["oms"].journal)
        inst_mgr = UpstoxInstrumentManager(
            ctx, cache_dir=tmp_project / ".local" / "cache" / "instruments"
        )
        obj = Instrument(
            id=inst,
            exchange="NSE",
            segment="EQ",
            symbol="RELIANCE",
            kind="equity",
            lot_size=1,
            tick_size=Decimal("0.05"),
            broker_keys={"upstox": upstox_key},
        )
        inst_mgr._instruments[str(inst)] = obj
        inst_mgr._key_to_inst[upstox_key] = obj
        inst_mgr._symbol_to_inst["RELIANCE"] = obj
        feed = UpstoxWebSocketFeed(inst_mgr, ctx)

        prices = [2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
        vol = 100
        for m_idx, p in enumerate(prices):
            if m_idx == 4:
                # Inject corrupt protobuf frame mid-session!
                for bad_ev in feed.decode_frame(
                    b"\x08\x96\x01\xff\xff\xff\xff\xff\xff\xff\xff\x7f"
                ):
                    yield bad_ev
            for sec in (10, 30, 50):
                vol += 10
                t_ev = t0 + timedelta(minutes=m_idx, seconds=sec)
                raw = _make_proto_tick_frame(upstox_key, p, int(t_ev.timestamp() * 1000), vol)
                for decoded in feed.decode_frame(raw):
                    fixed = Tick(
                        instrument=decoded.instrument,
                        exch_ts=t_ev,
                        recv_ts=t_ev,
                        ltp=decoded.ltp,
                        ltq=decoded.ltq,
                        volume=decoded.volume,
                    )
                    clk.set_time(t_ev)
                    yield fixed
                    yield Quote(
                        instrument=inst,
                        exch_ts=t_ev,
                        recv_ts=t_ev + timedelta(milliseconds=1),
                        bids=(Level(price=p - 0.5, qty=50, orders=1),),
                        asks=(Level(price=p + 0.5, qty=50, orders=1),),
                        ltp=p,
                        volume=vol,
                    )
                    await asyncio.sleep(0.001)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_proto_cont",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(e.get("kind") == "feed.malformed_frame" for e in events)
    assert any(e.get("kind") == "fill" for e in events)


def test_recorder_disk_full_stops_recording_continues_trading_alerts(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recorder low disk stops tick recording, alerts Telegram, journals, and trading continues."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg = TelegramHarness()

    # Simulate 1 GB free disk (< default 5 GB recorder.min_free_disk_gb)
    monkeypatch.setattr(
        "shutil.disk_usage",
        lambda _p: (1000 * 1024**3, 999 * 1024**3, 1 * 1024**3),
    )

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_disk_full",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    rec = comps["components"]["recorder"]
    assert rec is not None
    assert rec._disk_halted is True
    assert rec.total_rows == 0
    assert any(e.get("kind") == "recorder.disk_low" for e in events)
    assert any(
        "disk" in txt.lower() and "recording halted" in txt.lower() for txt in tg.all_texts()
    )
    # Trading continued cleanly and filled the BUY!
    assert any(e.get("kind") == "fill" for e in events)


def test_token_expiry_401_halts_entries_cancels_orders_sets_feed_auth(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 401 token expiry mid-session cancels open orders, alerts, sets feed_auth."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    seed_instrument_cache(tmp_project)
    patch_telegram_transport(monkeypatch, tg)
    sec = FakeSecrets()
    captured: dict[str, Any] = {}

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast telegram"
        )
        clock = SimClock(t0)
        runner = SessionRunner(
            rt, mode="paper", clock=clock, secrets=sec, quiet=True, run_id="fail_401"
        )

        orig_build = runner._build_components

        def _wrap_build(clk: Any, jrn: Any) -> dict[str, Any]:
            import time as _t

            comps = orig_build(clk, jrn)
            captured["comps"] = comps
            notify_bridge = comps.get("notify")
            for n_plug in getattr(notify_bridge, "_notifiers", ()):
                if hasattr(n_plug, "close"):
                    orig_close = n_plug.close

                    def _make_flushing_close(plug: Any, fn: Any) -> Any:
                        def _flushing_close() -> None:
                            client = getattr(plug, "_client", None)
                            q = getattr(client, "_queue", None)
                            if q is not None:
                                for _ in range(120):
                                    if getattr(q, "unfinished_tasks", 0) <= 0:
                                        break
                                    _t.sleep(0.01)
                            fn()

                        return _flushing_close

                    n_plug.close = _make_flushing_close(n_plug, orig_close)
            return comps

        monkeypatch.setattr(runner, "_build_components", _wrap_build)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
            yield Quote(
                instrument=inst,
                exch_ts=t0,
                recv_ts=t0,
                bids=(Level(price=2499.0, qty=10, orders=1),),
                asks=(Level(price=2501.0, qty=10, orders=1),),
                ltp=2500.0,
                volume=10,
            )
            await asyncio.sleep(0.01)
            # Submit a resting LIMIT BUY below market so an open order exists when 401 hits
            oms = c["oms"]
            re = c["risk_engine"]
            view = c["strat_rt"]._risk_view_builder()
            open_buy = PlaceOrder(
                intent_id="open-limit-401",
                spec=OrderSpec(
                    instrument=inst,
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.LIMIT,
                    price=Decimal("2475.00"),
                    product=Product.MIS,
                ),
            )
            dec = re.evaluate(open_buy, view)
            assert dec.allow is True
            await oms.submit(open_buy, dec)
            await asyncio.sleep(0.005)
            raise FeedAuthError(
                what="Upstox WebSocket rejected: HTTP 401",
                where="UpstoxWebSocketFeed",
                fix="run algodesk login upstox",
            )

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        with pytest.raises(FeedAuthError):
            asyncio.run(runner.run())

    res_dir = tmp_project / "results" / "fail_401"
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    m = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert m["stop_reason"] == "feed_auth"
    assert any(e.get("kind") == "feed.auth_failed" for e in events)
    assert any("Feed auth failed" in txt or "401" in txt for txt in tg.all_texts())
    oms = captured["comps"]["oms"]
    assert len(oms.orders) == 1
    assert next(iter(oms.orders.values())).state == OrderState.CANCELLED


def test_clock_skew_above_limit_blocks_entries(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SNTP clock skew > ops.max_clock_offset_ms blocks entries via HealthGuards."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    # Mock UDP SNTP packet with 1500ms offset (> 500ms limit) without freezing time.time()
    import time as _real_time

    NTP_DELTA = 2208988800

    def _mock_recvfrom(_n: int) -> tuple[bytes, tuple[str, int]]:
        pkt = bytearray(48)
        pkt[0] = 0x24
        t_remote = _real_time.time() + 1.500
        sec = int(t_remote) + NTP_DELTA
        frac = int((t_remote - int(t_remote)) * 4294967296)
        struct.pack_into("!II", pkt, 32, sec, frac)
        struct.pack_into("!II", pkt, 40, sec, frac)
        return bytes(pkt), ("time.google.com", 123)

    mock_sock = MagicMock()
    mock_sock.__enter__.return_value = mock_sock
    mock_sock.recvfrom.side_effect = _mock_recvfrom

    import socket as _sock_mod

    _orig_socket = _sock_mod.socket

    def _selective_socket(family: int = -1, sock_type: int = -1, *a: Any, **kw: Any) -> Any:
        if family == _sock_mod.AF_INET and sock_type == _sock_mod.SOCK_DGRAM:
            return mock_sock
        return _orig_socket(family, sock_type, *a, **kw)

    monkeypatch.setattr("socket.socket", _selective_socket)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_clock_skew",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(
        e.get("kind") == "guard.state"
        and e["payload"].get("rule") == "clock_skew"
        and e["payload"].get("action") == "block_entries"
        for e in events
    )
    assert any(
        e.get("kind") == "risk.decision"
        and not e["payload"].get("allow")
        and e["payload"].get("rule") == "clock_skew"
        for e in events
    )
    assert any("clock_skew" in txt for txt in tg.all_texts())
    assert [e for e in events if e.get("kind") == "order.created"] == []
