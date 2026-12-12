"""Tests for M7-4 runner probe and probe --compare."""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import ConfigError, DataError
from algodesk.api.market import InstrumentId, Tick
from algodesk.cli.app import app
from algodesk.data.manifest import DataManifest
from algodesk.data.recorder import Recorder
from algodesk.ops.runner_probe import (
    HttpSample,
    OverheadResult,
    collect_memory_stats,
    format_probe_compare,
    measure_session_feed_delay,
    measure_sntp_offset_ms,
    normalize_overhead_result,
    percentile,
    run_probe,
)

runner = CliRunner()


def _ok_probe(host: str) -> HttpSample:
    base = 3.0 if "kite" in host else 6.0
    return HttpSample(
        dns_ms=1.0, connect_ms=base, tls_ms=8.0, total_ms=base + 30.0, status_code=200
    )


def _failing_probe(host: str) -> HttpSample:
    return HttpSample(
        dns_ms=0.0,
        connect_ms=0.0,
        tls_ms=0.0,
        total_ms=5.0,
        status_code=0,
        error="Name or service not known",
    )


def test_percentile_empty_and_populated() -> None:
    assert percentile([], 0.5) is None
    assert percentile([10.0, 20.0, 30.0, 40.0], 0.50) == 30.0
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.95) == 5.0


def test_collect_memory_stats_has_positive_rss_and_total() -> None:
    mem = collect_memory_stats()
    assert mem["probe_rss_mb"] is not None and mem["probe_rss_mb"] > 0
    assert mem["total_mb"] is not None and mem["total_mb"] > 0


def test_normalize_overhead_result_honest_null() -> None:
    res = normalize_overhead_result(OverheadResult(True, 1.25, 0.5, bars=10, intents=2))
    assert res.measured is True
    assert res.platform_p95_ms == 1.25
    zero_intents = normalize_overhead_result(OverheadResult(True, 1.25, 0.5, bars=10, intents=0))
    assert zero_intents.measured is False
    assert zero_intents.platform_p95_ms is None


def test_measure_sntp_offset_offline_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("network disabled")

    monkeypatch.setattr(socket.socket, "sendto", _boom)
    assert measure_sntp_offset_ms() is None


def test_run_probe_writes_json_without_ip_hostname_or_tokens(tmp_project: Path) -> None:
    payload, out_path = run_probe(
        tmp_project,
        hosts=("api.kite.trade", "api.upstox.com"),
        samples=5,
        http_probe_fn=_ok_probe,
        sntp_fn=lambda: 1.5,
    )
    assert out_path.is_file()
    assert out_path.name.startswith("probe_runner_")
    assert payload["disclaimer"] == "these are read timings, not order timings"
    assert payload["clock_offset_ms"] == 1.5
    assert payload["platform_overhead_p95_ms"] is None
    assert payload["overhead"]["measured"] is False
    assert set(payload["machine"].keys()) == {"architecture", "cores", "ram_total_mb"}
    raw = out_path.read_text(encoding="utf-8")
    assert socket.gethostname() not in raw
    assert "token" not in raw.lower()
    assert len(payload["hosts"]) == 2
    assert payload["hosts"][0]["ok_samples"] == 5
    assert payload["hosts"][0]["connect_p50_ms"] == 3.0


def test_run_probe_unreachable_host_records_error_cleanly(tmp_project: Path) -> None:
    def _mixed(host: str) -> HttpSample:
        return _failing_probe(host) if "upstox" in host else _ok_probe(host)

    payload, _ = run_probe(
        tmp_project,
        hosts=("api.kite.trade", "api.upstox.com"),
        samples=3,
        http_probe_fn=_mixed,
        sntp_fn=lambda: None,
    )
    kite, upstox = payload["hosts"]
    assert kite["ok_samples"] == 3
    assert upstox["ok_samples"] == 0
    assert upstox["connect_p50_ms"] is None
    assert len(upstox["errors"]) == 3


def test_run_probe_invalid_samples_raises(tmp_project: Path) -> None:
    with pytest.raises(DataError, match="Invalid --samples"):
        run_probe(tmp_project, samples=0, http_probe_fn=_ok_probe, sntp_fn=lambda: 0.0)


def test_run_probe_with_session_computes_feed_delay_per_exchange(tmp_project: Path) -> None:
    sess_id = "demo_observe_20261211_093000_xyz"
    rdir = tmp_project / "results" / sess_id
    rdir.mkdir(parents=True)
    t0 = datetime(2026, 12, 11, 4, 0, 0, tzinfo=UTC)
    (rdir / "metrics.json").write_text(
        json.dumps(
            {
                "date": "2026-12-11",
                "first_tick_recv_utc": (t0 + timedelta(milliseconds=5)).isoformat(),
                "last_tick_recv_utc": (t0 + timedelta(seconds=10)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    man = DataManifest(tmp_project / "data" / "state" / "data_manifest.db")
    try:
        rec = Recorder(tmp_project / "data", manifest=man, session_id=sess_id)
        for inst_str, delay_ms in (("NSE:EQ:RELIANCE", 12), ("MCX:FUT:GOLD:2026-12-04", 120)):
            inst = InstrumentId(inst_str)
            for i in range(1, 5):
                ts = t0 + timedelta(seconds=i)
                rec.on_market_event(
                    Tick(
                        instrument=inst,
                        exch_ts=ts,
                        recv_ts=ts + timedelta(milliseconds=delay_ms + i),
                        ltp=Decimal("2500.0"),
                        ltq=1,
                        volume=100,
                    ),
                    seq=i if inst_str.startswith("NSE") else i + 10,
                )
        rec.close()
        rec.compact("2026-12-11")
    finally:
        man.close()

    custom_json = tmp_project / "probe_out.json"
    payload, out_path = run_probe(
        tmp_project,
        samples=2,
        session_id=sess_id,
        json_path=custom_json,
        http_probe_fn=_ok_probe,
        sntp_fn=lambda: 1.0,
    )
    assert out_path == custom_json
    fd = payload["feed_delay_by_exchange"]
    assert "NSE" in fd and "MCX" in fd
    assert fd["NSE"]["p50_ms"] < fd["MCX"]["p50_ms"]
    assert fd["MCX"]["p99_ms"] >= fd["MCX"]["p95_ms"] >= fd["MCX"]["p50_ms"]


def test_measure_session_feed_delay_missing_session_raises(tmp_project: Path) -> None:
    with pytest.raises(ConfigError, match="Session directory not found"):
        measure_session_feed_delay(
            tmp_project, tmp_project / "data", tmp_project / "results", "no_such_run"
        )


def test_format_probe_compare_table_and_disclaimer(tmp_path: Path) -> None:
    a = {
        "machine": {"architecture": "arm64", "cores": 8, "ram_total_mb": 16384.0},
        "memory": {"total_mb": 16384.0, "probe_rss_mb": 42.0},
        "clock_offset_ms": 2.0,
        "platform_overhead_p95_ms": 0.08,
        "hosts": [
            {
                "host": "api.kite.trade",
                "connect_p50_ms": 50.0,
                "total_p50_ms": 180.0,
                "total_p95_ms": 240.0,
            }
        ],
    }
    b = {
        "machine": {"architecture": "x86_64", "cores": 1, "ram_total_mb": 951.0},
        "memory": {"total_mb": 951.0, "probe_rss_mb": 38.0},
        "clock_offset_ms": 1.0,
        "platform_overhead_p95_ms": 0.16,
        "hosts": [
            {
                "host": "api.kite.trade",
                "connect_p50_ms": 2.5,
                "total_p50_ms": 45.0,
                "total_p95_ms": 60.0,
            }
        ],
    }
    pa = tmp_path / "mac.json"
    pb = tmp_path / "srv.json"
    pa.write_text(json.dumps(a), encoding="utf-8")
    pb.write_text(json.dumps(b), encoding="utf-8")

    table = format_probe_compare(pa, pb)
    assert "arm64" in table and "x86_64" in table
    assert "20.00x" in table  # 50.0 / 2.5
    assert "4.00x" in table  # 180.0 / 45.0
    assert "these are read timings, not order timings" in table


def test_format_probe_compare_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Probe JSON file not found"):
        format_probe_compare(tmp_path / "a.json", tmp_path / "b.json")


def test_cli_runner_probe_and_compare(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("algodesk.ops.runner_probe.probe_https_get", _ok_probe)
    monkeypatch.setattr("algodesk.ops.runner_probe.measure_sntp_offset_ms", lambda: 1.2)

    p1 = tmp_project / "p1.json"
    p2 = tmp_project / "p2.json"
    r1 = runner.invoke(
        app, ["--root", str(tmp_project), "runner", "probe", "--samples", "2", "--json", str(p1)]
    )
    assert r1.exit_code == 0, r1.output
    assert "these are read timings, not order timings" in r1.output

    r2 = runner.invoke(
        app, ["--root", str(tmp_project), "runner", "probe", "--samples", "2", "--json", str(p2)]
    )
    assert r2.exit_code == 0, r2.output

    rc = runner.invoke(
        app, ["--root", str(tmp_project), "runner", "probe", "--compare", str(p1), str(p2)]
    )
    assert rc.exit_code == 0, rc.output
    assert "these are read timings, not order timings" in rc.output


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("results/run_a/metrics.json", True),
        ("results/run_a/trades.csv", True),
        ("data/ticks/exchange=NSE/segment=EQ/symbol=TCS/date=2026-12-11/day.parquet", True),
        ("data/backup/2026-12-11/journal.db", True),
        ("data/backup/2026-12-11/journal.db.sha256", True),
        ("data/state/journal.db", False),
        ("data/state/data_manifest.db", False),
        ("data/state/results_index.db", False),
        ("data/state/params.db", False),
        ("data/state/recon_state.json", False),
        ("data/runner_inbox/runner/results/a/metrics.json", False),
        ("results/orphan.json", False),
    ],
)
def test_allowlist_matrix(rel_path: str, expected: bool) -> None:
    from algodesk.ops.runner_sync import is_allowed_manifest_relpath

    assert is_allowed_manifest_relpath(rel_path) is expected


def test_parse_what_filter_invalid_raises() -> None:
    from algodesk.ops.runner_sync import parse_what_filter

    with pytest.raises(DataError, match="Invalid --what"):
        parse_what_filter("ticks,secrets")


def test_backup_db_skips_absent_dbs(tmp_project: Path) -> None:
    from algodesk.ops.runner_sync import backup_runner_dbs

    summary = backup_runner_dbs(tmp_project)
    assert all(f.status == "skipped (absent)" for f in summary.files)
