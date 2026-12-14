"""Tests for M7-4 runner manifest, backup-db, pull, and merge."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from algodesk.api.errors import DataError
from algodesk.api.kinds import Mode
from algodesk.api.market import InstrumentId, Tick
from algodesk.cli.app import app
from algodesk.data.manifest import DataManifest
from algodesk.data.recorder import Recorder
from algodesk.data.replay import ReplayFeed
from algodesk.data.tick_merge import merge_tick_partition
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.journal.store import verify_journal
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.ops.runner_sync import (
    CommandResult,
    backup_runner_dbs,
    build_runner_manifest,
    compute_sha256,
    is_allowed_manifest_relpath,
    merge_runner_inbox,
    pull_from_runner,
    validate_safe_project_path,
)
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs
from algodesk.results.index import ResultsIndex

runner = CliRunner()


def _seed_finished_run(root: Path, run_id: str, extra: str = "ok") -> Path:
    rdir = root / "results" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    (rdir / "metrics.json").write_text(
        json.dumps({"run_id": run_id, "mode": "paper", "verdict": "PASS", "trades": 1}),
        encoding="utf-8",
    )
    (rdir / "SUMMARY.md").write_text(f"# Summary\n{extra}\n", encoding="utf-8")
    return rdir


def _record_ticks(
    data_dir: Path,
    inst: InstrumentId,
    session_id: str,
    date_str: str,
    base_price: Decimal,
    count: int = 3,
    compact: bool = True,
) -> list[str]:
    man = DataManifest(data_dir / "state" / "data_manifest.db")
    try:
        rec = Recorder(data_dir, manifest=man, session_id=session_id)
        t0 = datetime.fromisoformat(f"{date_str}T04:00:00+00:00")
        for i in range(1, count + 1):
            ts = t0 + timedelta(seconds=i)
            rec.on_market_event(
                Tick(
                    instrument=inst,
                    exch_ts=ts,
                    recv_ts=ts + timedelta(milliseconds=15),
                    ltp=base_price + Decimal(i),
                    ltq=1,
                    volume=100 * i,
                ),
                seq=i,
            )
        rec.close()
        return rec.compact(date_str) if compact else []
    finally:
        man.close()


def _fake_ssh_rsync(
    server_root: Path,
    *,
    corrupt_once: set[str] | None = None,
    corrupt_always: set[str] | None = None,
    fail_ssh: bool = False,
    fail_rsync: bool = False,
    tamper_manifest: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[list[str]]]:
    calls: list[list[str]] = []
    corrupt_once = corrupt_once or set()
    corrupt_always = corrupt_always or set()

    def _run(cmd: list[str], stdin_bytes: bytes | None = None) -> CommandResult:
        calls.append(list(cmd))
        if cmd[0] == "ssh":
            if fail_ssh:
                return CommandResult(127, "", "uv: command not found")
            if tamper_manifest is not None:
                return CommandResult(0, json.dumps({"files": tamper_manifest}), "")
            since_val = None
            if "--since" in cmd[-1]:
                since_str = cmd[-1].split("--since", 1)[1].strip().split()[0]
                since_val = date.fromisoformat(since_str)
            mf = build_runner_manifest(server_root, since=since_val)
            return CommandResult(0, json.dumps(mf), "")
        if cmd[0] == "rsync":
            if fail_rsync:
                return CommandResult(23, "", "rsync: connection unexpectedly closed")
            dst_dir = Path(cmd[-1])
            rel_lines = (stdin_bytes or b"").decode("utf-8").splitlines()
            for rel in rel_lines:
                if not rel:
                    continue
                src_file = server_root / rel
                dst_file = dst_dir / rel
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                if rel in corrupt_always:
                    dst_file.write_bytes(b"corrupted-forever")
                elif rel in corrupt_once:
                    corrupt_once.remove(rel)
                    dst_file.write_bytes(b"corrupted-once")
                else:
                    shutil.copy2(src_file, dst_file)
            return CommandResult(0, "", "")
        return CommandResult(1, "", f"unexpected command: {cmd}")

    return _run, calls


# --- Manifest & Security Tests ---


def test_allowlist_fixed_prefixes() -> None:
    assert is_allowed_manifest_relpath("results/run_1/metrics.json")
    assert is_allowed_manifest_relpath("data/ticks/exchange=NSE/day.parquet")
    assert is_allowed_manifest_relpath("data/backup/2026-12-11/journal.db")
    assert not is_allowed_manifest_relpath("data/state/killswitch.json")
    assert not is_allowed_manifest_relpath(".algodesk/secrets.toml")
    assert not is_allowed_manifest_relpath("config/runs/demo.toml")
    assert not is_allowed_manifest_relpath("../outside.txt")


def test_manifest_includes_only_allowlist_and_excludes_sensitive_files(tmp_project: Path) -> None:
    _seed_finished_run(tmp_project, "demo_paper_20261211_100000_abc")
    unfinished = tmp_project / "results" / "unfinished_run"
    unfinished.mkdir(parents=True)
    (unfinished / "partial.txt").write_text("wip", encoding="utf-8")

    _record_ticks(
        tmp_project / "data", InstrumentId("NSE:EQ:RELIANCE"), "s1", "2026-12-11", Decimal("2500")
    )
    (tmp_project / "data" / "state" / "killswitch.json").write_text("{}", encoding="utf-8")
    (tmp_project / "data" / "state" / "risk_state.json").write_text("{}", encoding="utf-8")
    (tmp_project / ".algodesk").mkdir(exist_ok=True)
    (tmp_project / ".algodesk" / "secrets.toml").write_text("secret = 'x'", encoding="utf-8")

    mf = build_runner_manifest(tmp_project)
    paths = [e["path"] for e in mf["files"]]
    assert any(p.startswith("results/demo_paper_20261211_100000_abc/") for p in paths)
    assert any(p.startswith("data/ticks/") for p in paths)
    assert not any("unfinished_run" in p for p in paths)
    assert not any("killswitch" in p or "risk_state" in p or "secrets" in p for p in paths)
    for e in mf["files"]:
        assert e["bytes"] >= 0
        assert len(e["sha256"]) == 64
        assert e["mtime"]


def test_manifest_since_filters_old_files(tmp_project: Path) -> None:
    rdir = _seed_finished_run(tmp_project, "old_run_20261201_100000_aaa")
    old_ts = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).timestamp()
    for p in rdir.iterdir():
        os.utime(p, (old_ts, old_ts))
    _seed_finished_run(tmp_project, "new_run_20261211_100000_bbb")

    mf = build_runner_manifest(tmp_project, since=date(2026, 12, 10))
    paths = [e["path"] for e in mf["files"]]
    assert any("new_run_20261211_100000_bbb" in p for p in paths)
    assert not any("old_run_20261201_100000_aaa" in p for p in paths)


def test_manifest_refuses_symlink_file_and_dir(tmp_project: Path) -> None:
    rdir = _seed_finished_run(tmp_project, "sym_run")
    outside = tmp_project.parent / "outside_secret.txt"
    outside.write_text("nope", encoding="utf-8")
    (rdir / "leak.txt").symlink_to(outside)

    with pytest.raises(DataError, match="Symlink"):
        build_runner_manifest(tmp_project)


def test_validate_safe_project_path_refuses_traversal_and_absolute(tmp_project: Path) -> None:
    with pytest.raises(DataError, match="traversal"):
        validate_safe_project_path(tmp_project, "data/ticks/../../etc/passwd")
    with pytest.raises(DataError, match="Invalid relative"):
        validate_safe_project_path(tmp_project, "/etc/passwd")
    with pytest.raises(DataError, match="Invalid relative"):
        validate_safe_project_path(tmp_project, "data\\ticks\\a.parquet")


def test_cli_runner_manifest_json(tmp_project: Path) -> None:
    _seed_finished_run(tmp_project, "cli_run_20261211_100000_xyz")
    res = runner.invoke(app, ["--root", str(tmp_project), "runner", "manifest", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert any("cli_run_20261211_100000_xyz" in e["path"] for e in data["files"])


# --- Backup-DB Tests ---


_JNL_SETTINGS = JournalSettings(
    flush_interval_ms=50, max_buffer_events=1000, backpressure_timeout_ms=5000
)


def test_backup_db_online_integrity_and_sidecar(tmp_project: Path) -> None:
    jnl_db = tmp_project / "data" / "state" / "journal.db"
    with Journal(jnl_db, settings=_JNL_SETTINGS) as jnl:
        jnl.start_run("paper", "sma", "demo", "r1")
        jnl.append("run.start", {"mode": "paper"}, durable=True)
        jnl.end_run("ok")
    man = DataManifest(tmp_project / "data" / "state" / "data_manifest.db")
    man.close()
    idx = ResultsIndex(tmp_project / "data" / "state" / "results_index.db")
    del idx

    summary = backup_runner_dbs(tmp_project, keep_days=14, today_ist=date(2026, 12, 11))
    assert summary.date_ist == "2026-12-11"
    for name in ("journal.db", "data_manifest.db", "results_index.db"):
        bk = summary.backup_dir / name
        assert bk.is_file()
        sidecar = summary.backup_dir / f"{name}.sha256"
        assert sidecar.is_file()
        assert compute_sha256(bk) in sidecar.read_text(encoding="utf-8")
        with sqlite3.connect(bk) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

    v = verify_journal(summary.backup_dir / "journal.db")
    assert v.ok


def test_backup_db_mid_run_passes_journal_verify(tmp_project: Path) -> None:
    jnl_db = tmp_project / "data" / "state" / "journal.db"
    with Journal(jnl_db, settings=_JNL_SETTINGS) as jnl:
        jnl.start_run("paper", "sma", "demo", "mid_run")
        jnl.append("run.start", {"mode": "paper"}, durable=True)
        jnl.append("tick.stats", {"count": 42}, durable=True)
        # Take backup WHILE the journal is still open and active
        summary = backup_runner_dbs(tmp_project, today_ist=date(2026, 12, 11))
        jnl.append("run.end", {"verdict": "PASS"}, durable=True)

    bk_journal = summary.backup_dir / "journal.db"
    assert verify_journal(bk_journal).ok
    with sqlite3.connect(bk_journal) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_backup_db_prunes_beyond_keep_days(tmp_project: Path) -> None:
    jnl_db = tmp_project / "data" / "state" / "journal.db"
    with Journal(jnl_db, settings=_JNL_SETTINGS) as jnl:
        jnl.start_run("paper", "sma", "demo", "r1")
        jnl.end_run("ok")

    for day_num in (1, 2, 3, 4):
        backup_runner_dbs(tmp_project, keep_days=2, today_ist=date(2026, 12, day_num))

    bk_root = tmp_project / "data" / "backup"
    remaining = sorted(p.name for p in bk_root.iterdir() if p.is_dir())
    assert remaining == ["2026-12-03", "2026-12-04"]


def test_cli_runner_backup_db(tmp_project: Path) -> None:
    jnl_db = tmp_project / "data" / "state" / "journal.db"
    with Journal(jnl_db, settings=_JNL_SETTINGS) as jnl:
        jnl.start_run("paper", "sma", "demo", "r1")
        jnl.end_run("ok")
    res = runner.invoke(app, ["--root", str(tmp_project), "runner", "backup-db"])
    assert res.exit_code == 0, res.output
    assert "journal.db: ok" in res.output


# --- Pull Tests ---


def test_pull_transfers_to_inbox_verifies_and_idempotent_second_run(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    (srv / "data" / "state").mkdir(parents=True)
    (mac / "data" / "state").mkdir(parents=True)
    _seed_finished_run(srv, "srv_run_20261211_093000_aaa")
    _record_ticks(
        srv / "data",
        InstrumentId("NSE:EQ:RELIANCE"),
        "srv_run_20261211_093000_aaa",
        "2026-12-11",
        Decimal("2500"),
    )

    fake_cmd, calls = _fake_ssh_rsync(srv)
    s1 = pull_from_runner(mac, command_runner=fake_cmd)
    assert s1.total_files == s1.verified_files
    assert s1.transferred_files == s1.total_files
    assert (
        mac
        / "data"
        / "runner_inbox"
        / "runner"
        / "results"
        / "srv_run_20261211_093000_aaa"
        / "metrics.json"
    ).is_file()
    # Verify no --delete and no StrictHostKeyChecking=no, and non-interactive runner_exec.sh wrapper
    manifest_ssh_calls = [c for c in calls if c[0] == "ssh" and "runner manifest" in c[-1]]
    assert manifest_ssh_calls, f"expected manifest ssh call in {calls}"
    ssh_call = manifest_ssh_calls[0]
    assert "StrictHostKeyChecking=no" not in " ".join(ssh_call)
    assert "scripts/runner_exec.sh" in ssh_call[-1]
    assert "source scripts/env.sh" not in ssh_call[-1]
    rsync_call = [c for c in calls if c[0] == "rsync"][0]
    assert "--delete" not in rsync_call
    assert "--partial" in rsync_call

    # Second pull transfers nothing
    calls.clear()
    s2 = pull_from_runner(mac, command_runner=fake_cmd)
    assert s2.transferred_files == 0
    assert s2.verified_files == s1.total_files
    assert not any(c[0] == "rsync" for c in calls)


def test_pull_retries_once_on_checksum_mismatch_then_succeeds(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    _seed_finished_run(srv, "r1")
    rel = "results/r1/metrics.json"
    fake_cmd, calls = _fake_ssh_rsync(srv, corrupt_once={rel})

    summary = pull_from_runner(mac, command_runner=fake_cmd)
    assert summary.verified_files == summary.total_files
    rsync_calls = [c for c in calls if c[0] == "rsync"]
    assert len(rsync_calls) == 2


def test_pull_fails_after_retry_on_persistent_checksum_mismatch(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    _seed_finished_run(srv, "r1")
    rel = "results/r1/metrics.json"
    fake_cmd, _ = _fake_ssh_rsync(srv, corrupt_always={rel})

    with pytest.raises(DataError, match="Checksum verification failed"):
        pull_from_runner(mac, command_runner=fake_cmd)


def test_pull_refuses_path_traversal_in_remote_manifest(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    bad_manifest = [
        {
            "path": "data/ticks/../../evil.txt",
            "bytes": 4,
            "mtime": "2026-12-11T00:00:00Z",
            "sha256": "0" * 64,
        }
    ]
    fake_cmd, _ = _fake_ssh_rsync(srv, tamper_manifest=bad_manifest)

    with pytest.raises(DataError, match="Disallowed path|traversal"):
        pull_from_runner(mac, command_runner=fake_cmd)


def test_pull_refuses_disallowed_file_in_remote_manifest(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    bad_manifest = [
        {
            "path": "data/state/killswitch.json",
            "bytes": 2,
            "mtime": "2026-12-11T00:00:00Z",
            "sha256": "0" * 64,
        }
    ]
    fake_cmd, _ = _fake_ssh_rsync(srv, tamper_manifest=bad_manifest)

    with pytest.raises(DataError, match="Disallowed path"):
        pull_from_runner(mac, command_runner=fake_cmd)


def test_pull_missing_remote_tool_raises_clear_error(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    fake_cmd, _ = _fake_ssh_rsync(srv, fail_ssh=True)

    with pytest.raises(DataError, match="Runner pull preflight failed"):
        pull_from_runner(mac, command_runner=fake_cmd)


def test_pull_interrupted_transfer_resumes(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    _seed_finished_run(srv, "r1")
    fake_cmd_fail, _ = _fake_ssh_rsync(srv, fail_rsync=True)
    with pytest.raises(DataError, match="rsync transfer failed"):
        pull_from_runner(mac, command_runner=fake_cmd_fail)

    fake_cmd_ok, _ = _fake_ssh_rsync(srv)
    summary = pull_from_runner(mac, command_runner=fake_cmd_ok)
    assert summary.verified_files == summary.total_files


def test_pull_dry_run_and_what_filter(tmp_path: Path) -> None:
    srv = tmp_path / "server"
    mac = tmp_path / "mac"
    _seed_finished_run(srv, "r1")
    _record_ticks(
        srv / "data", InstrumentId("NSE:EQ:RELIANCE"), "r1", "2026-12-11", Decimal("2500")
    )
    fake_cmd, calls = _fake_ssh_rsync(srv)

    summary = pull_from_runner(mac, what="ticks", dry_run=True, command_runner=fake_cmd)
    assert summary.dry_run
    assert all(p.startswith("data/ticks/") for p in summary.files)
    assert not any(c[0] == "rsync" for c in calls)
    assert not (mac / "data" / "runner_inbox").exists()


def test_cli_runner_pull_journals_event(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    srv = tmp_project.parent / "fake_srv"
    _seed_finished_run(srv, "r_cli_pull")
    fake_cmd, _ = _fake_ssh_rsync(srv)
    monkeypatch.setattr("algodesk.ops.runner_sync.default_command_runner", fake_cmd)

    res = runner.invoke(app, ["--root", str(tmp_project), "runner", "pull"])
    assert res.exit_code == 0, res.output
    assert "verified=" in res.output
    with sqlite3.connect(tmp_project / "data" / "state" / "journal.db") as conn:
        kinds = [r[0] for r in conn.execute("SELECT kind FROM events").fetchall()]
    assert "runner.pull" in kinds


# --- Merge & Replay Integration Tests ---


def test_merge_overlapping_day_files_idempotent_and_preserves_both_sessions(tmp_path: Path) -> None:
    mac_data = tmp_path / "mac" / "data"
    srv_data = tmp_path / "srv" / "data"
    inst = InstrumentId("NSE:EQ:RELIANCE")
    _record_ticks(mac_data, inst, "mac_sess", "2026-12-11", Decimal("2500"), count=3)
    srv_files = _record_ticks(srv_data, inst, "srv_sess", "2026-12-11", Decimal("2600"), count=3)

    target_dir = Path(
        mac_data / "ticks" / "exchange=NSE" / "segment=EQ" / "symbol=RELIANCE" / "date=2026-12-11"
    )
    man = DataManifest(mac_data / "state" / "data_manifest.db")
    try:
        res1 = merge_tick_partition(target_dir, [Path(srv_files[0])], man)
        assert res1.existing_rows == 3
        assert res1.incoming_rows == 3
        assert res1.merged_rows == 6
        assert res1.added_rows == 3

        # Merge twice -> idempotent
        res2 = merge_tick_partition(target_dir, [Path(srv_files[0])], man)
        assert res2.merged_rows == 6
        assert res2.added_rows == 0
        assert res2.skipped_duplicates == 3
    finally:
        man.close()

    day_pq = target_dir / "day.parquet"
    assert len(pq.read_table(day_pq)) == 6
    assert len(list(ReplayFeed([day_pq], session_id="mac_sess").iter_with_seq())) == 3
    assert len(list(ReplayFeed([day_pq], session_id="srv_sess").iter_with_seq())) == 3


def test_merge_inbox_never_overwrites_results_and_leaves_backups_in_inbox(
    tmp_project: Path,
) -> None:
    inbox = tmp_project / "data" / "runner_inbox" / "runner"
    _seed_finished_run(inbox, "existing_run", extra="from_server")
    _seed_finished_run(tmp_project, "existing_run", extra="from_mac")
    _seed_finished_run(inbox, "new_server_run", extra="new")

    bk_dir = inbox / "data" / "backup" / "2026-12-11"
    bk_dir.mkdir(parents=True)
    (bk_dir / "journal.db").write_bytes(b"backup-bytes")

    summary = merge_runner_inbox(tmp_project)
    assert "new_server_run" in summary.results_copied
    assert "existing_run" in summary.results_skipped
    assert summary.backups_left_in_inbox == 1
    assert "from_mac" in (tmp_project / "results" / "existing_run" / "SUMMARY.md").read_text(
        encoding="utf-8"
    )
    assert not (tmp_project / "data" / "backup" / "2026-12-11" / "journal.db").exists()

    idx = ResultsIndex(tmp_project / "data" / "state" / "results_index.db")
    assert idx.get_run("new_server_run") is not None


def test_merge_dry_run_makes_no_changes(tmp_project: Path) -> None:
    inbox = tmp_project / "data" / "runner_inbox" / "runner"
    _seed_finished_run(inbox, "dry_run_srv")
    summary = merge_runner_inbox(tmp_project, dry_run=True)
    assert summary.dry_run
    assert "dry_run_srv" in summary.results_copied
    assert not (tmp_project / "results" / "dry_run_srv").exists()


def test_cli_runner_merge(tmp_project: Path) -> None:
    inbox = tmp_project / "data" / "runner_inbox" / "runner"
    _seed_finished_run(inbox, "cli_merge_srv")
    res = runner.invoke(app, ["--root", str(tmp_project), "runner", "merge"])
    assert res.exit_code == 0, res.output
    assert "Results copied: 1" in res.output
    assert (tmp_project / "results" / "cli_merge_srv" / "metrics.json").is_file()


def test_end_to_end_server_session_pull_merge_and_replay_equal_true(
    tmp_project: Path, tmp_path: Path
) -> None:
    """Build a fake server session, pull+merge into Mac tmp_project, and replay to equal: True."""
    srv = tmp_path / "server"
    mac = tmp_project
    shutil.copytree(tmp_project, srv)

    # Record a real fake-feed paper session on server
    inst = InstrumentId("NSE:EQ:RELIANCE")
    t0 = datetime(2026, 12, 11, 3, 45, 0, tzinfo=UTC)
    ticks = [
        Tick(
            instrument=inst,
            exch_ts=t0 + timedelta(seconds=i * 10),
            recv_ts=t0 + timedelta(seconds=i * 10, milliseconds=5),
            ltp=Decimal("2500.00") + Decimal(i),
            ltq=10,
            volume=1000 * (i + 1),
        )
        for i in range(12)
    ]

    with open_runtime(srv, run="demo_paper_fast", ensure=True) as srv_rt:
        clk = SimClock(t0)
        srv_runner = SessionRunner(
            srv_rt,
            mode=Mode.PAPER,
            clock=clk,
            run_config=srv_rt.effective.run,
            quiet=True,
        )

        async def _feed(c: dict[str, Any], cl: SimClock) -> Any:
            for tick in ticks:
                cl.set_time(tick.recv_ts)
                yield tick
                await asyncio.sleep(0)

        srv_runner._build_event_stream = lambda c, cl: _feed(c, cl)  # type: ignore[method-assign]
        srv_runner.run_prestart_doctor = lambda: None  # type: ignore[method-assign]
        srv_res_dir = asyncio.run(srv_runner.run())
        srv_run_id = srv_runner.run_id
    assert srv_res_dir.is_dir()

    # Pull from server to mac inbox and merge
    fake_cmd, _ = _fake_ssh_rsync(srv)
    pull_summary = pull_from_runner(mac, command_runner=fake_cmd)
    assert pull_summary.verified_files > 0
    merge_summary = merge_runner_inbox(mac)
    assert srv_run_id in merge_summary.results_copied
    assert len(merge_summary.tick_partitions) >= 1

    # Replay the server session on Mac and verify equal: True
    with open_runtime(mac, run="demo_paper_fast", ensure=True) as mac_rt:
        rep_runner = SessionRunner(
            mac_rt,
            run_config=mac_rt.effective.run,
            mode="replay",
            replay_session=srv_run_id,
            quiet=True,
        )
        rep_runner.run_prestart_doctor = lambda: None  # type: ignore[method-assign]
        asyncio.run(rep_runner.run())
        rep_run_id = rep_runner.run_id

    is_equal, diff = compare_runs(mac, srv_run_id, rep_run_id)
    assert is_equal, f"Replay mismatch: {diff}"
