"""Tests for M7-5 results report fields, index date, and compare suspension note."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from algodesk.results.compare import compare_runs
from algodesk.results.index import ResultsIndex
from algodesk.results.writer import ResultsWriter

IST = ZoneInfo("Asia/Kolkata")


def _write_tick_parquet(path: Path, rows: list[tuple[datetime, datetime, str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tbl = pa.table(
        {
            "exch_ts": pa.array([r[0] for r in rows], type=pa.timestamp("us", tz="UTC")),
            "recv_ts": pa.array([r[1] for r in rows], type=pa.timestamp("us", tz="UTC")),
            "instrument": pa.array([r[2] for r in rows], type=pa.string()),
            "session_id": pa.array([r[3] for r in rows], type=pa.string()),
        }
    )
    pq.write_table(tbl, path)


def _write_bundle(
    results_dir: Path,
    run_id: str,
    *,
    metrics: dict,
    events: list[dict],
) -> None:
    rdir = results_dir / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    (rdir / "manifest.json").write_text(
        json.dumps({"mode": "paper", "result_hash": "abc123"}),
        encoding="utf-8",
    )
    (rdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# CP2 item 8: Report fields (first/last tick, coverage, run type, index DATE)
# ---------------------------------------------------------------------------


def test_results_writer_ignores_stale_snapshot_tick_from_earlier_day(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261214_031905_be48da"
    run_start_utc = datetime(2026, 12, 14, 8, 49, 5, tzinfo=IST).astimezone(UTC)
    fri_snapshot_exch = datetime(2026, 12, 11, 23, 54, 52, tzinfo=IST).astimezone(UTC)
    fri_snapshot_recv = datetime(2026, 12, 14, 9, 15, 0, tzinfo=IST).astimezone(UTC)
    mon_first = datetime(2026, 12, 14, 9, 15, 5, tzinfo=IST).astimezone(UTC)
    mon_last = datetime(2026, 12, 14, 15, 29, 55, tzinfo=IST).astimezone(UTC)

    ds_rel = "data/ticks/MCX_FUT_GOLD/2026-12-14/part-0001.parquet"
    _write_tick_parquet(
        tmp_path / ds_rel,
        [
            (fri_snapshot_exch, fri_snapshot_recv, "MCX:FUT:GOLD:2027-02-05", run_id),
            (mon_first, mon_first, "NSE:EQ:RELIANCE", run_id),
            (mon_last, mon_last, "NSE:EQ:RELIANCE", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo_shadow", "mode": "paper", "verdict": "PASS (partial)"},
        metrics={
            "mode": "paper",
            "verdict": "PASS (partial)",
            "is_partial": True,
            "session_coverage_pct": 0.0,
            "first_tick_utc": fri_snapshot_exch.isoformat(),
            "first_tick_ist": "2026-12-11 23:54:52",
            "last_tick_utc": mon_last.isoformat(),
            "last_tick_ist": "2026-12-14 15:29:55",
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={
            "mode": "paper",
            "datasets": [ds_rel],
            "result_hash": "keep_this_hash",
            "verdict": "PASS (partial)",
        },
        session_text=(
            "Session demo_shadow (paper) completed on 2026-12-14.\n"
            "Verdict: PASS (partial)\n"
            "Run Type: partial (started after session open)\n"
        ),
    )

    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    man = json.loads((tmp_path / "results" / run_id / "manifest.json").read_text(encoding="utf-8"))
    sess_md = (tmp_path / "results" / run_id / "session.md").read_text(encoding="utf-8")

    assert m["run_start_utc"] == run_start_utc.isoformat()
    assert m["first_tick_ist"].startswith("2026-12-14 09:15:05")
    assert m["last_tick_ist"].startswith("2026-12-14 15:29:55")
    assert m["is_partial"] is False
    assert m["session_coverage_pct"] > 99.0
    assert m["verdict"] == "PASS"
    assert man["result_hash"] == "keep_this_hash"
    assert "partial (started after session open)" not in sess_md


def test_results_writer_preserves_partial_when_started_after_open(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261214_043000_late1"
    mon_first = datetime(2026, 12, 14, 10, 0, 5, tzinfo=IST).astimezone(UTC)
    mon_last = datetime(2026, 12, 14, 15, 29, 55, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-14/part-0001.parquet"
    _write_tick_parquet(
        tmp_path / ds_rel,
        [
            (mon_first, mon_first, "NSE:EQ:RELIANCE", run_id),
            (mon_last, mon_last, "NSE:EQ:RELIANCE", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo_shadow", "mode": "paper", "verdict": "PASS (partial)"},
        metrics={
            "mode": "paper",
            "is_partial": True,
            "net_pnl": 0.0,
            "trades": 0,
            "max_drawdown": 0.0,
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel], "result_hash": "h1"},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    assert m["is_partial"] is True


def test_results_writer_ignores_ticks_received_before_run_start(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261214_043000_pre1"
    early_recv = datetime(2026, 12, 14, 9, 20, 0, tzinfo=IST).astimezone(UTC)
    after_start = datetime(2026, 12, 14, 10, 5, 0, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/NSE_EQ_RELIANCE/2026-12-14/part-0001.parquet"
    _write_tick_parquet(
        tmp_path / ds_rel,
        [
            (early_recv, early_recv, "NSE:EQ:RELIANCE", run_id),
            (after_start, after_start, "NSE:EQ:RELIANCE", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo_shadow", "mode": "paper", "verdict": "PASS"},
        metrics={"mode": "paper", "net_pnl": 0.0, "trades": 0, "max_drawdown": 0.0},
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel], "result_hash": "h2"},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    assert m["first_tick_ist"].startswith("2026-12-14 10:05:00")


def test_results_writer_respects_mcx_market_window_on_run_day(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261214_031905_mcx1"
    fri_mcx = datetime(2026, 12, 11, 23, 50, 0, tzinfo=IST).astimezone(UTC)
    mon_mcx_eve = datetime(2026, 12, 14, 18, 0, 0, tzinfo=IST).astimezone(UTC)
    ds_rel = "data/ticks/MCX_FUT_GOLD/2026-12-14/part-0001.parquet"
    _write_tick_parquet(
        tmp_path / ds_rel,
        [
            (fri_mcx, mon_mcx_eve, "MCX:FUT:GOLD:2027-02-05", run_id),
            (mon_mcx_eve, mon_mcx_eve, "MCX:FUT:GOLD:2027-02-05", run_id),
        ],
    )

    writer = ResultsWriter(run_id=run_id, results_dir=tmp_path / "results")
    writer.write(
        summary_info={"run_name": "demo_shadow", "mode": "paper", "verdict": "PASS"},
        metrics={"mode": "paper", "net_pnl": 0.0, "trades": 0, "max_drawdown": 0.0},
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper", "datasets": [ds_rel], "result_hash": "h3"},
    )
    m = json.loads((tmp_path / "results" / run_id / "metrics.json").read_text(encoding="utf-8"))
    assert m["first_tick_ist"].startswith("2026-12-14 18:00:00")


def test_results_index_date_uses_run_start_utc(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261214_031905_idx1"
    rdir = tmp_path / "results" / run_id
    rdir.mkdir(parents=True)
    (rdir / "metrics.json").write_text(
        json.dumps(
            {
                "mode": "paper",
                "run_start_utc": "2026-12-14T03:19:05+00:00",
                "first_tick_ist": "2026-12-11 23:54:52",
                "last_tick_ist": "2026-12-14 15:30:00",
                "trades": 1,
                "net_pnl": 10.0,
            }
        ),
        encoding="utf-8",
    )
    (rdir / "manifest.json").write_text(json.dumps({"mode": "paper"}), encoding="utf-8")

    idx = ResultsIndex(tmp_path / "results_index.db")
    idx.sync_missing(tmp_path / "results")
    runs = idx.list_runs(limit=5)
    assert len(runs) == 1
    assert runs[0]["start_date"] == "2026-12-14"


def test_results_index_date_falls_back_to_run_id_timestamp(tmp_path: Path) -> None:
    run_id = "demo_shadow_paper_20261214_031905_idx2"
    rdir = tmp_path / "results" / run_id
    rdir.mkdir(parents=True)
    (rdir / "metrics.json").write_text(
        json.dumps(
            {
                "mode": "paper",
                "first_tick_ist": "2026-12-11 23:54:52",
                "trades": 0,
                "net_pnl": 0.0,
            }
        ),
        encoding="utf-8",
    )
    (rdir / "manifest.json").write_text(json.dumps({"mode": "paper"}), encoding="utf-8")

    idx = ResultsIndex(tmp_path / "results_index.db")
    idx.sync_missing(tmp_path / "results")
    runs = idx.list_runs(limit=5)
    assert runs[0]["start_date"] == "2026-12-14"


def test_results_compare_still_equal_with_run_start_utc_added(tmp_path: Path) -> None:
    events = [
        {
            "seq": 1,
            "ts_utc": "2026-12-14T04:00:00+00:00",
            "kind": "signal",
            "payload_json": {"instrument": "NSE:EQ:RELIANCE", "side": "BUY", "qty": 1},
        },
        {
            "seq": 2,
            "ts_utc": "2026-12-14T04:00:00+00:00",
            "kind": "order.created",
            "payload_json": {
                "spec": {
                    "instrument": "NSE:EQ:RELIANCE",
                    "side": "BUY",
                    "qty": 1,
                    "type": "MARKET",
                    "price": "100.0",
                    "product": "MIS",
                }
            },
        },
    ]
    _write_bundle(
        tmp_path / "results",
        "run_a",
        metrics={"trades": 1, "net_pnl": 10.0, "run_start_utc": "2026-12-14T03:19:05+00:00"},
        events=events,
    )
    _write_bundle(
        tmp_path / "results",
        "run_b",
        metrics={"trades": 1, "net_pnl": 10.0},
        events=events,
    )
    eq, msg = compare_runs(tmp_path, "run_a", "run_b")
    assert eq is True, msg


# ---------------------------------------------------------------------------
# CP2 item 9: results compare suspension note
# ---------------------------------------------------------------------------


def test_compare_runs_prints_suspension_note_on_order_diff_in_window(tmp_path: Path) -> None:
    sig = {
        "seq": 1,
        "ts_utc": "2026-12-14T05:06:00+00:00",
        "kind": "signal",
        "payload_json": {"instrument": "NSE:EQ:RELIANCE", "side": "BUY", "qty": 1},
    }
    ord_ev = {
        "seq": 2,
        "ts_utc": "2026-12-14T05:06:40+00:00",
        "kind": "order.created",
        "payload_json": {
            "spec": {
                "instrument": "NSE:EQ:RELIANCE",
                "side": "BUY",
                "qty": 1,
                "type": "MARKET",
                "price": "100.0",
                "product": "MIS",
            }
        },
    }
    _write_bundle(
        tmp_path / "results",
        "paper_run",
        metrics={
            "trades": 0,
            "net_pnl": 0.0,
            "suspended_events": 6,
            "suspended_seconds": 1356.1,
            "risk_events": [
                {
                    "rule": "suspension",
                    "start_time": "2026-12-14T05:06:37+00:00",
                    "end_time": "2026-12-14T05:22:53+00:00",
                    "duration_s": 976.0,
                }
            ],
        },
        events=[sig],
    )
    _write_bundle(
        tmp_path / "results",
        "replay_run",
        metrics={"trades": 0, "net_pnl": 0.0, "suspended_events": 0, "suspended_seconds": 0.0},
        events=[sig, ord_ev],
    )

    eq, msg = compare_runs(tmp_path, "paper_run", "replay_run")
    assert eq is False
    assert msg is not None
    assert (
        "note: the paper run was suspended (6 events, 1356.1 seconds); "
        "the suspension block is not replayed, so a difference here is expected"
    ) in msg


def test_compare_runs_prints_suspension_note_on_risk_decision_just_after_window(
    tmp_path: Path,
) -> None:
    rd_a = {
        "seq": 1,
        "ts_utc": "2026-12-14T05:23:10+00:00",
        "kind": "risk.decision",
        "payload_json": {"instrument": "NSE:EQ:TCS", "allow": False, "reason": "suspension"},
    }
    rd_b = {
        "seq": 1,
        "ts_utc": "2026-12-14T05:23:10+00:00",
        "kind": "risk.decision",
        "payload_json": {"instrument": "NSE:EQ:TCS", "allow": True},
    }
    _write_bundle(
        tmp_path / "results",
        "paper_run2",
        metrics={
            "trades": 0,
            "net_pnl": 0.0,
            "suspended_events": 2,
            "suspended_seconds": 120.0,
            "risk_events": [
                {
                    "rule": "suspension",
                    "start_time": "2026-12-14T05:20:00+00:00",
                    "end_time": "2026-12-14T05:22:53+00:00",
                }
            ],
        },
        events=[rd_a],
    )
    _write_bundle(
        tmp_path / "results",
        "replay_run2",
        metrics={"trades": 0, "net_pnl": 0.0, "suspended_events": 0},
        events=[rd_b],
    )

    eq, msg = compare_runs(tmp_path, "paper_run2", "replay_run2")
    assert eq is False
    assert msg is not None
    assert "note: the paper run was suspended (2 events, 120.0 seconds)" in msg


def test_compare_runs_no_suspension_note_when_suspended_events_zero(tmp_path: Path) -> None:
    ord_ev = {
        "seq": 1,
        "ts_utc": "2026-12-14T05:06:40+00:00",
        "kind": "order.created",
        "payload_json": {
            "spec": {
                "instrument": "NSE:EQ:RELIANCE",
                "side": "BUY",
                "qty": 1,
                "type": "MARKET",
                "price": "100.0",
                "product": "MIS",
            }
        },
    }
    _write_bundle(
        tmp_path / "results",
        "run_zero_a",
        metrics={"trades": 0, "net_pnl": 0.0, "suspended_events": 0},
        events=[],
    )
    _write_bundle(
        tmp_path / "results",
        "run_zero_b",
        metrics={"trades": 0, "net_pnl": 0.0, "suspended_events": 0},
        events=[ord_ev],
    )

    eq, msg = compare_runs(tmp_path, "run_zero_a", "run_zero_b")
    assert eq is False
    assert msg is not None
    assert "suspended" not in msg


def test_compare_runs_no_suspension_note_when_first_diff_is_signal(tmp_path: Path) -> None:
    sig_ev = {
        "seq": 1,
        "ts_utc": "2026-12-14T05:06:40+00:00",
        "kind": "signal",
        "payload_json": {"instrument": "NSE:EQ:RELIANCE", "side": "BUY", "qty": 1},
    }
    _write_bundle(
        tmp_path / "results",
        "run_sig_a",
        metrics={"trades": 0, "net_pnl": 0.0, "suspended_events": 3, "suspended_seconds": 60.0},
        events=[],
    )
    _write_bundle(
        tmp_path / "results",
        "run_sig_b",
        metrics={"trades": 0, "net_pnl": 0.0},
        events=[sig_ev],
    )

    eq, msg = compare_runs(tmp_path, "run_sig_a", "run_sig_b")
    assert eq is False
    assert msg is not None
    assert "suspended" not in msg
