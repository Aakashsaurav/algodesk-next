"""Summary: Tests for M8-2 CP1 — replay of feed halts, suspensions, and guard blocks."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.api import FeedStatus, InstrumentId, Level, Quote, Tick
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs
from algodesk.risk.guards import HealthGuards
from algodesk.risk.state import RiskState

IST = ZoneInfo("Asia/Kolkata")


def _seed_cache(proj: Path) -> None:
    real_cache = (
        Path(__file__).resolve().parent.parent.parent.parent / ".local" / "cache" / "instruments"
    )
    today = datetime.now(IST).date()
    target = proj / ".local" / "cache" / "instruments"
    target.mkdir(parents=True, exist_ok=True)
    if real_cache.is_dir():
        for f in real_cache.glob("upstox_master_*.json.gz"):
            shutil.copyfile(f, target / f"upstox_master_{today.isoformat()}.json.gz")
            break


def _payload(e: dict[str, Any]) -> dict[str, Any]:
    p = e.get("payload_json", {})
    return json.loads(p) if isinstance(p, str) else p


class _StreamFromList:
    """Async iterator over (item, seq_opt) items."""

    def __init__(self, items: list[Any]) -> None:
        self._items = items
        self._idx = 0

    def __aiter__(self) -> _StreamFromList:
        return self

    async def __anext__(self) -> Any:
        if self._idx < len(self._items):
            item = self._items[self._idx]
            self._idx += 1
            return item
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._idx = len(self._items)


@pytest.mark.parametrize(
    ("rule", "scope", "action", "target"),
    [
        ("stale_receive", "instrument", "block_entries", "NSE:EQ:RELIANCE"),
        ("stale_exchange", "instrument", "warn", "NSE:EQ:RELIANCE"),
        ("feed_delay_p95", "global", "warn", "nse"),
        ("suspension", "global", "block_entries", ""),
    ],
)
def test_health_guards_record_seq_and_apply_recorded_transition(
    tmp_path: Path, rule: str, scope: str, action: str, target: str
) -> None:
    """HealthGuards records seq on guard.state and replays transitions deterministically."""
    seq_box = [42]
    t0 = datetime(2026, 12, 16, 9, 37, 58, tzinfo=UTC)
    clock = SimClock(t0)
    rs = RiskState(in_memory=True, clock=clock)
    events: list[tuple[str, dict[str, Any]]] = []

    class _FakeJournal:
        def append(self, kind: str, payload: dict[str, Any], durable: bool = True) -> None:
            events.append((kind, dict(payload)))

    hg = HealthGuards(
        params={},
        risk_state=rs,
        clock=clock,
        journal=_FakeJournal(),
        seq_fn=lambda: seq_box[0],
    )
    hg.apply_recorded_transition(
        {
            "state": "active",
            "rule": rule,
            "scope": scope,
            "target": target,
            "action": action,
            "reason": "test",
            "values": {"x": "1"},
        },
        now_dt=t0,
    )
    assert len(events) == 1
    assert events[0][0] == "guard.state"
    assert events[0][1]["seq"] == 42
    assert events[0][1]["state"] == "active"
    assert any(b.rule == rule and b.target == target for b in rs.active_blocks(now=t0))

    seq_box[0] = 55
    t1 = t0 + timedelta(seconds=5)
    hg.apply_recorded_transition(
        {
            "state": "cleared",
            "rule": rule,
            "scope": scope,
            "target": target,
            "action": action,
            "ended_by": "recovered",
        },
        now_dt=t1,
    )
    assert len(events) == 2
    assert events[1][1]["seq"] == 55
    assert events[1][1]["state"] == "cleared"
    assert not any(b.rule == rule and b.target == target for b in rs.active_blocks(now=t1))


def test_health_guards_replay_mode_disables_wall_clock_evaluation() -> None:
    """When replay_recorded_guards=True, on_tick and check_staleness do not trip guards."""
    t0 = datetime(2026, 12, 16, 9, 30, 0, tzinfo=UTC)
    clock = SimClock(t0)
    rs = RiskState(in_memory=True, clock=clock)
    hg = HealthGuards(
        params={
            "risk.monitor.stale_receive.default_seconds": 1.0,
            "risk.monitor.stale_receive.sustained_seconds": 2.0,
            "risk.monitor.stale_exchange.default_seconds": 1.0,
            "risk.monitor.stale_exchange.min_ticks": 1,
        },
        risk_state=rs,
        clock=clock,
        replay_recorded_guards=True,
    )
    # Delayed tick that would trip stale_exchange in live mode
    hg.on_tick("NSE:EQ:RELIANCE", t0 - timedelta(seconds=10), t0, now_dt=t0)
    hg.check_staleness(t0 + timedelta(seconds=60))
    assert rs.active_blocks(now=t0 + timedelta(seconds=60)) == []


def test_paper_and_replay_equal_with_feed_gap_and_stale_receive_block(tmp_project: Path) -> None:
    """Fixture with a feed gap and stale_receive block replays with equal=True."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 16, 9, 37, 0, tzinfo=UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))

        events_in: list[Any] = []
        # 5 ticks before gap (15:07:00 - 15:07:50 IST)
        for i in range(5):
            ts = t0 + timedelta(seconds=i * 10)
            events_in.append(
                Quote(
                    instrument=inst,
                    exch_ts=ts,
                    recv_ts=ts,
                    bids=(Level(price=1300.0, qty=100, orders=1),),
                    asks=(Level(price=1300.5, qty=100, orders=1),),
                    ltp=1300.25,
                    volume=1000 + i * 10,
                )
            )
        # Feed disconnects at 09:37:58 UTC
        events_in.append(
            FeedStatus(state="disconnected", ts=t0 + timedelta(seconds=58), details="ws drop")
        )
        # Feed reconnects at 09:38:00 UTC
        events_in.append(
            FeedStatus(state="connected", ts=t0 + timedelta(seconds=60), details="ws up")
        )
        # 5 ticks after reconnect
        for i in range(5):
            ts = t0 + timedelta(seconds=61 + i * 10)
            events_in.append(
                Quote(
                    instrument=inst,
                    exch_ts=ts,
                    recv_ts=ts,
                    bids=(Level(price=1301.0 + i, qty=100, orders=1),),
                    asks=(Level(price=1301.5 + i, qty=100, orders=1),),
                    ltp=1301.25 + i,
                    volume=2000 + i * 10,
                )
            )

        orig_build = runner._build_components

        def _wrapped_build(clk: Any, jrn: Any) -> dict[str, Any]:
            c = orig_build(clk, jrn)
            orig_on_disc = runner._outage_mgr.on_feed_disconnected

            def _hook_disc(ts: datetime) -> None:
                orig_on_disc(ts)
                # Simulate sustained stale_receive block during gap
                runner._health_guards.check_staleness(ts + timedelta(seconds=35))

            runner._outage_mgr.on_feed_disconnected = _hook_disc  # type: ignore[method-assign]
            return c

        runner._build_components = _wrapped_build  # type: ignore[method-assign]
        runner._build_event_stream = lambda c, clk: _StreamFromList(events_in)  # type: ignore[method-assign]
        res = asyncio.run(runner.run())
        paper_run_id = res.name

    # Verify feed.disconnected and feed.connected carry seq in paper events.jsonl
    paper_events_path = tmp_project / "results" / paper_run_id / "events.jsonl"
    paper_events = [
        json.loads(line)
        for line in paper_events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    disc_evs = [e for e in paper_events if e.get("kind") == "feed.disconnected"]
    conn_evs = [e for e in paper_events if e.get("kind") == "feed.connected"]
    assert len(disc_evs) >= 1 and "seq" in _payload(disc_evs[-1])
    assert len(conn_evs) >= 1 and any("seq" in _payload(e) for e in conn_evs)

    # Now replay the paper session
    with open_runtime(tmp_project, run="demo_paper_fast") as rt_rep:
        rep_clock = SimClock(t0)
        rep_runner = SessionRunner(
            rt_rep, mode="replay", replay_session=paper_run_id, clock=rep_clock, dry_run=False
        )
        assert rep_runner._has_recorded_guard_seqs is True
        rep_res = asyncio.run(rep_runner.run())
        replay_run_id = rep_res.name

    equal, diffs = compare_runs(tmp_project, paper_run_id, replay_run_id)
    assert equal is True, f"Compare diffs: {diffs}"


def test_paper_and_replay_equal_with_suspension_event(tmp_project: Path) -> None:
    """Fixture with system.suspended and suspension guard.state replays with equal=True."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 14, 5, 0, 0, tzinfo=UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))

        events_in: list[Any] = []
        for i in range(6):
            ts = t0 + timedelta(seconds=i * 15)
            events_in.append(
                Tick(
                    instrument=inst,
                    exch_ts=ts,
                    recv_ts=ts,
                    ltp=1300.0 + i,
                    ltq=10,
                    volume=1000 + i * 10,
                )
            )

        orig_build = runner._build_components

        def _wrapped_build(clk: Any, jrn: Any) -> dict[str, Any]:
            c = orig_build(clk, jrn)
            # Inject a suspension event after 2 ticks via scheduler or wrapper
            orig_on_tick = runner._health_guards.on_tick

            triggered = [False]

            def _hooked_on_tick(
                inst_s: str, ex_ts: datetime, rx_ts: datetime, now_dt: Any = None
            ) -> None:
                orig_on_tick(inst_s, ex_ts, rx_ts, now_dt=now_dt)
                if not triggered[0] and runner._tick_seq == 2:
                    triggered[0] = True
                    runner._health_guards.on_suspend(1356.0, now_dt=clk.now())
                    jrn.append(
                        "system.suspended",
                        {
                            "seconds": 1356.0,
                            "wall_start": clk.now().isoformat(),
                            "wall_end": (clk.now() + timedelta(seconds=1356)).isoformat(),
                            "seq": runner._tick_seq,
                        },
                    )

            runner._health_guards.on_tick = _hooked_on_tick  # type: ignore[method-assign]
            return c

        runner._build_components = _wrapped_build  # type: ignore[method-assign]
        runner._build_event_stream = lambda c, clk: _StreamFromList(events_in)  # type: ignore[method-assign]
        res = asyncio.run(runner.run())
        paper_run_id = res.name

    with open_runtime(tmp_project, run="demo_paper_fast") as rt_rep:
        rep_clock = SimClock(t0)
        rep_runner = SessionRunner(
            rt_rep, mode="replay", replay_session=paper_run_id, clock=rep_clock, dry_run=False
        )
        assert rep_runner._has_recorded_guard_seqs is True
        rep_res = asyncio.run(rep_runner.run())
        replay_run_id = rep_res.name

    equal, diffs = compare_runs(tmp_project, paper_run_id, replay_run_id)
    assert equal is True, f"Compare diffs: {diffs}"

    # Verify suspension guard.state was recorded in replay journal
    rep_events_path = tmp_project / "results" / replay_run_id / "events.jsonl"
    rep_events = [
        json.loads(line)
        for line in rep_events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        e.get("kind") == "guard.state" and _payload(e).get("rule") == "suspension"
        for e in rep_events
    )


def test_legacy_recording_without_guard_seqs_keeps_old_behaviour(tmp_project: Path) -> None:
    """Recordings without seq on guard.state / feed.* / system.suspended keep legacy behaviour."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 16, 9, 30, 0, tzinfo=UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))
        events_in = [
            Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=1300.0, ltq=10, volume=1000),
            Tick(
                instrument=inst,
                exch_ts=t0 + timedelta(seconds=10),
                recv_ts=t0 + timedelta(seconds=10),
                ltp=1301.0,
                ltq=10,
                volume=1010,
            ),
        ]
        runner._build_event_stream = lambda c, clk: _StreamFromList(events_in)  # type: ignore[method-assign]
        res = asyncio.run(runner.run())
        paper_run_id = res.name

    # Strip seq from guard.state/feed.*/system.suspended and inject legacy guard.state
    events_file = tmp_project / "results" / paper_run_id / "events.jsonl"
    lines = events_file.read_text(encoding="utf-8").splitlines()
    legacy_lines = []
    for line in lines:
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("kind") in (
            "feed.disconnected",
            "feed.connected",
            "feed.gap",
            "guard.state",
            "system.suspended",
        ):
            p = _payload(obj)
            p.pop("seq", None)
            obj["payload_json"] = json.dumps(p)
        legacy_lines.append(json.dumps(obj))
    legacy_lines.append(
        json.dumps(
            {
                "kind": "guard.state",
                "ts_utc": t0.isoformat(),
                "payload_json": json.dumps(
                    {"state": "active", "rule": "stale_receive", "target": str(inst)}
                ),
            }
        )
    )
    events_file.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")

    with open_runtime(tmp_project, run="demo_paper_fast") as rt_rep:
        rep_clock = SimClock(t0)
        rep_runner = SessionRunner(
            rt_rep, mode="replay", replay_session=paper_run_id, clock=rep_clock, dry_run=False
        )
        assert rep_runner._has_recorded_guard_seqs is False
        rep_res = asyncio.run(rep_runner.run())
        man = json.loads((rep_res / "manifest.json").read_text(encoding="utf-8"))
        assert man["verdict"] in ("PASS", "STOPPED")


@pytest.mark.parametrize(
    ("payload", "expect_active"),
    [
        ({"state": "active", "rule": ""}, False),
        ({"state": "unknown", "rule": "stale_receive"}, False),
        (
            {
                "state": "active",
                "rule": "stale_receive",
                "target": "NSE:EQ:INFY",
                "wall_clock": True,
            },
            True,
        ),
        ({"state": "active", "rule": "feed_delay_p95", "target": "mcx", "action": "warn"}, True),
    ],
)
def test_apply_recorded_transition_edge_cases(payload: dict[str, Any], expect_active: bool) -> None:
    """Table-driven edge cases for HealthGuards.apply_recorded_transition."""
    t0 = datetime(2026, 12, 16, 9, 30, tzinfo=UTC)
    clock = SimClock(t0)
    rs = RiskState(in_memory=True, clock=clock)
    hg = HealthGuards(params={}, risk_state=rs, clock=clock)
    hg.apply_recorded_transition(payload, now_dt=t0)
    assert (len(rs.active_blocks(now=t0)) > 0) is expect_active


@pytest.mark.parametrize(
    "rule", ["stale_receive", "stale_exchange", "feed_delay_p95", "suspension"]
)
def test_guard_events_excluded_from_result_hash(tmp_project: Path, rule: str) -> None:
    """Guard transitions (guard.state) do not alter result_hash on identical trades."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 16, 9, 30, tzinfo=UTC)
    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        inst = InstrumentId(
            str(SessionRunner(rt, mode="paper", clock=SimClock(t0)).run_config.universe.symbols[0])
        )
        base_ticks = [
            Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=1300.0, ltq=10, volume=1000),
            Tick(
                instrument=inst,
                exch_ts=t0 + timedelta(seconds=10),
                recv_ts=t0 + timedelta(seconds=10),
                ltp=1301.0,
                ltq=10,
                volume=1010,
            ),
        ]
        r_base = SessionRunner(rt, mode="paper", clock=SimClock(t0), dry_run=False)
        r_base._build_event_stream = lambda c, clk: _StreamFromList(list(base_ticks))  # type: ignore[method-assign]
        p_base = asyncio.run(r_base.run())
        h_base = json.loads((p_base / "manifest.json").read_text(encoding="utf-8"))["result_hash"]

    with open_runtime(tmp_project, run="demo_paper_fast") as rt2:
        r_g = SessionRunner(rt2, mode="paper", clock=SimClock(t0), dry_run=False)
        orig_build = r_g._build_components

        def _wb(clk: Any, jrn: Any) -> dict[str, Any]:
            c = orig_build(clk, jrn)
            orig_on_tick = r_g._health_guards.on_tick
            done = [False]

            def _hook(inst_s: str, ex_ts: datetime, rx_ts: datetime, now_dt: Any = None) -> None:
                orig_on_tick(inst_s, ex_ts, rx_ts, now_dt=now_dt)
                if not done[0]:
                    done[0] = True
                    r_g._health_guards.apply_recorded_transition(
                        {
                            "state": "active",
                            "rule": rule,
                            "scope": "instrument"
                            if rule in ("stale_receive", "stale_exchange")
                            else "global",
                            "target": str(inst)
                            if rule in ("stale_receive", "stale_exchange")
                            else "",
                            "action": "warn",
                        },
                        now_dt=t0,
                    )

            r_g._health_guards.on_tick = _hook  # type: ignore[method-assign]
            return c

        r_g._build_components = _wb  # type: ignore[method-assign]
        r_g._build_event_stream = lambda c, clk: _StreamFromList(list(base_ticks))  # type: ignore[method-assign]
        p_g = asyncio.run(r_g.run())
        h_g = json.loads((p_g / "manifest.json").read_text(encoding="utf-8"))["result_hash"]

    assert h_base == h_g
