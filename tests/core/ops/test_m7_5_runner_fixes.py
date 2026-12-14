"""Tests for M7-5 runner fixes: heartbeat, status, SSH BatchMode, and backup timer."""

from __future__ import annotations

import configparser
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from algodesk.journal.writer import Journal, JournalSettings
from algodesk.ops.runner_heartbeat import (
    collect_runner_status,
    format_runner_status,
    run_heartbeat,
)
from algodesk.ops.runner_sync import (
    CommandResult,
    preflight_runner_pull,
    pull_from_runner,
)
from algodesk.ops.runtime import open_runtime
from algodesk.registry.conformance import ConformanceStore

IST = ZoneInfo("Asia/Kolkata")


def _with_ping_secret(root: Path, ping_url: str) -> None:
    sec_dir = root / ".algodesk"
    sec_dir.mkdir(parents=True, exist_ok=True)
    sec_file = sec_dir / "secrets.toml"
    sec_file.write_text(
        f'healthchecks_ping_url = "{ping_url}"\n',
        encoding="utf-8",
    )
    os.chmod(sec_file, 0o600)


def _seed_journal_run(
    journal_db: Path,
    *,
    run_id: str,
    started_utc: datetime,
    stats_ts_utc: datetime | None = None,
    ended_verdict: str | None = None,
    status: str = "running",
) -> None:
    journal_db.parent.mkdir(parents=True, exist_ok=True)
    settings = JournalSettings(
        flush_interval_ms=50, max_buffer_events=100, backpressure_timeout_ms=5000
    )
    with Journal(journal_db, settings=settings):
        pass
    with sqlite3.connect(journal_db) as conn:
        end_ts = ((stats_ts_utc or started_utc) + timedelta(minutes=1)).isoformat()
        final_status = (
            ("failed" if ended_verdict.upper().startswith("FAIL") else "completed")
            if ended_verdict is not None
            else status
        )
        conn.execute(
            "INSERT INTO runs (run_id, started_utc, mode, code_version, config_hash, "
            "registry_hash, status, ended_utc) "
            "VALUES (?, ?, 'paper', '0.1.0', 'cfg', 'reg', ?, ?)",
            (
                run_id,
                started_utc.isoformat(),
                final_status,
                end_ts if final_status != "running" else None,
            ),
        )
        seq = 1
        if stats_ts_utc is not None:
            conn.execute(
                "INSERT INTO events "
                "(seq, run_id, ts_utc, mono_ns, kind, payload_json, prev_hash, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    seq,
                    run_id,
                    stats_ts_utc.isoformat(),
                    1000,
                    "tick.stats",
                    json.dumps({"ticks": 100}),
                    "0" * 64,
                    "a" * 64,
                ),
            )
            seq += 1
        if ended_verdict is not None:
            is_fail = ended_verdict.upper().startswith("FAIL")
            payload = {
                "run_id": run_id,
                "verdict": ended_verdict,
                "is_fail": is_fail,
                "stop_reason": "end of session" if not is_fail else "error",
            }
            conn.execute(
                "INSERT INTO events "
                "(seq, run_id, ts_utc, mono_ns, kind, payload_json, prev_hash, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, run_id, end_ts, 2000, "run.end", json.dumps(payload), "a" * 64, "b" * 64),
            )
        conn.commit()


# ---------------------------------------------------------------------------
# CP1: Heartbeat session window & run.end handling
# ---------------------------------------------------------------------------


def test_heartbeat_ended_at_1534_checked_at_1540_sends_ok_idle(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    end_stats_utc = datetime(2026, 12, 14, 15, 33, tzinfo=IST).astimezone(UTC)
    now_check = datetime(2026, 12, 14, 15, 40, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_abc123",
            started_utc=start_utc,
            stats_ts_utc=end_stats_utc,
            ended_verdict="PASS",
        )
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "idle"
    assert res.ok is True
    assert res.body == "idle (session ended)"
    assert len(calls) == 1
    assert calls[0] == (ping_url, "idle (session ended)")


def test_heartbeat_running_with_stale_stats_sends_fail(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    stats_utc = datetime(2026, 12, 14, 11, 0, tzinfo=IST).astimezone(UTC)
    now_check = datetime(2026, 12, 14, 11, 10, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_abc123",
            started_utc=start_utc,
            stats_ts_utc=stats_utc,
            ended_verdict=None,
        )
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "fail"
    assert res.ok is False
    assert calls[0][0] == f"{ping_url}/fail"
    assert "stale stats" in calls[0][1]


def test_heartbeat_ended_abnormally_verdict_fail_sends_ok_ended_fail(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    stats_utc = datetime(2026, 12, 14, 14, 0, tzinfo=IST).astimezone(UTC)
    now_check = datetime(2026, 12, 14, 14, 10, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_abc123",
            started_utc=start_utc,
            stats_ts_utc=stats_utc,
            ended_verdict="FAIL",
        )
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "ok"
    assert res.ok is True
    assert res.body == "ended: FAIL"
    assert calls[0] == (ping_url, "ended: FAIL")


def test_heartbeat_crashed_no_run_end_and_stale_stats_sends_fail(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    stats_utc = datetime(2026, 12, 14, 15, 25, tzinfo=IST).astimezone(UTC)
    # Within stop_time (15:35) + grace (300s) = 15:40, with no run.end
    now_check = datetime(2026, 12, 14, 15, 38, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_abc123",
            started_utc=start_utc,
            stats_ts_utc=stats_utc,
            ended_verdict=None,
        )
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "fail"
    assert res.ok is False
    assert calls[0][0] == f"{ping_url}/fail"


def test_heartbeat_after_stop_time_plus_grace_with_mcx_universe_is_idle(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    # 15:45 IST is past demo_shadow stop_time (15:35) + 5m grace even though MCX is open
    now_check = datetime(2026, 12, 14, 15, 45, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "idle"
    assert res.ok is True
    assert calls[0] == (ping_url, "idle")


def test_heartbeat_final_status_without_run_end_event_is_idle_ended(tmp_project: Path) -> None:
    ping_url = "https://hc-ping.com/11111111-2222-3333-4444-555555555555"
    _with_ping_secret(tmp_project, ping_url)
    calls: list[tuple[str, str]] = []
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    now_check = datetime(2026, 12, 14, 15, 40, tzinfo=IST).astimezone(UTC)

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_abc123",
            started_utc=start_utc,
            stats_ts_utc=None,
            ended_verdict=None,
            status="completed",
        )
        res = run_heartbeat(
            rt,
            now_fn=lambda: now_check,
            http_post_fn=lambda u, b, _t: (calls.append((u, b)), 200)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "idle"
    assert res.body == "idle (session ended)"


# ---------------------------------------------------------------------------
# CP2: runner status conformance, active session, and unit hygiene
# ---------------------------------------------------------------------------


def test_runner_status_conformance_current_for_run_plugins_only(tmp_project: Path) -> None:
    from algodesk.config.snapshot import build_effective
    from algodesk.registry import get_run_config_plugins

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        eff = build_effective(tmp_project, run_name="demo_shadow", profile="runner")
        assert eff.run is not None
        store = ConformanceStore(rt.paths.data / "state")
        for k, n in get_run_config_plugins(eff.run):
            info = rt.plugins.info(k, n)
            store.record_pass(k, n, "test", info.code_hash)

        st = collect_runner_status(rt, platform="darwin")
        txt = format_runner_status(st)

    assert st["conformance"]["current"] is True
    assert st["conformance"]["stale_count"] == 0
    assert "conformance: current" in txt


def test_runner_status_conformance_stale_when_run_plugin_missing(tmp_project: Path) -> None:
    from algodesk.config.snapshot import build_effective
    from algodesk.registry import get_run_config_plugins

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        eff = build_effective(tmp_project, run_name="demo_shadow", profile="runner")
        assert eff.run is not None
        store = rt.plugins._store
        store.forget()
        req = get_run_config_plugins(eff.run)
        for k, n in req[:-1]:
            info = rt.plugins.info(k, n)
            store.record_pass(k, n, "test", info.code_hash)

        st = collect_runner_status(rt, platform="darwin")
        txt = format_runner_status(st)

    assert st["conformance"]["current"] is False
    assert st["conformance"]["stale_count"] == 1
    assert "conformance: stale (1 plugins)" in txt


def test_runner_status_shows_running_session_with_start_time(tmp_project: Path) -> None:
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_live1",
            started_utc=start_utc,
            stats_ts_utc=start_utc + timedelta(minutes=1),
            ended_verdict=None,
        )
        st = collect_runner_status(rt, platform="darwin")
        txt = format_runner_status(st)

    assert st["running_session"] is not None
    assert st["running_session"]["run_id"] == "demo_shadow_paper_20261214_031900_live1"
    assert "Running session: demo_shadow_paper_20261214_031900_live1 (started " in txt


def test_runner_status_hides_running_session_after_run_end(tmp_project: Path) -> None:
    start_utc = datetime(2026, 12, 14, 8, 49, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        _seed_journal_run(
            rt.paths.data / "state" / "journal.db",
            run_id="demo_shadow_paper_20261214_031900_done1",
            started_utc=start_utc,
            stats_ts_utc=start_utc + timedelta(minutes=1),
            ended_verdict="PASS",
        )
        st = collect_runner_status(rt, platform="darwin")
        txt = format_runner_status(st)

    assert st["running_session"] is None
    assert "Running session:" not in txt


def test_runner_status_unit_diff_warns_with_sudo_reload(tmp_project: Path, tmp_path: Path) -> None:
    repo_dir = tmp_project / "deploy" / "runner"
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "algodesk-runner.service").write_text("[Unit]\nDescription=new\n", encoding="utf-8")
    sys_dir = tmp_path / "systemd_system"
    sys_dir.mkdir()
    (sys_dir / "algodesk-runner.service").write_text("[Unit]\nDescription=old\n", encoding="utf-8")

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        st = collect_runner_status(
            rt,
            platform="linux",
            run_cmd=lambda *a, **kw: CommandResult(0, "active", ""),
            meminfo_text="MemAvailable: 500000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
            systemd_dir=sys_dir,
        )
        txt = format_runner_status(st)

    assert "algodesk-runner.service" in st["unit_diffs"]
    assert "unit differs from repo: algodesk-runner.service" in txt
    assert "sudo cp" in txt
    assert "sudo systemctl daemon-reload" in txt


def test_runner_status_unit_matching_has_no_diff_warning(tmp_project: Path, tmp_path: Path) -> None:
    repo_dir = tmp_project / "deploy" / "runner"
    repo_dir.mkdir(parents=True, exist_ok=True)
    repo_text = "[Unit]\nDescription=same\n"
    (repo_dir / "algodesk-runner.service").write_text(repo_text, encoding="utf-8")
    sys_dir = tmp_path / "systemd_system"
    sys_dir.mkdir()
    (sys_dir / "algodesk-runner.service").write_text(repo_text, encoding="utf-8")

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        st = collect_runner_status(
            rt,
            platform="linux",
            run_cmd=lambda *a, **kw: CommandResult(0, "active", ""),
            meminfo_text="MemAvailable: 500000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
            systemd_dir=sys_dir,
        )
        txt = format_runner_status(st)

    assert st["unit_diffs"] == []
    assert "unit differs from repo:" not in txt


# ---------------------------------------------------------------------------
# CP3: SSH BatchMode, preflight "ssh key usable", and backup timer/age
# ---------------------------------------------------------------------------


def test_preflight_first_row_ssh_key_usable_and_batchmode_set() -> None:
    calls: list[list[str]] = []

    def _cmd(cmd: list[str], _stdin: bytes | None = None) -> CommandResult:
        calls.append(list(cmd))
        remote = cmd[-1]
        if "--selftest" in remote:
            return CommandResult(0, "ok uv 0.13.1", "")
        if remote == "command -v rsync":
            return CommandResult(0, "/usr/bin/rsync", "")
        if "runner manifest" in remote:
            return CommandResult(0, '{"files": []}', "")
        return CommandResult(0, "", "")

    summary = preflight_runner_pull(command_runner=_cmd)  # type: ignore[arg-type]
    assert summary.all_ok is True
    assert summary.checks[0].name == "ssh key usable"
    assert all(c[:3] == ["ssh", "-o", "BatchMode=yes"] for c in calls)


def test_preflight_permission_denied_publickey_returns_ssh_add_fix() -> None:
    def _cmd(cmd: list[str], _stdin: bytes | None = None) -> CommandResult:
        assert cmd[:3] == ["ssh", "-o", "BatchMode=yes"]
        return CommandResult(255, "", "Permission denied (publickey).")

    summary = preflight_runner_pull(command_runner=_cmd)  # type: ignore[arg-type]
    assert summary.all_ok is False
    assert len(summary.checks) == 1
    assert summary.checks[0].name == "ssh key usable"
    assert summary.checks[0].ok is False
    assert (
        summary.checks[0].fix
        == "MAC: ssh-add --apple-use-keychain ~/.ssh/algodesk_runner (enter the passphrase once)"
    )


def test_pull_uses_batchmode_for_ssh_and_rsync(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def _cmd(cmd: list[str], _stdin: bytes | None = None) -> CommandResult:
        calls.append(list(cmd))
        if cmd[0] == "rsync":
            return CommandResult(0, "", "")
        remote = cmd[-1]
        if "--selftest" in remote:
            return CommandResult(0, "ok", "")
        if remote == "command -v rsync":
            return CommandResult(0, "/usr/bin/rsync", "")
        if "runner manifest" in remote:
            return CommandResult(0, '{"files": []}', "")
        return CommandResult(0, "", "")

    pull_from_runner(tmp_path, command_runner=_cmd)  # type: ignore[arg-type]
    ssh_calls = [c for c in calls if c[0] == "ssh"]
    assert ssh_calls and all(c[1:3] == ["-o", "BatchMode=yes"] for c in ssh_calls)


def test_backup_systemd_units_parse_and_readme_uses_sudo() -> None:
    root = Path(__file__).resolve().parents[3]
    svc_path = root / "deploy" / "runner" / "algodesk-backup.service"
    tmr_path = root / "deploy" / "runner" / "algodesk-backup.timer"
    readme_path = root / "deploy" / "runner" / "README.md"

    assert svc_path.is_file()
    assert tmr_path.is_file()

    svc_cfg = configparser.ConfigParser()
    svc_cfg.read(svc_path, encoding="utf-8")
    assert svc_cfg["Service"]["Type"] == "oneshot"
    assert svc_cfg["Service"]["User"] == "ubuntu"
    assert "scripts/runner_exec.sh runner backup-db" in svc_cfg["Service"]["ExecStart"]

    tmr_cfg = configparser.ConfigParser()
    tmr_cfg.read(tmr_path, encoding="utf-8")
    assert tmr_cfg["Timer"]["OnCalendar"] == "*-*-* 11:00:00 UTC"
    assert tmr_cfg["Timer"]["Persistent"] == "true"
    assert tmr_cfg["Timer"]["Unit"] == "algodesk-backup.service"

    readme_txt = readme_path.read_text(encoding="utf-8")
    assert "sudo cp" in readme_txt
    assert "sudo systemctl daemon-reload" in readme_txt
    assert "sudo systemctl enable" in readme_txt
    assert "algodesk-backup.timer" in readme_txt


def test_runner_status_backup_fresh_has_age_no_warning(tmp_project: Path) -> None:
    now_check = datetime(2026, 12, 14, 18, 30, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        bdir = rt.paths.data / "backup" / "2026-12-14"
        bdir.mkdir(parents=True, exist_ok=True)
        bfile = bdir / "journal.db"
        bfile.write_bytes(b"ok")
        two_h_ago = (now_check - timedelta(hours=2)).timestamp()
        os.utime(bfile, (two_h_ago, two_h_ago))

        st = collect_runner_status(rt, platform="darwin", now_fn=lambda: now_check)
        txt = format_runner_status(st)

    assert st["last_backup_date"] == "2026-12-14"
    assert st["last_backup_age_hours"] == pytest.approx(2.0, abs=0.1)
    assert st["backup_stale"] is False
    assert "Last backup: 2026-12-14 (2.0h ago)" in txt
    assert "[WARN:" not in txt


def test_runner_status_backup_stale_warns_above_max_age(tmp_project: Path) -> None:
    now_check = datetime(2026, 12, 14, 18, 30, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        bdir = rt.paths.data / "backup" / "2026-12-12"
        bdir.mkdir(parents=True, exist_ok=True)
        bfile = bdir / "journal.db"
        bfile.write_bytes(b"old")
        forty_h_ago = (now_check - timedelta(hours=40)).timestamp()
        os.utime(bfile, (forty_h_ago, forty_h_ago))

        st = collect_runner_status(rt, platform="darwin", now_fn=lambda: now_check)
        txt = format_runner_status(st)

    assert st["backup_stale"] is True
    assert "[WARN: older than 36h]" in txt


def test_runner_status_no_backup_warns(tmp_project: Path) -> None:
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        st = collect_runner_status(rt, platform="darwin")
        txt = format_runner_status(st)

    assert st["last_backup_date"] == "none"
    assert st["backup_stale"] is True
    assert "Last backup: none [WARN: no backup found]" in txt
