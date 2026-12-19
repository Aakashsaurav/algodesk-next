"""Tests for M7-8: reboot resume, idempotent morning start, and Telegram restart notice."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.ops.runner_morning import (
    PriorRunSummary,
    _format_restart_notice,
    inspect_prior_runs_today,
    restarts_file_path,
    run_morning,
    write_restart_count,
)
from algodesk.ops.runtime import open_runtime

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeClock:
    def __init__(self, start_ist: datetime) -> None:
        self.now_utc = start_ist.astimezone(UTC)

    def now(self) -> datetime:
        return self.now_utc

    def sleep(self, seconds: float) -> None:
        self.now_utc += timedelta(seconds=seconds)


def _sessions_for(d: date) -> list[dict[str, str]]:
    s_start = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST).astimezone(UTC)
    s_end = datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).astimezone(UTC)
    return [
        {
            "exchange": "NSE",
            "segment": "eq",
            "name": "regular",
            "start_ist": "09:15",
            "end_ist": "15:30",
            "start_utc": s_start.isoformat(),
            "end_utc": s_end.isoformat(),
        }
    ]


def _create_journal(
    path: Path,
    runs: list[dict[str, Any]],
    events: list[dict[str, Any]] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS runs ("
            "run_id TEXT PRIMARY KEY, started_utc TEXT NOT NULL, mode TEXT NOT NULL, "
            "code_version TEXT NOT NULL, config_hash TEXT NOT NULL, registry_hash TEXT NOT NULL, "
            "status TEXT NOT NULL, ended_utc TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, ts_utc TEXT NOT NULL, "
            "mono_ns INTEGER NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL, "
            "prev_hash TEXT NOT NULL, hash TEXT NOT NULL)"
        )
        for r in runs:
            conn.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    r["run_id"],
                    r["started_utc"],
                    r.get("mode", "shadow"),
                    r.get("code_version", "0.1.0"),
                    r.get("config_hash", "cfg"),
                    r.get("registry_hash", "reg"),
                    r["status"],
                    r.get("ended_utc"),
                ),
            )
        for ev in events or []:
            conn.execute(
                "INSERT INTO events (run_id, ts_utc, mono_ns, kind, payload_json, prev_hash, hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    ev["run_id"],
                    ev["ts_utc"],
                    int(ev.get("mono_ns", 0)),
                    ev["kind"],
                    json.dumps(ev.get("payload", {})),
                    "0",
                    "1",
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def test_runner_timer_has_oncalendar_and_onbootsec() -> None:
    timer_text = (REPO_ROOT / "deploy" / "runner" / "algodesk-runner.timer").read_text(
        encoding="utf-8"
    )
    assert "OnCalendar=Mon..Fri *-*-* 03:00:00 UTC" in timer_text
    assert "OnBootSec=3min" in timer_text
    assert "Persistent=true" in timer_text
    assert "Unit=algodesk-runner.service" in timer_text


def test_runner_service_keeps_sigterm_and_restart_policy() -> None:
    svc_text = (REPO_ROOT / "deploy" / "runner" / "algodesk-runner.service").read_text(
        encoding="utf-8"
    )
    assert "KillSignal=SIGTERM" in svc_text
    assert "Restart=on-failure" in svc_text
    assert "runner morning" in svc_text


def test_morning_market_closed_exits_zero_with_prior_journal(tmp_project: Path) -> None:
    jdb = _create_journal(tmp_project / "data" / "state" / "journal.db", [])
    clock = _FakeClock(datetime(2026, 12, 19, 10, 0, tzinfo=IST))
    ran: list[str] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=lambda _d: [],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "market_closed"
    assert res.exit_code == 0
    assert ran == []


def test_morning_skips_when_session_already_completed_today(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    ended = datetime(2026, 12, 18, 15, 35, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030000",
                "started_utc": started.isoformat(),
                "status": "completed",
                "ended_utc": ended.isoformat(),
            }
        ],
        [
            {
                "run_id": "20261218_030000",
                "ts_utc": ended.isoformat(),
                "kind": "run.end",
                "payload": {"verdict": "PASS", "stop_reason": "session_end"},
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 16, 0, tzinfo=IST))
    out: list[str] = []
    ran: list[str] = []
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
            echo_fn=out.append,
        )
    assert res.status == "already_completed"
    assert res.exit_code == 0
    assert ran == []
    assert alerts == []
    assert any("session already completed today" in line for line in out)


def test_morning_skips_when_session_already_running_today(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030000",
                "started_utc": started.isoformat(),
                "status": "running",
                "ended_utc": None,
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 10, 20, tzinfo=IST))
    out: list[str] = []
    ran: list[str] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
            echo_fn=out.append,
        )
    assert res.status == "already_running"
    assert res.exit_code == 0
    assert ran == []
    assert any("session already running today" in line for line in out)


def test_morning_starts_normally_when_only_yesterday_completed(tmp_project: Path) -> None:
    y_start = datetime(2026, 12, 17, 8, 30, tzinfo=IST).astimezone(UTC)
    y_end = datetime(2026, 12, 17, 15, 35, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261217_030000",
                "started_utc": y_start.isoformat(),
                "status": "completed",
                "ended_utc": y_end.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 8, 30, tzinfo=IST))
    ran: list[str] = []
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "started"
    assert ran == ["demo_shadow"]
    assert alerts == []


def test_morning_resumes_crashed_run_before_latest_start_and_notifies(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    crashed_at = datetime(2026, 12, 18, 11, 31, 20, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030022",
                "started_utc": started.isoformat(),
                "status": "crashed",
                "ended_utc": crashed_at.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 11, 32, tzinfo=IST))
    ran: list[str] = []
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        write_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 18), 1)
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "started"
    assert res.restarts_used == 2
    assert ran == ["demo_shadow"]
    assert len(alerts) == 1
    title, text, severity = alerts[0]
    assert title == "Runner restarted"
    assert severity == "WARNING"
    assert "2/3" in text
    assert "20261218_030022" in text
    assert "11:31:20 IST" in text
    assert "crashed" in text


def test_morning_resumes_sigterm_stopped_run_and_notifies(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    stopped_at = datetime(2026, 12, 18, 10, 18, 5, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030010",
                "started_utc": started.isoformat(),
                "status": "stopped",
                "ended_utc": stopped_at.isoformat(),
            }
        ],
        [
            {
                "run_id": "20261218_030010",
                "ts_utc": stopped_at.isoformat(),
                "kind": "run.end",
                "payload": {"verdict": "STOPPED", "stop_reason": "terminated (SIGTERM)"},
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 10, 21, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "started"
    assert ran == ["demo_shadow"]
    assert len(alerts) == 1
    assert "20261218_030010" in alerts[0][1]
    assert "terminated (SIGTERM)" in alerts[0][1]


def test_morning_resumes_pass_verdict_ended_before_close(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    early_end = datetime(2026, 12, 18, 12, 0, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030001",
                "started_utc": started.isoformat(),
                "status": "completed",
                "ended_utc": early_end.isoformat(),
            }
        ],
        [
            {
                "run_id": "20261218_030001",
                "ts_utc": early_end.isoformat(),
                "kind": "run.end",
                "payload": {"verdict": "PASS"},
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 12, 5, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "started"
    assert ran == ["demo_shadow"]
    assert len(alerts) == 1


def test_morning_after_latest_start_alerts_once_and_exits_zero(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    crashed_at = datetime(2026, 12, 18, 14, 55, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030001",
                "started_utc": started.isoformat(),
                "status": "crashed",
                "ended_utc": crashed_at.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 15, 5, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "latest_start_missed"
    assert res.exit_code == 0
    assert ran == []
    assert len(alerts) == 1
    assert alerts[0][2] == "CRITICAL"


def test_morning_restart_limit_still_blocks_crashed_resume(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    crashed_at = datetime(2026, 12, 18, 10, 0, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030001",
                "started_utc": started.isoformat(),
                "status": "crashed",
                "ended_utc": crashed_at.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 10, 5, tzinfo=IST))
    ran: list[str] = []
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        write_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 18), 3)
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "restart_limit"
    assert res.exit_code == 0
    assert ran == []
    assert len(alerts) == 1


def test_morning_restart_notice_failure_never_blocks_start(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    crashed_at = datetime(2026, 12, 18, 10, 0, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030001",
                "started_utc": started.isoformat(),
                "status": "crashed",
                "ended_utc": crashed_at.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 10, 5, tzinfo=IST))
    ran: list[str] = []

    def _boom(_t: str, _x: str, _s: str) -> None:
        raise RuntimeError("telegram offline")

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=_boom,
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            journal_db=jdb,
        )
    assert res.status == "started"
    assert ran == ["demo_shadow"]


def test_morning_restart_notice_contains_no_secrets(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    crashed_at = datetime(2026, 12, 18, 10, 0, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030001",
                "started_utc": started.isoformat(),
                "status": "crashed",
                "ended_utc": crashed_at.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 10, 5, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            journal_db=jdb,
        )
    assert len(alerts) == 1
    body = alerts[0][1].lower()
    assert "secret:" not in body
    assert "token" not in body
    assert "api_key" not in body


def test_morning_dry_run_reports_prior_run_today(tmp_project: Path) -> None:
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    crashed_at = datetime(2026, 12, 18, 10, 0, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_project / "data" / "state" / "journal.db",
        [
            {
                "run_id": "20261218_030001",
                "started_utc": started.isoformat(),
                "status": "crashed",
                "ended_utc": crashed_at.isoformat(),
            }
        ],
    )
    clock = _FakeClock(datetime(2026, 12, 18, 10, 5, tzinfo=IST))
    out: list[str] = []
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            dry_run=True,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sessions_for,
            readiness_fn=lambda: (True, "ready"),
            journal_db=jdb,
            echo_fn=out.append,
        )
    assert res.status == "dry_run"
    assert any("Prior run today:  stopped_early (20261218_030001)" in line for line in out)


def test_inspect_prior_runs_missing_journal_returns_none(tmp_path: Path) -> None:
    state, summary = inspect_prior_runs_today(
        tmp_path / "missing.db", date(2026, 12, 18), _sessions_for(date(2026, 12, 18)), tmp_path
    )
    assert state == "none"
    assert summary is None


def test_inspect_prior_runs_corrupt_journal_returns_none(tmp_path: Path) -> None:
    bad = tmp_path / "journal.db"
    bad.write_bytes(b"not a sqlite database")
    state, summary = inspect_prior_runs_today(
        bad, date(2026, 12, 18), _sessions_for(date(2026, 12, 18)), tmp_path
    )
    assert state == "none"
    assert summary is None


def test_inspect_prior_runs_reads_metrics_json_fallback(tmp_path: Path) -> None:
    d = date(2026, 12, 18)
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    ended = datetime(2026, 12, 18, 15, 35, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_path / "journal.db",
        [
            {
                "run_id": "r_metrics",
                "started_utc": started.isoformat(),
                "status": "completed",
                "ended_utc": ended.isoformat(),
            }
        ],
    )
    rdir = tmp_path / "results" / "r_metrics"
    rdir.mkdir(parents=True)
    (rdir / "metrics.json").write_text(
        json.dumps({"verdict": "STOPPED", "stop_reason": "terminated (SIGTERM)"}),
        encoding="utf-8",
    )
    state, summary = inspect_prior_runs_today(jdb, d, _sessions_for(d), tmp_path / "results")
    assert state == "stopped_early"
    assert summary is not None
    assert summary.verdict == "STOPPED"
    assert summary.stop_reason == "terminated (SIGTERM)"


def test_inspect_prior_runs_failed_status_is_stopped_early(tmp_path: Path) -> None:
    d = date(2026, 12, 18)
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    ended = datetime(2026, 12, 18, 15, 35, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_path / "journal.db",
        [
            {
                "run_id": "r_fail",
                "started_utc": started.isoformat(),
                "status": "failed",
                "ended_utc": ended.isoformat(),
            }
        ],
    )
    state, summary = inspect_prior_runs_today(jdb, d, _sessions_for(d), tmp_path)
    assert state == "stopped_early"
    assert summary is not None and summary.status == "failed"


def test_inspect_prior_runs_completed_after_close_is_completed(tmp_path: Path) -> None:
    d = date(2026, 12, 18)
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    ended = datetime(2026, 12, 18, 15, 30, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_path / "journal.db",
        [
            {
                "run_id": "r_ok",
                "started_utc": started.isoformat(),
                "status": "completed",
                "ended_utc": ended.isoformat(),
            }
        ],
        [
            {
                "run_id": "r_ok",
                "ts_utc": ended.isoformat(),
                "kind": "run.end",
                "payload": {"verdict": "PASS"},
            }
        ],
    )
    state, summary = inspect_prior_runs_today(jdb, d, _sessions_for(d), tmp_path)
    assert state == "completed"
    assert summary is not None and summary.run_id == "r_ok"


def test_inspect_prior_runs_uses_latest_run_of_today(tmp_path: Path) -> None:
    d = date(2026, 12, 18)
    t1 = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    t1_end = datetime(2026, 12, 18, 10, 0, tzinfo=IST).astimezone(UTC)
    t2 = datetime(2026, 12, 18, 10, 3, tzinfo=IST).astimezone(UTC)
    t2_end = datetime(2026, 12, 18, 15, 35, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_path / "journal.db",
        [
            {
                "run_id": "r1_crash",
                "started_utc": t1.isoformat(),
                "status": "crashed",
                "ended_utc": t1_end.isoformat(),
            },
            {
                "run_id": "r2_ok",
                "started_utc": t2.isoformat(),
                "status": "completed",
                "ended_utc": t2_end.isoformat(),
            },
        ],
    )
    state, summary = inspect_prior_runs_today(jdb, d, _sessions_for(d), tmp_path)
    assert state == "completed"
    assert summary is not None and summary.run_id == "r2_ok"


@pytest.mark.parametrize("reason", ["reboot", "SIGKILL"])
def test_inspect_prior_runs_reboot_and_sigkill_reasons(tmp_path: Path, reason: str) -> None:
    d = date(2026, 12, 18)
    started = datetime(2026, 12, 18, 8, 30, tzinfo=IST).astimezone(UTC)
    ended = datetime(2026, 12, 18, 15, 35, tzinfo=IST).astimezone(UTC)
    jdb = _create_journal(
        tmp_path / "journal.db",
        [
            {
                "run_id": f"r_{reason}",
                "started_utc": started.isoformat(),
                "status": "completed",
                "ended_utc": ended.isoformat(),
            }
        ],
        [
            {
                "run_id": f"r_{reason}",
                "ts_utc": ended.isoformat(),
                "kind": "run.end",
                "payload": {"verdict": "PASS", "stop_reason": reason},
            }
        ],
    )
    state, _ = inspect_prior_runs_today(jdb, d, _sessions_for(d), tmp_path)
    assert state == "stopped_early"


def test_format_restart_notice_handles_missing_end_time() -> None:
    summary = PriorRunSummary(
        run_id="20261218_030000",
        status="crashed",
        verdict=None,
        stop_reason=None,
        ended_utc=None,
    )
    text = _format_restart_notice("demo_shadow", summary, 2, 3)
    assert "unknown" in text
    assert "20261218_030000" in text
    assert "2/3" in text
    assert "crashed" in text
