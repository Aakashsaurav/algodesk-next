"""Tests for M8-11: runner morning calendar-based open/closed, 1d accumulate, and empty universe."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from algodesk.config.snapshot import build_effective
from algodesk.journal.store import JournalReader
from algodesk.ops.runner_morning import (
    collect_sessions_for_date,
    inspect_prior_runs_today,
    read_restart_count,
    restarts_file_path,
    run_morning,
)
from algodesk.ops.runtime import open_runtime
from tests.core.engine.test_m8_3_screen_rotation_paper import _build_campaign_project

IST = ZoneInfo("Asia/Kolkata")
REAL_ROOT = Path(__file__).resolve().parents[3]
ALL_RUN_CONFIGS = sorted(p.stem for p in (REAL_ROOT / "config" / "runs").glob("*.toml"))


def _open_mon(_d: date) -> list[dict[str, str]]:
    return [
        {
            "exchange": "NSE",
            "segment": "eq",
            "name": "regular",
            "start_ist": "09:15",
            "end_ist": "15:30",
        }
    ]


def test_collect_sessions_screen_universe_open_monday_from_calendars(tmp_path: Path) -> None:
    """Screen-universe run with no symbols derives Monday NSE sessions from [[calendars]]."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        eff = build_effective(rt.root, run_name="camp_rot", profile=rt.effective.profile)
        sessions = collect_sessions_for_date(rt, eff.run, date(2026, 12, 21))
    assert sessions
    assert any(s["exchange"] == "NSE" and s["segment"] == "eq" for s in sessions)


def test_collect_sessions_screen_universe_closed_weekend(tmp_path: Path) -> None:
    """Saturday returns empty sessions from NSE calendar."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        eff = build_effective(rt.root, run_name="camp_rot", profile=rt.effective.profile)
        sessions = collect_sessions_for_date(rt, eff.run, date(2026, 12, 19))
    assert sessions == []


def test_collect_sessions_screen_universe_closed_holiday(tmp_path: Path) -> None:
    """NSE holiday (Christmas 2026-12-25) returns empty sessions."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        eff = build_effective(rt.root, run_name="camp_rot", profile=rt.effective.profile)
        sessions = collect_sessions_for_date(rt, eff.run, date(2026, 12, 25))
    assert sessions == []


def test_collect_sessions_screen_universe_special_muhurat_session(tmp_path: Path) -> None:
    """Special session (Diwali Muhurat 2026-11-08, Sunday) is open from [[calendars]]."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        eff = build_effective(rt.root, run_name="camp_rot", profile=rt.effective.profile)
        sessions = collect_sessions_for_date(rt, eff.run, date(2026, 11, 8))
    assert sessions
    assert any(s["exchange"] == "NSE" for s in sessions)


def test_morning_weekend_exits_zero_market_closed(tmp_path: Path) -> None:
    """Real calendar path on Sunday exits 0 with 'market closed today' and no alerts."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    out: list[str] = []
    alerts: list[tuple[str, str, str]] = []
    accum_calls: list[str] = []

    def _accum(g: str) -> bool:
        accum_calls.append(g)
        return True

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 20, 8, 30, tzinfo=IST).astimezone(UTC),
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            accumulate_fn=_accum,
            run_fn=lambda _r: 0,
            echo_fn=out.append,
        )
    assert res.status == "market_closed"
    assert res.exit_code == 0
    assert any("market closed today" in line for line in out)
    assert alerts == []
    assert accum_calls == []


def test_morning_holiday_exits_zero_market_closed(tmp_path: Path) -> None:
    """Real calendar path on holiday (2026-12-25) exits 0 with 'market closed today'."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    out: list[str] = []
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 25, 8, 30, tzinfo=IST).astimezone(UTC),
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda _r: 0,
            echo_fn=out.append,
        )
    assert res.status == "market_closed"
    assert res.exit_code == 0
    assert any("market closed today" in line for line in out)
    assert alerts == []


def test_morning_open_day_accumulates_before_resolving_five_symbols(tmp_path: Path) -> None:
    """Open Monday with stale bars accumulates 1d first, then resolves 5 symbols, then starts."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    order: list[str] = []
    ran: list[str] = []
    five_syms = [
        "NSE:EQ:RELIANCE",
        "NSE:EQ:TCS",
        "NSE:EQ:INFY",
        "NSE:EQ:HDFCBANK",
        "NSE:EQ:LT",
    ]
    bars_fresh = {"ok": False}

    def _accum(group: str) -> bool:
        order.append(f"accumulate:{group}")
        bars_fresh["ok"] = True
        return True

    def _resolve() -> list[str]:
        order.append("resolve")
        return list(five_syms) if bars_fresh["ok"] else []

    def _run_rec(r: str) -> int:
        order.append("run")
        ran.append(r)
        return 0

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=_accum,
            resolve_universe_fn=_resolve,
            actions_refresh_fn=lambda _h: True,
            run_fn=_run_rec,
            echo_fn=lambda _m: None,
        )
    assert res.status == "started"
    assert res.exit_code == 0
    assert order == ["accumulate:nifty50", "resolve", "run"]
    assert ran == ["camp_rot"]


def test_morning_open_day_empty_universe_alerts_journals_exits_one(tmp_path: Path) -> None:
    """Open day where screen still returns 0: 1 alert, journal event, exit 1, not market closed."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    alerts: list[tuple[str, str, str]] = []
    out: list[str] = []
    ran: list[str] = []
    jdb = root / "data" / "state" / "journal.db"

    def _run_rec(r: str) -> int:
        ran.append(r)
        return 0

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            calendar_fn=_open_mon,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            resolve_universe_fn=lambda: [],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            journal_db=jdb,
            run_fn=_run_rec,
            echo_fn=out.append,
        )
        cnt, corrupt = read_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 21))

    assert res.status == "universe_empty"
    assert res.exit_code == 1
    assert ran == []
    assert cnt == 1
    assert not corrupt
    assert not any("market closed today" in line.lower() for line in out)
    assert len(alerts) == 1
    assert "universe empty: screen returned no symbols or bars are stale" in alerts[0][1]
    assert alerts[0][2] == "CRITICAL"

    with JournalReader(jdb) as reader:
        evs = [e for e in reader.events() if e.get("kind") == "universe.frozen"]
    assert len(evs) == 1
    payload = evs[0]["payload_json"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["phase"] == "runner_morning"
    assert payload["status"] == "universe_empty"
    assert payload["count"] == 0


def test_morning_empty_universe_event_ignored_by_prior_run_inspection(tmp_path: Path) -> None:
    """Journal maint tag on empty-universe event does not block subsequent restart attempts."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    jdb = root / "data" / "state" / "journal.db"

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            calendar_fn=_open_mon,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            resolve_universe_fn=lambda: [],
            notify_fn=lambda _t, _m, _s: None,
            journal_db=jdb,
            run_fn=lambda _r: 0,
            echo_fn=lambda _m: None,
        )
    assert res.exit_code == 1
    state, summary = inspect_prior_runs_today(
        jdb, date(2026, 12, 21), _open_mon(date(2026, 12, 21)), root / "results"
    )
    assert state == "none"
    assert summary is None


def test_morning_empty_universe_triggers_crash_loop_guard(tmp_path: Path) -> None:
    """Repeated empty-universe exits increment restart counter until crash-loop guard stops."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        max_r = int(rt.params.get("runner.max_restarts_per_day"))
        for i in range(max_r):
            r = run_morning(
                rt,
                run_name="camp_rot",
                now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
                calendar_fn=_open_mon,
                readiness_fn=lambda: (True, "ready"),
                prepare_fn=lambda: None,
                accumulate_fn=lambda _g: True,
                resolve_universe_fn=lambda: [],
                notify_fn=lambda t, m, s: alerts.append((t, m, s)),
                run_fn=lambda _r: 0,
                echo_fn=lambda _m: None,
            )
            assert r.status == "universe_empty"
            assert r.exit_code == 1
            assert r.restarts_used == i + 1

        guard_res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            calendar_fn=_open_mon,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            resolve_universe_fn=lambda: [],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda _r: 0,
            echo_fn=lambda _m: None,
        )
    assert guard_res.status == "restart_limit"
    assert guard_res.exit_code == 0
    assert alerts[-1][0] == "Runner crash-loop guard"


def test_morning_resolve_universe_exception_treated_as_empty_exit_one(tmp_path: Path) -> None:
    """Exception from universe resolver alerts, journals, and exits 1 cleanly."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            calendar_fn=_open_mon,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=lambda _g: True,
            resolve_universe_fn=lambda: (_ for _ in ()).throw(RuntimeError("screen gap")),
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda _r: 0,
            echo_fn=lambda _m: None,
        )
    assert res.status == "universe_empty"
    assert res.exit_code == 1
    assert len(alerts) == 1
    assert "universe empty: screen returned no symbols or bars are stale" in alerts[0][1]
    assert "screen gap" in alerts[0][1]


def test_morning_accumulate_exception_retries_and_does_not_abort(tmp_path: Path) -> None:
    """An exception in accumulate_fn does not abort; it retries and starts once resolved."""
    root = _build_campaign_project(tmp_path, with_campaign=True)
    now_t = [datetime(2026, 12, 21, 8, 45, tzinfo=IST).astimezone(UTC)]
    attempts = [0]

    def _accum(_g: str) -> bool:
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("transient 502")
        return True

    def _sleep(sec: float) -> None:
        now_t[0] += timedelta(seconds=sec)

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_t[0],
            sleep_fn=_sleep,
            calendar_fn=_open_mon,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=_accum,
            resolve_universe_fn=lambda: ["NSE:EQ:RELIANCE"],
            actions_refresh_fn=lambda _h: True,
            run_fn=lambda _r: 0,
            echo_fn=lambda _m: None,
        )
    assert res.status == "started"
    assert res.exit_code == 0
    assert attempts[0] == 2


def test_morning_non_campaign_demo_shadow_unchanged(tmp_project: Path) -> None:
    """Non-campaign, non-screen run (demo_shadow) skips accumulate and universe check."""
    accum_calls: list[str] = []
    resolve_calls: list[int] = []
    ran: list[str] = []

    def _accum(g: str) -> bool:
        accum_calls.append(g)
        return True

    def _resolve() -> list[str]:
        resolve_calls.append(1)
        return ["NSE:EQ:X"]

    def _run_rec(r: str) -> int:
        ran.append(r)
        return 0

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            accumulate_fn=_accum,
            resolve_universe_fn=_resolve,
            run_fn=_run_rec,
            echo_fn=lambda _m: None,
        )
    assert res.status == "started"
    assert res.exit_code == 0
    assert ran == ["demo_shadow"]
    assert accum_calls == []
    assert resolve_calls == []


@pytest.mark.parametrize("run_name", ALL_RUN_CONFIGS)
def test_morning_dry_run_all_config_runs_show_plan_on_weekday(
    tmp_project: Path, run_name: str
) -> None:
    """Every config/runs/*.toml passes runner morning --dry-run with a plan on Monday 2026-12-21."""
    src_toml = REAL_ROOT / "config" / "runs" / f"{run_name}.toml"
    dst_toml = tmp_project / "config" / "runs" / f"{run_name}.toml"
    dst_toml.parent.mkdir(parents=True, exist_ok=True)
    dst_toml.write_text(src_toml.read_text(encoding="utf-8"), encoding="utf-8")
    out: list[str] = []
    with open_runtime(root=tmp_project, run=run_name, ensure=False) as rt:
        res = run_morning(
            rt,
            run_name=run_name,
            dry_run=True,
            now_fn=lambda: datetime(2026, 12, 21, 8, 30, tzinfo=IST).astimezone(UTC),
            readiness_fn=lambda: (True, "ready"),
            echo_fn=out.append,
        )
    assert res.status == "dry_run"
    assert res.exit_code == 0
    assert res.sessions_today
    assert any("[dry-run] Runner morning plan" in line for line in out)
    assert not any("market closed today" in line.lower() for line in out)
