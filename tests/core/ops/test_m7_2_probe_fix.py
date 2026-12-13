"""Tests for M7-2 CP1: probe and benchmark temp-project umask/profile isolation."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.cli.runner import measure_pipeline_overhead
from algodesk.engine.benchmark import run_benchmark_measurement
from algodesk.ops.checks import Severity
from algodesk.ops.runner_checks import check_runner_secrets_permissions
from algodesk.ops.runner_probe import (
    HttpSample,
    OverheadResult,
    format_probe_compare,
    normalize_overhead_result,
    run_probe,
)
from algodesk.ops.runtime import open_runtime

runner = CliRunner()


def _ok_probe(_host: str) -> HttpSample:
    return HttpSample(dns_ms=1.0, connect_ms=2.0, tls_ms=3.0, total_ms=10.0, status_code=200)


def test_probe_overhead_succeeds_under_umask_002_and_runner_profile(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    monkeypatch.setattr("algodesk.ops.runner_probe.probe_https_get", _ok_probe)
    monkeypatch.setattr("algodesk.ops.runner_probe.measure_sntp_offset_ms", lambda *_a, **_kw: 1.0)
    old_umask = os.umask(0o002)
    try:
        ov = measure_pipeline_overhead(tmp_project)
    finally:
        os.umask(old_umask)
    assert ov.measured is True
    assert ov.platform_p95_ms is not None and ov.platform_p95_ms > 0.0

    out = tmp_project / "probe_cp1.json"
    old_umask = os.umask(0o002)
    try:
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
    finally:
        os.umask(old_umask)
    assert res.exit_code == 0, res.output
    assert "offline replay overhead, not a live latency" in res.output
    assert "Bar-close delay" not in res.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert "bar_close_delay_p95_ms" not in data
    assert "bar_close_delay_p95_ms" not in data["overhead"]
    assert data["overhead"]["note"] == "offline replay overhead, not a live latency"


def test_probe_overhead_restores_algodesk_profile_env(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    measure_pipeline_overhead(tmp_project)
    assert os.environ.get("ALGODESK_PROFILE") == "runner"


def test_backtest_benchmark_succeeds_under_umask_002_and_runner_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    old_umask = os.umask(0o002)
    try:
        rep = run_benchmark_measurement(
            symbols_count=2, sessions_count=2, timeframe="1d", profile=False
        )
    finally:
        os.umask(old_umask)
    assert rep.total_bars > 0
    assert rep.elapsed_seconds > 0.0
    assert os.environ.get("ALGODESK_PROFILE") == "runner"


def test_real_project_mode_775_under_runner_profile_still_fails_critical(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    alg_dir = tmp_project / ".algodesk"
    alg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(alg_dir, 0o775)
    assert stat.S_IMODE(alg_dir.stat().st_mode) == 0o775
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        os.chmod(alg_dir, 0o775)
        res = check_runner_secrets_permissions(rt)
    assert res.ok is False
    assert res.severity == Severity.CRITICAL
    assert "0o775" in res.message


@pytest.mark.parametrize(
    "raw_ov",
    [
        None,
        OverheadResult(False, 1.0, bars=10, intents=5),
        OverheadResult(True, 0.0, bars=10, intents=5),
        OverheadResult(True, 1.0, bars=0, intents=5),
        OverheadResult(True, 1.0, bars=10, intents=0),
    ],
)
def test_normalize_overhead_result_invalid_cases(raw_ov: OverheadResult | None) -> None:
    norm = normalize_overhead_result(raw_ov)
    assert norm.measured is False
    assert norm.platform_p95_ms is None


def test_run_probe_json_omits_bar_close_delay_and_compare_omits_row(tmp_project: Path) -> None:
    p1, out1 = run_probe(
        tmp_project,
        samples=1,
        http_probe_fn=_ok_probe,
        sntp_fn=lambda: 1.0,
        overhead_fn=lambda: OverheadResult(True, 0.08, bars=374, intents=6),
    )
    p2, out2 = run_probe(
        tmp_project,
        samples=1,
        http_probe_fn=_ok_probe,
        sntp_fn=lambda: 2.0,
        overhead_fn=lambda: OverheadResult(True, 0.16, bars=374, intents=6),
    )
    assert "bar_close_delay_p95_ms" not in p1
    assert "bar_close_delay_p95_ms" not in p2
    cmp_text = format_probe_compare(out1, out2)
    assert "Platform overhead p95 ms" in cmp_text
    assert "Bar-close delay" not in cmp_text
