"""Steps 5 & 6 failure proofs: replay equality, architecture AST invariants, and property tests."""

from __future__ import annotations

import ast
import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algodesk.api import FeedStatus, InstrumentId, Level, Mode, Quote, Tick
from algodesk.api.errors import ParamError
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.params.defaults import load_defaults
from algodesk.params.registry import ParamRegistry
from algodesk.params.specs import ParamSpec, ParamType
from algodesk.results.compare import compare_runs
from tests.core.failure.conftest import (
    FakeSecrets,
    TelegramHarness,
    assert_no_order_outside_oms,
    build_crossover_events,
    configure_paper_run,
    install_venue_order_path_guard,
    load_events,
    patch_telegram_transport,
    run_paper_with_stream,
    seed_instrument_cache,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
PARAMS_DIR = REPO_ROOT / "config" / "params"


def _extract_proof_streams(events: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Extract normalized sequences for signals, risk decisions, orders, fills, and commands."""
    signals = [
        (e["payload"].get("symbol"), e["payload"].get("signal_type"), e["payload"].get("strategy"))
        for e in events
        if e.get("kind") == "signal.emitted"
    ]
    decisions = [
        (e["payload"].get("allow"), e["payload"].get("rule"))
        for e in events
        if e.get("kind") == "risk.decision"
    ]
    orders = [
        (
            e["payload"].get("instrument"),
            e["payload"].get("side"),
            e["payload"].get("qty"),
            e["payload"].get("order_type"),
        )
        for e in events
        if e.get("kind") == "order.created"
    ]
    fills = [
        (
            e["payload"].get("instrument"),
            e["payload"].get("side"),
            e["payload"].get("qty"),
            e["payload"].get("price"),
        )
        for e in events
        if e.get("kind") == "fill"
    ]
    commands = [
        (e["payload"].get("command"), tuple(e["payload"].get("args") or ()))
        for e in events
        if e.get("kind") == "control.command"
    ]
    risk_states = [
        (e["payload"].get("rule"), e["payload"].get("action"), e["payload"].get("scope"))
        for e in events
        if e.get("kind") == "risk.state"
    ]
    return {
        "signals": signals,
        "decisions": decisions,
        "orders": orders,
        "fills": fills,
        "commands": commands,
        "risk_states": risk_states,
    }


def test_replay_equality_with_stall_daily_loss_and_pause(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recorded fake-feed session with stall, daily_loss trip & /pause replays with equal=True."""
    venue_calls = install_venue_order_path_guard(monkeypatch)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    tcs = InstrumentId("NSE:EQ:TCS")
    configure_paper_run(
        tmp_project,
        allocated_capital=100000.0,
        risk_profile="conservative",
        symbols=[str(inst), str(tcs)],
        fast=2,
        slow=4,
        qty=5,
        exit_time="15:45",
    )

    t0 = datetime(2026, 11, 26, 4, 0, 0, tzinfo=UTC)
    # Phase 1: BUY ~2520 x 5 then drop to 2200 -> SELL ~2200 x 5 (loss ~1600 >= 1000 daily limit)
    # Phase 2 (later): second rally attempts BUY while daily_loss + /pause both block!
    prices_p1 = [
        2500.0,
        2500.0,
        2500.0,
        2500.0,
        2490.0,
        2480.0,
        2520.0,
        2520.0,
        2200.0,
        2200.0,
        2200.0,
    ]
    evs_p1 = build_crossover_events(inst, t0, prices=prices_p1)
    # TCS keeps clock advancing during RELIANCE stall after Phase 1
    t_phase1_end = evs_p1[-1].recv_ts
    prices_p2 = [2200.0, 2200.0, 2250.0, 2250.0, 2250.0]
    t_p2_start = t0 + timedelta(minutes=13)
    evs_p2 = build_crossover_events(inst, t_p2_start, prices=prices_p2)

    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        # Yield Phase 1 events (Buy -> Sell -> Realized daily_loss trip)
        for ev in evs_p1:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.02)

        # Inject feed disconnect/gap + 7s receive stall via TCS ticks (stale_receive > 5s)
        t_disc = t_phase1_end + timedelta(seconds=2)
        clk.set_time(t_disc)
        yield FeedStatus(state="disconnected", ts=t_disc, details="Injected WS disconnect")
        await asyncio.sleep(0.01)

        t_stall = t_disc + timedelta(seconds=7)
        clk.set_time(t_stall)
        yield Tick(instrument=tcs, exch_ts=t_stall, recv_ts=t_stall, ltp=3500.0, ltq=1, volume=50)
        yield Quote(
            instrument=tcs,
            exch_ts=t_stall,
            recv_ts=t_stall + timedelta(milliseconds=1),
            bids=(Level(price=3499.0, qty=50, orders=1),),
            asks=(Level(price=3501.0, qty=50, orders=1),),
            ltp=3500.0,
            volume=50,
        )
        await asyncio.sleep(0.15)

        t_rec = t_stall + timedelta(seconds=1)
        clk.set_time(t_rec)
        yield FeedStatus(state="connected", ts=t_rec, details="Reconnected")
        yield Tick(instrument=inst, exch_ts=t_rec, recv_ts=t_rec, ltp=2200.0, ltq=1, volume=500)
        yield Quote(
            instrument=inst,
            exch_ts=t_rec,
            recv_ts=t_rec + timedelta(milliseconds=1),
            bids=(Level(price=2199.0, qty=50, orders=1),),
            asks=(Level(price=2201.0, qty=50, orders=1),),
            ltp=2200.0,
            volume=500,
        )
        await asyncio.sleep(0.01)

        # Inject Telegram /pause and wait until applied by ControlService
        tg.queue_update(update_id=501, text="/pause")
        rs = c["risk_engine"].risk_state
        for _ in range(40):
            if rs is not None and any(
                b.rule == "manual.pause" for b in rs.active_blocks(now=clk.now())
            ):
                break
            await asyncio.sleep(0.02)

        # Phase 2 rally: BUY signal fires and gets rejected while blocked
        for ev in evs_p2:
            clk.set_time(ev.recv_ts)
            yield ev
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.02)

    paper_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="fail_replay_paper",
        param_overrides={
            "risk.conservative.daily_loss_limit_pct": 1.0,
            "engine.feed_poll_timeout_ms": 20,
        },
    )
    p_events = load_events(paper_dir)
    assert any(
        e.get("kind") == "risk.state" and e["payload"].get("rule") == "daily_loss_limit_pct"
        for e in p_events
    )
    assert any(
        e.get("kind") == "guard.state" and e["payload"].get("rule") == "stale_receive"
        for e in p_events
    )
    assert any(
        e.get("kind") == "control.command" and e["payload"].get("command") == "/pause"
        for e in p_events
    )
    assert any(e.get("kind") == "risk.decision" and not e["payload"].get("allow") for e in p_events)

    # Clear persisted runtime state before replaying from clean start
    rs_file = tmp_project / "data" / "state" / "risk_state.json"
    if rs_file.exists():
        rs_file.unlink()
    ks_file = tmp_project / "data" / "state" / "killswitch.json"
    if ks_file.exists():
        ks_file.unlink()

    tg_replay = TelegramHarness()
    seed_instrument_cache(tmp_project)
    patch_telegram_transport(monkeypatch, tg_replay)

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "risk.conservative.daily_loss_limit_pct", 1.0, by="test", reason="replay match"
        )
        rt.params.set("engine.feed_poll_timeout_ms", 20, by="test", reason="replay match")
        replay_runner = SessionRunner(
            rt,
            mode="replay",
            replay_session=paper_dir.name,
            secrets=FakeSecrets(),
            quiet=True,
            seed=42,
            run_id="fail_replay_proof",
        )
        replay_dir = asyncio.run(replay_runner.run())

    r_events = load_events(replay_dir)
    assert_no_order_outside_oms(venue_calls, p_events + r_events)
    assert tg_replay.poll_calls == 0

    is_equal, diff = compare_runs(tmp_project, paper_dir.name, replay_dir.name)
    assert is_equal is True, f"Replay diverged: {diff}"

    p_streams = _extract_proof_streams(p_events)
    r_streams = _extract_proof_streams(r_events)
    assert p_streams["signals"] == r_streams["signals"]
    assert p_streams["decisions"] == r_streams["decisions"]
    assert p_streams["orders"] == r_streams["orders"]
    assert p_streams["fills"] == r_streams["fills"]
    assert p_streams["commands"] == r_streams["commands"]
    p_persistent_rs = [
        item
        for item in p_streams["risk_states"]
        if item[0] not in ("stale_receive", "stale_exchange")
    ]
    r_persistent_rs = [
        item
        for item in r_streams["risk_states"]
        if item[0] not in ("stale_receive", "stale_exchange")
    ]
    assert p_persistent_rs == r_persistent_rs

    p_block_counts = Counter(
        e["payload"].get("rule")
        for e in p_events
        if e.get("kind") == "risk.decision" and not e["payload"].get("allow")
    )
    r_block_counts = Counter(
        e["payload"].get("rule")
        for e in r_events
        if e.get("kind") == "risk.decision" and not e["payload"].get("allow")
    )
    assert p_block_counts == r_block_counts
    assert sum(p_block_counts.values()) >= 1


def _collect_py_files(*paths: Path) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        if p.is_file() and p.suffix == ".py":
            files.append(p)
        elif p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
    return files


def test_architecture_no_monitor_guard_command_calls_venue() -> None:
    """AST proof: no monitor, guard, control command, or notifier imports/calls any venue."""
    targets = _collect_py_files(
        REPO_ROOT / "src" / "algodesk" / "risk",
        REPO_ROOT / "src" / "algodesk" / "engine" / "control.py",
        REPO_ROOT / "plugins" / "notifiers",
    )
    assert len(targets) >= 5
    forbidden_methods = {"place", "cancel", "order_status", "end_of_day"}

    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "plugins.venues" not in alias.name, (
                        f"{path}: forbidden import {alias.name}"
                    )
                    assert "algodesk.oms" not in alias.name, (
                        f"{path}: forbidden import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "plugins.venues" not in mod, f"{path}: forbidden from-import {mod}"
                assert "algodesk.oms" not in mod, f"{path}: forbidden from-import {mod}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr in forbidden_methods:
                    # Check self/risk_state helpers only when receiver is venue/oms
                    val_src = ast.unparse(node.func.value).lower()
                    assert "venue" not in val_src and "oms" not in val_src, (
                        f"{path}:{node.lineno} calls .{attr}() on {val_src}"
                    )


def test_architecture_only_order_manager_calls_venue_place_cancel() -> None:
    """AST proof: across src/algodesk/**, only OrderManager invokes venue place()/cancel()."""
    core_files = _collect_py_files(REPO_ROOT / "src" / "algodesk")
    oms_path = (REPO_ROOT / "src" / "algodesk" / "oms" / "manager.py").resolve()
    violations: list[str] = []

    for path in core_files:
        if path.resolve() == oms_path:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("place", "cancel"):
                    recv = ast.unparse(node.func.value).lower()
                    # Check receivers referencing a venue directly (venue.place / venue.cancel)
                    if "venue" in recv:
                        violations.append(f"{path}:{node.lineno} -> {recv}.{node.func.attr}()")

    assert violations == [], f"Venue place/cancel outside OrderManager: {violations}"


def _load_monitor_and_guard_specs() -> list[ParamSpec]:
    specs = load_defaults(PARAMS_DIR)
    return [
        s
        for s in specs
        if s.name.startswith("risk.monitor.") or s.name == "outage.flatten_after_seconds"
    ]


MONITOR_SPECS: list[ParamSpec] = _load_monitor_and_guard_specs()
ACTION_SPECS: list[ParamSpec] = [s for s in MONITOR_SPECS if s.name.endswith(".action")]


@pytest.mark.parametrize("spec", MONITOR_SPECS, ids=[s.name for s in MONITOR_SPECS])
def test_monitor_and_guard_params_reject_out_of_bound_values(
    tmp_path: Path, spec: ParamSpec
) -> None:
    """Property/exhaustive check: every monitor & guard parameter rejects out-of-bound values."""
    reg = ParamRegistry(tmp_path / "params.db", mode=Mode.PAPER, armed=lambda: False)
    for s in load_defaults(PARAMS_DIR):
        reg.register(s)

    if spec.type == ParamType.BOOL:
        for bad in ("not-a-bool", 2, -1):
            with pytest.raises(ParamError):
                reg.set(spec.name, bad, by="test", reason="invalid bool test")
    elif spec.type == ParamType.ENUM:
        for bad in ("invalid_enum_choice", "", "flatten_now"):
            with pytest.raises(ParamError):
                reg.set(spec.name, bad, by="test", reason="invalid enum test")
    elif spec.type == ParamType.INT:
        if spec.min is not None:
            with pytest.raises(ParamError):
                reg.set(spec.name, int(spec.min) - 1, by="test", reason="below min bound")
        if spec.max is not None:
            with pytest.raises(ParamError):
                reg.set(spec.name, int(spec.max) + 1, by="test", reason="above max bound")
        with pytest.raises(ParamError):
            reg.set(spec.name, True, by="test", reason="bool rejected for int")
    elif spec.type == ParamType.FLOAT:
        if spec.min is not None:
            with pytest.raises(ParamError):
                reg.set(spec.name, float(spec.min) - 0.05, by="test", reason="below min bound")
        if spec.max is not None:
            with pytest.raises(ParamError):
                reg.set(spec.name, float(spec.max) + 1.0, by="test", reason="above max bound")
        with pytest.raises(ParamError):
            reg.set(spec.name, "not-a-float", by="test", reason="string rejected for float")


def test_action_toward_warn_is_always_loosen_across_all_monitors(tmp_path: Path) -> None:
    """Every monitor/guard action moved toward warn is classified loosen and blocked when armed."""
    assert len(ACTION_SPECS) >= 10
    defaults = load_defaults(PARAMS_DIR)
    order = ["warn", "block_entries", "kill"]

    for spec in ACTION_SPECS:
        assert spec.choices == order
        for cur_i, cur_act in enumerate(order):
            for new_i, new_act in enumerate(order):
                if cur_i == new_i:
                    continue
                reg_armed = ParamRegistry(
                    tmp_path / f"a_{spec.name}_{cur_act}_{new_act}.db",
                    mode=Mode.LIVE,
                    armed=lambda: False,
                )
                for s in defaults:
                    reg_armed.register(s)
                reg_armed.set(
                    spec.name,
                    cur_act,
                    by="test",
                    reason="set armed base",
                    confirm=f"LOOSEN {spec.name}",
                )
                # Arm now for LIVE loosening enforcement
                reg_armed._armed = lambda: True

                if new_i < cur_i:
                    # Moving toward warn -> loosen -> refused without typed confirm in armed LIVE!
                    with pytest.raises(ParamError):
                        reg_armed.set(
                            spec.name,
                            new_act,
                            by="test",
                            reason="attempt loosen toward warn",
                            confirm=None,
                        )
                    rec = reg_armed.set(
                        spec.name,
                        new_act,
                        by="test",
                        reason="confirmed loosen",
                        confirm=f"LOOSEN {spec.name}",
                    )
                    assert rec.direction == "loosen"
                    assert rec.status == "pending"
                else:
                    # Moving away from warn -> tighten -> allowed immediately without confirm
                    rec = reg_armed.set(
                        spec.name,
                        new_act,
                        by="test",
                        reason="tighten action away from warn",
                        confirm=None,
                    )
                    assert rec.direction == "tighten"
                    assert rec.status == "applied"


NUMERIC_MONITOR_SPECS = [s for s in MONITOR_SPECS if s.type in (ParamType.INT, ParamType.FLOAT)]


@settings(max_examples=40, deadline=None)
@given(
    spec_idx=st.integers(min_value=0, max_value=len(NUMERIC_MONITOR_SPECS) - 1),
    delta=st.floats(min_value=0.01, max_value=5000.0, allow_nan=False, allow_infinity=False),
    below=st.booleans(),
)
def test_property_random_out_of_bound_numeric_monitors_rejected(
    tmp_path_factory: pytest.TempPathFactory,
    spec_idx: int,
    delta: float,
    below: bool,
) -> None:
    """Hypothesis property: out-of-bound numeric monitor values raise ParamError."""
    spec = NUMERIC_MONITOR_SPECS[spec_idx]
    db_path = tmp_path_factory.mktemp("hyp_mon") / "params.db"
    reg = ParamRegistry(db_path, mode=Mode.PAPER, armed=lambda: False)
    for s in load_defaults(PARAMS_DIR):
        reg.register(s)

    if below and spec.min is not None:
        bad_val: Any = (
            int(spec.min) - max(1, int(delta))
            if spec.type == ParamType.INT
            else float(spec.min) - delta
        )
    elif spec.max is not None:
        bad_val = (
            int(spec.max) + max(1, int(delta))
            if spec.type == ParamType.INT
            else float(spec.max) + delta
        )
    else:
        return

    with pytest.raises(ParamError):
        reg.set(spec.name, bad_val, by="hyp", reason="hypothesis out of bounds")


def test_swing_nohalt_profile_matches_swing_except_drawdown() -> None:
    """Research profile risk.swing_nohalt.* copies risk.swing.* with drawdown_halt_pct=100."""
    specs = {s.name: s for s in load_defaults(PARAMS_DIR)}
    swing_keys = sorted(k for k in specs if k.startswith("risk.swing."))
    nohalt_keys = sorted(k for k in specs if k.startswith("risk.swing_nohalt."))
    assert [k.replace("risk.swing.", "") for k in swing_keys] == [
        k.replace("risk.swing_nohalt.", "") for k in nohalt_keys
    ]
    for s_key in swing_keys:
        nh_key = s_key.replace("risk.swing.", "risk.swing_nohalt.")
        if s_key.endswith(".drawdown_halt_pct"):
            assert specs[s_key].default == 15.0
            assert specs[nh_key].default == 100.0
        else:
            assert specs[nh_key].default == specs[s_key].default
            assert specs[nh_key].min == specs[s_key].min
            assert specs[nh_key].max == specs[s_key].max
            assert specs[nh_key].tighten == specs[s_key].tighten
