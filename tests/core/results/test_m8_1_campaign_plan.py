"""Tests for M8-1 campaign plan schema, canonical hash, and `campaign plan check` CLI."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import ConfigError
from algodesk.cli.app import app
from algodesk.results.campaign_plan import (
    CampaignPlan,
    canonical_plan_hash,
    load_campaign_plan,
    validate_campaign_plan_file,
)


def _setup_tmp_proj(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    real_root = Path(__file__).resolve().parents[3]
    (root / "config" / "params").mkdir(parents=True)
    (root / "config" / "campaigns").mkdir(parents=True)
    (root / "config" / "runs").mkdir(parents=True)
    (root / "data" / "state").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (root / "config" / "platform.toml").write_text(
        (real_root / "config" / "platform.toml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    for p_name in ("core.toml", "report.toml", "risk_profiles.toml", "lifecycle.toml"):
        (root / "config" / "params" / p_name).write_text(
            (real_root / "config" / "params" / p_name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    shutil.copytree(
        real_root / "plugins" / "strategies" / "screen_rotation",
        root / "plugins" / "strategies" / "screen_rotation",
        dirs_exist_ok=True,
    )
    return root


def _valid_plan_text(*, with_start_after: bool = True, extra_line: str = "") -> str:
    sa = 'start_after = "2026-12-21"\n' if with_start_after else ""
    return (
        'name = "rotation_nifty50_c1"\n'
        'strategy = "screen_rotation"\n'
        'run = "campaign_rotation"\n'
        'risk_profile = "swing"\n'
        f"{sa}"
        "min_sessions = 20\n"
        "min_trades = 30\n"
        'exception = "swing strategy: at least 4 rebalances instead of 30 trades"\n'
        "min_rebalances = 4\n"
        f"{extra_line}\n"
        "[criteria]\n"
        "completed_sessions_pct = 95\n"
        "unhandled_exceptions = 0\n"
        "replay_equal_pct = 100\n"
        "signal_agreement_pct = 90\n"
        "median_entry_slippage_bps_max = 10\n"
        "hard_limit_breaches = 0\n"
        "unreviewed_blocks = 0\n"
    )


def test_campaign_plan_valid_and_optional_start_after(tmp_path: Path) -> None:
    p1 = tmp_path / "p1.toml"
    p1.write_text(_valid_plan_text(with_start_after=True), encoding="utf-8")
    plan1, h1 = load_campaign_plan(p1)
    assert isinstance(plan1, CampaignPlan)
    assert len(h1) == 64
    assert h1 == canonical_plan_hash(plan1)

    p2 = tmp_path / "p2.toml"
    p2.write_text(_valid_plan_text(with_start_after=False), encoding="utf-8")
    plan2, h2 = load_campaign_plan(p2)
    assert plan2.start_after is None
    assert h2 != h1


def test_campaign_plan_rejects_unknown_keys_and_bad_criteria(tmp_path: Path) -> None:
    bad_key = tmp_path / "bad_key.toml"
    bad_key.write_text(_valid_plan_text(extra_line="unexpected_key = 123\n"), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_campaign_plan(bad_key)

    res = validate_campaign_plan_file(bad_key)
    assert res.ok is False
    assert any("unexpected_key" in loc for loc, _ in res.errors)

    bad_crit = tmp_path / "bad_crit.toml"
    bad_crit.write_text(
        _valid_plan_text().replace("completed_sessions_pct = 95", "completed_sessions_pct = 150"),
        encoding="utf-8",
    )
    res_c = validate_campaign_plan_file(bad_crit)
    assert res_c.ok is False
    assert any("criteria.completed_sessions_pct" in loc for loc, _ in res_c.errors)


def test_campaign_plan_check_cli_on_shipped_example(tmp_path: Path) -> None:
    root = _setup_tmp_proj(tmp_path)
    real_root = Path(__file__).resolve().parents[3]
    shipped = real_root / "config" / "campaigns" / "rotation_nifty50_c1.toml"
    assert shipped.is_file()
    dst = root / "config" / "campaigns" / "rotation_nifty50_c1.toml"
    dst.write_text(shipped.read_text(encoding="utf-8"), encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "campaign", "plan", "check", str(dst)])
    assert res.exit_code == 0, res.output
    assert "Campaign plan OK: rotation_nifty50_c1" in res.output
    assert "Hash:" in res.output
    assert "WARNING" in res.output
    assert "campaign_rotation.toml" in res.output

    res_json = runner.invoke(
        app, ["--root", str(root), "--json", "campaign", "plan", "check", str(dst)]
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["ok"] is True
    assert len(payload["hash"]) == 64
    assert len(payload["warnings"]) == 1


def test_campaign_plan_check_cli_fails_on_unknown_strategy_or_risk(tmp_path: Path) -> None:
    root = _setup_tmp_proj(tmp_path)
    bad = root / "config" / "campaigns" / "bad.toml"
    bad.write_text(
        _valid_plan_text().replace('strategy = "screen_rotation"', 'strategy = "missing_strat"'),
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "campaign", "plan", "check", str(bad)])
    assert res.exit_code != 0
    assert "strategy" in res.output


@pytest.mark.parametrize(
    "missing_key",
    [
        'name = "rotation_nifty50_c1"',
        'strategy = "screen_rotation"',
        'run = "campaign_rotation"',
        'risk_profile = "swing"',
        "min_sessions = 20",
        "min_trades = 30",
        "completed_sessions_pct = 95",
        "unhandled_exceptions = 0",
        "replay_equal_pct = 100",
        "signal_agreement_pct = 90",
        "median_entry_slippage_bps_max = 10",
        "hard_limit_breaches = 0",
        "unreviewed_blocks = 0",
    ],
)
def test_campaign_plan_rejects_missing_required_fields(tmp_path: Path, missing_key: str) -> None:
    p = tmp_path / "missing.toml"
    p.write_text(_valid_plan_text().replace(missing_key + "\n", ""), encoding="utf-8")
    res = validate_campaign_plan_file(p)
    assert res.ok is False
    assert len(res.errors) >= 1


@pytest.mark.parametrize(
    ("old_line", "new_line"),
    [
        ("min_sessions = 20", "min_sessions = 0"),
        ("min_trades = 30", "min_trades = -1"),
        ("min_rebalances = 4", "min_rebalances = -1"),
        ("completed_sessions_pct = 95", "completed_sessions_pct = -1"),
        ("unhandled_exceptions = 0", "unhandled_exceptions = -1"),
        ("replay_equal_pct = 100", "replay_equal_pct = 101"),
        ("signal_agreement_pct = 90", "signal_agreement_pct = 105"),
        ("median_entry_slippage_bps_max = 10", "median_entry_slippage_bps_max = -0.5"),
        ("hard_limit_breaches = 0", "hard_limit_breaches = -1"),
        ("unreviewed_blocks = 0", "unreviewed_blocks = -1"),
    ],
)
def test_campaign_plan_rejects_out_of_bounds_values(
    tmp_path: Path, old_line: str, new_line: str
) -> None:
    p = tmp_path / "bounds.toml"
    p.write_text(_valid_plan_text().replace(old_line, new_line), encoding="utf-8")
    res = validate_campaign_plan_file(p)
    assert res.ok is False
