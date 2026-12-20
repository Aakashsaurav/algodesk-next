"""Tests for M8-1b: real-run strategy identity, evidence checking, and `strategy evidence --run`."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.registry.conformance import code_hash
from algodesk.results.index import ResultsIndex
from algodesk.results.lifecycle import (
    LifecycleState,
    LifecycleStore,
    evaluate_backtest_evidence,
)

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "backtest_runs"
RUN_5D = "rotation_5d_bt_backtest_20261219_161449_5c9146"
RUN_1D = "rotation_1d_bt_backtest_20261219_044122_e5ba82"


def _make_tmp_project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "config" / "params").mkdir(parents=True)
    (root / "config" / "campaigns").mkdir(parents=True)
    (root / "config" / "runs").mkdir(parents=True)
    (root / "data" / "state").mkdir(parents=True)
    (root / "results").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)

    real_root = Path(__file__).resolve().parents[3]
    (root / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (root / "config" / "platform.toml").write_text(
        (real_root / "config" / "platform.toml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    for p_name in ("core.toml", "report.toml", "risk_profiles.toml", "lifecycle.toml"):
        src = real_root / "config" / "params" / p_name
        if src.is_file():
            (root / "config" / "params" / p_name).write_text(
                src.read_text(encoding="utf-8"), encoding="utf-8"
            )

    for strat_name in ("sma_cross", "screen_rotation"):
        src_dir = real_root / "plugins" / "strategies" / strat_name
        if src_dir.is_dir():
            shutil.copytree(
                src_dir, root / "plugins" / "strategies" / strat_name, dirs_exist_ok=True
            )

    # Add a second non-machinery strategy plugin in tmp_path to test cross-strategy refusal
    other_dir = root / "plugins" / "strategies" / "other_strat"
    shutil.copytree(root / "plugins" / "strategies" / "screen_rotation", other_dir)
    pt = other_dir / "plugin.toml"
    pt.write_text(
        pt.read_text(encoding="utf-8").replace('name = "screen_rotation"', 'name = "other_strat"'),
        encoding="utf-8",
    )

    return root


def _copy_fixture_run(root: Path, run_id: str, *, index_run: bool = True) -> Path:
    src = FIXTURES_DIR / run_id
    dst = root / "results" / run_id
    shutil.copytree(src, dst, dirs_exist_ok=True)
    if index_run:
        idx = ResultsIndex(root / "data" / "state" / "results_index.db")
        assert idx.upsert_run(dst) is True
    return dst


def _index_strategy_col(root: Path, run_id: str) -> str:
    with sqlite3.connect(root / "data" / "state" / "results_index.db") as conn:
        row = conn.execute(
            "SELECT strategy FROM results_index WHERE run_id = ?", (run_id,)
        ).fetchone()
    assert row is not None
    return str(row[0])


def test_promote_5d_real_fixture_passes_despite_rotation_in_index(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_5D)
    assert _index_strategy_col(root, RUN_5D) == "rotation"

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "Evidence for campaign rotation_nifty50_c1",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "Promoted 'screen_rotation' -> backtested" in res.output

    rec = LifecycleStore(root / "data" / "state" / "strategies.db").get("screen_rotation")
    assert rec is not None
    assert rec.state == LifecycleState.BACKTESTED
    assert rec.evidence["run_id"] == RUN_5D
    assert rec.evidence["closed_round_trips"] == 41
    assert rec.evidence["trial_number"] == 16
    assert rec.evidence["study"] == "rotation_nifty50"


def test_promote_1d_real_fixture_requires_ack_low_trades_then_passes(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_1D)
    assert _index_strategy_col(root, RUN_1D) == "rotation"

    runner = CliRunner()
    res_fail = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_1D,
            "--accept-fee-fallback",
            "--note",
            "try 1d",
        ],
    )
    assert res_fail.exit_code != 0
    assert "closed_round_trips=21 < report.min_trades=30" in res_fail.output

    res_ok = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_1D,
            "--accept-fee-fallback",
            "--ack-low-trades",
            "Fewer than 30 round trips; process test only",
            "--note",
            "Evidence 1d",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    rec = LifecycleStore(root / "data" / "state" / "strategies.db").get("screen_rotation")
    assert rec is not None
    assert rec.state == LifecycleState.BACKTESTED
    assert rec.evidence["closed_round_trips"] == 21


def test_refuses_sma_cross_for_screen_rotation_run(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_5D)
    sma_hash = code_hash(root / "plugins" / "strategies" / "sma_cross")

    ev, _ = evaluate_backtest_evidence(
        results_dir=root / "results",
        index_db_path=root / "data" / "state" / "results_index.db",
        plugin_name="sma_cross",
        current_code_hash=sma_hash,
        run_id=RUN_5D,
        min_trades=30,
        accept_fee_fallback=True,
    )
    assert not ev.ok
    assert any("do not include 'sma_cross'" in m for m in ev.missing)


def test_cli_promote_refuses_other_strategy_on_screen_rotation_run(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_5D)
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "other_strat",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "wrong strategy",
        ],
    )
    assert res.exit_code != 0
    assert "do not include 'other_strat'" in res.output


def test_promote_refuses_stale_plugin_hash(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D)
    man_path = run_dir / "manifest.json"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    man["plugin_versions"]["screen_rotation"]["hash"] = "0" * 64
    man_path.write_text(json.dumps(man), encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "stale",
        ],
    )
    assert res.exit_code != 0
    assert "does not match current 'screen_rotation' hash" in res.output


def test_promote_refuses_missing_readiness(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D)
    (run_dir / "readiness.json").unlink()

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "no readiness",
        ],
    )
    assert res.exit_code != 0
    assert "readiness.json missing" in res.output


def test_promote_refuses_failed_readiness_problems(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D)
    rd_path = run_dir / "readiness.json"
    rd = json.loads(rd_path.read_text(encoding="utf-8"))
    rd["problems"] = ["missing bars"]
    rd_path.write_text(json.dumps(rd), encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "bad readiness",
        ],
    )
    assert res.exit_code != 0
    assert "readiness check failed" in res.output


def test_promote_refuses_missing_out_of_sample(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D)
    m_path = run_dir / "metrics.json"
    m = json.loads(m_path.read_text(encoding="utf-8"))
    m.pop("out_of_sample", None)
    m_path.write_text(json.dumps(m), encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "no oos",
        ],
    )
    assert res.exit_code != 0
    assert "out_of_sample block missing" in res.output


def test_promote_refuses_missing_trial_number(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D)
    for fname in ("metrics.json", "manifest.json"):
        p = run_dir / fname
        d = json.loads(p.read_text(encoding="utf-8"))
        d.pop("trial_number", None)
        d.pop("trial", None)
        p.write_text(json.dumps(d), encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "no trial",
        ],
    )
    assert res.exit_code != 0
    assert "trial_number missing" in res.output


def test_promote_refuses_fee_fallback_without_flag(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_5D)

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--note",
            "no fee flag",
        ],
    )
    assert res.exit_code != 0
    assert "fees.fallback_used=20" in res.output
    assert "--accept-fee-fallback" in res.output


def test_promote_refuses_non_backtest_run_type(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D, index_run=False)
    for fname in ("manifest.json", "metrics.json"):
        p = run_dir / fname
        d: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
        d["mode"] = "paper"
        p.write_text(json.dumps(d), encoding="utf-8")
    ResultsIndex(root / "data" / "state" / "results_index.db").upsert_run(run_dir)

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "paper run",
        ],
    )
    assert res.exit_code != 0
    assert "expected 'backtest'" in res.output


def test_promote_refuses_missing_manifest_or_metrics(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    run_dir = _copy_fixture_run(root, RUN_5D)
    (run_dir / "manifest.json").unlink()

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "backtested",
            "--run",
            RUN_5D,
            "--accept-fee-fallback",
            "--note",
            "no manifest",
        ],
    )
    assert res.exit_code != 0
    assert "manifest.json missing" in res.output


def test_strategy_evidence_run_option_5d_prints_present_and_missing_read_only(
    tmp_path: Path,
) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_5D)

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--root", str(root), "strategy", "evidence", "screen_rotation", "--run", RUN_5D],
    )
    assert res.exit_code == 0, res.output
    assert "Present:" in res.output
    assert '"strategies": ["screen_rotation"]' in res.output
    assert '"closed_round_trips": 41' in res.output
    assert '"trial_number": 16' in res.output
    assert '"study": "rotation_nifty50"' in res.output
    assert f"Missing: fees.fallback_used=20 in {RUN_5D}/metrics.json" in res.output
    # Must not mutate lifecycle state
    assert LifecycleStore(root / "data" / "state" / "strategies.db").get("screen_rotation") is None


def test_strategy_evidence_run_option_1d_shows_fee_fallback_and_low_round_trips(
    tmp_path: Path,
) -> None:
    root = _make_tmp_project(tmp_path)
    _copy_fixture_run(root, RUN_1D)

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--root", str(root), "strategy", "evidence", "screen_rotation", "--run", RUN_1D],
    )
    assert res.exit_code == 0, res.output
    assert "Present:" in res.output
    assert '"closed_round_trips": 21' in res.output
    assert f"fees.fallback_used=7 in {RUN_1D}/metrics.json" in res.output
    assert "closed_round_trips=21 < report.min_trades=30" in res.output
