"""Tests for M8-13: stale bar waiting, deferral regression, campaign replay, runner status."""

from __future__ import annotations

import asyncio
import glob
import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.api.kinds import Mode
from algodesk.api.market import InstrumentId, Level, Quote
from algodesk.config.models import CampaignConfig, RunConfig
from algodesk.config.snapshot import build_effective
from algodesk.engine.clock import SimClock
from algodesk.engine.replay_config import _TOP_FIELDS, parse_recorded_config
from algodesk.engine.runner import SessionRunner
from algodesk.journal.store import JournalReader
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.ops.runner_heartbeat import (
    _active_session_info,
    collect_runner_status,
    format_runner_status,
)
from algodesk.ops.runner_morning import (
    _check_group_bars_fresh,
    _last_completed_session_date,
    _record_universe_empty_event,
    read_restart_count,
    restarts_file_path,
    run_morning,
)
from algodesk.ops.runtime import open_runtime
from algodesk.results.campaign_state import CampaignStateStore
from tests.core.engine.test_m8_3_screen_rotation_paper import (
    _SYM_LIST,
    _build_campaign_project,
    _FakeDataService,
    _make_daily_bar,
)

IST = ZoneInfo("Asia/Kolkata")


def _open_wed(d: date) -> list[dict[str, str]]:
    return [
        {
            "exchange": "NSE",
            "segment": "eq",
            "name": "regular",
            "start_ist": "09:15",
            "end_ist": "15:30",
            "start_utc": datetime(d.year, d.month, d.day, 3, 45, tzinfo=UTC).isoformat(),
            "end_utc": datetime(d.year, d.month, d.day, 10, 0, tzinfo=UTC).isoformat(),
        }
    ]


def _seed_bars(last_bar: date) -> dict[str, list[Any]]:
    bars_by_sym: dict[str, list[Any]] = {}
    for idx, sym in enumerate(_SYM_LIST):
        bars = []
        d = date(2026, 12, 10)
        while d <= last_bar:
            if d.weekday() < 5:
                bars.append(_make_daily_bar(sym, d, 100.0 + idx * 10.0))
            d += timedelta(days=1)
        bars_by_sym[f"NSE:EQ:{sym}"] = bars
    return bars_by_sym


def _seed_held_position(root: Path, sym: str = "NSE:EQ:RELIANCE") -> None:
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-22",
        run_id="prev_run_01",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="sha256:0000",
        ledger_state={
            "cash": "900000",
            "positions": [{"instrument": sym, "qty": 10, "avg_price": "100"}],
        },
        strategy_state={"screen_rotation": {"sessions_seen": 1, "deferred_rebalance": False}},
        control_state={},
    )


def _run_paper_with_quotes(
    root: Path,
    run_id: str,
    start_ist: datetime,
    quotes: list[Quote],
    fake_ds: _FakeDataService,
    *,
    replay_session: str | None = None,
) -> tuple[dict[str, Any], Path]:
    clock = SimClock(start_ist.astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        runner = SessionRunner(
            runtime=rt,
            run_name="camp_rot",
            mode=Mode.PAPER,
            clock=clock,
            run_id=run_id,
            replay_session=replay_session,
        )
        runner._data_service = fake_ds
        runner.run_prestart_doctor = lambda: None  # type: ignore[method-assign]
        if not replay_session:

            async def _fake_stream(_c: dict[str, Any], clk: SimClock) -> AsyncIterator[Quote]:
                for ev in quotes:
                    if ev.recv_ts > clk.now():
                        clk.set_time(ev.recv_ts)
                    yield ev
                    await asyncio.sleep(0)
                await asyncio.sleep(0.02)
                runner.stop(reason="end of session")

            runner._build_event_stream = _fake_stream  # type: ignore[method-assign]
        res_dir = asyncio.run(runner.run())
        metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
        manifest = json.loads((res_dir / "manifest.json").read_text(encoding="utf-8"))
        metrics.setdefault("verdict", manifest.get("verdict"))
        return metrics, res_dir


# =====================================================================
# CP1: Stale daily bars wait, holdings path, fresh-but-empty exit 0
# =====================================================================


def test_morning_stale_then_fresh_polls_alerts_once_journals_once(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    jdb = root / "data" / "state" / "journal.db"
    now_box = [datetime(2026, 12, 23, 8, 30, tzinfo=IST).astimezone(UTC)]
    accum_calls: list[str] = []
    fresh_checks = [0]
    alerts: list[tuple[str, str, str]] = []
    started: list[str] = []
    sleeps: list[float] = []

    def _fresh(_g: str, _d: date) -> tuple[bool, list[str]]:
        fresh_checks[0] += 1
        if fresh_checks[0] < 3:
            return False, ["NSE:EQ:RELIANCE", "NSE:EQ:TCS"]
        return True, []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now_box[0] = now_box[0] + timedelta(seconds=sec)

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_box[0],
            sleep_fn=_sleep,
            calendar_fn=_open_wed,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda g: accum_calls.append(g) or True,
            bars_fresh_fn=_fresh,
            resolve_universe_fn=lambda: ["NSE:EQ:RELIANCE"],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda r: started.append(r) or 0,
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    assert res.exit_code == 0
    assert started == ["camp_rot"]
    assert len(accum_calls) == 3
    assert len(sleeps) == 2
    assert len(alerts) == 1
    assert "stale" in alerts[0][1].lower()

    with JournalReader(jdb) as reader:
        evs = [e for e in reader.events() if e.get("kind") == "data.accumulate"]
    assert len(evs) == 1
    payload = (
        json.loads(evs[0]["payload_json"])
        if isinstance(evs[0]["payload_json"], str)
        else evs[0]["payload_json"]
    )
    assert payload["status"] == "bars_fresh"
    assert payload["as_of"] == "2026-12-22"
    assert "ts_utc" in payload


def test_morning_stale_until_latest_start_no_restart_counted_and_reminders(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    now_box = [datetime(2026, 12, 23, 14, 30, tzinfo=IST).astimezone(UTC)]
    alerts: list[tuple[str, str, str]] = []
    started: list[str] = []
    accum_calls = [0]

    def _sleep(sec: float) -> None:
        now_box[0] = now_box[0] + timedelta(seconds=sec)

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_box[0],
            sleep_fn=_sleep,
            calendar_fn=_open_wed,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: accum_calls.__setitem__(0, accum_calls[0] + 1) or True,
            bars_fresh_fn=lambda _g, _d: (False, ["NSE:EQ:RELIANCE"]),
            resolve_universe_fn=lambda: ["NSE:EQ:RELIANCE"],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda r: started.append(r) or 0,
            echo_fn=lambda _m: None,
        )
        cnt, corrupt = read_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 23))

    assert res.status == "latest_start_missed"
    assert res.exit_code == 0
    assert started == []
    assert cnt == 0
    assert not corrupt
    assert accum_calls[0] > 5
    titles = [t for t, _, _ in alerts]
    assert "Runner waiting for fresh 1d bars" in titles
    assert "Runner 1d bars reminder" in titles
    assert "Runner latest start missed" in titles


def test_morning_stale_with_holdings_waits_until_login_wait_until_then_starts(
    tmp_path: Path,
) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    _seed_held_position(root)
    now_box = [datetime(2026, 12, 23, 9, 8, tzinfo=IST).astimezone(UTC)]
    alerts: list[tuple[str, str, str]] = []
    started: list[str] = []

    def _sleep(sec: float) -> None:
        now_box[0] = now_box[0] + timedelta(seconds=sec)

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_box[0],
            sleep_fn=_sleep,
            calendar_fn=_open_wed,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            bars_fresh_fn=lambda _g, _d: (False, ["NSE:EQ:RELIANCE"]),
            actions_refresh_fn=lambda _h: True,
            resolve_universe_fn=lambda: ["NSE:EQ:RELIANCE"],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda r: started.append(r) or 0,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    assert res.exit_code == 0
    assert started == ["camp_rot"]
    # Stopped waiting at 09:10 IST (login_wait_until), not 15:00 IST (latest_start)
    assert now_box[0].astimezone(IST).hour == 9
    assert now_box[0].astimezone(IST).minute == 10
    assert any("skip-rebalance" in m for _, m, _ in alerts)


def test_morning_fresh_with_holdings_starts_immediately_and_journals(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    _seed_held_position(root)
    jdb = root / "data" / "state" / "journal.db"
    now_box = [datetime(2026, 12, 23, 8, 35, tzinfo=IST).astimezone(UTC)]
    started: list[str] = []

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_box[0],
            calendar_fn=_open_wed,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            bars_fresh_fn=lambda _g, _d: (True, []),
            actions_refresh_fn=lambda _h: True,
            resolve_universe_fn=lambda: ["NSE:EQ:RELIANCE"],
            notify_fn=lambda _t, _m, _s: None,
            run_fn=lambda r: started.append(r) or 0,
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    assert started == ["camp_rot"]
    with JournalReader(jdb) as reader:
        evs = [e for e in reader.events() if e.get("kind") == "data.accumulate"]
    assert len(evs) == 1


def test_morning_fresh_bars_but_empty_screen_no_holdings_exits_zero(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    jdb = root / "data" / "state" / "journal.db"
    alerts: list[tuple[str, str, str]] = []
    started: list[str] = []

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 23, 8, 30, tzinfo=IST).astimezone(UTC),
            calendar_fn=_open_wed,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            bars_fresh_fn=lambda _g, _d: (True, []),
            resolve_universe_fn=lambda: [],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda r: started.append(r) or 0,
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )
        cnt, _ = read_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 23))

    assert res.status == "universe_empty"
    assert res.exit_code == 0
    assert started == []
    assert cnt == 0
    assert len(alerts) == 1
    assert alerts[0][0] == "Runner universe empty"
    assert "bars are fresh" in alerts[0][1]
    with JournalReader(jdb) as reader:
        unclosed = reader.unclosed_runs()
        evs = [e for e in reader.events() if e.get("kind") == "universe.frozen"]
    assert unclosed == []
    assert len(evs) == 1


def test_last_completed_session_date_skips_weekend(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        # Monday 08:30 IST -> Friday 2026-12-18
        d = _last_completed_session_date(
            rt, datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC)
        )
    assert d == date(2026, 12, 18)


def test_check_group_bars_fresh_uses_screen_adapter_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import algodesk.ops.screens as screens_mod

    root = _build_campaign_project(tmp_path, with_campaign=True)
    fresh_ds = _FakeDataService(_seed_bars(date(2026, 12, 22)))
    stale_ds = _FakeDataService(_seed_bars(date(2026, 12, 21)))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        monkeypatch.setattr(screens_mod, "build_data_service", lambda *a, **kw: fresh_ds)
        ok, missing = _check_group_bars_fresh(
            rt, rt.effective.run, "nifty50", date(2026, 12, 22), None
        )
        assert ok is True
        assert missing == []

        monkeypatch.setattr(screens_mod, "build_data_service", lambda *a, **kw: stale_ds)
        ok2, missing2 = _check_group_bars_fresh(
            rt, rt.effective.run, "nifty50", date(2026, 12, 22), None
        )
        assert ok2 is False
        assert len(missing2) == len(_SYM_LIST)


def test_record_universe_empty_event_closes_run_with_error_status(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    jdb = root / "data" / "state" / "journal.db"
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        _record_universe_empty_event(
            rt,
            jdb,
            "camp_rot",
            "universe empty",
            datetime(2026, 12, 24, 3, 3, 5, tzinfo=UTC),
        )
    with JournalReader(jdb) as reader:
        assert reader.unclosed_runs() == []
        runs = reader.runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "error"


# =====================================================================
# CP2 step 6: Snapshot quote deferral & true late start regression
# =====================================================================


def test_prev_day_snapshot_quote_does_not_defer_rebalance(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, rebalance_every=5, top_n=2, weight_pct=15.0)
    fake_ds = _FakeDataService(_seed_bars(date(2026, 12, 22)))
    p = Decimal("100")
    quotes = [
        Quote(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            exch_ts=datetime(2026, 12, 22, 15, 59, 18, tzinfo=IST).astimezone(UTC),
            recv_ts=datetime(2026, 12, 23, 8, 30, 33, tzinfo=IST).astimezone(UTC),
            bids=(Level(price=p - Decimal("0.5"), qty=10000),),
            asks=(Level(price=p + Decimal("0.5"), qty=10000),),
            ltp=p,
            volume=1000,
        ),
        Quote(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            exch_ts=datetime(2026, 12, 23, 9, 16, 5, tzinfo=IST).astimezone(UTC),
            recv_ts=datetime(2026, 12, 23, 9, 16, 5, tzinfo=IST).astimezone(UTC),
            bids=(Level(price=p - Decimal("0.5"), qty=10000),),
            asks=(Level(price=p + Decimal("0.5"), qty=10000),),
            ltp=p,
            volume=1000,
        ),
    ]
    metrics, _ = _run_paper_with_quotes(
        root=root,
        run_id="snap_no_defer",
        start_ist=datetime(2026, 12, 23, 8, 30, 33, tzinfo=IST),
        quotes=quotes,
        fake_ds=fake_ds,
    )
    assert metrics.get("rebalance_deferred", False) is False
    assert metrics.get("first_tick_ist") == "2026-12-22 15:59:18 IST"


def test_true_late_start_after_latest_rebalance_start_defers(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, rebalance_every=5, top_n=2, weight_pct=15.0)
    fake_ds = _FakeDataService(_seed_bars(date(2026, 12, 22)))
    p = Decimal("100")
    quotes = [
        Quote(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            exch_ts=datetime(2026, 12, 23, 10, 45, 5, tzinfo=IST).astimezone(UTC),
            recv_ts=datetime(2026, 12, 23, 10, 45, 5, tzinfo=IST).astimezone(UTC),
            bids=(Level(price=p - Decimal("0.5"), qty=10000),),
            asks=(Level(price=p + Decimal("0.5"), qty=10000),),
            ltp=p,
            volume=1000,
        ),
    ]
    metrics, _ = _run_paper_with_quotes(
        root=root,
        run_id="late_start_defer",
        start_ist=datetime(2026, 12, 23, 10, 45, 0, tzinfo=IST),
        quotes=quotes,
        fake_ds=fake_ds,
    )
    assert metrics.get("rebalance_deferred", False) is True


def test_stale_daily_bars_causes_rebalance_deferred(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, rebalance_every=5, top_n=2, weight_pct=15.0)
    fake_ds = _FakeDataService(_seed_bars(date(2026, 12, 18)))
    p = Decimal("100")
    quotes = [
        Quote(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            exch_ts=datetime(2026, 12, 23, 9, 16, 5, tzinfo=IST).astimezone(UTC),
            recv_ts=datetime(2026, 12, 23, 9, 16, 5, tzinfo=IST).astimezone(UTC),
            bids=(Level(price=p - Decimal("0.5"), qty=10000),),
            asks=(Level(price=p + Decimal("0.5"), qty=10000),),
            ltp=p,
            volume=1000,
        ),
    ]
    metrics, _ = _run_paper_with_quotes(
        root=root,
        run_id="stale_bars_defer",
        start_ist=datetime(2026, 12, 23, 8, 30, 33, tzinfo=IST),
        quotes=quotes,
        fake_ds=fake_ds,
    )
    assert metrics.get("rebalance_deferred", False) is True


# =====================================================================
# CP2 step 7: Replay config parser accepts campaign & all config/runs
# =====================================================================


def test_top_fields_covers_all_runconfig_fields() -> None:
    missing = set(RunConfig.model_fields.keys()) - set(_TOP_FIELDS)
    assert missing == set(), f"Missing from _TOP_FIELDS: {sorted(missing)}"


def test_parse_recorded_config_round_trip_all_config_runs() -> None:
    real_root = Path(__file__).resolve().parents[3]
    run_files = sorted(glob.glob(str(real_root / "config" / "runs" / "*.toml")))
    assert len(run_files) >= 10
    for rf in run_files:
        name = Path(rf).stem
        eff = build_effective(real_root, run_name=name)
        assert eff.run is not None
        parsed = parse_recorded_config(str(eff.run))
        # parse_recorded_config intentionally defaults missing strategy product='cnc'
        orig_dumped = eff.run.model_dump()
        parsed_dumped = parsed.model_dump()
        for s_orig, s_parsed in zip(
            orig_dumped["strategies"], parsed_dumped["strategies"], strict=True
        ):
            if (
                "product" not in s_orig.get("params", {})
                and s_parsed.get("params", {}).get("product") == "cnc"
            ):
                s_parsed["params"].pop("product")
        assert parsed_dumped == orig_dumped, f"Round-trip mismatch for {name}"


def test_parse_recorded_config_campaign_rotation_exact_snippet() -> None:
    real_root = Path(__file__).resolve().parents[3]
    eff = build_effective(real_root, run_name="campaign_rotation")
    assert eff.run is not None
    text = str(eff.run)
    assert "shadow=ShadowConfig(translator='zerodha') campaign=CampaignConfig(" in text
    parsed = parse_recorded_config(text)
    assert parsed.campaign == CampaignConfig(name="rotation_nifty50_c1", plan=None)


def test_record_then_replay_campaign_run_equal(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, rebalance_every=5, top_n=2, weight_pct=15.0)
    fake_ds = _FakeDataService(_seed_bars(date(2026, 12, 22)))
    quotes = [
        Quote(
            instrument=InstrumentId("NSE:EQ:LT"),
            exch_ts=datetime(2026, 12, 23, 9, 16, 5, tzinfo=IST).astimezone(UTC),
            recv_ts=datetime(2026, 12, 23, 9, 16, 5, tzinfo=IST).astimezone(UTC),
            bids=(Level(price=Decimal("159.5"), qty=10000),),
            asks=(Level(price=Decimal("160.5"), qty=10000),),
            ltp=Decimal("160"),
            volume=1000,
        ),
        Quote(
            instrument=InstrumentId("NSE:EQ:SBIN"),
            exch_ts=datetime(2026, 12, 23, 9, 16, 10, tzinfo=IST).astimezone(UTC),
            recv_ts=datetime(2026, 12, 23, 9, 16, 10, tzinfo=IST).astimezone(UTC),
            bids=(Level(price=Decimal("149.5"), qty=10000),),
            asks=(Level(price=Decimal("150.5"), qty=10000),),
            ltp=Decimal("150"),
            volume=1000,
        ),
    ]
    rec_metrics, _ = _run_paper_with_quotes(
        root=root,
        run_id="camp_rec_01",
        start_ist=datetime(2026, 12, 23, 9, 15, 0, tzinfo=IST),
        quotes=quotes,
        fake_ds=fake_ds,
    )
    rep_metrics, _ = _run_paper_with_quotes(
        root=root,
        run_id="camp_rep_01",
        start_ist=datetime(2026, 12, 23, 9, 15, 0, tzinfo=IST),
        quotes=[],
        fake_ds=fake_ds,
        replay_session="camp_rec_01",
    )
    assert rep_metrics.get("trades") == rec_metrics.get("trades")
    assert rep_metrics.get("rebalance_deferred", False) == rec_metrics.get(
        "rebalance_deferred", False
    )


# =====================================================================
# CP2 step 8: runner status ignores maintenance & failed-morning records
# =====================================================================


def test_active_session_info_ignores_maint_and_failed_morning(tmp_path: Path) -> None:
    jdb = tmp_path / "journal.db"
    s = JournalSettings(flush_interval_ms=20, max_buffer_events=100, backpressure_timeout_ms=1000)
    with Journal(jdb, settings=s) as jnl:
        # Leave a maint morning_universe_empty run unclosed (simulates pre-fix bug)
        jnl.start_run("research", "core", "maint", "morning_universe_empty")
        jnl.append(
            "universe.frozen",
            {"phase": "runner_morning", "status": "universe_empty", "count": 0},
            durable=True,
        )
    assert _active_session_info(jdb, busy_timeout_ms=2000) is None


def test_active_session_info_ignores_universe_empty_even_without_maint_tag(
    tmp_path: Path,
) -> None:
    jdb = tmp_path / "journal.db"
    s = JournalSettings(flush_interval_ms=20, max_buffer_events=100, backpressure_timeout_ms=1000)
    with Journal(jdb, settings=s) as jnl:
        jnl.start_run("paper", "campaign_rotation", "abc123", "run_morning_fail")
        jnl.append(
            "universe.frozen",
            {"phase": "runner_morning", "status": "universe_empty", "count": 0},
            durable=True,
        )
    assert _active_session_info(jdb, busy_timeout_ms=2000) is None


def test_active_session_info_still_reports_real_running_session(tmp_path: Path) -> None:
    jdb = tmp_path / "journal.db"
    s = JournalSettings(flush_interval_ms=20, max_buffer_events=100, backpressure_timeout_ms=1000)
    with Journal(jdb, settings=s) as jnl:
        rid = jnl.start_run("paper", "campaign_rotation", "abc123", "campaign_rotation")
        jnl.append("universe.frozen", {"count": 5, "symbols": ["NSE:EQ:LT"]}, durable=True)
    info = _active_session_info(jdb, busy_timeout_ms=2000)
    assert info is not None
    assert info["run_id"] == rid


def test_collect_runner_status_hides_failed_morning_record(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    jdb = root / "data" / "state" / "journal.db"
    s = JournalSettings(flush_interval_ms=20, max_buffer_events=100, backpressure_timeout_ms=1000)
    with Journal(jdb, settings=s) as jnl:
        jnl.start_run("research", "core", "maint", "morning_universe_empty")
        jnl.append(
            "universe.frozen",
            {"phase": "runner_morning", "status": "universe_empty", "count": 0},
            durable=True,
        )
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        status = collect_runner_status(rt, platform="darwin")
    assert status["running_session"] is None
    formatted = format_runner_status(status)
    assert "Running session:" not in formatted
