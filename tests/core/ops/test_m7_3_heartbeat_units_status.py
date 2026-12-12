"""Tests for M7-3 runner heartbeat, doctor check, systemd units, and runner status."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from algodesk.api.checks import Severity
from algodesk.cli.app import app
from algodesk.journal.store import JournalReader
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.ops.runner_checks import build_runner_checks, check_runner_heartbeat
from algodesk.ops.runner_heartbeat import (
    collect_runner_status,
    format_runner_status,
    run_heartbeat,
)
from algodesk.ops.runner_morning import restarts_file_path, write_restart_count
from algodesk.ops.runtime import open_runtime
from algodesk.results.index import ResultsIndex

IST = ZoneInfo("Asia/Kolkata")
cli = CliRunner()
REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeSecrets:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self._data = dict(data or {})

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def names(self) -> list[str]:
        return sorted(self._data.keys())


def _active_sessions(d: date) -> list[dict[str, str]]:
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


def _seed_journal(db_path: Path, *, kind: str | None = "tick.stats", age_s: int = 30) -> datetime:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    settings = JournalSettings(
        flush_interval_ms=50, max_buffer_events=100, backpressure_timeout_ms=5000
    )
    with Journal(db_path, settings=settings) as j:
        j.start_run("paper", "0.1", "cfg", "reg")
        if kind is not None:
            j.append(kind, {"total_ticks": 5}, durable=True)
    with JournalReader(db_path) as r:
        evs = r.events(kind=kind) if kind else []
        if evs:
            ts = datetime.fromisoformat(str(evs[-1]["ts_utc"]))
            return ts + timedelta(seconds=age_s)
    return datetime(2026, 12, 14, 10, 0, tzinfo=IST).astimezone(UTC)


def _with_ping_secret(tmp_project: Path, url: str) -> None:
    sec_dir = tmp_project / ".algodesk"
    sec_dir.mkdir(parents=True, exist_ok=True)
    sec_dir.chmod(0o700)
    sec_file = sec_dir / "secrets.toml"
    sec_file.write_text(f'healthchecks_ping_url = "{url}"\n', encoding="utf-8")
    sec_file.chmod(0o600)


@pytest.mark.parametrize("kind", ["tick.stats", "proc.stats"])
def test_heartbeat_fresh_stats_sends_ok_ping_without_url_in_body(
    tmp_project: Path, kind: str
) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        now_utc = _seed_journal(rt.paths.data / "state" / "journal.db", kind=kind, age_s=30)
        d_ist = now_utc.astimezone(IST).date()
        # Ensure we are inside active window after grace (10:00 IST on same date)
        now_utc = datetime(d_ist.year, d_ist.month, d_ist.day, 10, 0, tzinfo=IST).astimezone(UTC)
        # Update event ts_utc? Simpler: seed at real now_utc and set session around now_utc
        s_start = now_utc - timedelta(minutes=20)
        s_end = now_utc + timedelta(hours=2)
        sess = [{"start_utc": s_start.isoformat(), "end_utc": s_end.isoformat()}]

        # Re-read actual event ts_utc for exact age=30s
        with JournalReader(rt.paths.data / "state" / "journal.db") as r:
            ev_ts = datetime.fromisoformat(str(r.events(kind=kind)[-1]["ts_utc"]))
        now_check = ev_ts + timedelta(seconds=30)
        sess = [
            {
                "start_utc": (now_check - timedelta(minutes=20)).isoformat(),
                "end_utc": (now_check + timedelta(hours=2)).isoformat(),
            }
        ]

        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=lambda _d: sess,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "ok"
    assert res.ok
    assert res.ping_sent
    assert len(calls) == 1
    assert calls[0][0] == ping_url
    assert "/fail" not in calls[0][0]
    assert ping_url not in calls[0][1]
    assert "11111111-2222-3333-4444-555555555555" not in calls[0][1]


def test_heartbeat_stale_stats_sends_fail_ping(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal(rt.paths.data / "state" / "journal.db", kind="tick.stats", age_s=300)
        with JournalReader(rt.paths.data / "state" / "journal.db") as r:
            ev_ts = datetime.fromisoformat(str(r.events(kind="tick.stats")[-1]["ts_utc"]))
        now_check = ev_ts + timedelta(seconds=300)
        sess = [
            {
                "start_utc": (now_check - timedelta(minutes=20)).isoformat(),
                "end_utc": (now_check + timedelta(hours=2)).isoformat(),
            }
        ]

        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=lambda _d: sess,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "fail"
    assert not res.ok
    assert len(calls) == 1
    assert calls[0][0] == f"{ping_url}/fail"
    assert "stale" in calls[0][1]


def test_heartbeat_no_run_yet_sends_fail_ping(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    now_check = datetime(2026, 12, 14, 10, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "fail"
    assert len(calls) == 1
    assert calls[0][0] == f"{ping_url}/fail"
    assert "no run" in calls[0][1]


def test_heartbeat_no_stats_for_run_sends_fail_ping(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        now_check = _seed_journal(rt.paths.data / "state" / "journal.db", kind=None)
        sess = [
            {
                "start_utc": (now_check - timedelta(minutes=20)).isoformat(),
                "end_utc": (now_check + timedelta(hours=2)).isoformat(),
            }
        ]
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=lambda _d: sess,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "fail"
    assert len(calls) == 1
    assert calls[0][0] == f"{ping_url}/fail"
    assert "no stats" in calls[0][1]


def test_heartbeat_idle_outside_session_window(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    now_check = datetime(2026, 12, 14, 20, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "idle"
    assert res.ok
    assert len(calls) == 1
    assert calls[0][0] == ping_url
    assert calls[0][1] == "idle"


def test_heartbeat_unreadable_journal_sends_journal_busy_ok(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    now_check = datetime(2026, 12, 14, 10, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        jdb = rt.paths.data / "state" / "journal.db"
        jdb.parent.mkdir(parents=True, exist_ok=True)
        jdb.write_bytes(b"not a valid sqlite database")

        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "journal_busy"
    assert res.ok
    assert len(calls) == 1
    assert calls[0][0] == ping_url
    assert calls[0][1] == "journal busy"


def test_heartbeat_reads_while_journal_writer_is_open(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        jdb = rt.paths.data / "state" / "journal.db"
        settings = JournalSettings(
            flush_interval_ms=50, max_buffer_events=100, backpressure_timeout_ms=5000
        )
        with Journal(jdb, settings=settings) as j:
            j.start_run("paper", "0.1", "cfg", "reg")
            j.append("tick.stats", {"total_ticks": 12}, durable=True)
            with JournalReader(jdb) as r:
                ev_ts = datetime.fromisoformat(str(r.events(kind="tick.stats")[-1]["ts_utc"]))
            now_check = ev_ts + timedelta(seconds=10)
            sess = [
                {
                    "start_utc": (now_check - timedelta(minutes=20)).isoformat(),
                    "end_utc": (now_check + timedelta(hours=2)).isoformat(),
                }
            ]
            res = run_heartbeat(
                rt,
                now_fn=lambda: now_check,
                calendar_fn=lambda _d: sess,
                http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
                echo_fn=lambda _s: None,
            )
            j.end_run("ok")

    assert res.status == "ok"
    assert len(calls) == 1


def test_heartbeat_missing_secret_exits_zero_and_skips_http(tmp_project: Path) -> None:
    calls: list[tuple[str, str]] = []
    out: list[str] = []
    now_check = datetime(2026, 12, 14, 10, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=out.append,
        )

    assert res.status == "missing_secret"
    assert res.exit_code == 0
    assert not res.ping_sent
    assert calls == []
    assert any("healthchecks_ping_url" in line for line in out)


def test_heartbeat_http_failure_is_ignored(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    now_check = datetime(2026, 12, 14, 20, 0, tzinfo=IST).astimezone(UTC)

    def _fail_http(_u: str, _b: str, _t: float) -> int:
        raise RuntimeError("network unreachable")

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=_fail_http,
            echo_fn=lambda _s: None,
        )

    assert res.status == "idle"
    assert res.exit_code == 0
    assert not res.ping_sent


def test_heartbeat_dry_run_makes_no_http_call(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    now_check = datetime(2026, 12, 14, 20, 0, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            dry_run=True,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "dry_run"
    assert calls == []


def test_doctor_runner_heartbeat_check_warns_when_missing_and_ok_when_set(
    tmp_project: Path,
) -> None:
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        checks = {c.id: c for c in build_runner_checks(rt)}
        assert "runner.heartbeat" in checks
        assert checks["runner.heartbeat"].severity == Severity.WARNING

        res_missing = check_runner_heartbeat(rt)
        assert not res_missing.ok
        assert res_missing.severity == Severity.WARNING

        _with_ping_secret(tmp_project, "https://hc-ping.com/11111111-2222-3333-4444-555555555555")
        res_ok = check_runner_heartbeat(rt)
        assert res_ok.ok


def test_systemd_units_and_readme_conform_to_spec() -> None:
    deploy_dir = REPO_ROOT / "deploy" / "runner"
    runner_svc = (deploy_dir / "algodesk-runner.service").read_text(encoding="utf-8")
    runner_tmr = (deploy_dir / "algodesk-runner.timer").read_text(encoding="utf-8")
    hb_svc = (deploy_dir / "algodesk-heartbeat.service").read_text(encoding="utf-8")
    hb_tmr = (deploy_dir / "algodesk-heartbeat.timer").read_text(encoding="utf-8")
    readme = (deploy_dir / "README.md").read_text(encoding="utf-8")

    # Required keys in runner service
    for key in (
        "Type=simple",
        "User=ubuntu",
        "WorkingDirectory=/home/ubuntu/algodesk-next",
        "ExecStart=/home/ubuntu/algodesk-next/scripts/runner_exec.sh runner morning",
        "Restart=on-failure",
        "RestartSec=",
        "StartLimitIntervalSec=",
        "StartLimitBurst=",
        "TimeoutStopSec=",
    ):
        assert key in runner_svc

    # Required keys in heartbeat service
    for key in (
        "Type=oneshot",
        "User=ubuntu",
        "WorkingDirectory=/home/ubuntu/algodesk-next",
        "ExecStart=/home/ubuntu/algodesk-next/scripts/runner_exec.sh runner heartbeat",
    ):
        assert key in hb_svc

    # Timers
    assert "03:00:00 UTC" in runner_tmr
    assert "Mon..Fri" in runner_tmr
    assert "08:30 IST" in runner_tmr
    assert "Persistent=true" in runner_tmr
    assert "*:0/5" in hb_tmr
    assert "Persistent=true" in hb_tmr

    # No root, no secrets, no unexpected absolute paths in unit files
    for unit_text in (runner_svc, runner_tmr, hb_svc, hb_tmr):
        assert "User=root" not in unit_text
        assert "hc-ping.com" not in unit_text
        assert "secret:" not in unit_text
        for match in re.findall(r"(?<![A-Za-z0-9_])(/[A-Za-z0-9_./-]+)", unit_text):
            assert match.startswith("/home/ubuntu/algodesk-next"), f"Unexpected path {match}"

    # README summary <= 150 words and SERVER install/rollback commands
    summary_section = readme.split("## Summary", 1)[1].split("## ", 1)[0]
    assert len(summary_section.split()) <= 150
    assert "SERVER" in readme
    assert "RestartSec=30" in readme
    assert "StartLimitIntervalSec=1800" in readme
    assert "StartLimitBurst=3" in readme
    assert "systemctl enable --now algodesk-heartbeat.timer" in readme


def test_runner_status_off_linux_and_with_linux_fakes(tmp_project: Path) -> None:
    now_utc = datetime(2026, 12, 14, 12, 0, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        # Seed a finished run in results + results_index
        r_id = "demo_shadow_paper_20261214_091500_abc123"
        r_dir = rt.paths.results / r_id
        r_dir.mkdir(parents=True, exist_ok=True)
        (r_dir / "manifest.json").write_text(json.dumps({"run_id": r_id}), encoding="utf-8")
        (r_dir / "metrics.json").write_text(
            json.dumps(
                {
                    "run_id": r_id,
                    "mode": "paper",
                    "verdict": "STOPPED",
                    "stop_reason": "terminated (SIGTERM)",
                    "trades": 0,
                }
            ),
            encoding="utf-8",
        )
        (r_dir / "SUMMARY.md").write_text("# Summary\nok\n", encoding="utf-8")
        idx = ResultsIndex(rt.paths.data / "state" / "results_index.db")
        idx.upsert_run(r_dir)

        write_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 14), 2)
        (rt.paths.data / "backup" / "2026-12-14").mkdir(parents=True, exist_ok=True)

        st_mac = collect_runner_status(rt, platform="darwin", now_fn=lambda: now_utc)
        assert all(v == "unavailable" for v in st_mac["units"].values())
        assert st_mac["last_session"]["run_id"] == r_id
        assert st_mac["last_session"]["verdict"] == "STOPPED"
        assert st_mac["last_session"]["stop_reason"] == "terminated (SIGTERM)"
        assert st_mac["restarts"]["used"] == 2
        assert st_mac["last_backup_date"] == "2026-12-14"

        seen_cmds: list[list[str]] = []

        def _fake_cmd(cmd: list[str], **kwargs: Any) -> Any:
            seen_cmds.append(cmd)
            assert kwargs.get("shell") is False
            return SimpleNamespace(returncode=0, stdout="active\n")

        meminfo = (
            "MemTotal: 973824 kB\nMemAvailable: 221184 kB\n"
            "SwapTotal: 2097152 kB\nSwapFree: 1900000 kB\n"
        )
        st_linux = collect_runner_status(
            rt,
            platform="linux",
            run_cmd=_fake_cmd,
            meminfo_text=meminfo,
            disk_usage_fn=lambda _p: SimpleNamespace(free=12 * (1024**3)),
            now_fn=lambda: now_utc,
        )
        assert all(v == "active" for v in st_linux["units"].values())
        assert len(seen_cmds) == 4
        assert st_linux["memory_available_mb"] == 216
        assert st_linux["swap_used_mb"] == (2097152 - 1900000) // 1024
        assert st_linux["disk_free_gb"] == 12.0

        rendered = format_runner_status(st_linux)
        assert "=== Runner Status ===" in rendered
        assert r_id in rendered
        assert "terminated (SIGTERM)" in rendered


def test_runner_status_cli_json_smoke(tmp_project: Path) -> None:
    res = cli.invoke(
        app,
        ["--root", str(tmp_project), "--profile", "runner", "runner", "status", "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert "units" in data
    assert "last_session" in data
    assert "restarts" in data


def test_heartbeat_open_grace_period_sends_idle(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    # 09:16 IST is within 300s open grace after 09:15 IST open
    now_check = datetime(2026, 12, 14, 9, 16, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            calendar_fn=_active_sessions,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "idle"
    assert res.ok
    assert calls == [(ping_url, "idle")]


def test_heartbeat_cli_dry_run_and_missing_secret_smoke(tmp_project: Path) -> None:
    res_missing = cli.invoke(
        app,
        ["--root", str(tmp_project), "--profile", "runner", "runner", "heartbeat"],
    )
    assert res_missing.exit_code == 0, res_missing.output

    _with_ping_secret(tmp_project, "https://hc-ping.com/11111111-2222-3333-4444-555555555555")
    res_dry = cli.invoke(
        app,
        ["--root", str(tmp_project), "--profile", "runner", "runner", "heartbeat", "--dry-run"],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "[dry-run]" in res_dry.output


def test_runner_status_shows_last_heartbeat_and_corrupt_restarts(tmp_project: Path) -> None:
    from algodesk.ops.runner_heartbeat import heartbeat_state_path, write_heartbeat_state

    now_utc = datetime(2026, 12, 14, 12, 0, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        write_heartbeat_state(
            heartbeat_state_path(rt.paths.data),
            {
                "ts_utc": now_utc.isoformat(),
                "status": "ok",
                "ok": True,
                "body": "ok run1 age=15s",
                "ping_sent": True,
                "http_status": 200,
            },
        )
        p = restarts_file_path(rt.paths.data)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{corrupt", encoding="utf-8")

        st = collect_runner_status(rt, platform="darwin", now_fn=lambda: now_utc)
        txt = format_runner_status(st)

    assert "Last heartbeat: ok at" in txt
    assert "http=200" in txt
    assert "[CORRUPT - limit reached]" in txt


def test_runner_status_cli_text_smoke(tmp_project: Path) -> None:
    res = cli.invoke(
        app,
        ["--root", str(tmp_project), "--profile", "runner", "runner", "status"],
    )
    assert res.exit_code == 0, res.output
    assert "=== Runner Status ===" in res.output
