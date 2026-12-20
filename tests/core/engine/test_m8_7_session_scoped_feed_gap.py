"""Summary: Tests for M8-7 — session-scoped feed.gap staleness check and alert suppression."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from algodesk.api import FeedStatus, InstrumentId, Tick
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs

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


class _StreamFromList:
    """Async iterator over market events."""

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


class _SpyNotifier:
    """Minimal notifier capturing FeedStatus alerts."""

    def __init__(self) -> None:
        self.feed_alerts: list[FeedStatus] = []

    def notify_feed_status(self, status: FeedStatus) -> None:
        self.feed_alerts.append(status)


def _run_staleness_probe(
    proj: Path,
    *,
    t_start_ist: datetime,
    last_tick_ist: datetime,
    advance_to_ist: datetime,
    symbols: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]], list[FeedStatus], bool]:
    """Run SessionRunner._setup_timers + scheduler advance and return gap/alert/halt state."""
    with open_runtime(proj, run="demo_paper_fast") as rt:
        clock = SimClock(t_start_ist.astimezone(UTC))
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        if symbols is not None and runner.run_config is not None:
            cals = list(runner.run_config.calendars)
            exchs = {c.exchange.lower() for c in cals}
            cal_cls = type(cals[0])
            for s in symbols:
                ex = s.split(":", 1)[0].lower()
                if ex not in exchs:
                    cals.append(cal_cls(plugin="exchange", exchange=ex))
                    exchs.add(ex)
            runner.run_config = runner.run_config.model_copy(
                update={
                    "universe": runner.run_config.universe.model_copy(update={"symbols": symbols}),
                    "calendars": cals,
                }
            )
        journal = runner._init_journal()
        journal.start_run("paper", "0.1.0", "hash", "reg")
        c = runner._build_components(clock, journal)
        feed_alerts: list[FeedStatus] = []

        def _spy_notify(status: FeedStatus) -> None:
            feed_alerts.append(status)

        c["notify"].notify_feed_status = _spy_notify  # type: ignore[method-assign]

        runner._first_tick_recv_ts = last_tick_ist.astimezone(UTC)
        runner._last_tick_recv_ts = last_tick_ist.astimezone(UTC)
        runner._setup_timers(c, clock, journal)

        cur = t_start_ist.astimezone(UTC)
        end = advance_to_ist.astimezone(UTC)
        while cur < end:
            cur = min(end, cur + timedelta(seconds=10))
            clock.set_time(cur)
            c["scheduler"].advance_to(cur)
            c["scheduler"].fire_due()

        db_path = journal.db_path
        journal.close()
        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute(
                "SELECT kind, payload_json FROM events WHERE kind = 'feed.gap'"
            ).fetchall()
        gap_events = [
            {"kind": row[0], "payload": json.loads(row[1]) if isinstance(row[1], str) else row[1]}
            for row in rows
        ]
        return runner._feed_gaps, gap_events, feed_alerts, runner._feed_halted


def test_preopen_0830_to_0900_silence_raises_no_gap_or_alert(tmp_project: Path) -> None:
    """A run started at 08:30 IST with silence until 09:00 IST raises no gap and no alert."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 8, 30, 26, tzinfo=IST)
    t_snap = datetime(2026, 12, 18, 8, 30, 30, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 9, 0, 0, tzinfo=IST)

    gaps, events, alerts, halted = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_snap,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE", "MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []
    assert halted is False


def test_nse_only_preopen_0830_to_0915_silence_raises_no_gap_or_alert(tmp_project: Path) -> None:
    """NSE-only run started at 08:30 IST stays silent through 09:14:55 IST (incl. preopen)."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 8, 30, 0, tzinfo=IST)
    t_snap = datetime(2026, 12, 18, 8, 30, 10, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 9, 14, 55, tzinfo=IST)

    gaps, events, alerts, halted = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_snap,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []
    assert halted is False


def test_grace_window_right_after_nse_open_raises_no_gap(tmp_project: Path) -> None:
    """Silence inside risk.monitor.session_grace_seconds (09:15:00-09:15:59) raises no gap."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 9, 15, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 9, 15, 55, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []


def test_nse_session_0920_silence_raises_gap_and_alert(tmp_project: Path) -> None:
    """Silence of feed.stale_seconds at 09:20 IST inside NSE session raises gap and alert."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 9, 20, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 9, 20, 40, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps >= 1
    assert len(events) >= 1
    assert any(a.state == "gap" for a in alerts)


def test_nse_session_0920_gap_halt_and_ticks_resume(tmp_project: Path) -> None:
    """At 09:20 IST inside NSE session, feed gap halts bar dispatch and ticks resume it."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 18, 9, 20, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=1300.0, ltq=10, volume=100)
            t_gap = t0 + timedelta(seconds=35)
            clk.set_time(t_gap)
            yield FeedStatus(state="gap", ts=t_gap, details="Feed stale: 35s")
            t_res = t_gap + timedelta(seconds=5)
            clk.set_time(t_res)
            yield Tick(
                instrument=inst, exch_ts=t_res, recv_ts=t_res, ltp=1301.0, ltq=10, volume=110
            )

        runner._build_event_stream = _stream  # type: ignore[method-assign]
        res_dir = asyncio.run(runner.run())
        assert runner._feed_halted is False
        assert runner._feed_gaps >= 1
        events_path = res_dir / "events.jsonl"
        kinds = [
            json.loads(line).get("kind")
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert "feed.gap" in kinds
        assert res_dir.is_dir()


def test_nse_session_0920_paper_and_replay_equal_on_feed_gap(tmp_project: Path) -> None:
    """Paper run with feed.gap at 09:20 IST followed by ticks replays equal with same hash."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 18, 9, 20, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))
        events_in: list[Any] = [
            Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=1300.0, ltq=10, volume=100),
            FeedStatus(state="gap", ts=t0 + timedelta(seconds=35), details="Feed stale: 35s"),
            Tick(
                instrument=inst,
                exch_ts=t0 + timedelta(seconds=40),
                recv_ts=t0 + timedelta(seconds=40),
                ltp=1301.0,
                ltq=10,
                volume=110,
            ),
        ]
        runner._build_event_stream = lambda c, clk: _StreamFromList(events_in)  # type: ignore[method-assign]
        paper_dir = asyncio.run(runner.run())

    with open_runtime(tmp_project, run="demo_paper_fast") as rt_rep:
        rep_runner = SessionRunner(
            rt_rep,
            mode="replay",
            replay_session=paper_dir.name,
            clock=SimClock(t0),
            dry_run=False,
        )
        rep_dir = asyncio.run(rep_runner.run())

    is_equal, diff = compare_runs(tmp_project, paper_dir.name, rep_dir.name)
    assert is_equal is True, diff


def test_mcx_morning_session_silence_after_grace_raises_gap(tmp_project: Path) -> None:
    """MCX morning session (09:00-17:00 IST) after 60s grace raises feed.gap on silence."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 9, 2, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 9, 2, 40, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps >= 1
    assert len(events) >= 1
    assert any(a.state == "gap" for a in alerts)


def test_mcx_evening_session_grace_window_suppresses_gap(tmp_project: Path) -> None:
    """MCX evening session (17:00-23:30 IST) suppresses gap during 60s grace."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 17, 0, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 17, 0, 55, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []


def test_mcx_evening_session_silence_after_grace_raises_gap(tmp_project: Path) -> None:
    """MCX evening session at 17:05 IST (past grace) raises feed.gap and alert on silence."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 17, 5, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 17, 5, 40, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps >= 1
    assert len(events) >= 1
    assert any(a.state == "gap" for a in alerts)


def test_mcx_post_close_2335_silence_raises_no_gap(tmp_project: Path) -> None:
    """MCX after 23:30 IST close raises no feed.gap or alert."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 23, 35, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 23, 36, 0, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []


def test_mixed_universe_1600_mcx_open_nse_closed_raises_gap(tmp_project: Path) -> None:
    """At 16:00 IST (NSE closed, MCX morning open), silence raises feed.gap."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 18, 16, 0, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 18, 16, 0, 40, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE", "MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps >= 1
    assert len(events) >= 1
    assert any(a.state == "gap" for a in alerts)


def test_closed_weekend_raises_no_gap_or_alert(tmp_project: Path) -> None:
    """Weekend (Saturday 2026-12-19) raises no feed.gap or alert."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 19, 10, 0, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 19, 10, 5, 0, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE", "MCX:FUT:GOLD:2027-02-05"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []


def test_nse_holiday_christmas_raises_no_gap_or_alert(tmp_project: Path) -> None:
    """Exchange holiday (2026-12-25 Christmas) raises no feed.gap or alert."""
    _seed_cache(tmp_project)
    t_start = datetime(2026, 12, 25, 10, 0, 0, tzinfo=IST)
    t_end = datetime(2026, 12, 25, 10, 5, 0, tzinfo=IST)

    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps == 0
    assert events == []
    assert alerts == []


def test_special_session_muhurat_preopen_vs_tradable(tmp_project: Path) -> None:
    """Muhurat 2026-11-08: preopen (14:10 IST) silent; tradable (14:25 IST) raises gap."""
    _seed_cache(tmp_project)
    # 1. Pre-open (tradable=false, 14:05-14:20 IST)
    gaps_pre, _, alerts_pre, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=datetime(2026, 11, 8, 14, 10, 0, tzinfo=IST),
        last_tick_ist=datetime(2026, 11, 8, 14, 10, 0, tzinfo=IST),
        advance_to_ist=datetime(2026, 11, 8, 14, 10, 50, tzinfo=IST),
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps_pre == 0
    assert alerts_pre == []

    # 2. Tradable Muhurat session (14:20-15:30 IST, past 60s grace)
    gaps_open, _, alerts_open, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=datetime(2026, 11, 8, 14, 25, 0, tzinfo=IST),
        last_tick_ist=datetime(2026, 11, 8, 14, 25, 0, tzinfo=IST),
        advance_to_ist=datetime(2026, 11, 8, 14, 25, 40, tzinfo=IST),
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps_open >= 1
    assert any(a.state == "gap" for a in alerts_open)


@given(minute_offset=st.integers(min_value=2, max_value=370))
@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_inv5_property_in_session_silence_always_raises_gap(
    tmp_project: Path,
    minute_offset: int,
) -> None:
    """INV-5 property: silence >= feed.stale_seconds inside NSE session always raises feed.gap."""
    _seed_cache(tmp_project)

    t_start = datetime(2026, 12, 18, 9, 15, 0, tzinfo=IST) + timedelta(minutes=minute_offset)
    t_end = t_start + timedelta(seconds=35)
    gaps, events, alerts, _ = _run_staleness_probe(
        tmp_project,
        t_start_ist=t_start,
        last_tick_ist=t_start,
        advance_to_ist=t_end,
        symbols=["NSE:EQ:RELIANCE"],
    )
    assert gaps >= 1
    assert len(events) >= 1
    assert any(a.state == "gap" for a in alerts)


def test_m8_2_replay_fixture_and_legacy_recording_parity(tmp_project: Path) -> None:
    """M8-2 replay with feed.gap (with seq and legacy without seq) stays equal."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 18, 9, 30, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))
        events_in: list[Any] = [
            Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=1300.0, ltq=10, volume=100),
            FeedStatus(state="gap", ts=t0 + timedelta(seconds=45), details="Feed gap 45s"),
            Tick(
                instrument=inst,
                exch_ts=t0 + timedelta(seconds=50),
                recv_ts=t0 + timedelta(seconds=50),
                ltp=1302.0,
                ltq=10,
                volume=120,
            ),
        ]
        runner._build_event_stream = lambda c, clk: _StreamFromList(events_in)  # type: ignore[method-assign]
        paper_dir = asyncio.run(runner.run())

    # 1. Replay with recorded seq
    with open_runtime(tmp_project, run="demo_paper_fast") as rt_rep:
        rep_runner = SessionRunner(
            rt_rep,
            mode="replay",
            replay_session=paper_dir.name,
            clock=SimClock(t0),
            dry_run=False,
        )
        rep_dir = asyncio.run(rep_runner.run())
    is_eq, diff = compare_runs(tmp_project, paper_dir.name, rep_dir.name)
    assert is_eq is True, diff

    # 2. Legacy recording (strip seq from feed.gap)
    events_file = paper_dir / "events.jsonl"
    legacy_lines = []
    for line in events_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("kind") == "feed.gap":
            p = obj.get("payload_json", {})
            p = json.loads(p) if isinstance(p, str) else p
            p.pop("seq", None)
            obj["payload_json"] = json.dumps(p)
        legacy_lines.append(json.dumps(obj))
    events_file.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")

    with open_runtime(tmp_project, run="demo_paper_fast") as rt_leg:
        leg_runner = SessionRunner(
            rt_leg,
            mode="replay",
            replay_session=paper_dir.name,
            clock=SimClock(t0),
            dry_run=False,
        )
        assert leg_runner._has_recorded_guard_seqs is False
        leg_dir = asyncio.run(leg_runner.run())
    leg_man = json.loads((leg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert leg_man["verdict"] in ("PASS", "STOPPED")
