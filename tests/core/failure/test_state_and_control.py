"""Step 4 failure-injection tests: persisted risk state, Telegram control, outage policies."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from algodesk.api import FeedStatus, InstrumentId, Level, Quote, Tick
from algodesk.api.errors import SafetyViolation
from algodesk.api.trading import Product
from algodesk.engine.clock import SimClock
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy
from tests.core.failure.conftest import (
    TelegramHarness,
    assert_no_order_outside_oms,
    build_crossover_events,
    configure_paper_run,
    install_venue_order_path_guard,
    load_events,
    run_paper_with_stream,
)


def test_killswitch_survives_restart(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kill-switch engaged in session 1 persists across restart and blocks session 2."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg1 = TelegramHarness()
    ks_queued = False

    def _on_get(req: httpx.Request) -> httpx.Response:
        nonlocal ks_queued
        if "getUpdates" in req.url.path and not ks_queued:
            ks_queued = True
            tg1.queue_update(update_id=10, text="/killswitch on")
        return tg1.handler(req)

    # Queue /killswitch on immediately via TelegramHarness
    tg1.queue_update(update_id=10, text="/killswitch on")

    async def _stream1(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        for _ in range(30):
            if c["killswitch"].is_active():
                break
            await asyncio.sleep(0.02)

    res1, comps1, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream1,
        harness=tg1,
        run_id="fail_ks_s1",
    )
    events1 = load_events(res1)
    assert_no_order_outside_oms(venue_calls, events1)
    assert comps1["components"]["killswitch"].is_active()
    m1 = json.loads((res1 / "metrics.json").read_text(encoding="utf-8"))
    assert m1["stop_reason"] == "kill switch (operator)"
    assert any(e.get("kind") == "control.command" for e in events1)
    assert any(
        e.get("kind") == "killswitch.change" and e["payload"].get("active") is True for e in events1
    )
    assert any("Kill-switch activated" in txt for txt in tg1.all_texts())

    # Session 2 restart: KillSwitch file persists on disk -> immediately stops with kill switch
    t1 = datetime(2026, 11, 27, 4, 0, 0, tzinfo=UTC)
    evs2 = build_crossover_events(
        inst, t1, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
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
        run_id="fail_ks_s2",
    )
    events2 = load_events(res2)
    assert_no_order_outside_oms(venue_calls, events2)
    assert comps2["components"]["killswitch"].is_active()
    m2 = json.loads((res2 / "metrics.json").read_text(encoding="utf-8"))
    assert m2["stop_reason"] == "kill switch (operator)"
    assert [e for e in events2 if e.get("kind") == "order.created"] == []


def test_corrupt_risk_state_json_reads_as_blocked(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrupt data/state/risk_state.json fails closed at pre-start AND blocks mid-session."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    rs_path = tmp_project / "data" / "state" / "risk_state.json"
    rs_path.parent.mkdir(parents=True, exist_ok=True)
    rs_path.write_text("{corrupt-not-valid-json", encoding="utf-8")

    # 1. Pre-start doctor refuses to launch when risk_state.json is corrupt
    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg_pre = TelegramHarness()

    async def _empty_stream(c: dict[str, Any], clk: SimClock) -> Any:
        if False:
            yield None

    with pytest.raises(SafetyViolation, match="corrupt"):
        run_paper_with_stream(
            tmp_project,
            monkeypatch,
            t0=t0,
            stream_fn=_empty_stream,
            harness=tg_pre,
            run_id="fail_corrupt_pre",
        )

    # 2. Clean startup followed by mid-session corruption reads as blocked and stops orders
    rs_path.unlink()
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        # Corrupt risk_state.json mid-session before signal bars
        rs_path.write_text("{corrupt-mid-session", encoding="utf-8")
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
        run_id="fail_corrupt_rs",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    rs = comps["components"]["risk_engine"].risk_state
    assert rs.is_corrupt is True
    assert any(
        e.get("kind") == "risk.decision"
        and not e["payload"].get("allow")
        and e["payload"].get("rule") == "risk_state.corrupt"
        for e in events
    )
    assert [e for e in events if e.get("kind") == "order.created"] == []


def test_stale_block_from_old_day_resets_by_its_rule(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old-day daily_loss block resets next_session while weekly_loss stays until next ISO week."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    # Seed risk_state.json from Wed 2026-11-25 (ISO week 48) with both daily_loss & weekly_loss
    rs_path = tmp_project / "data" / "state" / "risk_state.json"
    rs_path.parent.mkdir(parents=True, exist_ok=True)
    seed_rs = RiskState(state_file=rs_path)
    t_old = datetime(2026, 11, 25, 8, 0, 0, tzinfo=UTC)
    seed_rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.NEXT_SESSION
        ),
        rule="daily_loss_limit_pct",
        reason="Old day daily loss",
        session_date="2026-11-25",
        now=t_old,
    )
    seed_rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.NEXT_WEEK
        ),
        rule="weekly_loss_limit_pct",
        reason="Old day weekly loss",
        session_date="2026-11-25",
        now=t_old,
    )

    # Run on Thu 2026-11-26 (same ISO week 48): daily_loss clears, weekly_loss remains
    t_thu = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs_thu = build_crossover_events(
        inst, t_thu, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg_thu = TelegramHarness()

    async def _stream_thu(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_thu:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_thu, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t_thu,
        stream_fn=_stream_thu,
        harness=tg_thu,
        run_id="fail_stale_blk_thu",
    )
    ev_thu = load_events(res_thu)
    assert_no_order_outside_oms(venue_calls, ev_thu)
    assert any(
        e.get("kind") == "risk.cleared" and e["payload"].get("rule") == "daily_loss_limit_pct"
        for e in ev_thu
    )
    assert any(
        e.get("kind") == "risk.decision"
        and not e["payload"].get("allow")
        and e["payload"].get("rule") == "weekly_loss_limit_pct"
        for e in ev_thu
    )
    assert any("Cleared" in txt and "daily_loss_limit_pct" in txt for txt in tg_thu.all_texts())

    # Run on Mon 2026-11-30 (ISO week 49): weekly_loss resets and entry fills!
    t_mon = datetime(2026, 11, 30, 4, 0, 0, tzinfo=UTC)
    evs_mon = build_crossover_events(
        inst, t_mon, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg_mon = TelegramHarness()

    async def _stream_mon(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs_mon:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.001)

    res_mon, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t_mon,
        stream_fn=_stream_mon,
        harness=tg_mon,
        run_id="fail_stale_blk_mon",
    )
    ev_mon = load_events(res_mon)
    assert_no_order_outside_oms(venue_calls, ev_mon)
    assert any(
        e.get("kind") == "risk.cleared" and e["payload"].get("rule") == "weekly_loss_limit_pct"
        for e in ev_mon
    )
    assert any("Cleared" in txt and "weekly_loss_limit_pct" in txt for txt in tg_mon.all_texts())
    assert any(e.get("kind") == "fill" for e in ev_mon)


def test_telegram_timeout_and_outage_never_block_trading(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telegram getUpdates timeout and sendMessage outage never interrupt or block trading."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg = TelegramHarness(fail_sends=httpx.ConnectError("Telegram outage"))
    tg.queue_raw_response(httpx.ReadTimeout("getUpdates timeout"))
    tg.queue_raw_response(httpx.Response(502, json={"ok": False, "description": "Bad Gateway"}))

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
        run_id="fail_tg_outage",
        param_overrides={
            "telegram.retry_backoff_base_s": 0.1,
            "telegram.retry_max_attempts": 1,
            "telegram.retry_jitter_s": 0.0,
        },
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    m = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert m["stop_reason"] == "end of session"
    assert m["trades"] >= 1
    assert any(e.get("kind") == "control.poll_error" for e in events)
    assert any(e.get("kind") == "fill" for e in events)


def test_foreign_chat_ignored_and_journaled(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands from unauthorized chat_id are ignored, get no reply, and journal rejected."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg = TelegramHarness()
    tg.queue_update(update_id=201, text="/killswitch on", chat_id=11111111)
    tg.queue_update(update_id=202, text="/pause", chat_id=11111111)

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        await asyncio.sleep(0.03)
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
        run_id="fail_foreign_chat",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    rejected = [e for e in events if e.get("kind") == "control.rejected"]
    assert len(rejected) == 2
    assert all(e["payload"]["reason"] == "unauthorized_chat" for e in rejected)
    assert not comps["components"]["killswitch"].is_active()
    assert not any("Kill-switch" in txt or "Paused" in txt for txt in tg.all_texts())
    assert any(e.get("kind") == "fill" for e in events)


def test_stale_command_dropped(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Commands older than max_command_age_seconds are dropped and journal stale_dropped."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg = TelegramHarness()
    stale_unix = int((datetime.now(UTC) - timedelta(seconds=300)).timestamp())
    tg.queue_update(update_id=301, text="/pause", date_unix=stale_unix)

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        await asyncio.sleep(0.03)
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
        run_id="fail_stale_cmd",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(e.get("kind") == "control.stale_dropped" for e in events)
    assert not any(e.get("kind") == "control.command" for e in events)
    assert not any("Paused" in txt for txt in tg.all_texts())
    assert any(e.get("kind") == "fill" for e in events)


def test_param_set_loosening_refused_and_tighten_allowed(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telegram /param set refuses loosening (requires CLI) and permits tightening."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()
    tg.queue_update(update_id=401, text="/param set risk.conservative.daily_loss_limit_pct 5.0")
    tg.queue_update(update_id=402, text="/param set risk.conservative.daily_loss_limit_pct 1.0")

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        for _ in range(30):
            if len(tg.sent_messages) >= 3:
                break
            await asyncio.sleep(0.02)

    res_dir, _, runner = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_param_loosen",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    cmds = [e["payload"] for e in events if e.get("kind") == "control.command"]
    assert any("Refused" in c_p["result"] and "algodesk param set" in c_p["result"] for c_p in cmds)
    assert any(
        "Updated risk.conservative.daily_loss_limit_pct: 1.5 -> 1.0" in c_p["result"]
        for c_p in cmds
    )
    import html

    assert any("Refused" in txt for txt in tg.all_texts())
    assert any("1.5 -> 1.0" in html.unescape(txt) for txt in tg.all_texts())


def test_killswitch_cannot_be_cleared_from_telegram(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill-switch cannot be cleared via Telegram; /killswitch off does nothing."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(tmp_project, symbols=[str(inst)], fast=2, slow=4, qty=1)

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()
    tg.queue_update(update_id=501, text="/killswitch off")

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        # Pre-trip killswitch, wait for /killswitch off attempt
        c["killswitch"].trip(reason="pre-tripped", by="cli")
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        await asyncio.sleep(0.05)

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_ks_noclear",
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert comps["components"]["killswitch"].is_active() is True
    assert not any(e.get("kind") == "killswitch.clear" for e in events)
    assert not any(
        e.get("kind") == "control.command" and e["payload"].get("command") == "/killswitch"
        for e in events
    )


@pytest.mark.parametrize(
    ("policy", "expect_flattened"),
    [
        ("hold_and_alert", False),
        ("manual_only", False),
        ("flatten_if_possible", True),
    ],
)
def test_outage_policies_through_runner(
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    expect_flattened: bool,
) -> None:
    """Three outage policies (hold_and_alert, manual_only, flatten_if_possible) in SessionRunner."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
        outage_policy=policy,
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    evs = build_crossover_events(
        inst, t0, prices=[2500.0, 2500.0, 2500.0, 2500.0, 2490.0, 2480.0, 2520.0, 2520.0]
    )
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for ev in evs:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.01)

        # Disconnect feed, advance > outage.flatten_after_seconds (10s), reconnect with quote
        t_disc = clk.now() + timedelta(seconds=1)
        clk.set_time(t_disc)
        yield FeedStatus(state="disconnected", ts=t_disc, details="Outage start")
        await asyncio.sleep(0.005)

        t_out = t_disc + timedelta(seconds=15)
        clk.set_time(t_out)
        yield FeedStatus(state="gap", ts=t_out, details="Outage persists 15s")
        await asyncio.sleep(0.005)

        t_rec = t_out + timedelta(seconds=1)
        clk.set_time(t_rec)
        yield FeedStatus(state="connected", ts=t_rec, details="Reconnected")
        yield Quote(
            instrument=inst,
            exch_ts=t_rec,
            recv_ts=t_rec,
            bids=(Level(price=2519.0, qty=50, orders=1),),
            asks=(Level(price=2521.0, qty=50, orders=1),),
            ltp=2520.0,
            volume=900,
        )
        # One more quote to fill any market flatten order submitted on reconnect
        t_fill = t_rec + timedelta(seconds=1)
        clk.set_time(t_fill)
        yield Quote(
            instrument=inst,
            exch_ts=t_fill,
            recv_ts=t_fill,
            bids=(Level(price=2519.0, qty=50, orders=1),),
            asks=(Level(price=2521.0, qty=50, orders=1),),
            ltp=2520.0,
            volume=910,
        )
        await asyncio.sleep(0.01)

    res_dir, comps, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id=f"fail_outage_{policy}",
        param_overrides={"outage.flatten_after_seconds": 10},
    )
    events = load_events(res_dir)
    assert_no_order_outside_oms(venue_calls, events)
    assert any(policy in txt for txt in tg.all_texts())
    ledger = comps["components"]["ledger"]
    pos = ledger.positions.get((inst, Product.MIS))
    fills = [e for e in events if e.get("kind") == "fill"]
    if expect_flattened:
        assert pos is None or pos.qty == 0
        assert len(fills) == 2
        assert any(f["payload"]["side"] == "SELL" for f in fills)
    else:
        assert pos is not None and pos.qty == 1
        assert len(fills) == 1
