"""Tests for M8-1 `strategy` CLI commands and promotion gates."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.registry.conformance import code_hash
from algodesk.results.index import ResultsIndex
from algodesk.results.lifecycle import LifecycleState, LifecycleStore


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

    # Copy sma_cross and screen_rotation strategy plugins
    for strat_name in ("sma_cross", "screen_rotation"):
        src_dir = real_root / "plugins" / "strategies" / strat_name
        dst_dir = root / "plugins" / "strategies" / strat_name
        shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)

    return root


def _seed_backtest_run(
    root: Path,
    *,
    run_id: str,
    strategy: str,
    plugin_hash: str,
    trades: int = 40,
    readiness_problems: list[Any] | None = None,
    with_oos: bool = True,
    trial_number: int | None = 1,
    fee_fallback: int = 0,
) -> Path:
    run_dir = root / "results" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "mode": "backtest",
        "strategy": strategy,
        "plugin_versions": {strategy: {"version": "0.1.0", "hash": plugin_hash}},
        "result_hash": "rh_1",
        "verdict": "PASS",
    }
    if trial_number is not None:
        manifest["trial_number"] = trial_number
        manifest["trial"] = trial_number
        manifest["study"] = f"{strategy}_study"
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    metrics: dict[str, Any] = {
        "mode": "backtest",
        "strategy": strategy,
        "trades": trades,
        "net_pnl": 1200.0,
        "win_rate": 55.0,
        "max_drawdown": 4.5,
        "cagr": 12.0,
        "sharpe": 1.4,
    }
    if with_oos:
        metrics["out_of_sample"] = {"net_pnl": 400.0, "trades": 15}
    if trial_number is not None:
        metrics["trial_number"] = trial_number
    if fee_fallback > 0:
        metrics["fees.fallback_used"] = fee_fallback
    (run_dir / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")

    readiness = {
        "version": 1,
        "problems": readiness_problems if readiness_problems is not None else [],
        "warnings": [],
    }
    (run_dir / "readiness.json").write_text(json.dumps(readiness), encoding="utf-8")
    (run_dir / "SUMMARY.md").write_text("Verdict: PASS.\n", encoding="utf-8")

    idx = ResultsIndex(root / "data" / "state" / "results_index.db")
    idx.upsert_run(run_dir)
    return run_dir


def _write_plan(
    root: Path, *, strategy: str = "screen_rotation", risk_profile: str = "swing"
) -> Path:
    plan_path = root / "config" / "campaigns" / f"{strategy}_c1.toml"
    plan_path.write_text(
        f"""name = "{strategy}_c1"
strategy = "{strategy}"
run = "rotation_paper_c1"
risk_profile = "{risk_profile}"
min_sessions = 20
min_trades = 30
min_rebalances = 2

[criteria]
completed_sessions_pct = 95
unhandled_exceptions = 0
replay_equal_pct = 100
signal_agreement_pct = 90
median_entry_slippage_bps_max = 10
hard_limit_breaches = 0
unreviewed_blocks = 0
""",
        encoding="utf-8",
    )
    return plan_path


def test_strategy_status_lists_all_and_json(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "strategy", "status"])
    assert res.exit_code == 0, res.output
    assert "screen_rotation" in res.output
    assert "sma_cross" in res.output
    assert "machinery_only" in res.output

    res_json = runner.invoke(
        app, ["--root", str(root), "--json", "strategy", "status", "screen_rotation"]
    )
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert len(data) == 1
    assert data[0]["strategy"] == "screen_rotation"
    assert data[0]["effective_state"] == "draft"


def test_strategy_status_unknown_plugin_fails(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "strategy", "status", "no_such_strat"])
    assert res.exit_code != 0


def test_strategy_evidence_shows_present_and_missing(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    h = code_hash(root / "plugins" / "strategies" / "screen_rotation")
    _seed_backtest_run(root, run_id="bt_1", strategy="screen_rotation", plugin_hash=h, trades=50)
    plan_path = _write_plan(root)

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "evidence",
            "screen_rotation",
            "--run",
            "bt_1",
            "--plan",
            str(plan_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "Missing: none" in res.output
    assert "not available until M8-4" not in res.output
    assert "--campaign <NAME>" in res.output
    assert "M9 gates, PRD 8.5" in res.output


def test_strategy_promote_machinery_refused(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "sma_cross",
            "--to",
            "backtested",
            "--note",
            "test",
        ],
    )
    assert res.exit_code != 0
    assert "machinery" in res.output.lower()


def test_strategy_promote_to_live_always_refused(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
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
            "live",
            "--note",
            "try live",
            "--override",
            "force",
        ],
        input="OVERRIDE screen_rotation\n",
    )
    assert res.exit_code != 0
    assert "M9 gates, PRD 8.5" in res.output


def test_strategy_promote_draft_to_backtested_gates(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    h = code_hash(root / "plugins" / "strategies" / "screen_rotation")
    runner = CliRunner()

    # Missing readiness problems -> fails
    _seed_backtest_run(
        root,
        run_id="bt_bad_ready",
        strategy="screen_rotation",
        plugin_hash=h,
        readiness_problems=["gap"],
    )
    res_bad = runner.invoke(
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
            "bt_bad_ready",
            "--note",
            "try",
        ],
    )
    assert res_bad.exit_code != 0
    assert "readiness" in res_bad.output.lower()

    # Missing OOS -> fails
    _seed_backtest_run(
        root, run_id="bt_no_oos", strategy="screen_rotation", plugin_hash=h, with_oos=False
    )
    res_oos = runner.invoke(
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
            "bt_no_oos",
            "--note",
            "try",
        ],
    )
    assert res_oos.exit_code != 0
    assert "out_of_sample" in res_oos.output

    # Missing trial_number -> fails
    _seed_backtest_run(
        root, run_id="bt_no_trial", strategy="screen_rotation", plugin_hash=h, trial_number=None
    )
    res_tr = runner.invoke(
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
            "bt_no_trial",
            "--note",
            "try",
        ],
    )
    assert res_tr.exit_code != 0
    assert "trial_number" in res_tr.output

    # Fee fallback & low trades require explicit flags
    _seed_backtest_run(
        root,
        run_id="bt_flags",
        strategy="screen_rotation",
        plugin_hash=h,
        trades=5,
        fee_fallback=3,
    )
    res_fb = runner.invoke(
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
            "bt_flags",
            "--note",
            "try",
        ],
    )
    assert res_fb.exit_code != 0
    assert "--accept-fee-fallback" in res_fb.output
    assert "--ack-low-trades" in res_fb.output

    # With both flags -> succeeds and stores verbatim ack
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
            "bt_flags",
            "--accept-fee-fallback",
            "--ack-low-trades",
            "swing rebalance has 5 trades in short window",
            "--note",
            "validated",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    rec = LifecycleStore(root / "data" / "state" / "strategies.db").get("screen_rotation")
    assert rec is not None
    assert rec.state == LifecycleState.BACKTESTED
    assert rec.evidence["ack_low_trades"] == "swing rebalance has 5 trades in short window"
    assert rec.evidence["accept_fee_fallback"] is True


def test_strategy_promote_backtested_to_paper_and_hash_drift(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    h = code_hash(root / "plugins" / "strategies" / "screen_rotation")
    _seed_backtest_run(root, run_id="bt_ok", strategy="screen_rotation", plugin_hash=h, trades=50)
    _write_plan(root)
    runner = CliRunner()

    # Promote to backtested
    res1 = runner.invoke(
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
            "bt_ok",
            "--note",
            "bt pass",
        ],
    )
    assert res1.exit_code == 0, res1.output

    # Bad risk profile in plan -> fails
    bad_plan = _write_plan(root, risk_profile="nonexistent_profile")
    res_bad_plan = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "paper",
            "--plan",
            str(bad_plan),
            "--note",
            "paper",
        ],
    )
    assert res_bad_plan.exit_code != 0
    assert "risk profile" in res_bad_plan.output.lower()

    # Valid plan -> succeeds
    good_plan = _write_plan(root, risk_profile="swing")
    res2 = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "paper",
            "--plan",
            str(good_plan),
            "--note",
            "start paper c1",
        ],
    )
    assert res2.exit_code == 0, res2.output
    rec = LifecycleStore(root / "data" / "state" / "strategies.db").get("screen_rotation")
    assert rec is not None
    assert rec.state == LifecycleState.PAPER
    assert "plan_hash" in rec.evidence

    # Modify plugin file -> effective state drops to "needs re-promotion"
    strat_file = root / "plugins" / "strategies" / "screen_rotation" / "plugin.py"
    strat_file.write_text(strat_file.read_text(encoding="utf-8") + "\n# edit\n", encoding="utf-8")
    res_st = runner.invoke(app, ["--root", str(root), "strategy", "status", "screen_rotation"])
    assert res_st.exit_code == 0
    assert "needs re-promotion" in res_st.output


def test_strategy_promote_live_candidate_requires_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_tmp_project(tmp_path)
    runner = CliRunner()

    res_refuse = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "live_candidate",
            "--note",
            "try",
        ],
    )
    assert res_refuse.exit_code != 0
    assert "not available until M8-4" not in res_refuse.output
    assert "must be current 'paper'" in res_refuse.output

    # Wrong typed phrase -> fails
    res_wrong_phrase = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "live_candidate",
            "--note",
            "emergency",
            "--override",
            "owner approved",
        ],
        input="WRONG PHRASE\n",
    )
    assert res_wrong_phrase.exit_code != 0

    # Correct typed phrase -> succeeds, journals lifecycle.override, best-effort telegram
    res_ok = runner.invoke(
        app,
        [
            "--root",
            str(root),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "live_candidate",
            "--note",
            "emergency",
            "--override",
            "owner approved",
        ],
        input="OVERRIDE screen_rotation\n",
    )
    assert res_ok.exit_code == 0, res_ok.output

    with sqlite3.connect(root / "data" / "state" / "journal.db") as conn:
        kinds = [row[0] for row in conn.execute("SELECT kind FROM events").fetchall()]
    assert "lifecycle.override" in kinds


def test_strategy_demote_and_retire(tmp_path: Path) -> None:
    root = _make_tmp_project(tmp_path)
    h = code_hash(root / "plugins" / "strategies" / "screen_rotation")
    _seed_backtest_run(root, run_id="bt_ok", strategy="screen_rotation", plugin_hash=h, trades=50)
    plan_path = _write_plan(root)
    runner = CliRunner()

    assert (
        runner.invoke(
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
                "bt_ok",
                "--note",
                "bt",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app,
            [
                "--root",
                str(root),
                "strategy",
                "promote",
                "screen_rotation",
                "--to",
                "paper",
                "--plan",
                str(plan_path),
                "--note",
                "paper",
            ],
        ).exit_code
        == 0
    )

    res_dem = runner.invoke(
        app,
        ["--root", str(root), "strategy", "demote", "screen_rotation", "--reason", "drawdown"],
    )
    assert res_dem.exit_code == 0, res_dem.output
    store = LifecycleStore(root / "data" / "state" / "strategies.db")
    assert store.get("screen_rotation").state == LifecycleState.BACKTESTED  # type: ignore[union-attr]

    res_ret = runner.invoke(
        app,
        ["--root", str(root), "strategy", "retire", "screen_rotation", "--reason", "replaced"],
    )
    assert res_ret.exit_code == 0, res_ret.output
    assert store.get("screen_rotation").state == LifecycleState.RETIRED  # type: ignore[union-attr]
    # Cannot demote retired
    res_dem2 = runner.invoke(
        app,
        ["--root", str(root), "strategy", "demote", "screen_rotation", "--reason", "x"],
    )
    assert res_dem2.exit_code != 0
