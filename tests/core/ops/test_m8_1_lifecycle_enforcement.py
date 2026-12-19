"""Tests for M8-1 lifecycle pre-start enforcement, machinery label, and all config/runs."""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import SafetyViolation
from algodesk.cli.app import app
from algodesk.config.models import RunConfig
from algodesk.ops.checks import build_run_checks
from algodesk.ops.runner_morning import _run_prepare_steps
from algodesk.ops.runtime import open_runtime
from algodesk.registry.conformance import code_hash
from algodesk.results.lifecycle import LifecycleState, LifecycleStore
from algodesk.results.writer import ResultsWriter


def _build_full_tmp_project(
    tmp_path: Path,
    *,
    run_name: str,
    strategy: str,
    mode: str = "paper",
    machinery_test: bool = False,
) -> Path:
    root = tmp_path / "proj"
    real_root = Path(__file__).resolve().parents[3]
    for sub in (
        "config/params",
        "config/profiles",
        "config/runs",
        "config/instruments",
        "config/groups",
        "config/screens",
    ):
        src = real_root / sub
        dst = root / sub
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
    for fname in (
        "platform.toml",
        "corporate_action_purposes.toml",
        "corporate_actions_overrides.toml",
        "secretscan.toml",
        "secretscan_allow.toml",
    ):
        if (real_root / "config" / fname).is_file():
            (root / "config" / fname).write_text(
                (real_root / "config" / fname).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
    (root / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (root / "data" / "state").mkdir(parents=True, exist_ok=True)
    (root / "results").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)

    # Copy plugins
    shutil.copytree(real_root / "plugins", root / "plugins", dirs_exist_ok=True)

    mach_line = "machinery_test = true\n" if machinery_test else ""
    bt_block = (
        '[backtest]\nstart = "2025-01-01"\nend = "2025-01-10"\nfidelity = "bar"\ntimeframe = "1d"\n'
        if mode == "backtest"
        else ""
    )
    (root / "config" / "runs" / f"{run_name}.toml").write_text(
        f"""allocated_capital = 100000

[run]
name = "{run_name}"
mode = "{mode}"

{bt_block}
[data_source]
plugin = "upstox"

[execution_venue]
plugin = "sim"

[fees]
schedule = "zerodha_nse"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "keychain"

[universe]
symbols = ["NSE:EQ:RELIANCE"]

[[strategies]]
plugin = "{strategy}"
risk_profile = "conservative"
{mach_line}params = {{}}
""",
        encoding="utf-8",
    )
    return root


def test_doctor_strategy_lifecycle_refuses_draft_paper_run(tmp_path: Path) -> None:
    root = _build_full_tmp_project(
        tmp_path, run_name="rot_paper", strategy="screen_rotation", mode="paper"
    )
    with open_runtime(root=root, run="rot_paper", ensure=True) as rt:
        checks = build_run_checks(rt, "rot_paper")
        lc = [c for c in checks if c.id == "strategy.lifecycle"]
        assert len(lc) == 1
        res = lc[0].run()
        assert res.ok is False
        assert "screen_rotation" in res.message
        assert "algodesk strategy promote screen_rotation" in (res.fix or "")


def test_doctor_strategy_lifecycle_allows_promoted_paper_run(tmp_path: Path) -> None:
    root = _build_full_tmp_project(
        tmp_path, run_name="rot_paper", strategy="screen_rotation", mode="paper"
    )
    h = code_hash(root / "plugins" / "strategies" / "screen_rotation")
    LifecycleStore(root / "data" / "state" / "strategies.db").record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.PAPER,
        plugin_code_hash=h,
        note="promoted",
        evidence={"plan_hash": "abc"},
        ts="2026-12-16T00:00:00Z",
    )
    with open_runtime(root=root, run="rot_paper", ensure=True) as rt:
        checks = build_run_checks(rt, "rot_paper")
        lc = [c for c in checks if c.id == "strategy.lifecycle"]
        assert len(lc) == 1
        assert lc[0].run().ok is True


def test_doctor_strategy_lifecycle_refuses_machinery_on_non_machinery_plugin(
    tmp_path: Path,
) -> None:
    root = _build_full_tmp_project(
        tmp_path, run_name="rot_mach", strategy="screen_rotation", mode="paper", machinery_test=True
    )
    with open_runtime(root=root, run="rot_mach", ensure=True) as rt:
        checks = build_run_checks(rt, "rot_mach")
        lc = [c for c in checks if c.id == "strategy.lifecycle"]
        assert len(lc) == 1
        res = lc[0].run()
        assert res.ok is False
        assert "lifecycle.machinery_only" in res.message


def test_backtest_mode_not_blocked_by_lifecycle(tmp_path: Path) -> None:
    root = _build_full_tmp_project(
        tmp_path, run_name="rot_bt", strategy="screen_rotation", mode="backtest"
    )
    with open_runtime(root=root, run="rot_bt", ensure=True) as rt:
        checks = build_run_checks(rt, "rot_bt")
        assert [c for c in checks if c.id == "strategy.lifecycle"] == []


def test_run_dry_run_and_runner_morning_refuse_unpromoted_strategy(tmp_path: Path) -> None:
    root = _build_full_tmp_project(
        tmp_path, run_name="rot_paper", strategy="screen_rotation", mode="paper"
    )
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "run", "rot_paper", "--dry-run"])
    assert res.exit_code != 0
    assert "strategy.lifecycle" in res.output or "screen_rotation" in res.output

    with open_runtime(root=root, run="rot_paper", ensure=True) as rt:
        with pytest.raises(SafetyViolation):
            _run_prepare_steps(rt, "rot_paper", rt.effective.run)


def test_results_writer_prints_machinery_label(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    run_id = "demo_paper_fast_1"
    writer = ResultsWriter(run_id=run_id, results_dir=results_dir)
    run_dir = writer.write(
        summary_info={"run_name": "demo_paper_fast", "mode": "paper", "verdict": "PASS"},
        metrics={"trades": 2, "net_pnl": 10.0, "gross_pnl": 12.0, "charges": 2.0},
        trades=[],
        equity_points=[],
        effective_config_text='[[strategies]]\nplugin = "sma_cross"\nmachinery_test = true\n',
        registry_snapshot={"hash": "h", "params": {}},
        manifest_info={"mode": "paper"},
        session_text="Session demo_paper_fast completed.\n",
    )
    assert "machinery test, no lifecycle claim" in (run_dir / "SUMMARY.md").read_text(
        encoding="utf-8"
    )
    assert "machinery test, no lifecycle claim" in (run_dir / "session.md").read_text(
        encoding="utf-8"
    )


def test_all_repo_config_runs_pass_lifecycle_check(tmp_path: Path) -> None:
    """Guard 16 Dec failure class: every paper/shadow run in config/runs passes lifecycle."""
    real_root = Path(__file__).resolve().parents[3]
    run_files = sorted((real_root / "config" / "runs").glob("*.toml"))
    assert len(run_files) >= 1

    # Copy config + plugins into tmp_path once
    root = _build_full_tmp_project(tmp_path, run_name="dummy", strategy="sma_cross", mode="paper")
    for rf in run_files:
        (root / "config" / "runs" / rf.name).write_text(
            rf.read_text(encoding="utf-8"), encoding="utf-8"
        )

    for rf in run_files:
        run_name = rf.stem
        cfg = RunConfig.model_validate(tomllib.loads(rf.read_text(encoding="utf-8")))
        if cfg.run.mode.value in ("paper", "shadow", "live"):
            with open_runtime(root=root, run=run_name, ensure=True) as rt:
                checks = build_run_checks(rt, run_name)
                lc = [c for c in checks if c.id == "strategy.lifecycle"]
                assert len(lc) == 1, f"{rf.name} missing strategy.lifecycle check"
                res = lc[0].run()
                if rf.name == "campaign_rotation.toml":
                    # screen_rotation is draft until owner promotes; verify refusal has promote cmd
                    assert res.ok is False
                    assert "strategy promote" in str(res.fix)
                    from algodesk.api.kinds import PluginKind
                    from algodesk.results.lifecycle import LifecycleState, LifecycleStore

                    sr_hash = str(rt.plugins.info(PluginKind.STRATEGY, "screen_rotation").code_hash)
                    store = LifecycleStore(root / "data" / "state" / "strategies.db")
                    store.record_transition(
                        plugin_name="screen_rotation",
                        to_state=LifecycleState.BACKTESTED,
                        plugin_code_hash=sr_hash,
                        note="ok",
                        evidence={"run_id": "bt1"},
                    )
                    store.record_transition(
                        plugin_name="screen_rotation",
                        to_state=LifecycleState.PAPER,
                        plugin_code_hash=sr_hash,
                        note="ok",
                        evidence={"plan": "config/campaigns/rotation_nifty50_c1.toml"},
                    )
                    res_after = lc[0].run()
                    assert res_after.ok is True, (
                        f"{rf.name} failed after promote: {res_after.message}"
                    )
                else:
                    assert res.ok is True, f"{rf.name} failed strategy.lifecycle: {res.message}"
