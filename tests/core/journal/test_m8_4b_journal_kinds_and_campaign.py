"""Tests for M8-4b: journal event kind registration completeness and campaign CLI journaling."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from typer.testing import CliRunner

from algodesk.api.kinds import PluginKind
from algodesk.cli.app import app
from algodesk.journal.kinds import REGISTERED_EVENT_KINDS, is_registered_kind
from algodesk.journal.store import JournalReader
from algodesk.ops.runtime import open_runtime
from algodesk.results.lifecycle import LifecycleState, LifecycleStore

_REPO_ROOT = Path(__file__).resolve().parents[3]

_JOURNAL_WRAPPERS: dict[str, int] = {
    "_journal_campaign_event": 1,
    "_journal_data_event": 1,
    "_journal_lifecycle": 1,
    "_journal_guard": 1,
    "_journal": 1,
}

# Pre-existing invalid-format literal in data/groups.py:652 (contains '-', fails _KIND_REGEX
# in Journal.append and is swallowed by try/except). Outside M8-4b Touch scope.
_LEGACY_INVALID_REGEX_KINDS: frozenset[str] = frozenset({"groups.import-history"})


def _scan_journal_literal_kinds(root: Path) -> list[tuple[str, int, str]]:
    """Return (relative_or_abs_path, lineno, kind_literal) for journal append calls under root."""
    found: list[tuple[str, int, str]] = []
    for path in sorted(root.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            kind_node: ast.expr | None = None
            if isinstance(func, ast.Attribute) and func.attr == "append":
                target = ast.get_source_segment(src, func.value) or ""
                is_jrn_name = (
                    any(tok in target.lower() for tok in ("journal", "jrn", "jnl")) or target == "j"
                )
                has_two_str_arg = (
                    len(node.args) >= 2
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                )
                if is_jrn_name or has_two_str_arg:
                    if node.args:
                        kind_node = node.args[0]
                    else:
                        for kw in node.keywords:
                            if kw.arg == "kind":
                                kind_node = kw.value
                                break
            elif isinstance(func, ast.Name) and func.id in _JOURNAL_WRAPPERS:
                idx = _JOURNAL_WRAPPERS[func.id]
                if len(node.args) > idx:
                    kind_node = node.args[idx]
                else:
                    for kw in node.keywords:
                        if kw.arg in ("kind", "event_type"):
                            kind_node = kw.value
                            break
            elif isinstance(func, ast.Attribute) and func.attr in _JOURNAL_WRAPPERS:
                idx = _JOURNAL_WRAPPERS[func.attr]
                if len(node.args) > idx:
                    kind_node = node.args[idx]
                else:
                    for kw in node.keywords:
                        if kw.arg in ("kind", "event_type"):
                            kind_node = kw.value
                            break

            if isinstance(kind_node, ast.Constant) and isinstance(kind_node.value, str):
                found.append((str(path), node.lineno, kind_node.value))
    return found


def test_campaign_kinds_registered() -> None:
    """All campaign lifecycle journal kinds are registered."""
    for kind in ("campaign.start", "campaign.pause", "campaign.resume"):
        assert kind in REGISTERED_EVENT_KINDS
        assert is_registered_kind(kind) is True


def test_all_src_journal_kinds_are_registered() -> None:
    """AST scan of src/algodesk finds zero unregistered journal event kinds."""
    src_root = _REPO_ROOT / "src" / "algodesk"
    calls = _scan_journal_literal_kinds(src_root)
    assert len(calls) > 0
    unregistered = [
        (path, lineno, kind)
        for path, lineno, kind in calls
        if not is_registered_kind(kind) and kind not in _LEGACY_INVALID_REGEX_KINDS
    ]
    assert unregistered == [], f"Unregistered journal kinds found: {unregistered}"


def test_ast_scanner_catches_unregistered_kind(tmp_path: Path) -> None:
    """Failing-case test: AST scanner detects unregistered literal kinds."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def f(journal, rt):\n"
        '    journal.append("bogus.unregistered_kind", {"a": 1})\n'
        '    _journal_campaign_event(rt, "campaign.bogus", {"b": 2})\n',
        encoding="utf-8",
    )
    calls = _scan_journal_literal_kinds(tmp_path)
    unregistered = [kind for _, _, kind in calls if not is_registered_kind(kind)]
    assert unregistered == ["bogus.unregistered_kind", "campaign.bogus"]


def _prepare_campaign_project(tmp_project: Path, *, with_lifecycle: bool = True) -> Path:
    """Create a valid campaign plan, matching run config, and optional lifecycle entry."""
    with open_runtime(tmp_project, ensure=True) as rt:
        strats = {p.name: p for p in rt.plugins.list(PluginKind.STRATEGY)}
    strat_name = "screen_rotation" if "screen_rotation" in strats else next(iter(strats))
    strat_hash = strats[strat_name].code_hash

    if with_lifecycle:
        lc = LifecycleStore(tmp_project / "data" / "state" / "strategies.db")
        lc.record_transition(
            plugin_name=strat_name,
            to_state=LifecycleState.PAPER,
            plugin_code_hash=strat_hash,
            note="ready for campaign",
            evidence={"plan": "cli_jrn_c1.toml"},
        )

    plan_path = tmp_project / "config" / "campaigns" / "cli_jrn_c1.toml"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(
        "\n".join(
            [
                'name = "cli_jrn_c1"',
                f'strategy = "{strat_name}"',
                'run = "cli_jrn_run"',
                'backtest_run = "bt_ref"',
                'risk_profile = "swing"',
                "min_sessions = 10",
                "min_trades = 0",
                'exception = "test campaign"',
                "min_rebalances = 2",
                "",
                "[criteria]",
                "completed_sessions_pct = 95",
                "unhandled_exceptions = 0",
                "replay_equal_pct = 100",
                "signal_agreement_pct = 90",
                "median_entry_slippage_bps_max = 10",
                "hard_limit_breaches = 0",
                "unreviewed_blocks = 0",
                "",
            ]
        ),
        encoding="utf-8",
    )

    run_path = tmp_project / "config" / "runs" / "cli_jrn_run.toml"
    run_path.parent.mkdir(parents=True, exist_ok=True)
    run_path.write_text(
        "\n".join(
            [
                "allocated_capital = 1000000",
                "",
                "[run]",
                'name = "cli_jrn_run"',
                'mode = "paper"',
                'stop_time = "15:35"',
                "",
                "[campaign]",
                'name = "cli_jrn_c1"',
                "",
                "[data_source]",
                'plugin = "upstox"',
                "",
                "[execution_venue]",
                'plugin = "sim"',
                "",
                "[fees]",
                'schedule = "zerodha_nse"',
                "",
                "[[calendars]]",
                'plugin = "exchange"',
                'exchange = "nse"',
                "",
                "[secrets]",
                'plugin = "keychain"',
                "",
                "[universe]",
                'group = "nifty50"',
                "",
                "[[strategies]]",
                f'plugin = "{strat_name}"',
                'risk_profile = "swing"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    bar_file = (
        tmp_project
        / "data"
        / "bars"
        / "timeframe=1d"
        / "instrument=NSE_EQ_RELIANCE"
        / "part.parquet"
    )
    bar_file.parent.mkdir(parents=True, exist_ok=True)
    bar_file.write_bytes(b"PAR1")

    return plan_path


def test_cli_campaign_start_pause_resume_journals_and_verifies(tmp_project: Path) -> None:
    """Driving campaign start/pause/resume via CLI stores real journal events and passes verify."""
    plan_path = _prepare_campaign_project(tmp_project, with_lifecycle=True)
    runner = CliRunner()

    res_start = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "start", str(plan_path), "--machine", "testbox"],
    )
    assert res_start.exit_code == 0, res_start.output
    assert "Campaign started: cli_jrn_c1" in res_start.output

    res_pause = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "pause", "cli_jrn_c1", "--reason", "drill"],
    )
    assert res_pause.exit_code == 0, res_pause.output
    assert "paused" in res_pause.output

    res_resume = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "resume", "cli_jrn_c1", "--note", "resumed ok"],
    )
    assert res_resume.exit_code == 0, res_resume.output
    assert "resumed" in res_resume.output

    journal_db = tmp_project / "data" / "state" / "journal.db"
    assert journal_db.is_file()
    with JournalReader(journal_db) as reader:
        evs = reader.events()
    camp_evs = [e for e in evs if str(e.get("kind", "")).startswith("campaign.")]
    assert [e["kind"] for e in camp_evs] == ["campaign.start", "campaign.pause", "campaign.resume"]
    assert json.loads(camp_evs[0]["payload_json"])["campaign"] == "cli_jrn_c1"
    assert json.loads(camp_evs[0]["payload_json"])["machine"] == "testbox"
    assert json.loads(camp_evs[1]["payload_json"])["reason"] == "drill"
    assert json.loads(camp_evs[2]["payload_json"])["note"] == "resumed ok"

    res_verify = runner.invoke(app, ["--root", str(tmp_project), "journal", "verify"])
    assert res_verify.exit_code == 0, res_verify.output


def test_cli_campaign_start_preflight_failure_does_not_journal(tmp_project: Path) -> None:
    """Failing-case test: preflight failure exits non-zero and writes no start event."""
    plan_path = _prepare_campaign_project(tmp_project, with_lifecycle=False)
    runner = CliRunner()

    res_start = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "start", str(plan_path)],
    )
    assert res_start.exit_code != 0

    journal_db = tmp_project / "data" / "state" / "journal.db"
    if journal_db.is_file():
        with JournalReader(journal_db) as reader:
            camp_starts = [e for e in reader.events() if e.get("kind") == "campaign.start"]
        assert camp_starts == []
