"""M8-6 CP3 tests: session First/Last Tick & Coverage filtering (pre-open, MCX evening, normal)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.results.writer import ResultsWriter

IST = ZoneInfo("Asia/Kolkata")


def _write_ticks(path: Path, rows: list[tuple[datetime, datetime, str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tbl = pa.table(
        {
            "exch_ts": [r[0].astimezone(UTC).isoformat() for r in rows],
            "recv_ts": [r[1].astimezone(UTC).isoformat() for r in rows],
            "instrument": [r[2] for r in rows],
            "session_id": [r[3] for r in rows],
        }
    )
    pq.write_table(tbl, path)


def test_preopen_run_only_previous_day_ticks_sets_na_and_preserves_hash(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261218_030024_pre1"
    prev_exch = datetime(2026, 12, 17, 15, 59, 54, tzinfo=IST).astimezone(UTC)
    preopen_recv = datetime(2026, 12, 18, 8, 30, 30, tzinfo=IST).astimezone(UTC)

    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(tmp_path / ds_rel, [(prev_exch, preopen_recv, "NSE:EQ:RELIANCE", run_id)])

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo_shadow", "mode": "paper", "verdict": "FAIL"},
        metrics={
            "mode": "paper",
            "verdict": "FAIL",
            "session_coverage_pct": 0.0,
            "first_tick_utc": prev_exch.isoformat(),
            "first_tick_ist": "2026-12-17 15:59:54 IST",
            "last_tick_utc": prev_exch.isoformat(),
            "last_tick_ist": "2026-12-17 15:59:54 IST",
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel], "result_hash": "hash_keep"},
    )

    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    man = json.loads((tmp_path / "results" / run_id / "manifest.json").read_text(encoding="utf-8"))
    summary_md = (tmp_path / "results" / run_id / "SUMMARY.md").read_text(encoding="utf-8")

    assert "session_coverage_pct" in m
    assert m["session_coverage_pct"] is None
    assert m["first_tick_utc"] is None
    assert m["last_tick_utc"] is None
    assert m["first_tick_ist"] == "N/A"
    assert m["last_tick_ist"] == "N/A"
    assert man["result_hash"] == "hash_keep"
    assert "2026-12-17 15:59:54" not in summary_md


def test_preopen_run_ignores_ticks_received_before_open_and_uses_intraday_ticks(
    tmp_path: Path,
) -> None:
    run_id = "demo_shadow_paper_20261218_030024_pre2"
    prev_exch = datetime(2026, 12, 17, 15, 59, 54, tzinfo=IST).astimezone(UTC)
    preopen_recv = datetime(2026, 12, 18, 8, 30, 30, tzinfo=IST).astimezone(UTC)
    # A tick whose recv_ts is before 09:15 open must also be excluded
    early_recv_exch = datetime(2026, 12, 18, 9, 15, 0, tzinfo=IST).astimezone(UTC)
    early_recv = datetime(2026, 12, 18, 9, 10, 0, tzinfo=IST).astimezone(UTC)
    first_in = datetime(2026, 12, 18, 9, 15, 5, tzinfo=IST).astimezone(UTC)
    last_in = datetime(2026, 12, 18, 15, 29, 55, tzinfo=IST).astimezone(UTC)

    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_rel,
        [
            (prev_exch, preopen_recv, "NSE:EQ:RELIANCE", run_id),
            (early_recv_exch, early_recv, "NSE:EQ:RELIANCE", run_id),
            (first_in, first_in, "NSE:EQ:RELIANCE", run_id),
            (last_in, last_in, "NSE:EQ:RELIANCE", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo_shadow", "mode": "paper", "verdict": "PASS"},
        metrics={
            "mode": "paper",
            "verdict": "PASS",
            "session_coverage_pct": 0.0,
            "first_tick_utc": prev_exch.isoformat(),
            "first_tick_ist": "2026-12-17 15:59:54 IST",
            "last_tick_utc": last_in.isoformat(),
            "last_tick_ist": "2026-12-18 15:29:55 IST",
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel], "result_hash": "hash_ok"},
    )

    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    assert m["first_tick_ist"].startswith("2026-12-18 09:15:05")
    assert m["last_tick_ist"].startswith("2026-12-18 15:29:55")
    assert m["session_coverage_pct"] > 99.0


def test_mcx_evening_run_coverage_nonzero(tmp_path: Path) -> None:
    # 17:00 IST = 11:30 UTC
    run_id = "mcx_gold_paper_20261215_113000_mcx1"
    mcx_first = datetime(2026, 12, 15, 17, 0, 5, tzinfo=IST).astimezone(UTC)
    mcx_last = datetime(2026, 12, 15, 23, 29, 55, tzinfo=IST).astimezone(UTC)

    ds_rel = "data/ticks/MCX_FUT_GOLD/2026-12-15/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_rel,
        [
            (mcx_first, mcx_first, "MCX:FUT:GOLD:2027-02-05", run_id),
            (mcx_last, mcx_last, "MCX:FUT:GOLD:2027-02-05", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "mcx_gold", "mode": "paper", "verdict": "PASS"},
        metrics={
            "mode": "paper",
            "verdict": "PASS",
            "session_coverage_pct": 0.0,
            "first_tick_utc": mcx_first.isoformat(),
            "last_tick_utc": mcx_last.isoformat(),
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel]},
    )

    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    assert m["first_tick_ist"].startswith("2026-12-15 17:00:05")
    assert m["last_tick_ist"].startswith("2026-12-15 23:29:55")
    # 6.5h / 14.5h = ~44.8%
    assert 44.0 < m["session_coverage_pct"] < 46.0


def test_session_report_cli_normalizes_preopen_na_and_mcx_evening(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)

    # 1. Pre-open run already written with stale previous-day tick and 0.0%
    run_pre = "demo_shadow_paper_20261218_030024_precli"
    prev_exch = datetime(2026, 12, 17, 15, 59, 54, tzinfo=IST).astimezone(UTC)
    preopen_recv = datetime(2026, 12, 18, 8, 30, 30, tzinfo=IST).astimezone(UTC)
    ds_pre = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(tmp_path / ds_pre, [(prev_exch, preopen_recv, "NSE:EQ:RELIANCE", run_pre)])

    sdir_pre = tmp_path / "results" / run_pre
    sdir_pre.mkdir(parents=True, exist_ok=True)
    (sdir_pre / "manifest.json").write_text(
        json.dumps({"mode": "paper", "datasets": [ds_pre]}), encoding="utf-8"
    )
    (sdir_pre / "metrics.json").write_text(
        json.dumps(
            {
                "mode": "paper",
                "verdict": "FAIL",
                "session_coverage_pct": 0.0,
                "first_tick_utc": prev_exch.isoformat(),
                "first_tick_ist": "2026-12-17 15:59:54 IST",
                "last_tick_utc": prev_exch.isoformat(),
                "last_tick_ist": "2026-12-17 15:59:54 IST",
            }
        ),
        encoding="utf-8",
    )
    (sdir_pre / "session.md").write_text(
        "Session demo_shadow (paper)\nVerdict: FAIL\n", encoding="utf-8"
    )

    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_path), "session", "report", run_pre])
    assert res.exit_code == 0, res.output
    assert "2026-12-17 15:59:54" not in res.output
    assert "First Tick (IST):     N/A" in res.output
    assert "Session Coverage:     n/a" in res.output


def test_normal_nse_run_full_day_coverage(tmp_path: Path) -> None:
    run_id = "demo_paper_20261218_034500_norm1"
    t1 = datetime(2026, 12, 18, 9, 15, 2, tzinfo=IST).astimezone(UTC)
    t2 = datetime(2026, 12, 18, 15, 29, 58, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_rel,
        [(t1, t1, "NSE:EQ:RELIANCE", run_id), (t2, t2, "NSE:EQ:RELIANCE", run_id)],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo", "mode": "paper", "verdict": "PASS"},
        metrics={
            "mode": "paper",
            "verdict": "PASS",
            "session_coverage_pct": 0.0,
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel]},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text())
    assert m["session_coverage_pct"] > 99.9
    assert m["is_partial"] is False


def test_late_start_nse_run_marks_partial(tmp_path: Path) -> None:
    # 11:30 IST = 06:00 UTC
    run_id = "demo_paper_20261218_060000_late1"
    t1 = datetime(2026, 12, 18, 11, 30, 5, tzinfo=IST).astimezone(UTC)
    t2 = datetime(2026, 12, 18, 15, 30, 0, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_rel,
        [(t1, t1, "NSE:EQ:RELIANCE", run_id), (t2, t2, "NSE:EQ:RELIANCE", run_id)],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo", "mode": "paper", "verdict": "PASS"},
        metrics={
            "mode": "paper",
            "verdict": "PASS",
            "session_coverage_pct": 0.0,
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel]},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text())
    assert m["is_partial"] is True
    assert 60.0 < m["session_coverage_pct"] < 66.0


def test_session_ignores_ticks_from_other_session_id(tmp_path: Path) -> None:
    run_id = "demo_paper_20261218_034500_s1"
    t_other = datetime(2026, 12, 18, 9, 15, 1, tzinfo=IST).astimezone(UTC)
    t_own = datetime(2026, 12, 18, 10, 0, 0, tzinfo=IST).astimezone(UTC)
    t_end = datetime(2026, 12, 18, 15, 30, 0, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_rel,
        [
            (t_other, t_other, "NSE:EQ:RELIANCE", "other_session"),
            (t_own, t_own, "NSE:EQ:RELIANCE", run_id),
            (t_end, t_end, "NSE:EQ:RELIANCE", run_id),
        ],
    )
    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo", "mode": "paper", "verdict": "PASS"},
        metrics={
            "mode": "paper",
            "verdict": "PASS",
            "session_coverage_pct": 0.0,
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel]},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text())
    assert m["first_tick_ist"].startswith("2026-12-18 10:00:00")


def test_session_ignores_ticks_received_before_run_start(tmp_path: Path) -> None:
    run_id = "demo_paper_20261218_043000_rs1"  # 10:00 IST
    t_early = datetime(2026, 12, 18, 9, 30, 0, tzinfo=IST).astimezone(UTC)
    t_after = datetime(2026, 12, 18, 10, 5, 0, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_rel,
        [
            (t_early, t_early, "NSE:EQ:RELIANCE", run_id),
            (t_after, t_after, "NSE:EQ:RELIANCE", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo", "mode": "paper", "verdict": "PASS"},
        metrics={
            "mode": "paper",
            "verdict": "PASS",
            "session_coverage_pct": 0.0,
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel]},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text())
    assert m["first_tick_ist"].startswith("2026-12-18 10:05:00")


def test_session_report_cli_mcx_evening_nonzero_coverage(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    run_mcx = "mcx_gold_paper_20261215_113000_mcxcli"
    t1 = datetime(2026, 12, 15, 17, 0, 0, tzinfo=IST).astimezone(UTC)
    t2 = datetime(2026, 12, 15, 23, 30, 0, tzinfo=IST).astimezone(UTC)
    ds_mcx = "data/ticks/MCX_FUT_GOLD/2026-12-15/part-0001.parquet"
    _write_ticks(
        tmp_path / ds_mcx,
        [
            (t1, t1, "MCX:FUT:GOLD:2027-02-05", run_mcx),
            (t2, t2, "MCX:FUT:GOLD:2027-02-05", run_mcx),
        ],
    )

    sdir = tmp_path / "results" / run_mcx
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "manifest.json").write_text(
        json.dumps({"mode": "paper", "datasets": [ds_mcx]}), encoding="utf-8"
    )
    (sdir / "metrics.json").write_text(
        json.dumps({"mode": "paper", "verdict": "PASS", "session_coverage_pct": 0.0}),
        encoding="utf-8",
    )
    (sdir / "session.md").write_text("Session mcx_gold (paper)\nVerdict: PASS\n", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_path), "session", "report", run_mcx])
    assert res.exit_code == 0, res.output
    assert "Session Coverage:     44.8%" in res.output


def test_session_report_cli_normal_run_preserves_coverage(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    run_id = "demo_paper_20261218_034500_ncli"
    t1 = datetime(2026, 12, 18, 9, 15, 0, tzinfo=IST).astimezone(UTC)
    t2 = datetime(2026, 12, 18, 15, 30, 0, tzinfo=IST).astimezone(UTC)
    ds = "data/ticks/NSE_EQ_RELIANCE/2026-12-18/part-0001.parquet"
    _write_ticks(
        tmp_path / ds, [(t1, t1, "NSE:EQ:RELIANCE", run_id), (t2, t2, "NSE:EQ:RELIANCE", run_id)]
    )

    sdir = tmp_path / "results" / run_id
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "manifest.json").write_text(
        json.dumps({"mode": "paper", "datasets": [ds]}), encoding="utf-8"
    )
    (sdir / "metrics.json").write_text(
        json.dumps({"mode": "paper", "verdict": "PASS", "session_coverage_pct": 100.0}),
        encoding="utf-8",
    )
    (sdir / "session.md").write_text("Session demo (paper)\nVerdict: PASS\n", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_path), "session", "report", run_id])
    assert res.exit_code == 0, res.output
    assert "Session Coverage:     100.0%" in res.output
