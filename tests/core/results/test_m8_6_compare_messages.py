"""M8-6 CP2 tests: results compare manifest diff messages, new-field detection, scrubbing."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.results.compare import compare_backtest_manifests


def _write_bt_run(
    root: Path,
    run_id: str,
    *,
    result_hash: str,
    strategy_parameters: dict[str, object],
    seed: int = 42,
    fee_hash: str = "fee_v1",
    code_version: str = "0.1.0",
) -> Path:
    rdir = root / "results" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(
        json.dumps(
            {
                "mode": "backtest",
                "result_hash": result_hash,
                "dataset_checksums": ["chk_1"],
                "fee_schedule_hash": fee_hash,
                "strategy_parameters": strategy_parameters,
                "seed": seed,
                "code_version": code_version,
            }
        ),
        encoding="utf-8",
    )
    (rdir / "metrics.json").write_text(
        json.dumps(
            {
                "mode": "backtest",
                "net_pnl": 1000.0,
                "trades": 2,
                "win_rate": 50.0,
                "max_drawdown": 1.0,
                "cagr": 0.1,
                "sharpe": 1.2,
                "sortino": 1.5,
                "profit_factor": 1.8,
            }
        ),
        encoding="utf-8",
    )
    (rdir / "trades.csv").write_text("instrument,side,qty,price\n", encoding="utf-8")
    return rdir


def test_compare_real_example_new_default_fields_only(tmp_path: Path) -> None:
    """Real RunConfig repr with only new default fields reports configuration text differs."""
    repr_a = (
        "Decimal('1000000') run=RunMeta(name='rotation_1d_bt', mode='backtest') "
        "strategies=[StrategyRunConfig(name='screen_rotation', params={'lookback': 20})]"
    )
    repr_b = (
        "Decimal('1000000') run=RunMeta(name='rotation_1d_bt', mode='backtest') "
        "strategies=[StrategyRunConfig(name='screen_rotation', "
        "params={'lookback': 20, 'include_holdings': True, 'top_n': 5}, machinery_test=False)]"
    )
    dir_a = _write_bt_run(
        tmp_path, "rot_a", result_hash="h1", strategy_parameters={"allocated_capital": repr_a}
    )
    dir_b = _write_bt_run(
        tmp_path, "rot_b", result_hash="h2", strategy_parameters={"allocated_capital": repr_b}
    )

    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert (
        diff == "configuration text differs (new fields: include_holdings, machinery_test, top_n)"
    )


def test_compare_real_example_names_actual_differing_field(tmp_path: Path) -> None:
    """When a field in packed RunConfig repr changes, name that key, not allocated_capital."""
    repr_a = (
        "Decimal('1000000') run=RunMeta(name='rotation_1d_bt', mode='backtest') "
        "strategies=[StrategyRunConfig(name='screen_rotation', "
        "params={'lookback': 20, 'top_n': 5})]"
    )
    repr_b = (
        "Decimal('1000000') run=RunMeta(name='rotation_1d_bt', mode='backtest') "
        "strategies=[StrategyRunConfig(name='screen_rotation', "
        "params={'lookback': 30, 'top_n': 10})]"
    )
    dir_a = _write_bt_run(
        tmp_path, "rot_a", result_hash="h1", strategy_parameters={"allocated_capital": repr_a}
    )
    dir_b = _write_bt_run(
        tmp_path, "rot_b", result_hash="h2", strategy_parameters={"allocated_capital": repr_b}
    )

    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff is not None
    assert "allocated_capital" not in diff
    assert "parameter: lookback (20 != 30)" in diff
    assert "also differs: top_n" in diff


def test_compare_truncates_long_values_and_scrubs_secrets(tmp_path: Path) -> None:
    long_secret_a = "Bearer sk-secret-token-" + ("x" * 120)
    long_secret_b = "Bearer sk-secret-token-" + ("y" * 120)
    dir_a = _write_bt_run(
        tmp_path,
        "sec_a",
        result_hash="h1",
        strategy_parameters={"api_key": long_secret_a, "window": 10},
    )
    dir_b = _write_bt_run(
        tmp_path,
        "sec_b",
        result_hash="h2",
        strategy_parameters={"api_key": long_secret_b, "window": 20},
    )

    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff is not None
    assert "sk-secret-token" not in diff
    assert "parameter: api_key (" in diff
    assert "also differs: window" in diff
    # Each value inside parens is <= 80 chars
    paren_inner = diff.split("(", 1)[1].split(")", 1)[0]
    val_a, val_b = paren_inner.split(" != ", 1)
    assert len(val_a) <= 80
    assert len(val_b) <= 80


def test_compare_lists_further_differing_manifest_sections(tmp_path: Path) -> None:
    dir_a = _write_bt_run(
        tmp_path, "m_a", result_hash="h1", strategy_parameters={"fast": 5}, seed=1, fee_hash="f1"
    )
    dir_b = _write_bt_run(
        tmp_path, "m_b", result_hash="h2", strategy_parameters={"fast": 5}, seed=2, fee_hash="f2"
    )

    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff == "fee schedule: f1 != f2; also differs: seed"


def test_cli_results_compare_metrics_equal_hashes_different(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    repr_a = "Decimal('1000000') run=RunMeta(name='r1') params={'lookback': 20}"
    repr_b = "Decimal('1000000') run=RunMeta(name='r1') params={'lookback': 20, 'top_n': 5}"
    _write_bt_run(
        tmp_path, "bt_a", result_hash="ha", strategy_parameters={"allocated_capital": repr_a}
    )
    _write_bt_run(
        tmp_path, "bt_b", result_hash="hb", strategy_parameters={"allocated_capital": repr_b}
    )

    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_path), "results", "compare", "bt_a", "bt_b"])
    assert res.exit_code == 0, res.output
    assert "hashes equal: False" in res.output
    assert "configuration text differs (new fields: top_n)" in res.output
    assert "equal: True (metrics and trades equal; hashes differ)" in res.output


def test_compare_backtest_manifests_identical_hashes_returns_true(tmp_path: Path) -> None:
    dir_a = _write_bt_run(tmp_path, "eq_a", result_hash="same", strategy_parameters={"fast": 5})
    dir_b = _write_bt_run(tmp_path, "eq_b", result_hash="same", strategy_parameters={"fast": 5})
    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is True
    assert diff is None


def test_compare_backtest_manifests_long_checksum_truncated(tmp_path: Path) -> None:
    dir_a = _write_bt_run(tmp_path, "cs_a", result_hash="h1", strategy_parameters={})
    dir_b = _write_bt_run(tmp_path, "cs_b", result_hash="h2", strategy_parameters={})
    man_a = json.loads((dir_a / "manifest.json").read_text())
    man_b = json.loads((dir_b / "manifest.json").read_text())
    man_a["dataset_checksums"] = ["a" * 120]
    man_b["dataset_checksums"] = ["b" * 120]
    (dir_a / "manifest.json").write_text(json.dumps(man_a))
    (dir_b / "manifest.json").write_text(json.dumps(man_b))
    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff is not None
    assert diff.startswith("data checksum: ")
    left, right = diff.removeprefix("data checksum: ").split(" != ", 1)
    assert len(left) <= 80
    assert len(right) <= 80


def test_compare_backtest_manifests_multiple_param_keys_lists_others(tmp_path: Path) -> None:
    dir_a = _write_bt_run(
        tmp_path, "pk_a", result_hash="h1", strategy_parameters={"a": 1, "b": 2, "c": 3}
    )
    dir_b = _write_bt_run(
        tmp_path, "pk_b", result_hash="h2", strategy_parameters={"a": 10, "b": 20, "c": 3}
    )
    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff == "parameter: a (1 != 10); also differs: b"


def test_compare_backtest_manifests_new_field_plus_changed_field_reports_changed(
    tmp_path: Path,
) -> None:
    repr_a = "Decimal('1000000') run=RunMeta(name='r1') params={'lookback': 20}"
    repr_b = "Decimal('1000000') run=RunMeta(name='r1') params={'lookback': 30, 'top_n': 5}"
    dir_a = _write_bt_run(
        tmp_path, "nc_a", result_hash="h1", strategy_parameters={"allocated_capital": repr_a}
    )
    dir_b = _write_bt_run(
        tmp_path, "nc_b", result_hash="h2", strategy_parameters={"allocated_capital": repr_b}
    )
    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff is not None
    assert "parameter: lookback (20 != 30)" in diff
    assert "top_n" in diff


def test_compare_backtest_manifests_removed_key_in_b(tmp_path: Path) -> None:
    dir_a = _write_bt_run(
        tmp_path, "rm_a", result_hash="h1", strategy_parameters={"fast": 5, "old": 1}
    )
    dir_b = _write_bt_run(tmp_path, "rm_b", result_hash="h2", strategy_parameters={"fast": 5})
    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff == "parameter: old (1 != None)"


def test_compare_backtest_manifests_unknown_hash_diff_fallback(tmp_path: Path) -> None:
    dir_a = _write_bt_run(tmp_path, "uh_a", result_hash="hash_1", strategy_parameters={"fast": 5})
    dir_b = _write_bt_run(tmp_path, "uh_b", result_hash="hash_2", strategy_parameters={"fast": 5})
    h_eq, diff = compare_backtest_manifests(dir_a, dir_b)
    assert h_eq is False
    assert diff == "result_hash: hash_1 != hash_2"
