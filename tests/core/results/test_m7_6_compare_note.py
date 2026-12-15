"""Tests for M7-6 suspension note window in results.compare."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from algodesk.results.compare import compare_runs


def _write_run(
    root: Path,
    run_id: str,
    *,
    metrics: dict[str, Any],
    events: list[dict[str, Any]],
) -> None:
    run_dir = root / "results" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events),
        encoding="utf-8",
    )


def _order_ev(ts: str, inst: str = "NSE:EQ:TCS") -> dict[str, Any]:
    return {
        "seq": 1,
        "ts_utc": ts,
        "kind": "order.created",
        "payload_json": {
            "ts": ts,
            "spec": {
                "instrument": inst,
                "side": "BUY",
                "qty": 1,
                "type": "MARKET",
                "price": "100.0",
                "product": "MIS",
            },
        },
    }


def _fill_ev(ts: str, inst: str = "NSE:EQ:TCS") -> dict[str, Any]:
    return {
        "seq": 2,
        "ts_utc": ts,
        "kind": "fill",
        "payload_json": {
            "ts": ts,
            "instrument": inst,
            "side": "BUY",
            "qty": 1,
            "price": "100.0",
            "charges_total": "0.0",
        },
    }


def _signal_ev(ts: str, inst: str = "NSE:EQ:TCS") -> dict[str, Any]:
    return {
        "seq": 1,
        "ts_utc": ts,
        "kind": "signal",
        "payload_json": {
            "ts": ts,
            "instrument": inst,
            "side": "BUY",
            "qty": 1,
        },
    }


def test_compare_suspension_note_prints_with_real_sleep_evidence_numbers(tmp_path: Path) -> None:
    """Real evidence: sleep detected 05:06:37 after 975.7s, block to 05:22:53, diff at 05:06:00."""
    _write_run(
        tmp_path,
        "paper_real",
        metrics={
            "suspended_events": 6,
            "suspended_seconds": 1356.1,
            "risk_events": [
                {
                    "rule": "suspension",
                    "scope": "global",
                    "target": "",
                    "action": "block_entries",
                    "start_time": "2026-12-14T05:06:37+00:00",
                    "end_time": "2026-12-14T05:22:53+00:00",
                    "duration_s": 975.7,
                    "values": {"suspended_seconds": 975.7, "clear_seconds": 30},
                }
            ],
        },
        events=[
            {
                "seq": 0,
                "ts_utc": "2026-12-14T05:06:37+00:00",
                "kind": "system.suspended",
                "payload_json": {
                    "seconds": 975.7,
                    "wall_start": "2026-12-14T04:50:21+00:00",
                    "wall_end": "2026-12-14T05:06:37+00:00",
                },
            },
            _order_ev("2026-12-14T05:06:00+00:00", "NSE:EQ:TCS"),
        ],
    )
    _write_run(
        tmp_path,
        "replay_real",
        metrics={"suspended_events": 0, "suspended_seconds": 0.0, "risk_events": []},
        events=[_order_ev("2026-12-14T05:06:00+00:00", "NSE:EQ:INFY")],
    )

    eq, msg = compare_runs(tmp_path, "paper_real", "replay_real")
    assert eq is False
    assert msg is not None
    assert (
        "note: the paper run was suspended (6 events, 1356.1 seconds); "
        "the suspension block is not replayed, so a difference here is expected"
    ) in msg


def test_compare_suspension_note_prints_on_fill_difference_within_grace(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        "paper_fill",
        metrics={
            "suspended_events": 1,
            "suspended_seconds": 60.0,
            "risk_events": [],
        },
        events=[
            {
                "seq": 0,
                "ts_utc": "2026-12-14T05:10:00+00:00",
                "kind": "system.suspended",
                "payload_json": {"seconds": 60.0},
            },
            _fill_ev("2026-12-14T05:11:30+00:00", "NSE:EQ:TCS"),
        ],
    )
    _write_run(
        tmp_path,
        "replay_fill",
        metrics={"suspended_events": 0, "suspended_seconds": 0.0},
        events=[_fill_ev("2026-12-14T05:11:30+00:00", "NSE:EQ:INFY")],
    )

    eq, msg = compare_runs(tmp_path, "paper_fill", "replay_fill")
    assert eq is False
    assert msg is not None
    assert "note: the paper run was suspended (1 events, 60.0 seconds)" in msg


def test_compare_suspension_note_absent_when_no_suspension(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        "paper_nosusp",
        metrics={"suspended_events": 0, "suspended_seconds": 0.0},
        events=[_order_ev("2026-12-14T05:06:00+00:00", "NSE:EQ:TCS")],
    )
    _write_run(
        tmp_path,
        "replay_nosusp",
        metrics={"suspended_events": 0, "suspended_seconds": 0.0},
        events=[_order_ev("2026-12-14T05:06:00+00:00", "NSE:EQ:INFY")],
    )

    eq, msg = compare_runs(tmp_path, "paper_nosusp", "replay_nosusp")
    assert eq is False
    assert msg is not None
    assert "note: the paper run was suspended" not in msg


def test_compare_suspension_note_absent_when_diff_far_outside_window(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        "paper_far",
        metrics={
            "suspended_events": 1,
            "suspended_seconds": 60.0,
            "risk_events": [
                {
                    "rule": "suspension",
                    "start_time": "2026-12-14T05:06:37+00:00",
                    "end_time": "2026-12-14T05:10:00+00:00",
                    "values": {"suspended_seconds": 60.0},
                }
            ],
        },
        events=[
            {
                "seq": 0,
                "ts_utc": "2026-12-14T05:06:37+00:00",
                "kind": "system.suspended",
                "payload_json": {"seconds": 60.0},
            },
            _order_ev("2026-12-14T07:00:00+00:00", "NSE:EQ:TCS"),
        ],
    )
    _write_run(
        tmp_path,
        "replay_far",
        metrics={"suspended_events": 0},
        events=[_order_ev("2026-12-14T07:00:00+00:00", "NSE:EQ:INFY")],
    )

    eq, msg = compare_runs(tmp_path, "paper_far", "replay_far")
    assert eq is False
    assert msg is not None
    assert "note: the paper run was suspended" not in msg


def test_compare_suspension_note_absent_when_diff_is_signal(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        "paper_sig",
        metrics={
            "suspended_events": 1,
            "suspended_seconds": 975.7,
        },
        events=[
            {
                "seq": 0,
                "ts_utc": "2026-12-14T05:06:37+00:00",
                "kind": "system.suspended",
                "payload_json": {"seconds": 975.7},
            },
            _signal_ev("2026-12-14T05:06:00+00:00", "NSE:EQ:TCS"),
        ],
    )
    _write_run(
        tmp_path,
        "replay_sig",
        metrics={"suspended_events": 0},
        events=[_signal_ev("2026-12-14T05:06:00+00:00", "NSE:EQ:INFY")],
    )

    eq, msg = compare_runs(tmp_path, "paper_sig", "replay_sig")
    assert eq is False
    assert msg is not None
    assert "note: the paper run was suspended" not in msg


def test_compare_suspension_note_respects_custom_grace_param(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        "paper_param",
        metrics={"suspended_events": 1, "suspended_seconds": 30.0},
        events=[
            {
                "seq": 0,
                "ts_utc": "2026-12-14T05:10:00+00:00",
                "kind": "system.suspended",
                "payload_json": {"seconds": 30.0},
            },
            _order_ev("2026-12-14T05:11:00+00:00", "NSE:EQ:TCS"),
        ],
    )
    _write_run(
        tmp_path,
        "replay_param",
        metrics={"suspended_events": 0},
        events=[_order_ev("2026-12-14T05:11:00+00:00", "NSE:EQ:INFY")],
    )

    eq_short, msg_short = compare_runs(
        tmp_path,
        "paper_param",
        "replay_param",
        params={"results.suspension_note_seconds": 10},
    )
    assert eq_short is False
    assert msg_short is not None
    assert "note: the paper run was suspended" not in msg_short

    eq_long, msg_long = compare_runs(
        tmp_path,
        "paper_param",
        "replay_param",
        params={"results.suspension_note_seconds": 120},
    )
    assert eq_long is False
    assert msg_long is not None
    assert "note: the paper run was suspended" in msg_long
