"""Tests for universe.expiry doctor check and pre-start refusal (M7-1c)."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from algodesk.api.checks import Severity
from algodesk.api.errors import ParamError, SafetyViolation
from algodesk.engine.runner import SessionRunner
from algodesk.ops.checks import build_run_checks
from algodesk.ops.runtime import open_runtime


def _today_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _make_run_project(
    tmp_path: Path,
    *,
    run_name: str = "test_run",
    mode: str = "paper",
    symbols: list[str],
    warn_days: int | None = None,
) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "algodesk"\nversion = "0.0.0"\n')
    (proj / "config" / "params").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "runs").mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_root / "config" / "platform.toml", proj / "config" / "platform.toml")
    shutil.copy(
        repo_root / "config" / "params" / "instruments.toml",
        proj / "config" / "params" / "instruments.toml",
    )
    shutil.copy(
        repo_root / "config" / "params" / "core.toml",
        proj / "config" / "params" / "core.toml",
    )
    shutil.copy(
        repo_root / "config" / "params" / "markets.toml",
        proj / "config" / "params" / "markets.toml",
    )
    if warn_days is not None:
        (proj / "config" / "params" / "instruments.toml").write_text(
            "[[param]]\n"
            'name = "instruments.expiry_warn_days"\n'
            'type = "int"\n'
            f"default = {warn_days}\n"
            "min = 0\n"
            "max = 30\n"
        )

    syms_toml = ", ".join(f'"{s}"' for s in symbols)
    venue_block = (
        '[execution_venue]\nplugin = "sim"\n'
        if mode in ("paper", "backtest")
        else '[execution_venue]\nplugin = "sim"\n'
    )
    bt_block = (
        '[backtest]\nstart = "2026-01-01"\nend = "2026-01-31"\n' if mode == "backtest" else ""
    )
    (proj / "config" / "runs" / f"{run_name}.toml").write_text(
        "allocated_capital = 100000\n\n"
        "[run]\n"
        f'name = "{run_name}"\n'
        f'mode = "{mode}"\n\n'
        f"{bt_block}\n"
        "[universe]\n"
        f"symbols = [{syms_toml}]\n\n"
        "[data_source]\n"
        'plugin = "upstox"\n\n'
        "[fees]\n"
        'schedule = "zerodha_nse"\n\n'
        "[secrets]\n"
        'plugin = "env"\n\n'
        "[[calendars]]\n"
        'plugin = "exchange"\n'
        'exchange = "nse"\n\n'
        "[[calendars]]\n"
        'plugin = "exchange"\n'
        'exchange = "mcx"\n\n'
        "[[strategies]]\n"
        'plugin = "sma_cross"\n'
        'risk_profile = "conservative"\n'
        "machinery_test = true\n\n"
        f"{venue_block}"
    )
    return proj


def test_expired_contract_refuses_start_with_find_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    past = (_today_ist() - timedelta(days=5)).isoformat()
    cid = f"MCX:FUT:GOLD:{past}"
    proj = _make_run_project(tmp_path, symbols=[cid], mode="paper")

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        assert "universe.expiry" in checks
        res = checks["universe.expiry"].run()
        assert res.ok is False
        assert res.severity == Severity.CRITICAL
        assert cid in res.message
        assert "algodesk instruments find GOLD --exchange MCX --kind fut" in (res.fix or "")

        monkeypatch.setattr(rt.plugins, "conformance_status", lambda *_a, **_kw: "current")
        runner = SessionRunner(rt, run_config=rt.effective.run, run_name="test_run", dry_run=True)
        with pytest.raises(SafetyViolation) as exc_info:
            runner.run_prestart_doctor()
        err_txt = (
            f"ERROR: {exc_info.value.what}\n"
            f"WHERE: {exc_info.value.where}\n"
            f"FIX: {exc_info.value.fix}"
        )
        assert "ERROR:" in err_txt
        assert "WHERE:" in err_txt
        assert "FIX:" in err_txt
        assert "algodesk instruments find GOLD --exchange MCX --kind fut" in err_txt


def test_expiring_tomorrow_warns_and_allows_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tomorrow = (_today_ist() + timedelta(days=1)).isoformat()
    cid = f"MCX:FUT:GOLD:{tomorrow}"
    proj = _make_run_project(tmp_path, symbols=[cid], mode="paper")

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        assert "universe.expiry" in checks
        res = checks["universe.expiry"].run()
        assert res.ok is False
        assert res.severity == Severity.WARNING
        assert cid in res.message

        monkeypatch.setattr(rt.plugins, "conformance_status", lambda *_a, **_kw: "current")
        runner = SessionRunner(rt, run_config=rt.effective.run, run_name="test_run", dry_run=True)
        runner.run_prestart_doctor()  # Warning must NOT raise SafetyViolation


def test_expiring_beyond_warn_days_passes(tmp_path: Path) -> None:
    future = (_today_ist() + timedelta(days=10)).isoformat()
    cid = f"MCX:FUT:GOLD:{future}"
    proj = _make_run_project(tmp_path, symbols=[cid], mode="paper", warn_days=3)

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        res = checks["universe.expiry"].run()
        assert res.ok is True


def test_backtest_with_expired_contract_unaffected(tmp_path: Path) -> None:
    past = (_today_ist() - timedelta(days=30)).isoformat()
    cid = f"MCX:FUT:GOLD:{past}"
    proj = _make_run_project(tmp_path, symbols=[cid], mode="backtest")

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        assert "universe.expiry" not in checks


def test_equities_and_indexes_never_flagged(tmp_path: Path) -> None:
    proj = _make_run_project(
        tmp_path,
        symbols=["NSE:EQ:RELIANCE", "NSE:INDEX:NIFTY50"],
        mode="paper",
    )

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        res = checks["universe.expiry"].run()
        assert res.ok is True


def test_instrument_with_no_expiry_never_flagged(tmp_path: Path) -> None:
    proj = _make_run_project(tmp_path, symbols=["MCX:COM:GOLD"], mode="paper")

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        res = checks["universe.expiry"].run()
        assert res.ok is True


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_universe_expiry_runs_for_all_non_backtest_modes(tmp_path: Path, mode: str) -> None:
    past = (_today_ist() - timedelta(days=2)).isoformat()
    cid = f"MCX:FUT:GOLD:{past}"
    proj = _make_run_project(tmp_path / mode, symbols=[cid], mode=mode)

    with open_runtime(proj, run="test_run", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_run")}
        assert "universe.expiry" in checks
        res = checks["universe.expiry"].run()
        assert res.ok is False
        assert res.severity == Severity.CRITICAL


def test_expiry_warn_days_param_bounds(tmp_path: Path) -> None:
    proj = _make_run_project(tmp_path, symbols=["NSE:EQ:RELIANCE"], mode="paper")
    with open_runtime(proj, run="test_run", ensure=True) as rt:
        assert rt.params is not None
        assert rt.params.get("instruments.expiry_warn_days") == 3
        with pytest.raises((ParamError, ValueError)):
            rt.params.set("instruments.expiry_warn_days", 31, by="test", reason="out of bounds")
        with pytest.raises((ParamError, ValueError)):
            rt.params.set("instruments.expiry_warn_days", -1, by="test", reason="out of bounds")


def test_prepare_refuses_expired_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from algodesk.cli.app import app

    past = (_today_ist() - timedelta(days=3)).isoformat()
    cid = f"MCX:FUT:GOLD:{past}"
    proj = _make_run_project(tmp_path, symbols=[cid], mode="paper")
    monkeypatch.setattr("algodesk.cli.run_replay.get_run_config_plugins", lambda _run_cfg: [])
    monkeypatch.setattr("algodesk.registry.get_run_config_plugins", lambda _run_cfg: [])
    res = CliRunner().invoke(app, ["--root", str(proj), "run", "test_run", "--prepare"])
    assert res.exit_code != 0
    assert cid in res.output
    assert "algodesk instruments find GOLD --exchange MCX --kind fut" in res.output
