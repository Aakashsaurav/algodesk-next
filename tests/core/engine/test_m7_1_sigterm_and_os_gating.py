"""Tests for SIGTERM handling (like Ctrl-C) and Linux OS gating for caffeinate/power."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from algodesk.api.kinds import Mode
from algodesk.ops.checks import build_core_checks
from algodesk.ops.power import check_power, start_keep_awake
from algodesk.ops.runtime import open_runtime


def _build_sig_project(tmp_path: Path, *, shadow: bool = False) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    proj = tmp_path / "sig_proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "algodesk"\nversion = "0.0.0"\n')
    (proj / "config" / "runs").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "profiles").mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_root / "config" / "platform.toml", proj / "config" / "platform.toml")
    shutil.copy(
        repo_root / "config" / "profiles" / "runner.toml",
        proj / "config" / "profiles" / "runner.toml",
    )
    shutil.copytree(repo_root / "config" / "params", proj / "config" / "params")
    shutil.copytree(repo_root / "config" / "instruments", proj / "config" / "instruments")
    shutil.copytree(
        repo_root / "plugins",
        proj / "plugins",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shadow_block = '\n[shadow]\ntranslator = "zerodha"\n' if shadow else ""
    (proj / "config" / "runs" / "demo_sig.toml").write_text(
        f"""
allocated_capital = 100000
[run]
name = "demo_sig"
mode = "paper"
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
plugin = "keychain"{shadow_block}
[universe]
symbols = ["NSE:EQ:RELIANCE"]
[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
machinery_test = true
params = {{ timeframe = "1m", fast = 3, slow = 8, qty = 1 }}
""",
        encoding="utf-8",
    )
    return proj


_SUBPROC_SCRIPT = """
import asyncio, os, sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from algodesk.api.kinds import Mode
from algodesk.api.market import Tick
from algodesk.api import OrderSpec, OrderType, PlaceOrder, Product, RiskDecision, Side, Validity
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime

proj = Path(sys.argv[1])
observe_flag = sys.argv[2] == "1"
place_open_order = sys.argv[3] == "1"
os.chdir(proj)

rt = open_runtime(proj, run="demo_sig", profile="runner", mode=Mode.PAPER, ensure=True)
for k, n in [
    ("secrets", "file"),
    ("broker", "upstox"),
    ("venue", "sim"),
    ("fees", "zerodha_nse"),
    ("calendar", "exchange"),
    ("strategy", "sma_cross"),
    ("risk_rule", "builtin"),
    ("indicator", "builtin"),
    ("translator", "zerodha"),
]:
    rt.plugins.record_conformance(k, n, suite="test")

runner = SessionRunner(
    rt,
    run_config=rt.effective.run,
    observe=observe_flag,
    quiet=True,
)

oms_holder = []

async def slow_stream(c, clock):
    seq = 0
    if c.get("oms") is not None:
        oms_holder.append(c["oms"])
    if place_open_order and c.get("oms") is not None:
        spec = OrderSpec(
            instrument="NSE:EQ:RELIANCE",
            side=Side.BUY,
            qty=1,
            type=OrderType.LIMIT,
            price=Decimal("10.00"),
            product=Product.MIS,
            validity=Validity.DAY,
        )
        intent = PlaceOrder(spec=spec)
        await c["oms"].submit(intent, RiskDecision(allow=True, rule="test"))
    print("READY", flush=True)
    while True:
        seq += 1
        yield Tick(
            instrument="NSE:EQ:RELIANCE",
            exch_ts=datetime.now(UTC),
            recv_ts=datetime.now(UTC),
            ltp=100.0,
            ltq=1,
            volume=100,
            oi=None,
        ), seq
        await asyncio.sleep(0.05)

runner._build_event_stream = slow_stream
res = asyncio.run(runner.run())
print("RESULTS=" + str(res))
if oms_holder:
    vals = [str(getattr(o.state, "value", o.state)) for o in oms_holder[0].orders.values()]
    print("ORDER_STATES=" + ",".join(vals))
"""


def _run_signal_subprocess(
    proj: Path, sig: signal.Signals, *, observe: bool = False, open_order: bool = False
) -> tuple[int, Path, dict[str, Any], str]:
    env = os.environ.copy()
    env.pop("PYTEST_XDIST_WORKER", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3] / "src")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SUBPROC_SCRIPT,
            str(proj),
            "1" if observe else "0",
            "1" if open_order else "0",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ready_line = proc.stdout.readline()
    if "READY" not in ready_line:
        out_rest, err = proc.communicate(timeout=10)
        raise AssertionError(f"Subprocess failed before READY: {ready_line!r} {out_rest}\n{err}")
    time.sleep(0.1)
    proc.send_signal(sig)
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 0, f"stdout={out}\nstderr={err}"
    res_dirs = sorted((proj / "results").glob("demo_sig_*"))
    assert res_dirs, f"No results folder written; stdout={out}\nstderr={err}"
    latest = res_dirs[-1]
    manifest = json.loads((latest / "manifest.json").read_text(encoding="utf-8"))
    return proc.returncode, latest, manifest, out


def test_sigterm_stops_paper_cleanly_with_terminated_reason(tmp_path: Path) -> None:
    proj = _build_sig_project(tmp_path)
    rc, res_dir, manifest, _ = _run_signal_subprocess(proj, signal.SIGTERM)
    assert rc == 0
    assert res_dir.is_dir()
    assert str(manifest.get("verdict", "")).startswith("STOPPED")
    assert manifest.get("stop_reason") == "terminated (SIGTERM)"


def test_sigint_stops_paper_cleanly_with_interrupt_reason(tmp_path: Path) -> None:
    proj = _build_sig_project(tmp_path)
    rc, res_dir, manifest, _ = _run_signal_subprocess(proj, signal.SIGINT)
    assert rc == 0
    assert res_dir.is_dir()
    assert str(manifest.get("verdict", "")).startswith("STOPPED")
    assert manifest.get("stop_reason") == "interrupt"


def test_sigterm_during_open_order_cancels_orders_flushes_recorder_and_writes_results(
    tmp_path: Path,
) -> None:
    proj = _build_sig_project(tmp_path)
    rc, res_dir, manifest, out = _run_signal_subprocess(proj, signal.SIGTERM, open_order=True)
    assert rc == 0
    assert str(manifest.get("verdict", "")).startswith("STOPPED")
    assert manifest.get("stop_reason") == "terminated (SIGTERM)"
    assert (res_dir / "metrics.json").is_file()
    assert (res_dir / "manifest.json").is_file()
    assert (res_dir / "trades.csv").is_file()
    assert "ORDER_STATES=CANCELLED" in out, out


def test_sigterm_stops_shadow_and_observe_cleanly(tmp_path: Path) -> None:
    proj_shadow = _build_sig_project(tmp_path / "s", shadow=True)
    rc_s, _, m_s, _ = _run_signal_subprocess(proj_shadow, signal.SIGTERM)
    assert rc_s == 0
    assert str(m_s.get("verdict", "")).startswith("STOPPED")
    assert m_s.get("stop_reason") == "terminated (SIGTERM)"

    proj_obs = _build_sig_project(tmp_path / "o")
    rc_o, _, m_o, _ = _run_signal_subprocess(proj_obs, signal.SIGTERM, observe=True)
    assert rc_o == 0
    assert str(m_o.get("verdict", "")).startswith("STOPPED")
    assert m_o.get("stop_reason") == "terminated (SIGTERM)"


def test_replay_stop_reason_unaffected(tmp_path: Path) -> None:
    from algodesk.engine.runner import SessionRunner

    proj = _build_sig_project(tmp_path)
    with open_runtime(
        proj, run="demo_sig", profile="runner", mode=Mode.BACKTEST, ensure=True
    ) as rt:
        sr = SessionRunner(rt, run_config=rt.effective.run, mode="replay", quiet=True)
        sr.stop(reason="interrupt")
        assert sr._stop_reason == "end of session"


def test_start_keep_awake_and_check_power_skip_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[Any] = []

    def _fake_popen(*args: Any, **kwargs: Any) -> Any:
        spawned.append((args, kwargs))
        return object()

    proc, err = start_keep_awake(12345, popen_fn=_fake_popen, platform="linux")
    assert proc is None
    assert err is None
    assert spawned == []

    proj = _build_sig_project(tmp_path)
    monkeypatch.setattr("sys.platform", "linux")
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        res = check_power(rt)
        assert res.ok is True
        assert "skipped on linux" in res.message.lower()

        checks = {c.id: c for c in build_core_checks(rt)}
        power_res = checks["ops.power"].run()
        assert power_res.ok is True
        assert "skipped on linux" in power_res.message.lower()


def test_session_runner_stop_reasons_and_backtest_unaffected(tmp_path: Path) -> None:
    from algodesk.engine.runner import SessionRunner

    proj = _build_sig_project(tmp_path)
    with open_runtime(proj, run="demo_sig", profile="runner", mode=Mode.PAPER, ensure=True) as rt:
        sr = SessionRunner(rt, run_config=rt.effective.run, quiet=True)
        sr.stop(reason="terminated (SIGTERM)")
        assert sr._stop_reason == "terminated (SIGTERM)"
        assert sr._interrupted is True

    with open_runtime(
        proj, run="demo_sig", profile="runner", mode=Mode.BACKTEST, ensure=True
    ) as rt_bt:
        sr_bt = SessionRunner(rt_bt, run_config=rt_bt.effective.run, quiet=True)
        sr_bt.stop(reason="end of data")
        assert sr_bt._stop_reason == "end of data"
        assert sr_bt._interrupted is False
