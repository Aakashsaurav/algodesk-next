"""Tests for M7-7 CP2: fail-closed universe.sessions check and feed.no_session reporting."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from algodesk.api.checks import Severity
from algodesk.api.errors import SafetyViolation
from algodesk.api.market import InstrumentId, Tick
from algodesk.cli.app import app
from algodesk.engine.runner import SessionRunner
from algodesk.ops.checks import build_run_checks
from algodesk.ops.runtime import open_runtime

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_run_project(
    tmp_path: Path,
    *,
    run_name: str = "test_mcx",
    mode: str = "paper",
    symbols: list[str],
    calendar_exchanges: list[str],
    copy_markets: bool = True,
) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "algodesk"\nversion = "0.0.0"\n')
    shutil.copytree(
        REPO_ROOT / "plugins",
        proj / "plugins",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )
    (proj / "config" / "params").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "runs").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO_ROOT / "config" / "platform.toml", proj / "config" / "platform.toml")
    for pfile in (REPO_ROOT / "config" / "params").glob("*.toml"):
        if pfile.name == "markets.toml" and not copy_markets:
            continue
        shutil.copy(pfile, proj / "config" / "params" / pfile.name)

    syms_toml = ", ".join(f'"{s}"' for s in symbols)
    cals_toml = "\n".join(
        f'[[calendars]]\nplugin = "exchange"\nexchange = "{ex}"\n' for ex in calendar_exchanges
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
        "[execution_venue]\n"
        'plugin = "sim"\n\n'
        "[fees]\n"
        'schedule = "zerodha_nse"\n\n'
        "[secrets]\n"
        'plugin = "env"\n\n'
        f"{cals_toml}"
        "[[strategies]]\n"
        'plugin = "sma_cross"\n'
        'risk_profile = "conservative"\n'
        'params = { timeframe = "1m", fast = 3, slow = 8, qty = 1 }\n'
    )
    return proj


def test_universe_sessions_refuses_mcx_without_mcx_calendar(tmp_path: Path) -> None:
    proj = _make_run_project(
        tmp_path,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
        calendar_exchanges=["nse"],
    )
    with open_runtime(proj, run="test_mcx", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_mcx")}
        assert "universe.sessions" in checks
        res = checks["universe.sessions"].run()
        assert res.ok is False
        assert res.severity == Severity.CRITICAL
        assert "MCX:FUT:GOLD:2027-02-05" in res.message
        assert "MCX" in res.message and "FUT" in res.message
        assert res.fix is not None
        assert 'add [[calendars]] exchange = "mcx"' in res.fix


def test_universe_sessions_passes_mcx_with_mcx_calendar(tmp_path: Path) -> None:
    proj = _make_run_project(
        tmp_path,
        symbols=["MCX:FUT:GOLD:2027-02-05", "MCX:FUT:GOLDM:2027-01-05"],
        calendar_exchanges=["mcx"],
    )
    with open_runtime(proj, run="test_mcx", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_mcx")}
        res = checks["universe.sessions"].run()
        assert res.ok is True


def test_universe_sessions_refuses_unmapped_segment_and_missing_registry_key(
    tmp_path: Path,
) -> None:
    proj = _make_run_project(
        tmp_path,
        symbols=["MCX:EQ:INVALID"],
        calendar_exchanges=["mcx"],
    )
    with open_runtime(proj, run="test_mcx", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_mcx")}
        res = checks["universe.sessions"].run()
        assert res.ok is False
        assert res.severity == Severity.CRITICAL
        assert "MCX:EQ:INVALID" in res.message

    proj2 = _make_run_project(
        tmp_path / "no_keys",
        symbols=["MCX:FUT:GOLD:2027-02-05"],
        calendar_exchanges=["mcx"],
        copy_markets=False,
    )
    with open_runtime(proj2, run="test_mcx", ensure=False) as rt2:
        checks2 = {c.id: c for c in build_run_checks(rt2, "test_mcx")}
        res2 = checks2["universe.sessions"].run()
        assert res2.ok is False
        assert res2.severity == Severity.CRITICAL
        assert "market.mcx.com.*" in res2.message


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_universe_sessions_active_in_live_paper_shadow_observe(tmp_path: Path, mode: str) -> None:
    proj = _make_run_project(
        tmp_path,
        mode=mode,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
        calendar_exchanges=["nse"],
    )
    with open_runtime(proj, run="test_mcx", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_mcx")}
        assert "universe.sessions" in checks


@pytest.mark.parametrize("mode", ["research", "backtest"])
def test_universe_sessions_skipped_in_research_and_backtest(tmp_path: Path, mode: str) -> None:
    proj = _make_run_project(
        tmp_path,
        mode=mode,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
        calendar_exchanges=["nse"],
    )
    with open_runtime(proj, run="test_mcx", ensure=False) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "test_mcx")}
        assert "universe.sessions" not in checks


def test_session_runner_prestart_refuses_mcx_without_calendar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SessionRunner.run_prestart_doctor refuses start with three-line SafetyViolation."""
    proj = _make_run_project(
        tmp_path,
        symbols=["MCX:FUT:GOLD:2027-02-05"],
        calendar_exchanges=["nse"],
    )
    monkeypatch.setattr(
        "algodesk.ops.checks.check_run_plugins_conformance",
        lambda rt, rn: (1, []),
    )
    with open_runtime(proj, run="test_mcx", ensure=False) as rt:
        runner = SessionRunner(runtime=rt, run_name="test_mcx", mode="paper", dry_run=True)
        with pytest.raises(SafetyViolation) as exc_info:
            runner.run_prestart_doctor()
        err = exc_info.value
        assert "MCX:FUT:GOLD:2027-02-05" in err.what
        assert err.where == "SessionRunner.run_prestart_doctor"
        assert 'add [[calendars]] exchange = "mcx"' in err.fix


def test_forced_no_session_tick_journals_once_writes_metrics_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forced no-session tick journals feed.no_session once, records metrics, prints in report."""
    proj = _make_run_project(
        tmp_path,
        symbols=["NSE:EQ:RELIANCE"],
        calendar_exchanges=["nse"],
    )

    class _FakeFeed:
        def iter_with_seq(self) -> Any:
            base = datetime(2026, 12, 14, 17, 25, 0, tzinfo=IST).astimezone(UTC)
            for idx in range(3):
                ts = base.replace(second=idx * 5)
                yield (
                    Tick(
                        instrument=InstrumentId("MCX:FUT:GOLD:2027-02-05"),
                        exch_ts=ts,
                        recv_ts=ts,
                        ltp=75000.0 + idx,
                        ltq=1,
                        volume=100 * (idx + 1),
                    ),
                    idx + 1,
                )

    monkeypatch.setattr(
        SessionRunner,
        "run_prestart_doctor",
        lambda self: None,
    )

    with open_runtime(proj, run="test_mcx", ensure=True) as rt:
        monkeypatch.setattr(rt.plugins, "_check_mode_and_safety", lambda *_a, **_kw: None)
        runner = SessionRunner(
            runtime=rt,
            run_name="test_mcx",
            mode="paper",
            feed=_FakeFeed(),
        )
        res_dir = asyncio.run(runner.run())

    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["no_session_instruments"] == ["MCX:FUT:GOLD:2027-02-05"]

    events_lines = (res_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    no_sess_events = [json.loads(line) for line in events_lines if '"feed.no_session"' in line]
    assert len(no_sess_events) == 1
    payload = no_sess_events[0]["payload_json"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["instrument"] == "MCX:FUT:GOLD:2027-02-05"
    assert payload["exchange"] == "MCX"
    assert payload["segment"] == "FUT"

    cli = CliRunner()
    result = cli.invoke(app, ["--root", str(proj), "session", "report", res_dir.name])
    assert result.exit_code == 0, result.output
    assert "No session:" in result.output
    assert "MCX:FUT:GOLD:2027-02-05" in result.output
