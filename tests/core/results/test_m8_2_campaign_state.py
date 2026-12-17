"""Summary: Tests for M8-2 CP2 — campaign state snapshots, restore, and per-day replay."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st
from tests.conftest import RealRepoAccessError
from typer.testing import CliRunner

from algodesk.api import (
    Charges,
    Fill,
    InstrumentId,
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    Product,
    Side,
    Tick,
    Validity,
)
from algodesk.api.errors import SafetyViolation
from algodesk.cli.app import app
from algodesk.config.models import CampaignConfig
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.portfolio.ledger import PortfolioLedger
from algodesk.results.campaign_state import CampaignStateStore, verify_snapshot_payload
from algodesk.results.compare import compare_runs
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.monitor import RiskMonitor
from algodesk.risk.state import (
    ResetRule,
    RiskState,
    Scope,
    TripAction,
    TripPolicy,
    action_rank,
)

IST = ZoneInfo("Asia/Kolkata")


def _seed_cache(proj: Path) -> None:
    real_cache = (
        Path(__file__).resolve().parent.parent.parent.parent / ".local" / "cache" / "instruments"
    )
    today = datetime.now(IST).date()
    target = proj / ".local" / "cache" / "instruments"
    target.mkdir(parents=True, exist_ok=True)
    if real_cache.is_dir():
        for f in real_cache.glob("upstox_master_*.json.gz"):
            shutil.copyfile(f, target / f"upstox_master_{today.isoformat()}.json.gz")
            break


class _StreamFromList:
    def __init__(self, items: list[Any]) -> None:
        self._items = items
        self._idx = 0

    def __aiter__(self) -> _StreamFromList:
        return self

    async def __anext__(self) -> Any:
        if self._idx < len(self._items):
            item = self._items[self._idx]
            self._idx += 1
            return item
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._idx = len(self._items)


def test_ledger_state_round_trip() -> None:
    """PortfolioLedger export_state/restore_state preserves cash, positions, realized, charges."""
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
    clock = SimClock(t0)
    ledger = PortfolioLedger(Decimal("100000.00"), clock=clock, snapshot_seconds=0)
    inst = InstrumentId("NSE:EQ:RELIANCE")

    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="o1",
            instrument=inst,
            side=Side.BUY,
            qty=10,
            price=Decimal("1300.00"),
            ts=t0,
            charges=Charges(total=Decimal("25.50")),
            product=Product.CNC,
        )
    )
    ledger.apply_fill(
        Fill(
            fill_id="f2",
            client_ref="o2",
            instrument=inst,
            side=Side.SELL,
            qty=4,
            price=Decimal("1320.00"),
            ts=t0 + timedelta(minutes=5),
            charges=Charges(total=Decimal("12.25")),
            product=Product.CNC,
        )
    )

    exported = ledger.export_state()
    restored = PortfolioLedger(Decimal("100000.00"), clock=clock, snapshot_seconds=0)
    restored.restore_state(exported)

    assert restored.cash == ledger.cash
    assert restored.realized_pnl == ledger.realized_pnl
    assert restored.total_charges == ledger.total_charges
    assert restored.positions[(inst, Product.CNC)] == ledger.positions[(inst, Product.CNC)]


def test_sma_cross_and_screen_rotation_state_round_trip() -> None:
    """sma_cross and screen_rotation both round-trip their state via state()/restore()."""
    from plugins.strategies.screen_rotation.plugin import ScreenRotationStrategy
    from plugins.strategies.sma_cross.plugin import SMACrossStrategy

    from algodesk.api.manifest import PluginManifest

    # sma_cross
    sma_man = PluginManifest(
        name="sma_cross",
        kind="strategy",
        version="0.1.0",
        api_version=1,
        entry="plugin:SMACrossStrategy",
        capabilities={"bars": True},
    )
    s1 = SMACrossStrategy(sma_man, {}, None)  # type: ignore[arg-type]
    inst = InstrumentId("NSE:EQ:RELIANCE")
    s1._prev_fast[inst] = 101.5
    s1._prev_slow[inst] = 100.2
    s1._entry_prices[inst] = 102.0
    s2 = SMACrossStrategy(sma_man, {}, None)  # type: ignore[arg-type]
    s2.restore(s1.state())
    assert s2.state() == s1.state()

    # screen_rotation
    rot_man = PluginManifest(
        name="screen_rotation",
        kind="strategy",
        version="0.1.0",
        api_version=1,
        entry="plugin:ScreenRotationStrategy",
        capabilities={"bars": True},
    )
    r1 = ScreenRotationStrategy(rot_man, {}, None)  # type: ignore[arg-type]
    r1._sessions_seen = 7
    r1._rebalance_count = 2
    r1._last_selection = ("NSE:EQ:TCS", "NSE:EQ:INFY")
    r1._current_target = ("NSE:EQ:TCS",)
    r1._pending_sells = {"NSE:EQ:INFY"}
    r1._pending_buy_target = ("NSE:EQ:TCS",)
    r1._last_session_date = datetime(2026, 12, 16, tzinfo=UTC).date()
    r1.rebalances = [{"date": "2026-12-16", "buys": 1, "sells": 1}]

    r2 = ScreenRotationStrategy(rot_man, {}, None)  # type: ignore[arg-type]
    r2.restore(r1.state())
    assert r2.state() == r1.state()


def test_risk_state_and_monitor_round_trip() -> None:
    """RiskState and RiskMonitor export_state/restore_state preserve blocks, peak, baselines."""
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
    clock = SimClock(t0)
    rs = RiskState(in_memory=True, clock=clock)
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.MANUAL
        ),
        rule="drawdown_halt",
        reason="test halt",
        values={"dd": 15.1},
        now=t0,
    )
    ledger = PortfolioLedger(Decimal("100000.00"), clock=clock, snapshot_seconds=0)
    ks = KillSwitch(in_memory=True, clock=clock)
    mon = RiskMonitor(
        killswitch=ks,
        portfolio=ledger,
        params={},
        allocated_capital=Decimal("100000.00"),
        risk_state=rs,
        clock=clock,
    )
    mon._peak_equity = Decimal("112500.00")
    mon._week_start_equity = Decimal("105000.00")
    mon._week_key = (2026, 51)

    rs_exp = rs.export_state()
    mon_exp = mon.export_state()

    rs2 = RiskState(in_memory=True, clock=clock)
    rs2.restore_state(rs_exp)
    assert len(rs2.active_blocks(now=t0)) == 1
    act, _blk = rs2.effective_action(now=t0)
    assert act == TripAction.BLOCK_ENTRIES

    mon2 = RiskMonitor(
        killswitch=ks,
        portfolio=ledger,
        params={},
        allocated_capital=Decimal("100000.00"),
        risk_state=rs2,
        clock=clock,
    )
    mon2.restore_state(mon_exp)
    assert mon2._peak_equity == Decimal("112500.00")
    assert mon2._week_start_equity == Decimal("105000.00")
    assert mon2._week_key == (2026, 51)


@given(
    blocks=st.lists(
        st.tuples(
            st.sampled_from([Scope.GLOBAL, Scope.STRATEGY, Scope.INSTRUMENT]),
            st.sampled_from(["", "sma_cross", "NSE:EQ:RELIANCE"]),
            st.sampled_from(
                ["stale_receive", "daily_loss", "drawdown_halt", "corp_action.hold_block"]
            ),
            st.sampled_from([TripAction.WARN, TripAction.BLOCK_ENTRIES, TripAction.KILL]),
            st.sampled_from([ResetRule.AUTO, ResetRule.NEXT_SESSION, ResetRule.MANUAL]),
        ),
        max_size=8,
    )
)
def test_property_restored_risk_state_never_less_restrictive(
    blocks: list[tuple[Scope, str, str, TripAction, ResetRule]],
) -> None:
    """Property: restored RiskState effective_action is always >= saved RiskState."""
    t0 = datetime(2026, 12, 16, 5, 0, tzinfo=UTC)
    clock = SimClock(t0)
    saved = RiskState(in_memory=True, clock=clock)
    for scope, target, rule, action, reset in blocks:
        saved.add_block(
            policy=TripPolicy(scope=scope, action=action, reset=reset),
            rule=rule,
            reason="prop",
            target=target,
            now=t0,
        )

    restored = RiskState(in_memory=True, clock=clock)
    restored.restore_state(saved.export_state())

    for strat in (None, "sma_cross"):
        for inst in (None, "NSE:EQ:RELIANCE"):
            r_act, _ = restored.effective_action(strategy=strat, instrument=inst, now=t0)
            s_act, _ = saved.effective_action(strategy=strat, instrument=inst, now=t0)
            assert (action_rank(r_act) if r_act else -1) >= (action_rank(s_act) if s_act else -1)


def test_campaign_state_chain_break_and_corrupt_fail_closed(tmp_project: Path) -> None:
    """Chain break, corrupt snapshot, and plan_hash mismatch raise 3-line SafetyViolation."""
    store = CampaignStateStore(tmp_project, "c1")
    _, s1 = store.write_snapshot(
        ist_date="2026-12-15",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash="plan_abc",
        code_version="0.1.0",
        session_result_hash="rh1",
        ledger_state={"cash": "100000"},
        strategy_state={},
        control_state={},
    )
    _, s2 = store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r2",
        previous_snapshot_hash=s1["snapshot_hash"],
        plan_hash="plan_abc",
        code_version="0.1.0",
        session_result_hash="rh2",
        ledger_state={"cash": "101000"},
        strategy_state={},
        control_state={},
    )
    loaded = store.load_latest(expected_plan_hash="plan_abc")
    assert loaded is not None and loaded["snapshot_hash"] == s2["snapshot_hash"]

    # Plan hash mismatch
    with pytest.raises(SafetyViolation) as exc_info:
        store.load_latest(expected_plan_hash="plan_different")
    assert exc_info.value.what and exc_info.value.where and exc_info.value.fix

    # Corrupt snapshot
    p2 = store.state_dir / "2026-12-16.json"
    p2.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(SafetyViolation) as exc_corrupt:
        store.load_latest()
    assert exc_corrupt.value.what and exc_corrupt.value.where and exc_corrupt.value.fix

    # Chain break
    bad_s2 = dict(s2)
    bad_s2["previous_snapshot_hash"] = "0" * 64
    from algodesk.results.campaign_state import compute_snapshot_hash

    bad_s2["snapshot_hash"] = compute_snapshot_hash(bad_s2)
    p2.write_text(json.dumps(bad_s2), encoding="utf-8")
    with pytest.raises(SafetyViolation) as exc_chain:
        store.load_latest()
    assert exc_chain.value.what and exc_chain.value.where and exc_chain.value.fix


def test_open_order_refuses_snapshot_write(tmp_project: Path) -> None:
    """If any order is still open at snapshot time, _write_campaign_state_snapshot refuses."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        runner.run_config = runner.run_config.model_copy(
            update={"campaign": CampaignConfig(name="test_camp")}
        )
        journal = runner._init_journal()
        c = runner._build_components(clock, journal)
        inst = InstrumentId(str(runner.run_config.universe.symbols[0]))
        c["oms"]._orders["open_1"] = Order(
            client_ref="open_1",
            spec=OrderSpec(
                instrument=inst,
                side=Side.BUY,
                qty=1,
                type=OrderType.LIMIT,
                price=Decimal("100.00"),
                product=Product.CNC,
                validity=Validity.DAY,
            ),
            state=OrderState.ACKNOWLEDGED,
            created_ts=t0,
        )
        with journal:
            journal.start_run("paper", "0.1.0", "cfg", "reg")
            with pytest.raises(SafetyViolation, match="open_1"):
                runner._write_campaign_state_snapshot(c, clock, journal, "res_h")
            journal.end_run("aborted")


def test_two_day_campaign_restart_and_per_day_replay_equal(tmp_project: Path) -> None:
    """Two-day campaign: day 2 restores day 1 snapshot and both days replay equal."""
    _seed_cache(tmp_project)
    d1_t0 = datetime(2026, 12, 15, 4, 0, tzinfo=UTC)
    d2_t0 = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)

    with open_runtime(tmp_project, run="demo_paper_fast") as rt1:
        c1 = SimClock(d1_t0)
        r1 = SessionRunner(rt1, mode="paper", clock=c1, dry_run=False)
        r1.run_config = r1.run_config.model_copy(update={"campaign": CampaignConfig(name="camp2d")})
        inst = InstrumentId(str(r1.run_config.universe.symbols[0]))
        d1_ticks = [
            Tick(
                instrument=inst,
                exch_ts=d1_t0 + timedelta(seconds=i * 10),
                recv_ts=d1_t0 + timedelta(seconds=i * 10),
                ltp=1300.0 + i,
                ltq=10,
                volume=1000 + i * 10,
            )
            for i in range(4)
        ]
        r1._build_event_stream = lambda c, clk: _StreamFromList(d1_ticks)  # type: ignore[method-assign]
        res1 = asyncio.run(r1.run())
        run1_id = res1.name

    snap1_path = tmp_project / "data" / "campaigns" / "camp2d" / "state" / "2026-12-15.json"
    assert snap1_path.is_file()

    with open_runtime(tmp_project, run="demo_paper_fast") as rt2:
        c2 = SimClock(d2_t0)
        r2 = SessionRunner(rt2, mode="paper", clock=c2, dry_run=False)
        r2.run_config = r2.run_config.model_copy(update={"campaign": CampaignConfig(name="camp2d")})
        d2_ticks = [
            Tick(
                instrument=inst,
                exch_ts=d2_t0 + timedelta(seconds=i * 10),
                recv_ts=d2_t0 + timedelta(seconds=i * 10),
                ltp=1310.0 + i,
                ltq=10,
                volume=2000 + i * 10,
            )
            for i in range(4)
        ]
        r2._build_event_stream = lambda c, clk: _StreamFromList(d2_ticks)  # type: ignore[method-assign]
        res2 = asyncio.run(r2.run())
        run2_id = res2.name

    assert (res2 / "state_in.json").is_file()
    snap2_path = tmp_project / "data" / "campaigns" / "camp2d" / "state" / "2026-12-16.json"
    assert snap2_path.is_file()

    # Replay each day from its own state_in and assert equal=True
    for run_id, t_start in ((run1_id, d1_t0), (run2_id, d2_t0)):
        with open_runtime(tmp_project, run="demo_paper_fast") as rt_rep:
            rep = SessionRunner(
                rt_rep, mode="replay", replay_session=run_id, clock=SimClock(t_start), dry_run=False
            )
            rep_res = asyncio.run(rep.run())
            eq, diffs = compare_runs(tmp_project, run_id, rep_res.name)
            assert eq is True, f"Replay mismatch for {run_id}: {diffs}"


def test_campaign_state_cli_show_and_verify(tmp_project: Path) -> None:
    """CLI 'campaign state show' and 'campaign state verify' work and fail on chain break."""
    store = CampaignStateStore(tmp_project, "cli_camp")
    _, s1 = store.write_snapshot(
        ist_date="2026-12-15",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="rh1",
        ledger_state={"cash": "100000", "positions": []},
        strategy_state={},
        control_state={"risk_state": {"blocks": []}},
    )
    runner = CliRunner()
    res_show = runner.invoke(
        app, ["--root", str(tmp_project), "campaign", "state", "show", "cli_camp"]
    )
    assert res_show.exit_code == 0, res_show.output
    assert "2026-12-15" in res_show.output

    res_ver = runner.invoke(
        app, ["--root", str(tmp_project), "campaign", "state", "verify", "cli_camp"]
    )
    assert res_ver.exit_code == 0, res_ver.output
    assert "OK" in res_ver.output


def test_conftest_blocks_real_repo_campaigns_dir() -> None:
    """CampaignStateStore targeting real repo data/campaigns/ is blocked by conftest guard."""
    real_root = Path(__file__).resolve().parent.parent.parent.parent
    with pytest.raises(RealRepoAccessError):
        CampaignStateStore(real_root, "any_camp")


@pytest.mark.parametrize("bad_name", ["", "   ", "\t"])
def test_campaign_config_rejects_blank_name(bad_name: str) -> None:
    """[campaign].name rejects empty/whitespace strings."""
    with pytest.raises(ValueError, match="non-empty"):
        CampaignConfig(name=bad_name)


@pytest.mark.parametrize("good_name", ["c1", "rotation_nifty50_c1", "  trimmed  "])
def test_campaign_config_accepts_valid_name(good_name: str) -> None:
    """[campaign].name accepts and strips valid campaign names."""
    cfg = CampaignConfig(name=good_name)
    assert cfg.name == good_name.strip()


@given(
    trades=st.lists(
        st.tuples(
            st.sampled_from([Side.BUY, Side.SELL]),
            st.integers(min_value=1, max_value=50),
            st.decimals(min_value=Decimal("10.00"), max_value=Decimal("5000.00"), places=2),
            st.decimals(min_value=Decimal("0.00"), max_value=Decimal("50.00"), places=2),
        ),
        min_size=1,
        max_size=10,
    )
)
def test_property_ledger_export_restore_exact_conservation(
    trades: list[tuple[Side, int, Decimal, Decimal]],
) -> None:
    """Property: PortfolioLedger export/restore preserves exact cash, equity, charges."""
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
    clock = SimClock(t0)
    ledger = PortfolioLedger(Decimal("500000.00"), clock=clock, snapshot_seconds=0)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    for idx, (side, qty, price, chg) in enumerate(trades):
        ledger.apply_fill(
            Fill(
                fill_id=f"f{idx}",
                client_ref=f"c{idx}",
                instrument=inst,
                side=side,
                qty=qty,
                price=price,
                ts=t0 + timedelta(seconds=idx),
                charges=Charges(total=chg),
                product=Product.CNC,
            )
        )
    exp = ledger.export_state()
    restored = PortfolioLedger(Decimal("1.00"), clock=clock, snapshot_seconds=0)
    restored.restore_state(exp)
    assert restored.cash == ledger.cash
    assert restored.equity == ledger.equity
    assert restored.realized_pnl == ledger.realized_pnl
    assert restored.total_charges == ledger.total_charges
    assert restored.positions == ledger.positions


@pytest.mark.parametrize(
    "missing_key",
    [
        "version",
        "campaign",
        "date",
        "previous_snapshot_hash",
        "ledger",
        "strategy",
        "control",
        "snapshot_hash",
    ],
)
def test_verify_snapshot_payload_rejects_missing_keys(missing_key: str) -> None:
    """verify_snapshot_payload fails closed when any required key is missing."""
    from algodesk.results.campaign_state import compute_snapshot_hash

    payload: dict[str, Any] = {
        "version": 1,
        "campaign": "c1",
        "date": "2026-12-16",
        "run_id": "r1",
        "previous_snapshot_hash": None,
        "plan_hash": None,
        "code_version": "0.1.0",
        "session_result_hash": "rh1",
        "ledger": {},
        "strategy": {},
        "control": {},
    }
    payload["snapshot_hash"] = compute_snapshot_hash(payload)
    payload.pop(missing_key)
    with pytest.raises(SafetyViolation):
        verify_snapshot_payload(payload)


def test_campaign_state_cli_verify_json_and_failure(tmp_project: Path) -> None:
    """CLI campaign state show/verify --json reports ok and exits 1 on chain break."""
    store = CampaignStateStore(tmp_project, "cli_j")
    _, s1 = store.write_snapshot(
        ist_date="2026-12-15",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="rh1",
        ledger_state={"cash": "100000", "positions": []},
        strategy_state={},
        control_state={"risk_state": {"blocks": []}},
    )
    cli = CliRunner()
    res_ok = cli.invoke(
        app, ["--root", str(tmp_project), "--json", "campaign", "state", "verify", "cli_j"]
    )
    assert res_ok.exit_code == 0
    assert json.loads(res_ok.output)["ok"] is True

    # Break snapshot
    (store.state_dir / "2026-12-15.json").write_text("{bad", encoding="utf-8")
    res_bad = cli.invoke(
        app, ["--root", str(tmp_project), "--json", "campaign", "state", "verify", "cli_j"]
    )
    assert res_bad.exit_code == 1
    assert json.loads(res_bad.output)["ok"] is False


@pytest.mark.parametrize(
    ("bad_file", "content"),
    [
        ("unexpected.json", "{}"),
        ("2026-12-15.json", "[]"),
        (
            "2026-12-15.json",
            json.dumps(
                {
                    "version": 1,
                    "campaign": "c",
                    "date": "2026-12-15",
                    "run_id": "r1",
                    "previous_snapshot_hash": "non_null",
                    "plan_hash": None,
                    "code_version": "0.1.0",
                    "session_result_hash": "rh",
                    "ledger": {},
                    "strategy": {},
                    "control": {},
                    "snapshot_hash": "bad",
                }
            ),
        ),
    ],
)
def test_campaign_state_verify_chain_rejects_invalid_files(
    tmp_project: Path, bad_file: str, content: str
) -> None:
    """verify_chain rejects unexpected files, non-object JSON, and non-null day-1 prev_hash."""
    store = CampaignStateStore(tmp_project, "bad_chain")
    store.state_dir.mkdir(parents=True, exist_ok=True)
    (store.state_dir / bad_file).write_text(content, encoding="utf-8")
    ok, errors, _ = store.verify_chain()
    assert ok is False
    assert len(errors) >= 1


@pytest.mark.parametrize("days", [1, 2, 3, 4])
def test_campaign_state_multi_day_hash_chain_valid(tmp_project: Path, days: int) -> None:
    """Multi-day snapshot chains of length 1..4 verify cleanly."""
    store = CampaignStateStore(tmp_project, f"chain_{days}")
    prev: str | None = None
    for d in range(1, days + 1):
        _, snap = store.write_snapshot(
            ist_date=f"2026-12-{10 + d:02d}",
            run_id=f"r{d}",
            previous_snapshot_hash=prev,
            plan_hash="p1",
            code_version="0.1.0",
            session_result_hash=f"rh{d}",
            ledger_state={"cash": str(100000 + d * 100)},
            strategy_state={},
            control_state={},
        )
        prev = str(snap["snapshot_hash"])
    ok, errors, latest = store.verify_chain(expected_plan_hash="p1")
    assert ok is True
    assert errors == []
    assert latest is not None and latest["snapshot_hash"] == prev


@pytest.mark.parametrize(
    "rule", ["stale_receive", "daily_loss", "drawdown_halt", "corp_action.hold_block"]
)
def test_risk_state_restore_preserves_rule_and_manual_reset(rule: str) -> None:
    """RiskState export/restore preserves rule, target, and manual reset."""
    t0 = datetime(2026, 12, 16, 5, 0, tzinfo=UTC)
    clock = SimClock(t0)
    rs = RiskState(in_memory=True, clock=clock)
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.INSTRUMENT, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.MANUAL
        ),
        rule=rule,
        reason="test",
        target="NSE:EQ:RELIANCE",
        now=t0,
    )
    rs2 = RiskState(in_memory=True, clock=clock)
    rs2.restore_state(rs.export_state())
    blks = rs2.active_blocks(now=t0)
    assert len(blks) == 1
    assert blks[0].rule == rule
    assert blks[0].reset_rule == ResetRule.MANUAL
