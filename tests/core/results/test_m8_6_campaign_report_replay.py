"""M8-6 CP1 tests: campaign report --replay real replay, comparison, days.csv & criteria.json."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.cli.campaign import _replay_campaign_session
from algodesk.ops.runtime import open_runtime
from algodesk.results.campaign_plan import CampaignCriteria, CampaignPlan, canonical_plan_hash
from algodesk.results.campaign_registry import CampaignRegistry


def _setup_campaign_root(tmp_path: Path, days: list[dict[str, Any]]) -> tuple[Path, str]:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    (tmp_path / "config" / "campaigns").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "runs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "state").mkdir(parents=True, exist_ok=True)

    plan_toml = tmp_path / "config" / "campaigns" / "c_rep.toml"
    plan_toml.write_text(
        """name = "c_rep"
strategy = "screen_rotation"
run = "campaign_rotation"
risk_profile = "swing"
backtest_run = ""
min_sessions = 1
min_trades = 0

[criteria]
completed_sessions_pct = 90.0
unhandled_exceptions = 0
replay_equal_pct = 100.0
signal_agreement_pct = 90.0
median_entry_slippage_bps_max = 10.0
hard_limit_breaches = 0
unreviewed_blocks = 0
""",
        encoding="utf-8",
    )
    plan = CampaignPlan(
        name="c_rep",
        strategy="screen_rotation",
        run="campaign_rotation",
        risk_profile="swing",
        backtest_run="",
        min_sessions=1,
        min_trades=0,
        criteria=CampaignCriteria(
            completed_sessions_pct=90.0,
            unhandled_exceptions=0,
            replay_equal_pct=100.0,
            signal_agreement_pct=90.0,
            median_entry_slippage_bps_max=10.0,
            hard_limit_breaches=0,
            unreviewed_blocks=0,
        ),
    )
    plan_hash = canonical_plan_hash(plan)
    reg = CampaignRegistry(tmp_path, "c_rep")
    reg.start(
        plan=plan,
        plan_path="config/campaigns/c_rep.toml",
        plan_hash=plan_hash,
        start_date=date(2026, 12, 14),
    )
    for d in days:
        reg.write_day_record(
            ist_date=d["date"],
            run_id=d.get("run_id"),
            coverage_pct=100.0,
        )
    return tmp_path, plan_hash


def _make_paper_session(
    root: Path,
    run_id: str,
    *,
    with_ticks: bool = True,
    with_state_in: bool = False,
) -> Path:
    sdir = root / "results" / run_id
    sdir.mkdir(parents=True, exist_ok=True)
    datasets: list[str] = []
    if with_ticks:
        tick_file = root / "data" / "ticks" / f"{run_id}.parquet"
        tick_file.parent.mkdir(parents=True, exist_ok=True)
        tick_file.write_bytes(b"PAR1")
        datasets = [str(tick_file.relative_to(root))]
    (sdir / "manifest.json").write_text(
        json.dumps({"mode": "paper", "datasets": datasets}), encoding="utf-8"
    )
    (sdir / "metrics.json").write_text(json.dumps({"mode": "paper", "trades": 0}), encoding="utf-8")
    if with_state_in:
        (sdir / "state_in.json").write_text(json.dumps({"snapshot_hash": "ok"}), encoding="utf-8")
    return sdir


def test_replay_campaign_session_equal_and_different(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _setup_campaign_root(
        tmp_path,
        [
            {"date": "2026-12-14", "day_number": 1, "counted": True, "run_id": "run_d1"},
            {"date": "2026-12-15", "day_number": 2, "counted": True, "run_id": "run_d2"},
        ],
    )
    _make_paper_session(root, "run_d1", with_ticks=True, with_state_in=False)
    _make_paper_session(root, "run_d2", with_ticks=True, with_state_in=True)

    calls: list[str] = []

    class FakeRunner:
        def __init__(self, rt: Any, **kwargs: Any) -> None:
            self.replay_session = kwargs["replay_session"]
            calls.append(self.replay_session)

        async def run(self) -> Path:
            rdir = root / "results" / f"{self.replay_session}_replay"
            rdir.mkdir(parents=True, exist_ok=True)
            return rdir

    monkeypatch.setattr(
        "algodesk.engine.replay_config.load_recorded_session_config", lambda d, r: (object(), [])
    )
    monkeypatch.setattr("algodesk.engine.runner.SessionRunner", FakeRunner)

    def fake_compare(r: Any, a: str, b: str) -> tuple[bool, str | None]:
        if a == "run_d1":
            return True, None
        return False, "signals[0] mismatch\ncounts: signals (A=1, B=0)"

    monkeypatch.setattr("algodesk.results.compare.compare_runs", fake_compare)

    with open_runtime(root, ensure=True) as rt:
        res1 = _replay_campaign_session(
            rt, "run_d1", day_record={"date": "2026-12-14", "day_number": 1}
        )
        res2 = _replay_campaign_session(
            rt, "run_d2", day_record={"date": "2026-12-15", "day_number": 2}
        )

    assert calls == ["run_d1", "run_d2"]
    assert res1["checked"] is True
    assert res1["equal"] is True
    assert res1["difference"] is None
    assert res2["checked"] is True
    assert res2["equal"] is False
    assert res2["difference"] == "signals[0] mismatch"


def test_replay_campaign_session_missing_ticks_and_missing_state_in(tmp_path: Path) -> None:
    root, _ = _setup_campaign_root(tmp_path, [])
    # Missing ticks: manifest lists a dataset file that does not exist on disk
    s1 = _make_paper_session(root, "run_no_ticks", with_ticks=False)
    (s1 / "manifest.json").write_text(
        json.dumps({"mode": "paper", "datasets": ["data/ticks/missing.parquet"]}),
        encoding="utf-8",
    )
    # Missing state_in.json on day 2
    _make_paper_session(root, "run_no_state", with_ticks=True, with_state_in=False)

    with open_runtime(root, ensure=True) as rt:
        res_ticks = _replay_campaign_session(
            rt, "run_no_ticks", day_record={"date": "2026-12-14", "day_number": 1}
        )
        res_state = _replay_campaign_session(
            rt, "run_no_state", day_record={"date": "2026-12-15", "day_number": 2}
        )
        res_missing_dir = _replay_campaign_session(
            rt, "run_nonexistent", day_record={"date": "2026-12-16", "day_number": 3}
        )

    assert res_ticks["checked"] is False
    assert res_ticks["equal"] is None
    assert "missing" in str(res_ticks["difference"]).lower()

    assert res_state["checked"] is False
    assert res_state["equal"] is None
    assert "state_in" in str(res_state["difference"])

    assert res_missing_dir["checked"] is False
    assert res_missing_dir["equal"] is None


def test_campaign_report_cli_replay_writes_days_csv_and_criteria_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = [
        {"date": "2026-12-14", "day_number": 1, "counted": True, "run_id": "run_d1"},
        {"date": "2026-12-15", "day_number": 2, "counted": True, "run_id": "run_d2"},
        {"date": "2026-12-16", "day_number": 3, "counted": True, "run_id": "run_d3"},
    ]
    root, _ = _setup_campaign_root(tmp_path, days)
    _make_paper_session(root, "run_d1", with_ticks=True, with_state_in=False)
    _make_paper_session(root, "run_d2", with_ticks=True, with_state_in=True)
    s3 = _make_paper_session(root, "run_d3", with_ticks=False, with_state_in=True)
    (s3 / "manifest.json").write_text(
        json.dumps({"mode": "paper", "datasets": ["data/ticks/absent.parquet"]}),
        encoding="utf-8",
    )

    def fake_replay(rt: Any, run_id: str | None, *, day_record: Any = None) -> dict[str, object]:
        if run_id == "run_d1":
            return {
                "date": "2026-12-14",
                "run_id": "run_d1",
                "checked": True,
                "equal": True,
                "difference": None,
            }
        if run_id == "run_d2":
            return {
                "date": "2026-12-15",
                "run_id": "run_d2",
                "checked": True,
                "equal": False,
                "difference": "fills[0] mismatch",
            }
        return {
            "date": "2026-12-16",
            "run_id": "run_d3",
            "checked": False,
            "equal": None,
            "difference": "missing recorded ticks",
        }

    monkeypatch.setattr("algodesk.cli.campaign._replay_campaign_session", fake_replay)

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--root", str(root), "--json", "campaign", "report", "c_rep", "--replay"],
    )
    assert res.exit_code == 0, res.output
    # Progress lines go to stderr (output has json)
    assert "Replaying session" in res.output or "report_dir" in res.output

    out_dir = root / "results" / "campaign_c_rep_all"
    crit = json.loads((out_dir / "criteria.json").read_text(encoding="utf-8"))
    assert len(crit["replay_results"]) == 3
    rp = next(c for c in crit["evaluation"]["criteria"] if c["name"] == "replay_equal_pct")
    # 1 equal out of 2 checked (run_d3 not checked, never counted as equal)
    assert rp["value"] == 50.0
    assert rp["passed"] is False
    assert rp["note"] == "1/2 checked"

    with open(out_dir / "days.csv", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["replay_checked"] == "True"
    assert rows[0]["replay_equal"] == "True"
    assert rows[0]["replay_diff"] == ""
    assert rows[1]["replay_checked"] == "True"
    assert rows[1]["replay_equal"] == "False"
    assert rows[1]["replay_diff"] == "fills[0] mismatch"
    assert rows[2]["replay_checked"] == "False"
    assert rows[2]["replay_equal"] == ""
    assert rows[2]["replay_diff"] == "missing recorded ticks"


def test_campaign_report_without_replay_leaves_not_checked(tmp_path: Path) -> None:
    days = [{"date": "2026-12-14", "day_number": 1, "counted": True, "run_id": "run_d1"}]
    root, _ = _setup_campaign_root(tmp_path, days)
    _make_paper_session(root, "run_d1", with_ticks=True)

    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "campaign", "report", "c_rep"])
    assert res.exit_code == 0, res.output

    out_dir = root / "results" / "campaign_c_rep_all"
    crit = json.loads((out_dir / "criteria.json").read_text(encoding="utf-8"))
    assert crit["replay_results"] == []
    rp = next(c for c in crit["evaluation"]["criteria"] if c["name"] == "replay_equal_pct")
    assert rp["value"] is None
    assert rp["note"] == "not checked"


def test_campaign_report_replay_week_filter_and_progress_every(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = [
        {"date": "2026-12-08", "day_number": 1, "counted": True, "run_id": "run_w50"},
        {"date": "2026-12-14", "day_number": 2, "counted": True, "run_id": "run_w51_a"},
        {"date": "2026-12-15", "day_number": 3, "counted": True, "run_id": "run_w51_b"},
        {"date": "2026-12-16", "day_number": 4, "counted": True, "run_id": "run_w51_c"},
    ]
    root, _ = _setup_campaign_root(tmp_path, days)
    for d in days:
        _make_paper_session(root, str(d["run_id"]), with_ticks=True, with_state_in=True)

    replayed: list[str] = []

    def fake_replay(rt: Any, run_id: str | None, *, day_record: Any = None) -> dict[str, object]:
        replayed.append(str(run_id))
        return {
            "date": day_record.get("date") if day_record else None,
            "run_id": run_id,
            "checked": True,
            "equal": True,
            "difference": None,
        }

    monkeypatch.setattr("algodesk.cli.campaign._replay_campaign_session", fake_replay)

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--root", str(root), "campaign", "report", "c_rep", "--week", "2026-W51", "--replay"],
    )
    assert res.exit_code == 0, res.output
    assert replayed == ["run_w51_a", "run_w51_b", "run_w51_c"]
    assert "Replaying session 1/3: run_w51_a" in res.output
    assert "Replaying session 3/3: run_w51_c" in res.output


def test_replay_campaign_session_missing_run_id(tmp_path: Path) -> None:
    root, _ = _setup_campaign_root(tmp_path, [])
    with open_runtime(root, ensure=True) as rt:
        res = _replay_campaign_session(rt, None, day_record={"date": "2026-12-14", "day_number": 1})
    assert res["checked"] is False
    assert res["equal"] is None
    assert res["difference"] == "missing run_id"


def test_replay_campaign_session_runner_exception_marks_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _setup_campaign_root(tmp_path, [])
    _make_paper_session(root, "run_err", with_ticks=True)

    def boom(d: Any, r: Any) -> Any:
        raise RuntimeError("corrupt tick stream")

    monkeypatch.setattr("algodesk.engine.replay_config.load_recorded_session_config", boom)
    with open_runtime(root, ensure=True) as rt:
        res = _replay_campaign_session(
            rt, "run_err", day_record={"date": "2026-12-14", "day_number": 1}
        )
    assert res["checked"] is False
    assert res["equal"] is None
    assert "corrupt tick stream" in str(res["difference"])


def test_campaign_report_replay_all_not_checked_keeps_none(tmp_path: Path) -> None:
    days = [{"date": "2026-12-14", "day_number": 1, "counted": True, "run_id": "missing_dir"}]
    root, _ = _setup_campaign_root(tmp_path, days)
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "campaign", "report", "c_rep", "--replay"])
    assert res.exit_code == 0, res.output
    crit = json.loads((root / "results" / "campaign_c_rep_all" / "criteria.json").read_text())
    rp = next(c for c in crit["evaluation"]["criteria"] if c["name"] == "replay_equal_pct")
    assert rp["value"] is None
    assert rp["note"] == "not checked"
    assert rp["passed"] is False


def test_campaign_report_days_csv_has_replay_columns_when_not_replayed(tmp_path: Path) -> None:
    days = [{"date": "2026-12-14", "day_number": 1, "counted": True, "run_id": "run_d1"}]
    root, _ = _setup_campaign_root(tmp_path, days)
    _make_paper_session(root, "run_d1", with_ticks=True)
    runner = CliRunner()
    res = runner.invoke(app, ["--root", str(root), "campaign", "report", "c_rep"])
    assert res.exit_code == 0, res.output
    with open(
        root / "results" / "campaign_c_rep_all" / "days.csv", newline="", encoding="utf-8"
    ) as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames is not None
        assert {"replay_checked", "replay_equal", "replay_diff"}.issubset(set(reader.fieldnames))


def test_campaign_report_replay_json_output_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = [{"date": "2026-12-14", "day_number": 1, "counted": True, "run_id": "run_d1"}]
    root, _ = _setup_campaign_root(tmp_path, days)
    _make_paper_session(root, "run_d1", with_ticks=True)
    monkeypatch.setattr(
        "algodesk.cli.campaign._replay_campaign_session",
        lambda rt, rid, day_record=None: {
            "date": "2026-12-14",
            "run_id": rid,
            "checked": True,
            "equal": True,
            "difference": None,
        },
    )
    runner = CliRunner()
    res = runner.invoke(
        app, ["--root", str(root), "--json", "campaign", "report", "c_rep", "--replay"]
    )
    assert res.exit_code == 0, res.output
    json_line = [
        ln
        for ln in res.output.splitlines()
        if ln.strip().startswith("{") or ln.strip().startswith('"')
    ]
    assert json_line


def test_replay_campaign_session_day2_verifies_state_in_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _setup_campaign_root(tmp_path, [])
    _make_paper_session(root, "run_d2_ok", with_ticks=True, with_state_in=True)

    class FakeRunner:
        def __init__(self, rt: Any, **kwargs: Any) -> None:
            self.replay_session = kwargs["replay_session"]

        async def run(self) -> Path:
            rdir = root / "results" / f"{self.replay_session}_rep"
            rdir.mkdir(parents=True, exist_ok=True)
            return rdir

    monkeypatch.setattr(
        "algodesk.engine.replay_config.load_recorded_session_config", lambda d, r: (object(), [])
    )
    monkeypatch.setattr("algodesk.engine.runner.SessionRunner", FakeRunner)
    monkeypatch.setattr("algodesk.results.compare.compare_runs", lambda r, a, b: (True, None))

    with open_runtime(root, ensure=True) as rt:
        res = _replay_campaign_session(
            rt, "run_d2_ok", day_record={"date": "2026-12-15", "day_number": 2}
        )
    assert res["checked"] is True
    assert res["equal"] is True
