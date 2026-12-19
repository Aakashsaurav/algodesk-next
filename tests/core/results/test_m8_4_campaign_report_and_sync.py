"""M8-4 tests: sync allow-list, drift, criteria, report, live_candidate promote, morning hook."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import DataError
from algodesk.cli.app import app
from algodesk.ops.runner_sync import (
    MANIFEST_ALLOWLIST,
    build_runner_manifest,
    is_allowed_manifest_relpath,
    merge_runner_inbox,
    parse_what_filter,
    validate_safe_project_path,
)
from algodesk.results.campaign_plan import CampaignCriteria, CampaignPlan, canonical_plan_hash
from algodesk.results.campaign_registry import CampaignRegistry
from algodesk.results.campaign_report import (
    REQUIRED_REPORT_CAVEATS,
    compute_campaign_drift,
    evaluate_campaign_criteria,
    evaluate_live_candidate_evidence,
    generate_campaign_report,
)


def _make_plan(**overrides: Any) -> tuple[CampaignPlan, str]:
    crit_ov = overrides.pop("criteria", None)
    criteria = crit_ov or CampaignCriteria(
        completed_sessions_pct=95.0,
        unhandled_exceptions=0,
        replay_equal_pct=100.0,
        signal_agreement_pct=90.0,
        median_entry_slippage_bps_max=10.0,
        hard_limit_breaches=0,
        unreviewed_blocks=0,
    )
    defaults: dict[str, Any] = {
        "name": "c_rep",
        "strategy": "screen_rotation",
        "run": "campaign_rotation",
        "risk_profile": "swing",
        "backtest_run": "rotation_5d_bt",
        "min_sessions": 2,
        "min_trades": 4,
        "exception": "swing: at least 2 rebalances",
        "min_rebalances": 2,
        "criteria": criteria,
    }
    defaults.update(overrides)
    plan = CampaignPlan(**defaults)
    return plan, canonical_plan_hash(plan)


def _good_days(count: int = 2, rebalances: int = 2) -> list[dict[str, Any]]:
    days: list[dict[str, Any]] = []
    for i in range(count):
        days.append(
            {
                "date": f"2026-12-{14 + i:02d}",
                "day_number": i + 1,
                "counted": True,
                "status": "counted",
                "reason": "ok",
                "coverage_pct": 100.0,
                "unhandled_exceptions": 0,
                "rebalance_done": i < rebalances,
                "rebalance_deferred": False,
                "corp_action_hold_flag": False,
                "review_required": False,
                "hard_limit_breaches": 0,
                "unreviewed_blocks": 0,
                "equity": 1000000.0 + i * 1000.0,
                "open_positions": 5,
                "rejects": 0,
                "blocks": 0,
                "state_chain_ok": True,
                "next_rebalance_date": "2026-12-21",
            }
        )
    return days


# --- Allow-list & merge safety (ADR-119 + M8-4) ---


@pytest.mark.parametrize(
    ("rel_path", "allowed"),
    [
        ("data/campaigns/c1/campaign.json", True),
        ("data/campaigns/c1/days/2026-12-21.json", True),
        ("data/campaigns/c1/days/sub/2026-12-21.json", True),
        ("data/campaigns/c1/state/2026-12-21.json", False),
        ("data/campaigns/c1/state/secret.json", False),
        ("data/campaigns/c1/other.json", False),
        ("data/campaigns/../secrets.toml", False),
        ("data/campaigns/c1/days/../../state/2026-12-21.json", False),
        ("/data/campaigns/c1/campaign.json", False),
        ("data/state/strategies.db", False),
        ("results/run_1/metrics.json", True),
        ("data/ticks/a/b.parquet", True),
        ("data/backup/2026-12-21/journal.db", True),
    ],
)
def test_manifest_allowlist_campaigns(rel_path: str, allowed: bool) -> None:
    assert is_allowed_manifest_relpath(rel_path) is allowed


def test_manifest_allowlist_tuple_contains_campaigns_only() -> None:
    assert "data/campaigns/<name>/campaign.json" in MANIFEST_ALLOWLIST
    assert "data/campaigns/<name>/days/**" in MANIFEST_ALLOWLIST
    assert not any("state" in p for p in MANIFEST_ALLOWLIST)


def test_parse_what_filter_includes_campaigns() -> None:
    assert "campaigns" in parse_what_filter(None)
    assert parse_what_filter("campaigns,results") == ("campaigns", "results")


def test_build_runner_manifest_includes_campaign_and_excludes_state(tmp_path: Path) -> None:
    c_dir = tmp_path / "data" / "campaigns" / "c1"
    (c_dir / "days").mkdir(parents=True)
    (c_dir / "state").mkdir(parents=True)
    (c_dir / "campaign.json").write_text('{"name":"c1"}\n', encoding="utf-8")
    (c_dir / "days" / "2026-12-21.json").write_text('{"counted":true}\n', encoding="utf-8")
    (c_dir / "state" / "2026-12-21.json").write_text('{"positions":[]}\n', encoding="utf-8")

    mf = build_runner_manifest(tmp_path)
    paths = [e["path"] for e in mf["files"]]
    assert "data/campaigns/c1/campaign.json" in paths
    assert "data/campaigns/c1/days/2026-12-21.json" in paths
    assert "data/campaigns/c1/state/2026-12-21.json" not in paths


def test_build_runner_manifest_refuses_campaign_symlink(tmp_path: Path) -> None:
    c_dir = tmp_path / "data" / "campaigns" / "c1"
    (c_dir / "days").mkdir(parents=True)
    secret = tmp_path / "outside.json"
    secret.write_text("{}", encoding="utf-8")
    os.symlink(secret, c_dir / "campaign.json")
    with pytest.raises(DataError, match="Symlink"):
        build_runner_manifest(tmp_path)


def test_build_runner_manifest_refuses_campaign_days_symlink(tmp_path: Path) -> None:
    c_dir = tmp_path / "data" / "campaigns" / "c1"
    (c_dir / "days").mkdir(parents=True)
    secret = tmp_path / "outside.json"
    secret.write_text("{}", encoding="utf-8")
    os.symlink(secret, c_dir / "days" / "2026-12-21.json")
    with pytest.raises(DataError, match="Symlink"):
        build_runner_manifest(tmp_path)


def test_validate_safe_project_path_refuses_traversal(tmp_path: Path) -> None:
    with pytest.raises(DataError, match="traversal"):
        validate_safe_project_path(tmp_path, "data/campaigns/../state/x.json")


def test_merge_runner_inbox_copies_absent_campaign_files_only(tmp_path: Path) -> None:
    inbox_c = tmp_path / "data" / "runner_inbox" / "runner" / "data" / "campaigns" / "c1"
    (inbox_c / "days").mkdir(parents=True)
    (inbox_c / "campaign.json").write_text('{"from":"server"}\n', encoding="utf-8")
    (inbox_c / "days" / "2026-12-21.json").write_text('{"day":1}\n', encoding="utf-8")
    (inbox_c / "days" / "2026-12-22.json").write_text('{"day":2}\n', encoding="utf-8")

    local_c = tmp_path / "data" / "campaigns" / "c1"
    (local_c / "days").mkdir(parents=True)
    (local_c / "days" / "2026-12-21.json").write_text('{"day":1,"local":true}\n', encoding="utf-8")

    summary = merge_runner_inbox(tmp_path)
    assert "data/campaigns/c1/campaign.json" in summary.campaigns_copied
    assert "data/campaigns/c1/days/2026-12-22.json" in summary.campaigns_copied
    assert "data/campaigns/c1/days/2026-12-21.json" in summary.campaigns_skipped
    assert json.loads((local_c / "days" / "2026-12-21.json").read_text())["local"] is True


# --- Drift known-answer fixtures ---


def test_drift_exact_match_zero_slippage() -> None:
    dec = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:INFY", "side": "BUY"}]
    tr = [
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:INFY",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 500.0,
            "is_exit": False,
        }
    ]
    drift = compute_campaign_drift(dec, tr, dec, tr)
    assert drift.signal_agreement_pct == 100.0
    assert drift.median_entry_slippage_bps == 0.0
    assert drift.missed_trades == 0 and drift.extra_trades == 0
    assert drift.total_pnl_diff == 0.0


def test_drift_adverse_slippage_buy_and_sell() -> None:
    p_tr = [
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:A",
            "side": "BUY",
            "price": 100.1,
            "net_pnl": 90.0,
            "is_exit": False,
        },
        {
            "session_date": "2026-12-15",
            "instrument": "NSE:EQ:A",
            "side": "SELL",
            "price": 99.9,
            "net_pnl": 80.0,
            "is_exit": True,
        },
    ]
    b_tr = [
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:A",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 100.0,
            "is_exit": False,
        },
        {
            "session_date": "2026-12-15",
            "instrument": "NSE:EQ:A",
            "side": "SELL",
            "price": 100.0,
            "net_pnl": 100.0,
            "is_exit": True,
        },
    ]
    drift = compute_campaign_drift(p_tr, p_tr, b_tr, b_tr)
    assert drift.median_entry_slippage_bps == pytest.approx(10.0, abs=0.01)
    assert drift.median_exit_slippage_bps == pytest.approx(10.0, abs=0.01)
    assert drift.total_pnl_diff == pytest.approx(-30.0)


def test_drift_missed_trade_causes() -> None:
    bt_tr = [
        {
            "session_date": "2026-12-10",
            "instrument": "NSE:EQ:A",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        },
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:B",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        },
        {
            "session_date": "2026-12-15",
            "instrument": "NSE:EQ:C",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        },
        {
            "session_date": "2026-12-16",
            "instrument": "NSE:EQ:D",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        },
        {
            "session_date": "2026-12-17",
            "instrument": "NSE:EQ:E",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        },
    ]
    day_records = [
        {"date": "2026-12-14", "corp_action_hold_flag": True, "coverage_pct": 100.0},
        {"date": "2026-12-15", "blocks": 1, "coverage_pct": 100.0},
        {"date": "2026-12-16", "coverage_pct": 80.0, "min_coverage_pct": 95.0},
        {"date": "2026-12-17", "coverage_pct": 100.0},
    ]
    drift = compute_campaign_drift(
        [], [], [], bt_tr, day_records=day_records, start_date="2026-12-14"
    )
    causes = {r.instrument: r.cause for r in drift.rows}
    assert causes["NSE:EQ:A"] == "late_start"
    assert causes["NSE:EQ:B"] == "corporate_action_hold"
    assert causes["NSE:EQ:C"] == "block"
    assert causes["NSE:EQ:D"] == "missing_data"
    assert causes["NSE:EQ:E"] == "unexplained"
    assert drift.unexplained_count == 1


# --- Criteria evaluation ---


def test_criteria_all_pass_with_rebalance_exception() -> None:
    plan, _ = _make_plan(min_sessions=2, min_trades=30, exception="swing", min_rebalances=2)
    days = _good_days(count=2, rebalances=2)
    dec = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:A", "side": "BUY"}]
    tr = [
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:A",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        }
    ]
    drift = compute_campaign_drift(dec, tr, dec, tr)
    replays = [{"date": "2026-12-14", "checked": True, "equal": True}]
    ev = evaluate_campaign_criteria(plan, days, replay_results=replays, drift=drift, trades_count=1)
    assert ev.sample_ok is True
    assert ev.all_passed is True


def test_criteria_fails_sample_minimum_first() -> None:
    plan, _ = _make_plan(min_sessions=5, min_trades=10, exception=None, min_rebalances=0)
    ev = evaluate_campaign_criteria(plan, _good_days(count=2), trades_count=1)
    assert ev.sample_ok is False
    assert ev.all_passed is False
    assert any("counted_sessions" in n for n in ev.sample_notes)
    assert any("trades=" in n for n in ev.sample_notes)


def test_criteria_missing_replay_listed_not_checked() -> None:
    plan, _ = _make_plan()
    ev = evaluate_campaign_criteria(plan, _good_days(), replay_results=[])
    rp = next(c for c in ev.criteria if c.name == "replay_equal_pct")
    assert rp.passed is False
    assert rp.note == "not checked"


def test_criteria_fails_on_slippage_and_breaches() -> None:
    plan, _ = _make_plan()
    days = _good_days()
    days[0]["hard_limit_breaches"] = 1
    days[0]["unreviewed_blocks"] = 1
    p_tr = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:A", "side": "BUY", "price": 100.5}]
    b_tr = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:A", "side": "BUY", "price": 100.0}]
    drift = compute_campaign_drift(p_tr, p_tr, b_tr, b_tr)
    ev = evaluate_campaign_criteria(plan, days, drift=drift, trades_count=10)
    failed = set(ev.failed_names())
    assert "median_entry_slippage_bps_max" in failed
    assert "hard_limit_breaches" in failed
    assert "unreviewed_blocks" in failed


# --- Report writer ---


def test_generate_campaign_report_files_and_caveats(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    days = _good_days(count=2, rebalances=2)
    dec = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:A", "side": "BUY"}]
    tr = [
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:A",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 50.0,
        }
    ]
    drift = compute_campaign_drift(dec, tr, dec, tr)
    replays = [{"date": "2026-12-14", "checked": True, "equal": True}]
    out = generate_campaign_report(
        results_dir=tmp_path / "results",
        plan=plan,
        plan_hash=p_hash,
        day_records=days,
        period="final",
        is_final=True,
        replay_results=replays,
        drift=drift,
        trades_count=1,
    )
    assert out.name == f"campaign_{plan.name}_final"
    for fname in ("SUMMARY.md", "criteria.json", "days.csv", "drift.csv", "manifest.json"):
        assert (out / fname).is_file()
    summary = (out / "SUMMARY.md").read_text(encoding="utf-8")
    assert len(summary.split()) <= 150
    for caveat in REQUIRED_REPORT_CAVEATS:
        assert caveat in summary
    for bad in ("secret", "token", "chat_id", "order_id"):
        assert bad not in summary.lower()


def test_generate_weekly_report_filters_iso_week(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    days = _good_days(count=1, rebalances=1)
    days.append({**days[0], "date": "2026-12-22"})
    out = generate_campaign_report(
        results_dir=tmp_path / "results",
        plan=plan,
        plan_hash=p_hash,
        day_records=days,
        period="2026-W51",
        is_final=False,
        week="2026-W51",
    )
    crit = json.loads((out / "criteria.json").read_text(encoding="utf-8"))
    assert crit["total_days"] == 1
    assert crit["is_final"] is False


# --- Live candidate promotion evidence ---


def _write_final_report(
    tmp_path: Path, plan: CampaignPlan, p_hash: str, *, pass_all: bool = True
) -> Path:
    replays = [{"date": "2026-12-14", "checked": True, "equal": pass_all}]
    dec = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:A", "side": "BUY"}]
    tr = [
        {
            "session_date": "2026-12-14",
            "instrument": "NSE:EQ:A",
            "side": "BUY",
            "price": 100.0 if pass_all else 101.0,
        }
    ]
    bt = [{"session_date": "2026-12-14", "instrument": "NSE:EQ:A", "side": "BUY", "price": 100.0}]
    drift = compute_campaign_drift(dec, tr, dec, bt)
    return generate_campaign_report(
        results_dir=tmp_path / "results",
        plan=plan,
        plan_hash=p_hash,
        day_records=_good_days(count=2, rebalances=2),
        period="final",
        is_final=True,
        replay_results=replays,
        drift=drift,
        trades_count=1,
    )


def test_live_candidate_evidence_pass(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    _write_final_report(tmp_path, plan, p_hash, pass_all=True)
    res, payload = evaluate_live_candidate_evidence(
        results_dir=tmp_path / "results",
        campaign_name=plan.name,
        expected_plan_hash=p_hash,
    )
    assert res.ok is True
    assert payload["implies_live_permission"] is False


def test_live_candidate_evidence_missing_report(tmp_path: Path) -> None:
    res, _ = evaluate_live_candidate_evidence(
        results_dir=tmp_path / "results",
        campaign_name="no_such_camp",
    )
    assert res.ok is False
    assert any("not found" in m for m in res.missing)


def test_live_candidate_evidence_hash_mismatch(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    _write_final_report(tmp_path, plan, p_hash, pass_all=True)
    res, _ = evaluate_live_candidate_evidence(
        results_dir=tmp_path / "results",
        campaign_name=plan.name,
        expected_plan_hash="deadbeef" * 8,
    )
    assert res.ok is False
    assert any("plan_hash" in m for m in res.missing)


def test_live_candidate_evidence_failures_and_accept_reason(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    _write_final_report(tmp_path, plan, p_hash, pass_all=False)
    res_fail, _ = evaluate_live_candidate_evidence(
        results_dir=tmp_path / "results",
        campaign_name=plan.name,
        expected_plan_hash=p_hash,
    )
    assert res_fail.ok is False
    assert any("replay_equal_pct" in m for m in res_fail.missing)

    res_ok, payload = evaluate_live_candidate_evidence(
        results_dir=tmp_path / "results",
        campaign_name=plan.name,
        expected_plan_hash=p_hash,
        accept_failures="known one-off sim tick mismatch",
    )
    assert res_ok.ok is True
    assert payload["accept_reason"] == "known one-off sim tick mismatch"
    assert payload["implies_live_permission"] is False


def test_cli_strategy_promote_live_candidate_replaces_m84_stub(tmp_project: Path) -> None:
    plan, p_hash = _make_plan(name="c_cli")
    _write_final_report(tmp_project, plan, p_hash, pass_all=True)
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "strategy",
            "promote",
            "screen_rotation",
            "--to",
            "live_candidate",
            "--campaign",
            "c_cli",
            "--note",
            "final pass",
        ],
    )
    assert res.exit_code != 0
    assert "not available until M8-4" not in res.output
    assert "must be current 'paper'" in res.output


def test_cli_strategy_evidence_replaces_m84_stub(tmp_project: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(
        app, ["--root", str(tmp_project), "strategy", "evidence", "screen_rotation"]
    )
    assert res.exit_code == 0, res.output
    assert "not available until M8-4" not in res.output
    assert "[paper -> live_candidate]" in res.output


def test_live_candidate_evidence_rejects_non_final(tmp_path: Path) -> None:
    plan, p_hash = _make_plan()
    out = tmp_path / "results" / f"campaign_{plan.name}_final"
    out.mkdir(parents=True)
    (out / "criteria.json").write_text(
        json.dumps({"is_final": False, "plan_hash": p_hash, "evaluation": {"all_passed": True}}),
        encoding="utf-8",
    )
    res, _ = evaluate_live_candidate_evidence(
        results_dir=tmp_path / "results",
        campaign_name=plan.name,
        expected_plan_hash=p_hash,
    )
    assert res.ok is False
    assert any("not a --final report" in m for m in res.missing)


def test_live_candidate_evidence_rejects_empty_campaign_name(tmp_path: Path) -> None:
    res, _ = evaluate_live_candidate_evidence(results_dir=tmp_path / "results", campaign_name="")
    assert res.ok is False


def test_drift_extra_trade_and_p95_slippage() -> None:
    p_tr = [
        {
            "session_date": f"2026-12-{14 + i:02d}",
            "instrument": f"NSE:EQ:S{i}",
            "side": "BUY",
            "price": 100.0 + i * 0.1,
            "net_pnl": 10.0,
        }
        for i in range(5)
    ] + [
        {
            "session_date": "2026-12-21",
            "instrument": "NSE:EQ:EXTRA",
            "side": "BUY",
            "price": 50.0,
            "net_pnl": 25.0,
        }
    ]
    b_tr = [
        {
            "session_date": f"2026-12-{14 + i:02d}",
            "instrument": f"NSE:EQ:S{i}",
            "side": "BUY",
            "price": 100.0,
            "net_pnl": 10.0,
        }
        for i in range(5)
    ]
    drift = compute_campaign_drift(
        p_tr,
        p_tr,
        b_tr,
        b_tr,
        day_records=[{"date": f"2026-12-{14 + i:02d}"} for i in range(5)]
        + [{"date": "2026-12-21"}],
    )
    assert drift.extra_trades == 1
    assert drift.missed_trades == 0
    assert drift.median_entry_slippage_bps == pytest.approx(20.0, abs=0.1)
    assert (
        drift.p95_entry_slippage_bps is not None
        and drift.p95_entry_slippage_bps >= drift.median_entry_slippage_bps
    )


def test_morning_skips_paused_campaign(tmp_project: Path) -> None:
    from algodesk.ops.runner_morning import run_morning
    from algodesk.ops.runtime import open_runtime

    run_dir = tmp_project / "config" / "runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "camp_m.toml").write_text(
        "allocated_capital = 1000000\n\n"
        '[run]\nname = "camp_m"\nmode = "paper"\n\n'
        '[campaign]\nname = "m_camp"\n\n'
        '[data_source]\nplugin = "upstox"\n\n'
        '[execution_venue]\nplugin = "sim"\n\n'
        '[fees]\nschedule = "zerodha_nse"\n\n'
        '[[calendars]]\nplugin = "exchange"\nexchange = "nse"\n\n'
        '[secrets]\nplugin = "keychain"\n\n'
        '[universe]\nsymbols = ["NSE:EQ:RELIANCE"]\n\n'
        '[[strategies]]\nplugin = "screen_rotation"\nrisk_profile = "swing"\n',
        encoding="utf-8",
    )
    plan, p_hash = _make_plan(name="m_camp", run="camp_m")
    reg = CampaignRegistry(tmp_project, "m_camp")
    reg.start(plan=plan, plan_hash=p_hash, plan_path="p.toml", start_date=date(2026, 12, 14))
    reg.pause("calendar edge")

    alerts: list[tuple[str, str, str]] = []
    with open_runtime(tmp_project, ensure=True) as rt:
        mr = run_morning(
            rt,
            run_name="camp_m",
            now_fn=lambda: datetime(2026, 12, 21, 3, 45, tzinfo=UTC),
            calendar_fn=lambda _d: [
                {
                    "exchange": "NSE",
                    "segment": "eq",
                    "name": "regular",
                    "start_ist": "09:15",
                    "end_ist": "15:30",
                    "start_utc": "2026-12-21T03:45:00+00:00",
                    "end_utc": "2026-12-21T10:00:00+00:00",
                }
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            run_fn=lambda _r: 0,
            echo_fn=lambda _m: None,
        )
    assert mr.status == "campaign_paused"
    assert mr.exit_code == 0
    assert alerts and alerts[0][0] == "Campaign paused"
    day_rec = reg.load_day_record(date(2026, 12, 21))
    assert day_rec is not None and day_rec["counted"] is False and day_rec["status"] == "missed"
