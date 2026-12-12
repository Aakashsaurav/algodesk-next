"""Tests for M7-4b honest runner probe overhead measurement and JSON schema."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.cli.runner import measure_pipeline_overhead
from algodesk.ops.runner_probe import (
    HttpSample,
    OverheadResult,
    format_probe_compare,
    normalize_overhead_result,
    run_probe,
)

runner = CliRunner()


def _ok_probe(host: str) -> HttpSample:
    return HttpSample(dns_ms=1.0, connect_ms=3.0, tls_ms=8.0, total_ms=33.0, status_code=200)


def test_probe_without_overhead_sets_null_and_prints_hint(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("algodesk.ops.runner_probe.probe_https_get", _ok_probe)
    monkeypatch.setattr("algodesk.ops.runner_probe.measure_sntp_offset_ms", lambda: 1.0)
    out = tmp_project / "probe_no_oh.json"
    res = runner.invoke(
        app,
        ["--root", str(tmp_project), "runner", "probe", "--samples", "1", "--json", str(out)],
    )
    assert res.exit_code == 0, res.output
    assert "not measured (use --overhead)" in res.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["platform_overhead_p95_ms"] is None
    assert data["bar_close_delay_p95_ms"] is None
    assert data["overhead"]["requested"] is False
    assert data["overhead"]["measured"] is False


def test_probe_no_intents_maps_to_null_and_not_measured(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("algodesk.ops.runner_probe.probe_https_get", _ok_probe)
    monkeypatch.setattr("algodesk.ops.runner_probe.measure_sntp_offset_ms", lambda: 1.0)
    monkeypatch.setattr(
        "algodesk.cli.runner.measure_pipeline_overhead",
        lambda _root: normalize_overhead_result(OverheadResult(True, 2.5, 1.0, bars=20, intents=0)),
    )
    out = tmp_project / "probe_zero_intents.json"
    res = runner.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "runner",
            "probe",
            "--overhead",
            "--samples",
            "1",
            "--json",
            str(out),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "not measured" in res.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["platform_overhead_p95_ms"] is None
    assert data["bar_close_delay_p95_ms"] is None
    assert data["overhead"]["measured"] is False
    assert data["overhead"]["bars"] == 20
    assert data["overhead"]["intents"] == 0


def test_probe_no_bars_maps_to_null_and_not_measured(tmp_project: Path) -> None:
    payload, _ = run_probe(
        tmp_project,
        samples=1,
        http_probe_fn=_ok_probe,
        sntp_fn=lambda: 1.0,
        overhead_fn=lambda: OverheadResult(True, 3.0, 1.0, bars=0, intents=2),
    )
    assert payload["platform_overhead_p95_ms"] is None
    assert payload["bar_close_delay_p95_ms"] is None
    assert payload["overhead"]["measured"] is False


def test_probe_with_real_overhead_fixture_positive_p95_bars_and_intents(
    tmp_project: Path,
) -> None:
    ov = measure_pipeline_overhead(tmp_project)
    assert ov.measured is True
    assert ov.bars > 0
    assert ov.intents > 0
    assert ov.platform_p95_ms is not None and ov.platform_p95_ms > 0.0
    assert ov.bar_close_delay_p95_ms is not None and ov.bar_close_delay_p95_ms >= 0.0


def test_probe_compare_prints_na_for_null_side(tmp_path: Path) -> None:
    a = {
        "machine": {"architecture": "arm64", "cores": 8, "ram_total_mb": 16384.0},
        "memory": {"total_mb": 16384.0, "probe_rss_mb": 42.0},
        "clock_offset_ms": 2.0,
        "platform_overhead_p95_ms": None,
        "bar_close_delay_p95_ms": None,
        "hosts": [],
    }
    b = {
        "machine": {"architecture": "x86_64", "cores": 1, "ram_total_mb": 951.0},
        "memory": {"total_mb": 951.0, "probe_rss_mb": 38.0},
        "clock_offset_ms": 1.0,
        "platform_overhead_p95_ms": 4.94,
        "bar_close_delay_p95_ms": 12.5,
        "hosts": [],
    }
    pa = tmp_path / "a.json"
    pb = tmp_path / "b.json"
    pa.write_text(json.dumps(a), encoding="utf-8")
    pb.write_text(json.dumps(b), encoding="utf-8")

    table = format_probe_compare(pa, pb)
    assert "n/a" in table
    assert "4.94" in table
    assert "12.50" in table


def test_probe_json_schema_carries_null_never_zero(tmp_project: Path) -> None:
    payload, out = run_probe(
        tmp_project,
        samples=1,
        http_probe_fn=_ok_probe,
        sntp_fn=lambda: None,
        overhead_fn=None,
    )
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert raw["platform_overhead_p95_ms"] is None
    assert raw["bar_close_delay_p95_ms"] is None
    assert set(raw["overhead"].keys()) == {
        "requested",
        "measured",
        "platform_p95_ms",
        "bar_close_delay_p95_ms",
        "bars",
        "intents",
    }
    assert payload["overhead"] == raw["overhead"]
