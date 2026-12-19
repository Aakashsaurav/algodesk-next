"""M8-4 tests: campaign registry, day counting, pause rules, calendar edge, and summary."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import ConfigError, SafetyViolation
from algodesk.cli.app import app
from algodesk.results.campaign_plan import CampaignCriteria, CampaignPlan, canonical_plan_hash
from algodesk.results.campaign_registry import (
    CAMPAIGN_STATUS_ACTIVE,
    CAMPAIGN_STATUS_PAUSED,
    CAMPAIGN_STATUS_REVIEW_REQUIRED,
    CampaignRegistry,
    check_calendar_lookahead,
    evaluate_day_count,
    is_calendar_covered_for_date,
    list_campaigns,
    next_session_covered,
    validate_campaign_start,
)
from algodesk.results.campaign_report import format_daily_campaign_summary
from algodesk.results.campaign_state import CampaignStateStore
from algodesk.results.lifecycle import LifecycleState, LifecycleStore

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_plan(
    name: str = "camp_test",
    strategy: str = "screen_rotation",
    run: str = "camp_run",
    backtest_run: str | None = "rotation_5d_bt",
    min_sessions: int = 5,
    min_trades: int = 10,
    exception: str | None = "swing: at least 2 rebalances",
    min_rebalances: int = 2,
) -> tuple[CampaignPlan, str]:
    plan = CampaignPlan(
        name=name,
        strategy=strategy,
        run=run,
        risk_profile="swing",
        backtest_run=backtest_run,
        min_sessions=min_sessions,
        min_trades=min_trades,
        exception=exception,
        min_rebalances=min_rebalances,
        criteria=CampaignCriteria(
            completed_sessions_pct=95.0,
            unhandled_exceptions=0,
            replay_equal_pct=100.0,
            signal_agreement_pct=90.0,
            median_entry_slippage_bps_max=10.0,
            hard_limit_breaches=0,
            unreviewed_blocks=0,
        ),
    )
    return plan, canonical_plan_hash(plan)


def _write_plan_toml(path: Path, name: str = "camp_test", run: str = "camp_run") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'name = "{name}"\n'
        f'strategy = "screen_rotation"\n'
        f'run = "{run}"\n'
        f'backtest_run = "rotation_5d_bt"\n'
        f'risk_profile = "swing"\n'
        f"min_sessions = 5\n"
        f"min_trades = 10\n"
        f'exception = "swing exception"\n'
        f"min_rebalances = 2\n\n"
        f"[criteria]\n"
        f"completed_sessions_pct = 95\n"
        f"unhandled_exceptions = 0\n"
        f"replay_equal_pct = 100\n"
        f"signal_agreement_pct = 90\n"
        f"median_entry_slippage_bps_max = 10\n"
        f"hard_limit_breaches = 0\n"
        f"unreviewed_blocks = 0\n",
        encoding="utf-8",
    )
    return path


def _write_run_toml(root: Path, run_name: str, campaign_name: str | None) -> Path:
    p = root / "config" / "runs" / f"{run_name}.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    camp_block = f'\n[campaign]\nname = "{campaign_name}"\n' if campaign_name else ""
    p.write_text(
        f"allocated_capital = 1000000\n\n"
        f"[run]\n"
        f'name = "{run_name}"\n'
        f'mode = "paper"\n'
        f"{camp_block}\n"
        f"[data_source]\n"
        f'plugin = "upstox"\n\n'
        f"[execution_venue]\n"
        f'plugin = "sim"\n\n'
        f"[fees]\n"
        f'schedule = "zerodha_nse"\n\n'
        f"[[calendars]]\n"
        f'plugin = "exchange"\n'
        f'exchange = "nse"\n\n'
        f"[secrets]\n"
        f'plugin = "keychain"\n\n'
        f"[universe]\n"
        f'symbols = ["NSE:EQ:RELIANCE"]\n\n'
        f"[[strategies]]\n"
        f'plugin = "screen_rotation"\n'
        f'risk_profile = "swing"\n'
        f'params = {{ group = "nifty50" }}\n',
        encoding="utf-8",
    )
    return p


class _FakeCalendar:
    def __init__(self, last_date: date | None = None, raise_on: set[date] | None = None) -> None:
        self.last_date = last_date
        self.raise_on = raise_on or set()

    def is_trading_day(self, d: date) -> bool:
        if d in self.raise_on:
            raise ValueError(f"no calendar data for {d}")
        if self.last_date is not None and d > self.last_date:
            raise ValueError(f"calendar ends on {self.last_date}")
        return d.weekday() < 5


def test_registry_start_and_load(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    assert not reg.exists()
    meta = reg.start(
        plan=plan,
        plan_hash=p_hash,
        plan_path="config/campaigns/camp_test.toml",
        start_date=date(2026, 12, 21),
        machine="runner-1",
    )
    assert reg.exists()
    assert meta["plan_hash"] == p_hash
    assert meta["status"] == CAMPAIGN_STATUS_ACTIVE
    assert meta["machine"] == "runner-1"
    assert reg.load()["start_date"] == "2026-12-21"


def test_registry_plan_hash_immutability_same_hash_ok(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(
        plan=plan,
        plan_hash=p_hash,
        plan_path="config/campaigns/camp_test.toml",
        start_date=date(2026, 12, 21),
    )
    meta2 = reg.start(
        plan=plan,
        plan_hash=p_hash,
        plan_path="config/campaigns/camp_test.toml",
        start_date=date(2026, 12, 22),
    )
    assert meta2["start_date"] == "2026-12-21"


def test_registry_plan_hash_mismatch_refused(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(
        plan=plan,
        plan_hash=p_hash,
        plan_path="config/campaigns/camp_test.toml",
        start_date=date(2026, 12, 21),
    )
    _other_plan, other_hash = _make_plan(min_sessions=25)
    assert other_hash != p_hash
    with pytest.raises(SafetyViolation, match="plan hash mismatch"):
        reg.start(
            plan=plan,
            plan_hash=other_hash,
            plan_path="config/campaigns/camp_test.toml",
            start_date=date(2026, 12, 21),
        )


def test_registry_load_missing_raises(tmp_path: Path) -> None:
    reg = CampaignRegistry(tmp_path, "missing")
    with pytest.raises(ConfigError, match="not started"):
        reg.load()


def test_registry_load_corrupt_raises(tmp_path: Path) -> None:
    reg = CampaignRegistry(tmp_path, "bad")
    reg.meta_path.parent.mkdir(parents=True, exist_ok=True)
    reg.meta_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(SafetyViolation, match="Corrupt campaign registry"):
        reg.load()


def test_two_simulated_weeks_day_counting(tmp_path: Path) -> None:
    """Simulate 10 trading days: counted, missed, deferred, corp-action flagged, paused."""
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    start = date(2026, 12, 14)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=start)

    # Week 1: Mon-Fri
    d1 = reg.write_day_record(ist_date=date(2026, 12, 14), coverage_pct=100.0, rebalance_done=True)
    assert d1["counted"] is True and d1["day_number"] == 1
    d2 = reg.write_day_record(ist_date=date(2026, 12, 15), coverage_pct=96.0)
    assert d2["counted"] is True and d2["day_number"] == 2
    d3 = reg.write_day_record(ist_date=date(2026, 12, 16), missed_reason="server down")
    assert d3["counted"] is False and d3["status"] == "missed"
    d4 = reg.write_day_record(ist_date=date(2026, 12, 17), coverage_pct=92.0, min_coverage_pct=95.0)
    assert d4["counted"] is False and d4["status"] == "missed"
    d5 = reg.write_day_record(
        ist_date=date(2026, 12, 18), coverage_pct=99.0, rebalance_deferred=True
    )
    assert d5["counted"] is True and d5["status"] == "deferred" and d5["day_number"] == 3

    # Week 2: Mon-Fri
    d6 = reg.write_day_record(
        ist_date=date(2026, 12, 21), coverage_pct=100.0, corp_action_hold_flag=True
    )
    assert d6["counted"] is True and d6["status"] == "flagged" and d6["day_number"] == 4
    assert reg.load()["status"] == CAMPAIGN_STATUS_ACTIVE
    d7 = reg.write_day_record(
        ist_date=date(2026, 12, 22), coverage_pct=100.0, block_entries_tripped=True
    )
    assert d7["counted"] is False and d7["review_required"] is True
    assert reg.load()["status"] == CAMPAIGN_STATUS_REVIEW_REQUIRED
    d8 = reg.write_day_record(ist_date=date(2026, 12, 23), coverage_pct=100.0)
    assert d8["counted"] is False and d8["status"] == "paused"
    reg.resume("investigated block_entries")
    d9 = reg.write_day_record(ist_date=date(2026, 12, 24), coverage_pct=100.0, rebalance_done=True)
    assert d9["counted"] is True and d9["day_number"] == 5
    d10 = reg.write_day_record(ist_date=date(2026, 12, 25), coverage_pct=95.0)
    assert d10["counted"] is True and d10["day_number"] == 6

    st = reg.status()
    assert st.counted_days == 6
    assert st.missed_days == 2
    assert st.paused_days == 2
    assert st.rebalances_done == 2
    assert st.deferred_days == 1
    assert st.flagged_days == 1


@pytest.mark.parametrize(
    ("kwargs", "expected_counted", "expected_status"),
    [
        ({"unhandled_exceptions": 0, "coverage_pct": 95.0}, True, "counted"),
        ({"unhandled_exceptions": 0, "coverage_pct": 94.9}, False, "missed"),
        ({"unhandled_exceptions": 1, "coverage_pct": 100.0}, False, "missed"),
        (
            {"unhandled_exceptions": 0, "coverage_pct": 100.0, "rebalance_deferred": True},
            True,
            "deferred",
        ),
        (
            {"unhandled_exceptions": 0, "coverage_pct": 100.0, "corp_action_hold_flag": True},
            True,
            "flagged",
        ),
        (
            {"unhandled_exceptions": 0, "coverage_pct": 100.0, "missed_reason": "no login"},
            False,
            "missed",
        ),
        (
            {"unhandled_exceptions": 0, "coverage_pct": 100.0, "campaign_status": "paused"},
            False,
            "paused",
        ),
        (
            {
                "unhandled_exceptions": 0,
                "coverage_pct": 100.0,
                "campaign_status": "review_required",
            },
            False,
            "paused",
        ),
    ],
)
def test_evaluate_day_count_matrix(
    kwargs: dict[str, Any], expected_counted: bool, expected_status: str
) -> None:
    base: dict[str, Any] = {
        "unhandled_exceptions": 0,
        "coverage_pct": 100.0,
        "min_coverage_pct": 95.0,
        "campaign_status": CAMPAIGN_STATUS_ACTIVE,
    }
    base.update(kwargs)
    counted, status, _reason = evaluate_day_count(**base)
    assert counted is expected_counted
    assert status == expected_status


def test_pause_on_kill_sets_review_required(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    rec = reg.write_day_record(ist_date=date(2026, 12, 21), coverage_pct=100.0, killed=True)
    assert rec["review_required"] is True
    assert rec["counted"] is False
    assert reg.load()["status"] == CAMPAIGN_STATUS_REVIEW_REQUIRED


def test_pause_on_hard_limit_breach_sets_review_required(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    rec = reg.write_day_record(
        ist_date=date(2026, 12, 21), coverage_pct=100.0, hard_limit_breaches=2
    )
    assert rec["review_required"] is True
    assert "hard_limit_breaches=2" in str(reg.load()["pause_reason"])


def test_pause_and_resume_validation(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    with pytest.raises(ConfigError, match="cannot be empty"):
        reg.pause("   ")
    reg.pause("manual check")
    assert reg.load()["status"] == CAMPAIGN_STATUS_PAUSED
    with pytest.raises(ConfigError, match="cannot be empty"):
        reg.resume("   ")
    meta = reg.resume("all clear")
    assert meta["status"] == CAMPAIGN_STATUS_ACTIVE
    assert len(meta["pause_history"]) == 2


def test_calendar_lookahead_and_edge_helpers() -> None:
    cal_ok = _FakeCalendar(last_date=date(2027, 1, 31))
    ok, msg = check_calendar_lookahead(cal_ok, date(2026, 12, 21), 10)
    assert ok is True and msg == ""

    cal_edge = _FakeCalendar(last_date=date(2026, 12, 31))
    ok2, msg2 = check_calendar_lookahead(cal_edge, date(2026, 12, 21), 10)
    assert ok2 is False
    assert "Calendar ends" in msg2

    cov, _ = is_calendar_covered_for_date(cal_edge, date(2026, 12, 31))
    assert cov is True
    cov2, detail2 = is_calendar_covered_for_date(cal_edge, date(2027, 1, 1))
    assert cov2 is False and "2026-12-31" in detail2

    n_ok, next_d, n_err = next_session_covered(cal_edge, date(2026, 12, 31))
    assert n_ok is False and next_d == date(2027, 1, 1) and n_err


def test_calendar_none_handled_gracefully() -> None:
    ok, _ = check_calendar_lookahead(None, date(2026, 12, 21), 10)
    assert ok is False
    cov, _ = is_calendar_covered_for_date(None, date(2026, 12, 21))
    assert cov is False
    n_ok, _, _ = next_session_covered(None, date(2026, 12, 21))
    assert n_ok is False


def test_list_campaigns_and_not_started_status(tmp_path: Path) -> None:
    assert list_campaigns(tmp_path) == []
    reg = CampaignRegistry(tmp_path, "alpha")
    st = reg.status()
    assert st.started is False and st.status == "not_started"
    plan, p_hash = _make_plan(name="alpha")
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    assert list_campaigns(tmp_path) == ["alpha"]


def test_validate_campaign_start_all_pass(tmp_project: Path) -> None:
    plan_file = _write_plan_toml(tmp_project / "config" / "campaigns" / "camp_test.toml")
    _write_run_toml(tmp_project, "camp_run", "camp_test")
    lc = LifecycleStore(tmp_project / "data" / "state" / "strategies.db")
    lc.record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.PAPER,
        plugin_code_hash="abc123",
        note="ok",
        evidence={"plan": "p.toml"},
    )
    fake_strat = type("P", (), {"name": "screen_rotation", "code_hash": "abc123"})()
    chk = validate_campaign_start(
        tmp_project,
        plan_file,
        known_strategies={"screen_rotation": fake_strat},
        known_risk_profiles={"swing"},
        lifecycle_store=lc,
        calendar=_FakeCalendar(last_date=date(2027, 2, 1)),
        today_ist=date(2026, 12, 21),
        has_daily_bars_fn=lambda _g: True,
    )
    assert chk.ok is True, chk.errors
    assert chk.errors == ()


def test_validate_campaign_start_missing_bars_returns_accumulate_cmd(tmp_path: Path) -> None:
    plan_file = _write_plan_toml(tmp_path / "config" / "campaigns" / "camp_test.toml")
    _write_run_toml(tmp_path, "camp_run", "camp_test")
    chk = validate_campaign_start(
        tmp_path,
        plan_file,
        has_daily_bars_fn=lambda _g: False,
    )
    assert chk.ok is False
    assert (
        chk.accumulate_cmd
        == "algodesk data accumulate --group nifty50 --source upstox --timeframe 1d"
    )


def test_validate_campaign_start_rejects_wrong_lifecycle(tmp_path: Path) -> None:
    plan_file = _write_plan_toml(tmp_path / "config" / "campaigns" / "camp_test.toml")
    _write_run_toml(tmp_path, "camp_run", "camp_test")
    lc = LifecycleStore(tmp_path / "data" / "state" / "strategies.db")
    lc.record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.BACKTESTED,
        plugin_code_hash="abc123",
        note="bt",
        evidence={"run_id": "r1"},
    )
    fake_strat = type("P", (), {"name": "screen_rotation", "code_hash": "abc123"})()
    chk = validate_campaign_start(
        tmp_path,
        plan_file,
        known_strategies={"screen_rotation": fake_strat},
        lifecycle_store=lc,
    )
    assert chk.ok is False
    assert any("requires current 'paper'" in e for e in chk.errors)


def test_validate_campaign_start_rejects_nonempty_state_dir(tmp_path: Path) -> None:
    plan_file = _write_plan_toml(tmp_path / "config" / "campaigns" / "camp_test.toml")
    _write_run_toml(tmp_path, "camp_run", "camp_test")
    st_store = CampaignStateStore(tmp_path, "camp_test")
    st_store.write_snapshot(
        ist_date="2026-12-20",
        run_id="r0",
        previous_snapshot_hash=None,
        plan_hash="abc",
        code_version="0.1.0",
        session_result_hash="h",
        ledger_state={},
        strategy_state={},
        control_state={},
    )
    chk = validate_campaign_start(tmp_path, plan_file)
    assert chk.ok is False
    assert any("not empty" in e for e in chk.errors)


def test_validate_campaign_start_calendar_warning_does_not_block(tmp_project: Path) -> None:
    plan_file = _write_plan_toml(tmp_project / "config" / "campaigns" / "camp_test.toml")
    _write_run_toml(tmp_project, "camp_run", "camp_test")
    chk = validate_campaign_start(
        tmp_project,
        plan_file,
        calendar=_FakeCalendar(last_date=date(2026, 12, 24)),
        lookahead_sessions=10,
        today_ist=date(2026, 12, 21),
    )
    assert chk.ok is True, chk.errors
    assert len(chk.warnings) >= 1


def test_daily_telegram_summary_limit_and_safety() -> None:
    text = format_daily_campaign_summary(
        campaign_name="rotation_nifty50_c1",
        ist_date="2026-12-21",
        day_number=1,
        equity=1001234.56,
        open_positions=5,
        rebalance_status="done",
        rejects=0,
        blocks=0,
        state_chain_ok=True,
        next_rebalance_date="2026-12-28",
        max_lines=8,
        paused_note=None,
    )
    lines = text.splitlines()
    assert len(lines) <= 8
    assert "Day 1" in text
    assert "State chain: OK" in text
    for bad in ("secret", "token", "chat_id", "order_id"):
        assert bad not in text.lower()


def test_daily_telegram_summary_respects_custom_max_lines() -> None:
    text = format_daily_campaign_summary(
        campaign_name="c1",
        ist_date="2026-12-21",
        day_number=2,
        equity=None,
        open_positions=0,
        rebalance_status="deferred",
        rejects=1,
        blocks=1,
        state_chain_ok=False,
        next_rebalance_date=None,
        max_lines=3,
        paused_note="review_required",
    )
    assert len(text.splitlines()) == 3


def test_campaign_start_refuses_every_repo_run_file(tmp_project: Path) -> None:
    """Every config/runs/*.toml without matching [campaign].name is refused by campaign start."""
    import shutil

    runs_src = _REPO_ROOT / "config" / "runs"
    runs_dst = tmp_project / "config" / "runs"
    runs_dst.mkdir(parents=True, exist_ok=True)
    run_files = sorted(runs_src.glob("*.toml"))
    assert len(run_files) >= 5
    for rf in run_files:
        shutil.copy2(rf, runs_dst / rf.name)
        plan_i = _write_plan_toml(
            tmp_project / "config" / "campaigns" / f"p_{rf.stem}.toml",
            name="mismatched_campaign_name",
            run=rf.stem,
        )
        chk = validate_campaign_start(tmp_project, plan_i)
        assert chk.ok is False, f"expected refusal for run file {rf.name}"


def test_example_plan_schema_includes_backtest_run() -> None:
    from algodesk.results.campaign_plan import load_campaign_plan

    plan, p_hash = load_campaign_plan(
        _REPO_ROOT / "config" / "campaigns" / "rotation_nifty50_c1.toml"
    )
    assert plan.name == "rotation_nifty50_c1"
    assert plan.backtest_run == "rotation_5d_bt"
    assert len(p_hash) == 64


def test_cli_campaign_status_pause_resume(tmp_project: Path) -> None:
    plan, p_hash = _make_plan(name="cli_c1")
    reg = CampaignRegistry(tmp_project, "cli_c1")
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    reg.write_day_record(ist_date=date(2026, 12, 21), coverage_pct=100.0, rebalance_done=True)

    runner = CliRunner()
    res_st = runner.invoke(app, ["--root", str(tmp_project), "campaign", "status", "cli_c1"])
    assert res_st.exit_code == 0, res_st.output
    assert "day=1" in res_st.output
    assert "counted=1" in res_st.output

    res_st_json = runner.invoke(
        app, ["--root", str(tmp_project), "--json", "campaign", "status", "cli_c1"]
    )
    assert res_st_json.exit_code == 0, res_st_json.output
    data = json.loads(res_st_json.output)
    assert data[0]["name"] == "cli_c1"
    assert data[0]["day_number"] == 1

    res_p = runner.invoke(
        app, ["--root", str(tmp_project), "campaign", "pause", "cli_c1", "--reason", "holiday test"]
    )
    assert res_p.exit_code == 0, res_p.output
    assert "paused" in res_p.output

    res_r = runner.invoke(
        app, ["--root", str(tmp_project), "campaign", "resume", "cli_c1", "--note", "lists loaded"]
    )
    assert res_r.exit_code == 0, res_r.output
    assert "resumed" in res_r.output
    assert reg.load()["status"] == CAMPAIGN_STATUS_ACTIVE


def test_cli_campaign_status_not_started(tmp_project: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_project), "campaign", "status", "not_yet"])
    assert res.exit_code == 0, res.output
    assert "not started" in res.output


def test_cli_campaign_status_empty(tmp_project: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(tmp_project), "campaign", "status"])
    assert res.exit_code == 0, res.output
    assert "No campaigns started" in res.output


def test_cli_campaign_pause_missing_refuses(tmp_project: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(
        app, ["--root", str(tmp_project), "campaign", "pause", "no_camp", "--reason", "test"]
    )
    assert res.exit_code != 0


def test_cli_campaign_resume_missing_refuses(tmp_project: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(
        app, ["--root", str(tmp_project), "campaign", "resume", "no_camp", "--note", "test"]
    )
    assert res.exit_code != 0


def test_day_record_overwrite_same_date_is_idempotent(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    r1 = reg.write_day_record(ist_date=date(2026, 12, 21), coverage_pct=100.0)
    r2 = reg.write_day_record(ist_date=date(2026, 12, 21), coverage_pct=100.0, rebalance_done=True)
    assert r1["day_number"] == 1
    assert r2["day_number"] == 1
    assert len(reg.list_day_records()) == 1
    assert reg.status().rebalances_done == 1


def test_day_record_stores_next_rebalance_date_and_chain_status(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 21))
    rec = reg.write_day_record(
        ist_date=date(2026, 12, 21),
        coverage_pct=100.0,
        next_rebalance_date="2026-12-28",
        state_chain_ok=False,
    )
    assert rec["state_chain_ok"] is False
    assert reg.status().next_rebalance_date == "2026-12-28"


def test_validate_campaign_start_rejects_mismatched_run_campaign_name(tmp_project: Path) -> None:
    plan_file = _write_plan_toml(
        tmp_project / "config" / "campaigns" / "camp_test.toml", name="camp_test", run="camp_run"
    )
    _write_run_toml(tmp_project, "camp_run", "different_name")
    chk = validate_campaign_start(tmp_project, plan_file)
    assert chk.ok is False
    assert any("different_name" in e for e in chk.errors)


def test_validate_campaign_start_rejects_missing_plan_file(tmp_path: Path) -> None:
    chk = validate_campaign_start(tmp_path, tmp_path / "nope.toml")
    assert chk.ok is False


def test_calendar_edge_pause_flag_cleared_on_resume(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    reg = CampaignRegistry(tmp_path, plan.name)
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 30))
    meta_p = reg.pause("calendar ends 2026-12-31", calendar_edge=True)
    assert meta_p["calendar_edge"] is True
    meta_r = reg.resume("2027 holiday list loaded")
    assert meta_r["calendar_edge"] is False
    assert meta_r["status"] == CAMPAIGN_STATUS_ACTIVE
