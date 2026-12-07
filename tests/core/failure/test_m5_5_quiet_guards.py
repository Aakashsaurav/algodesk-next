"""M5-5 tests: quiet & meaningful health guards, aggregated reports/digests, and STOPPED verdict."""

from __future__ import annotations

import asyncio
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api.market import InstrumentId, Level, Quote, Tick
from algodesk.cli.app import app
from algodesk.engine.clock import SimClock
from algodesk.engine.notify import NotifyBridge
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs
from algodesk.results.writer import aggregate_risk_events
from algodesk.risk.guards import HealthGuards
from algodesk.risk.state import RiskState
from tests.core.failure.conftest import (
    FakeSecrets,
    TelegramHarness,
    configure_paper_run,
    load_events,
    patch_telegram_transport,
    run_paper_with_stream,
)


def _assert_replay_equal(
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    paper_dir: Path,
    run_id: str,
    param_overrides: dict[str, Any] | None = None,
) -> None:
    """Replay a recorded fake-feed session and assert paper == replay."""
    risk_file = tmp_project / "data" / "state" / "risk_state.json"
    if risk_file.exists():
        risk_file.unlink()
    ks_file = tmp_project / "data" / "state" / "killswitch.json"
    if ks_file.exists():
        ks_file.unlink()

    tg_replay = TelegramHarness()
    patch_telegram_transport(monkeypatch, tg_replay)
    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        if rt.params is not None:
            rt.params.set("engine.feed_poll_timeout_ms", 20, by="test", reason="replay match")
            for k, v in (param_overrides or {}).items():
                rt.params.set(k, v, by="test", reason="replay match")
        runner = SessionRunner(
            rt,
            mode="replay",
            replay_session=paper_dir.name,
            secrets=FakeSecrets(),
            quiet=True,
            seed=42,
            run_id=run_id,
        )
        replay_dir = asyncio.run(runner.run())
    is_equal, diff = compare_runs(tmp_project, paper_dir.name, replay_dir.name)
    assert is_equal, f"Replay mismatch for {paper_dir.name}: {diff}"


def _run_session_report(tmp_project: Path, run_name: str) -> str:
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--root", str(tmp_project), "session", "report", run_name],
    )
    assert res.exit_code == 0, res.output
    return res.output


def test_batched_7s_ticks_no_stale_receive_and_no_telegram(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ticks batched every 7 s produce no stale_receive events and no Telegram."""
    inst = InstrumentId("NSE:EQ:ICICIBANK")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        for i in range(10):
            ts = t0 + timedelta(seconds=i * 7)
            clk.set_time(ts)
            yield Tick(instrument=inst, exch_ts=ts, recv_ts=ts, ltp=1000.0 + i, ltq=1, volume=100)
            yield Quote(
                instrument=inst,
                exch_ts=ts,
                recv_ts=ts,
                bids=(Level(price=999.0 + i, qty=10, orders=1),),
                asks=(Level(price=1001.0 + i, qty=10, orders=1),),
                ltp=1000.0 + i,
                volume=100,
            )
            await asyncio.sleep(0.02)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_batched_7s",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
    )
    events = load_events(res_dir)
    sr_guards = [
        e
        for e in events
        if e.get("kind") == "guard.state" and e["payload"].get("rule") == "stale_receive"
    ]
    assert sr_guards == []
    assert not any("stale_receive" in txt for txt in tg.all_texts())
    _assert_replay_equal(tmp_project, monkeypatch, res_dir, "m5_5_batched_7s_replay")


def test_sustained_40s_silence_produces_one_block_and_one_end(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 40 s silence produces exactly one stale_receive block and one end message."""
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        await asyncio.sleep(0.02)
        t1 = t0 + timedelta(seconds=40)
        clk.set_time(t1)
        await asyncio.sleep(0.05)
        t2 = t1 + timedelta(seconds=1)
        clk.set_time(t2)
        yield Tick(instrument=inst, exch_ts=t2, recv_ts=t2, ltp=2501.0, ltq=1, volume=20)
        await asyncio.sleep(0.02)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_silence_40s",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
    )
    events = load_events(res_dir)
    sr_guards = [
        e
        for e in events
        if e.get("kind") == "guard.state" and e["payload"].get("rule") == "stale_receive"
    ]
    assert [g["payload"]["state"] for g in sr_guards] == ["active", "cleared"]
    sr_msgs = [txt for txt in tg.all_texts() if "stale_receive" in txt]
    assert len(sr_msgs) == 2
    _assert_replay_equal(tmp_project, monkeypatch, res_dir, "m5_5_silence_40s_replay")


def test_2s_lag_burst_no_warn_and_3_consecutive_ticks_warn(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 2-tick lag burst gives no warn; 3 consecutive ticks above limit give one warn."""
    inst = InstrumentId("NSE:EQ:TCS")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        # 2 laggy ticks (5s lag > 4s limit) -> below min_ticks=3, then 1 clean tick resets streak
        for i in range(2):
            ts = t0 + timedelta(seconds=i + 1)
            clk.set_time(ts)
            yield Tick(
                instrument=inst,
                exch_ts=ts - timedelta(seconds=5),
                recv_ts=ts,
                ltp=3500.0,
                ltq=1,
                volume=10 + i,
            )
            await asyncio.sleep(0.01)
        ts_clean = t0 + timedelta(seconds=4)
        clk.set_time(ts_clean)
        yield Tick(
            instrument=inst, exch_ts=ts_clean, recv_ts=ts_clean, ltp=3500.0, ltq=1, volume=15
        )
        await asyncio.sleep(0.01)

        # Now 3 consecutive laggy ticks -> triggers exactly 1 stale_exchange warn
        for i in range(3):
            ts = t0 + timedelta(seconds=6 + i)
            clk.set_time(ts)
            yield Tick(
                instrument=inst,
                exch_ts=ts - timedelta(seconds=5),
                recv_ts=ts,
                ltp=3500.0,
                ltq=1,
                volume=20 + i,
            )
            await asyncio.sleep(0.01)
        # Recover
        ts_rec = t0 + timedelta(seconds=10)
        clk.set_time(ts_rec)
        yield Tick(instrument=inst, exch_ts=ts_rec, recv_ts=ts_rec, ltp=3501.0, ltq=1, volume=30)
        await asyncio.sleep(0.01)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_lag_3_ticks",
        param_overrides={
            "engine.feed_poll_timeout_ms": 20,
            "risk.monitor.feed_delay_p95.enabled": False,
        },
    )
    events = load_events(res_dir)
    se_active = [
        e
        for e in events
        if e.get("kind") == "guard.state"
        and e["payload"].get("rule") == "stale_exchange"
        and e["payload"].get("state") == "active"
    ]
    assert len(se_active) == 1
    # Warn goes to digest, not individual start/end alerts
    assert not any("Risk WARN:stale_exchange" in txt for txt in tg.all_texts())
    _assert_replay_equal(tmp_project, monkeypatch, res_dir, "m5_5_lag_3_ticks_replay")


def test_300_warn_events_one_digest_and_10_line_report_matching_journal(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """300 warn events produce one digest message and a <=10-line Risk block matching journal."""
    inst = InstrumentId("NSE:EQ:INFY")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        # Alternate 1 laggy tick (with min_ticks=1) and 1 clean tick 300 times
        for i in range(300):
            ts_bad = t0 + timedelta(seconds=i * 2 + 1)
            clk.set_time(ts_bad)
            yield Tick(
                instrument=inst,
                exch_ts=ts_bad - timedelta(seconds=5),
                recv_ts=ts_bad,
                ltp=1500.0,
                ltq=1,
                volume=100 + i * 2,
            )
            ts_ok = ts_bad + timedelta(seconds=1)
            clk.set_time(ts_ok)
            yield Tick(
                instrument=inst,
                exch_ts=ts_ok,
                recv_ts=ts_ok,
                ltp=1500.0,
                ltq=1,
                volume=101 + i * 2,
            )
            if i % 50 == 0:
                await asyncio.sleep(0.001)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_300_warns",
        param_overrides={
            "engine.feed_poll_timeout_ms": 20,
            "risk.monitor.stale_exchange.min_ticks": 1,
            "risk.monitor.feed_delay_p95.enabled": False,
            "risk.digest_minutes": 15,
        },
    )
    events = load_events(res_dir)
    journal_active = [
        e
        for e in events
        if e.get("kind") == "guard.state"
        and e["payload"].get("rule") == "stale_exchange"
        and e["payload"].get("state") == "active"
    ]
    assert len(journal_active) == 300

    digest_msgs = [txt for txt in tg.all_texts() if "Warn guard digest" in txt]
    assert len(digest_msgs) == 1
    assert "stale_exchange: 300 events" in digest_msgs[0]
    assert str(inst) in digest_msgs[0]

    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    summary_rows = metrics["risk_summary"]
    assert summary_rows[0]["rule"] == "stale_exchange"
    assert summary_rows[0]["events"] == len(journal_active)

    report_out = _run_session_report(tmp_project, res_dir.name)
    risk_lines = []
    in_risk = False
    for ln in report_out.splitlines():
        if ln.startswith("Risk:"):
            in_risk = True
            continue
        if in_risk:
            if ln.startswith("  "):
                risk_lines.append(ln)
            else:
                break
    assert 1 <= len(risk_lines) <= 10
    assert "events=300" in risk_lines[0]
    assert "see journal" in risk_lines[-1]
    assert len((res_dir / "SUMMARY.md").read_text(encoding="utf-8").split()) <= 150
    _assert_replay_equal(tmp_project, monkeypatch, res_dir, "m5_5_300_warns_replay")


def test_operator_killswitch_verdict_stopped_and_no_fail_reason(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator kill-switch (/killswitch on or CLI) ends with Verdict STOPPED and no Fail Reason."""
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        await asyncio.sleep(0.01)
        c["killswitch"].trip(reason="telegram", by="telegram", rule="telegram.killswitch")
        t1 = t0 + timedelta(seconds=2)
        clk.set_time(t1)
        yield Tick(instrument=inst, exch_ts=t1, recv_ts=t1, ltp=2501.0, ltq=1, volume=20)
        await asyncio.sleep(0.02)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_op_kill",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
    )
    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["stop_reason"] == "kill switch (operator)"
    assert "Verdict: STOPPED" in (res_dir / "session.md").read_text(encoding="utf-8")
    assert "Feed halted" not in (res_dir / "session.md").read_text(encoding="utf-8")

    report_out = _run_session_report(tmp_project, res_dir.name)
    assert "Verdict:              STOPPED" in report_out
    assert "Stop Reason:          kill switch (operator)" in report_out
    assert "Fail Reason:" not in report_out
    _assert_replay_equal(tmp_project, monkeypatch, res_dir, "m5_5_op_kill_replay")


def test_drawdown_halt_kill_verdict_fail_with_rule_and_values(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automatic risk-rule kill stays FAIL and names the rule and values."""
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        await asyncio.sleep(0.01)
        c["killswitch"].trip(
            reason="Drawdown 5.2% >= 5.0%",
            by="risk_monitor",
            rule="drawdown_halt",
            values={"drawdown_pct": 5.2, "limit_pct": 5.0},
        )
        t1 = t0 + timedelta(seconds=2)
        clk.set_time(t1)
        yield Tick(instrument=inst, exch_ts=t1, recv_ts=t1, ltp=2501.0, ltq=1, volume=20)
        await asyncio.sleep(0.02)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_dd_kill",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
    )
    session_md = (res_dir / "session.md").read_text(encoding="utf-8")
    assert "Verdict: FAIL" in session_md
    assert "drawdown_halt" in session_md
    assert "Feed halted" not in session_md

    report_out = _run_session_report(tmp_project, res_dir.name)
    assert "Verdict:              FAIL" in report_out
    assert "Fail Reason:" in report_out
    assert "drawdown_halt" in report_out
    assert "drawdown_pct=5.2" in report_out
    _assert_replay_equal(tmp_project, monkeypatch, res_dir, "m5_5_dd_kill_replay")


def test_telegram_daily_summary_drops_timer_latency_and_session_report_labels_it(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telegram daily summary omits Timer Latency (p95); session report labels it."""
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        await asyncio.sleep(0.01)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id="m5_5_timer_label",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
        on_runner_ready=lambda r: r._timer_latencies.append(59521.0),
    )
    daily_msgs = [txt for txt in tg.all_texts() if "Daily Summary" in txt]
    assert len(daily_msgs) == 1
    assert "Timer Latency (p95)" not in daily_msgs[0]

    report_out = _run_session_report(tmp_project, res_dir.name)
    assert "scheduled-exit gap, not platform latency" in report_out


@pytest.mark.parametrize("seed", list(range(15)))
def test_aggregate_risk_events_property_counts_match_journal(seed: int) -> None:
    """Property test: aggregated event counts and unique instruments always match raw events."""
    rng = random.Random(seed)
    rules = ["stale_exchange", "stale_receive", "feed_delay_p95", "suspension", "order_rate"]
    insts = ["NSE:EQ:TCS", "NSE:EQ:INFY", "NSE:EQ:ICICIBANK", "MCX:FUT:GOLD:2026-12-04", ""]
    raw: list[dict[str, Any]] = []
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    for i in range(rng.randint(0, 80)):
        r = rng.choice(rules)
        tgt = rng.choice(insts)
        dur = round(rng.uniform(0.5, 45.0), 3)
        st = t0 + timedelta(seconds=i * 3)
        en = st + timedelta(seconds=dur)
        raw.append(
            {
                "rule": r,
                "target": tgt,
                "action": "warn" if r in ("stale_exchange", "feed_delay_p95") else "block_entries",
                "start_time": st.isoformat(),
                "end_time": en.isoformat(),
                "duration_s": dur,
            }
        )
    agg = aggregate_risk_events(raw)
    assert sum(row["events"] for row in agg) == len(raw)
    for row in agg:
        matching = [e for e in raw if e["rule"] == row["rule"]]
        assert row["events"] == len(matching)
        expected_insts = sorted({e["target"] for e in matching if e["target"]})
        assert row["instruments"] == expected_insts
        assert row["instruments_affected"] == len(expected_insts)


@pytest.mark.parametrize(
    ("lags", "min_ticks", "expect_active"),
    [
        ([5.0], 3, False),
        ([5.0, 5.0], 3, False),
        ([5.0, 5.0, 5.0], 3, True),
        ([5.0, 5.0, 1.0, 5.0, 5.0], 3, False),
        ([5.0, 5.0, 1.0, 5.0, 5.0, 5.0], 3, True),
        ([2.0, 2.0, 2.0], 3, False),
    ],
)
def test_stale_exchange_consecutive_ticks_parametrized(
    tmp_path: Path, lags: list[float], min_ticks: int, expect_active: bool
) -> None:
    """stale_exchange evaluates recv_ts - exch_ts on arrival and requires min_ticks consecutive."""
    clk = SimClock(datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clk, in_memory=True)
    params = {
        "risk.monitor.stale_exchange.enabled": True,
        "risk.monitor.stale_exchange.action": "warn",
        "risk.monitor.stale_exchange.reset": "auto",
        "risk.monitor.stale_exchange.nse_seconds": 4.0,
        "risk.monitor.stale_exchange.min_ticks": min_ticks,
        "risk.monitor.feed_delay_p95.enabled": False,
    }
    guards = HealthGuards(params=params, risk_state=rs, clock=clk)
    for idx, lag in enumerate(lags):
        t = clk.now() + timedelta(seconds=idx + 1)
        guards.on_tick("NSE:EQ:TCS", t - timedelta(seconds=lag), t, now_dt=t)
    has_active = any(ev["rule"] == "stale_exchange" for ev in guards.all_events())
    assert has_active is expect_active


@pytest.mark.parametrize(
    ("inst", "age_s", "expect_guard", "expect_transient"),
    [
        ("NSE:EQ:TCS", 4.0, False, 0),
        ("NSE:EQ:TCS", 7.0, False, 1),
        ("NSE:EQ:TCS", 29.0, False, 1),
        ("NSE:EQ:TCS", 30.0, True, 0),
        ("MCX:FUT:GOLD:2026-12-04", 95.0, False, 1),
        ("MCX:FUT:GOLD:2026-12-04", 120.0, True, 0),
    ],
)
def test_stale_receive_two_tier_parametrized(
    tmp_path: Path, inst: str, age_s: float, expect_guard: bool, expect_transient: int
) -> None:
    """Transient stale_receive counts stats only; sustained raises block_entries guard."""
    clk = SimClock(datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clk, in_memory=True)
    guards = HealthGuards(params={}, risk_state=rs, clock=clk)
    t0 = clk.now()
    guards.on_tick(inst, t0, t0, now_dt=t0)
    t1 = t0 + timedelta(seconds=age_s)
    guards.check_staleness(t1)
    assert (len(guards.all_events()) > 0) is expect_guard
    assert guards.transient_receive_counts().get(inst, 0) == expect_transient


@pytest.mark.parametrize(
    ("targets", "gap_s", "expected_alerts"),
    [
        (["NSE:EQ:TCS", "NSE:EQ:TCS"], 10.0, 1),
        (["NSE:EQ:TCS", "NSE:EQ:INFY"], 10.0, 2),
        (["NSE:EQ:TCS", "NSE:EQ:TCS"], 65.0, 2),
    ],
)
def test_cooldown_per_rule_and_instrument_parametrized(
    tmp_path: Path, targets: list[str], gap_s: float, expected_alerts: int
) -> None:
    """block_entries alerts are rate-limited per (rule, instrument) by alert_cooldown_seconds."""
    clk = SimClock(datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC))
    sent: list[Any] = []

    class _N:
        def send(self, msg: Any) -> None:
            sent.append(msg)

    bridge = NotifyBridge([_N()], clock=clk)
    guards = HealthGuards(
        params={"risk.alert_cooldown_seconds": 60},
        clock=clk,
        notify=bridge,
    )
    for i, tgt in enumerate(targets):
        t = clk.now() + timedelta(seconds=i * gap_s)
        clk.set_time(t)
        guards._send_transition_alert("stale_receive", tgt, "start", "block_entries", f"msg-{i}", t)
    assert len(sent) == expected_alerts


@pytest.mark.parametrize("n_rules", [0, 1, 5, 10, 15])
def test_session_report_risk_block_line_cap_parametrized(tmp_project: Path, n_rules: int) -> None:
    """session report Risk block never exceeds 10 rule lines + see journal."""
    run_dir = tmp_project / "results" / f"cap_test_{n_rules}"
    run_dir.mkdir(parents=True, exist_ok=True)
    events = [
        {
            "rule": f"rule_{i:02d}",
            "action": "warn",
            "target": "NSE:EQ:TCS",
            "start_time": "2026-12-07T04:00:00+00:00",
            "end_time": "2026-12-07T04:00:05+00:00",
            "duration_s": 5.0,
        }
        for i in range(n_rules)
    ]
    metrics = {
        "mode": "paper",
        "risk_events": events,
        "risk_summary": aggregate_risk_events(events),
    }
    (run_dir / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    (run_dir / "session.md").write_text("Verdict: PASS\n", encoding="utf-8")
    out = _run_session_report(tmp_project, run_dir.name)
    if n_rules == 0:
        assert "Risk:                 None" in out
    else:
        risk_lines = []
        in_risk = False
        for ln in out.splitlines():
            if ln.startswith("Risk:"):
                in_risk = True
                continue
            if in_risk:
                if ln.startswith("  "):
                    risk_lines.append(ln)
                else:
                    break
        assert len(risk_lines) <= 11  # at most 10 rule lines + 1 'see journal' line
        assert "see journal" in risk_lines[-1]


@pytest.mark.parametrize("n_events", [0, 10, 100, 300])
def test_summary_md_under_150_words_with_many_risk_events(tmp_path: Path, n_events: int) -> None:
    """SUMMARY.md stays within 150 words regardless of how many guard events occurred."""
    from algodesk.results.writer import ResultsWriter

    events = [
        {
            "rule": f"rule_{i % 5}",
            "action": "warn",
            "target": f"NSE:EQ:SYM{i % 3}",
            "start_time": "2026-12-07T04:00:00+00:00",
            "end_time": "2026-12-07T04:00:05+00:00",
            "duration_s": 5.0,
        }
        for i in range(n_events)
    ]
    writer = ResultsWriter(run_id=f"sum_word_{n_events}", results_dir=tmp_path)
    out = writer.write(
        summary_info={"run_name": "demo", "mode": "paper", "verdict": "PASS"},
        metrics={
            "date": "2026-12-07",
            "mode": "paper",
            "net_pnl": 0.0,
            "gross_pnl": 0.0,
            "charges": 0.0,
            "trades": 0,
            "win_rate": 0.0,
            "closed_round_trips": 0,
            "max_drawdown": 0.0,
            "risk_events": events,
            "risk_summary": aggregate_risk_events(events),
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={"mode": "paper"},
    )
    summary_text = (out / "SUMMARY.md").read_text(encoding="utf-8")
    assert len(summary_text.split()) <= 150


@pytest.mark.parametrize("feed_halted", [False, True])
def test_feed_halted_text_only_when_feed_halted(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch, feed_halted: bool
) -> None:
    """The text 'Feed halted' appears only when the feed really halted."""
    inst = InstrumentId("NSE:EQ:RELIANCE")
    configure_paper_run(
        tmp_project,
        symbols=[str(inst)],
        fast=2,
        slow=4,
        qty=1,
        exit_time="15:45",
    )
    t0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    tg = TelegramHarness()

    holder: dict[str, SessionRunner] = {}

    async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
        yield Tick(instrument=inst, exch_ts=t0, recv_ts=t0, ltp=2500.0, ltq=1, volume=10)
        await asyncio.sleep(0.01)
        if feed_halted:
            holder["r"]._feed_halted = True
            holder["r"]._stop_reason = None
        else:
            c["killswitch"].trip(
                reason="daily_loss", by="risk_monitor", rule="daily_loss", values={"loss": 5000}
            )
            t1 = t0 + timedelta(seconds=2)
            clk.set_time(t1)
            yield Tick(instrument=inst, exch_ts=t1, recv_ts=t1, ltp=2501.0, ltq=1, volume=20)
            await asyncio.sleep(0.02)

    res_dir, _, _ = run_paper_with_stream(
        tmp_project,
        monkeypatch,
        t0=t0,
        stream_fn=_stream,
        harness=tg,
        run_id=f"m5_5_fh_{feed_halted}",
        param_overrides={"engine.feed_poll_timeout_ms": 20},
        on_runner_ready=lambda r: holder.__setitem__("r", r),
    )
    session_md = (res_dir / "session.md").read_text(encoding="utf-8")
    assert ("Feed halted" in session_md) is feed_halted
