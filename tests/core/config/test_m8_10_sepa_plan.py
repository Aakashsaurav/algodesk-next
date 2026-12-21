"""Tests for M8-10 pre-registered SEPA rotation research plan and run files."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path
from typing import Any

import pytest

from algodesk.api.kinds import Mode
from algodesk.config.models import RunConfig
from algodesk.ops.checks import _build_strategy_lifecycle_check

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNS_DIR = REPO_ROOT / "config" / "runs"
PLAN_PATH = REPO_ROOT / "config" / "research" / "sepa_plan.toml"
REF_RUN_PATH = RUNS_DIR / "rotation_5d_bt.toml"

PHASE1_GRID: tuple[tuple[int, int, float], ...] = (
    (5, 5, 15.0),
    (5, 10, 9.0),
    (10, 5, 15.0),
    (10, 10, 9.0),
    (21, 5, 15.0),
    (21, 10, 9.0),
)
PHASE1_PATHS: tuple[Path, ...] = tuple(
    RUNS_DIR / f"sepa_is_r{r}_n{n}.toml" for r, n, _ in PHASE1_GRID
)
OOS_TEMPLATE_PATH = RUNS_DIR / "sepa_oos_template.toml"


def _load_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _strip_grid_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-enough normalized dict excluding name, rebalance_every, top_n, weight_pct."""
    cleaned: dict[str, Any] = {k: v for k, v in raw.items() if k != "strategies"}
    cleaned["run"] = {k: v for k, v in raw["run"].items() if k != "name"}
    cleaned["strategies"] = [
        {
            **{k: v for k, v in s.items() if k != "params"},
            "params": {
                pk: pv
                for pk, pv in s["params"].items()
                if pk not in ("rebalance_every", "top_n", "weight_pct")
            },
        }
        for s in raw["strategies"]
    ]
    return cleaned


@pytest.mark.parametrize("path", [*PHASE1_PATHS, OOS_TEMPLATE_PATH], ids=lambda p: p.name)
def test_all_sepa_run_files_validate_with_run_config(path: Path) -> None:
    """Every Phase 1 run file and the Phase 2 template validates as a backtest RunConfig."""
    assert path.is_file(), f"Missing run config file: {path}"
    raw = _load_toml(path)
    cfg = RunConfig.model_validate(raw)
    assert cfg.run.mode == Mode.BACKTEST
    assert cfg.backtest is not None
    assert cfg.universe.group == "nifty500"
    assert cfg.universe.membership == "at_start"
    assert cfg.fees.schedule == "zerodha_nse"
    assert cfg.fees.fallback == "earliest"
    assert cfg.allocated_capital == 1_000_000
    assert cfg.strategies[0].plugin == "screen_rotation"
    assert cfg.strategies[0].risk_profile == "swing"
    assert cfg.strategies[0].params["screen"] == "sepa_trend_py"
    assert cfg.strategies[0].params["group"] == "nifty500"
    assert cfg.strategies[0].params["product"] == "CNC"


def test_phase1_files_have_no_oos_from_and_correct_window() -> None:
    """All six Phase 1 files are in-sample only (no oos_from) on study sepa_rot_is."""
    for path in PHASE1_PATHS:
        raw = _load_toml(path)
        bt = raw["backtest"]
        assert "oos_from" not in bt, f"{path.name} must not set oos_from"
        assert bt["start"] == "2024-01-02"
        assert bt["end"] == "2025-06-30"
        assert bt["study"] == "sepa_rot_is"
        assert bt["fidelity"] == "bar"
        assert bt["timeframe"] == "1d"


def test_phase2_template_has_oos_from_and_choice_comment() -> None:
    """Phase 2 template sets oos_from = 2025-07-01, study = sepa_rot_oos, and choice comment."""
    text = OOS_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "config/research/sepa_rot_choice.toml" in text
    raw = _load_toml(OOS_TEMPLATE_PATH)
    bt = raw["backtest"]
    assert bt["start"] == "2024-01-02"
    assert bt["end"] == "2026-11-13"
    assert bt["oos_from"] == "2025-07-01"
    assert bt["study"] == "sepa_rot_oos"
    assert raw["run"]["name"] == "sepa_oos_chosen"


def test_six_phase1_files_differ_only_in_grid_fields_and_name() -> None:
    """All six Phase 1 configs are identical except name, rebalance_every, top_n, weight_pct."""
    base = _strip_grid_fields(_load_toml(PHASE1_PATHS[0]))
    seen_tuples: set[tuple[int, int, float]] = set()
    for (reb, top_n, weight_pct), path in zip(PHASE1_GRID, PHASE1_PATHS, strict=True):
        raw = _load_toml(path)
        assert _strip_grid_fields(raw) == base, f"{path.name} differs outside grid fields/name"
        assert raw["run"]["name"] == f"sepa_is_r{reb}_n{top_n}"
        params = raw["strategies"][0]["params"]
        assert params["rebalance_every"] == reb
        assert params["top_n"] == top_n
        assert float(params["weight_pct"]) == weight_pct
        seen_tuples.add((reb, top_n, weight_pct))
    assert seen_tuples == set(PHASE1_GRID)


def test_phase1_matches_rotation_5d_bt_non_study_settings() -> None:
    """Phase 1 copies capital, data source, venue/seed, fees, calendar, secrets from reference."""
    ref = _load_toml(REF_RUN_PATH)
    sample = _load_toml(PHASE1_PATHS[0])
    assert sample["allocated_capital"] == ref["allocated_capital"]
    assert sample["data_source"] == ref["data_source"]
    assert sample["execution_venue"] == ref["execution_venue"]
    assert sample["fees"] == ref["fees"]
    assert sample["calendars"] == ref["calendars"]
    assert sample["secrets"] == ref["secrets"]
    assert sample["strategies"][0]["plugin"] == ref["strategies"][0]["plugin"]
    assert sample["strategies"][0]["risk_profile"] == ref["strategies"][0]["risk_profile"]


def test_sepa_plan_hash_matches_plan_text() -> None:
    """config/research/sepa_plan.toml SHA-256 matches its recorded plan_text."""
    assert PLAN_PATH.is_file()
    plan = _load_toml(PLAN_PATH)
    plan_text: str = plan["plan_text"]
    expected = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()
    assert plan["plan_sha256"] == expected
    assert plan["study_is"] == "sepa_rot_is"
    assert plan["study_oos"] == "sepa_rot_oos"
    assert plan["min_is_round_trips"] == 20
    assert plan["survivorship_caveat"] is True
    assert plan["grid_rebalance_every"] == [5, 10, 21]
    assert plan["grid_top_n"] == [5, 10]
    assert plan["weight_pct_by_top_n"] == {"5": 15.0, "10": 9.0}
    assert "survivorship" in plan_text.lower()
    assert "dividends not credited" in plan_text.lower()
    assert "split-adjusted" in plan_text.lower()


def test_sepa_plan_detects_tampering() -> None:
    """Modifying a single character in plan_text breaks the recorded SHA-256 digest."""
    plan = _load_toml(PLAN_PATH)
    tampered = plan["plan_text"] + " "
    assert hashlib.sha256(tampered.encode("utf-8")).hexdigest() != plan["plan_sha256"]


def test_no_sepa_run_file_is_lifecycle_blocked_in_backtest_mode() -> None:
    """Backtest mode skips _build_strategy_lifecycle_check (only paper/shadow/observe/live gate)."""
    checks_src = (REPO_ROOT / "src" / "algodesk" / "ops" / "checks.py").read_text(encoding="utf-8")
    assert 'if mode_str in ("paper", "shadow", "observe", "live"):' in checks_src
    assert callable(_build_strategy_lifecycle_check)
    for path in (*PHASE1_PATHS, OOS_TEMPLATE_PATH):
        cfg = RunConfig.model_validate(_load_toml(path))
        assert cfg.run.mode == Mode.BACKTEST
        assert cfg.run.mode.value not in ("paper", "shadow", "observe", "live")
