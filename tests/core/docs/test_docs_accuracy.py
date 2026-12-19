"""Tests for documentation accuracy against codebase implementation (DOC-1..DOC-10)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from typer.main import get_command

from algodesk.cli.app import app
from algodesk.ops.paths import find_project_root
from algodesk.params.defaults import load_defaults

ALLOWED_NON_PARAM_NAMES = {
    "algodesk.api": "Core plugin API import package",
    "algodesk.api.protocols": "Core protocols module",
    "requires.packages": "Plugin manifest requirement specification attribute",
    "config.valid": "Doctor diagnostic check ID for configuration validity",
    "env.isolated": "Doctor diagnostic check ID for workspace isolation",
    "plugins.conformance": "Doctor diagnostic check ID for plugin conformance",
    "calendar.coverage_horizon": "Doctor diagnostic check ID for calendar coverage horizon",
    "data.closure_disagreements": "Doctor diagnostic check ID for market closure disagreements",
    "data.legacy_ids": "Doctor diagnostic check ID for legacy instrument identifiers",
    "instruments.diff_warnings": "Doctor diagnostic check ID for instrument master diff warnings",
    "instruments.diff": "Journal event type for instrument master diff",
    "universe.frozen": "Journal event type for frozen universe resolution",
    "check.sh": "Shell quality check script filename",
    "env.sh": "Environment setup script filename",
    "metrics.json": "Execution results metrics filename",
    "campaign.json": "Campaign registry metadata filename (M8-4)",
    "criteria.json": "Campaign report criteria evaluation filename (M8-4)",
    "days.csv": "Campaign report day records CSV filename (M8-4)",
    "drift.csv": "Campaign report drift comparison CSV filename (M8-4)",
    "calibration.json": "Slippage calibration results filename",
    "platform.toml": "Platform core configuration filename",
    "plugin.py": "Plugin module implementation filename",
    "plugin.toml": "Plugin manifest configuration filename",
    "golden.toml": "Indicator golden vectors configuration filename",
    "uv.lock": "Dependency lockfile filename",
    "zerodha_nse.toml": "Example fee schedule filename",
    "data_manifest.db": "Data manifest database filename",
    "daily.parquet": "Daily partitioned bars parquet filename",
    "data.quarantine": "Journal event type for market data quarantine",
    "risk.state": "Doctor check ID and journal event type for persisted risk state",
    "guard.state": "Journal event type for health guard state transitions",
    "risk.cleared": "Journal event type for cleared risk state blocks",
    "order.unfilled_warn": "Journal event type for unfilled MARKET order warning",
    "order.unfilled_cancel": "Journal event type for unfilled MARKET order cancellation",
    "data.accumulate": "Journal event type for data accumulation",
    "data.coverage.repair": "Journal event type for coverage repair",
    "data.accumulation_lag": "Doctor diagnostic check ID for data accumulation lag",
    "data.closures.clear": "Journal event type for market closure clearing",
    "day.parquet": "Compacted day parquet filename",
    "order.created": "Journal event type for order creation",
    "order.duplicate_terminal": "Journal event type for duplicate terminal order events",
    "warmup_bars.parquet": "Persisted warmup bars parquet filename",
    "run.start": "Journal event type for run start",
    "config.effective": "Journal event type for effective config",
    "control.command": "Journal event type for accepted Telegram control command",
    "control.poll_error": "Journal event type for Telegram polling error",
    "control.rejected": "Journal event type for rejected Telegram control command",
    "control.stale_dropped": "Journal event type for dropped stale Telegram command",
    "control.telegram": "Doctor diagnostic check ID for Telegram control readiness",
    "requires.translator": "Plugin manifest dependency key for translator injection",
    "run.safety.no_order_capable_credentials": (
        "Doctor check ID for paper/backtest credential isolation"
    ),
    "venue.auth": "Journal event kind for venue authentication state changes",
    "zerodha.redirect": "Doctor diagnostic check ID for Zerodha redirect URI and port",
    "zerodha.token": "Doctor diagnostic check ID for Zerodha access token state",
    "manual.pause": "Risk state block rule name for manual Telegram pause",
    "registry.snapshot": "Journal event type for registry snapshot",
    "instruments.loaded": "Journal event type for instruments loaded",
    "instruments.tick_diff": (
        "Journal event type and doctor check ID for Zerodha map tick differences"
    ),
    "rt.effective.profile": "Effective profile name attribute on Runtime",
    "secrets.linux_keychain": "Doctor check ID warning when keychain secrets is active on Linux",
    "secrets.scan": "Doctor check ID for secret scanner",
    "universe.expiry": "Doctor check ID for universe contract expiry guard",
    "universe.sessions": "Doctor check ID for universe market session and calendar readiness",
    "feed.no_session": "Journal event type when a tick arrives for an instrument without a session",
    "strategy.lifecycle": "Doctor check ID for strategy lifecycle pre-start enforcement",
    "lifecycle.change": "Journal event type for strategy lifecycle state transitions",
    "lifecycle.override": "Journal event type for forced strategy lifecycle overrides",
    "registry.code_hash": "Plugin code hash function in algodesk.registry.conformance",
    "strategies.db": "SQLite database for strategy lifecycle state",
    "market_mapping.py": "Engine module mapping InstrumentId segments to market session keys",
    "markets.toml": "Parameter registry file for market session hours",
    "demo_mcx_observe.toml": "MCX observe run configuration filename",
    "feed.connected": "Journal event type for feed connected",
    "tick.stats": "Journal event type for tick stats",
    "bar.stats": "Journal event type for bar stats",
    "127.0.0.1": "Loopback IPv4 address used in Kite redirect URI",
    "login.attempt": "Journal event type for Zerodha Telegram login attempts",
    "runner.live_secrets": "Doctor check ID for live-only secrets store permissions",
    "secrets.refused": "Journal event type for blocked non-live access to order-capable secrets",
    "secrets.operator_access": (
        "Journal event type for allow-listed operator CLI access to live secrets"
    ),
    "alert.failed": "Journal event type when Telegram alert delivery fails",
    "secrets_live.toml": "Live-only secrets store filename",
    "bar.timer_close": "Journal event type for timer-driven bar close",
    "proc.stats": "Journal event type for process stats",
    "latency.stats": "Journal event type for latency stats",
    "risk.decision": "Journal event type for risk decision",
    "recon.result": "Journal event type for reconciliation result",
    "recon.mismatch": "Journal event type for reconciliation mismatch",
    "recon.baseline": "Journal event type for reconciliation daily baseline",
    "flatten.request": "Journal event type for flatten request",
    "shadow.request": "Journal event type for shadow order request",
    "shadow.cancel": "Journal event type for shadow order cancel",
    "shadow.invalid": "Journal event type for invalid shadow order translation",
    "order.event": "Journal event type for order event",
    "portfolio.snapshot": "Journal event type for portfolio snapshot",
    "run.end": "Journal event type for run end",
    "config.effective.txt": "Effective configuration snapshot filename",
    "equity.csv": "Equity curve timeseries filename",
    "journal.db.lock": "Journal database lock filename",
    "manifest.json": "Execution run manifest filename",
    "registry.snapshot.json": "Parameter registry snapshot filename",
    "report.json": "Quarantine validation report filename",
    "session.md": "Telegram session markdown summary filename",
    "trades.csv": "Executed trades CSV filename",
    "rebalances.csv": "Executed rotation rebalances CSV filename",
    "ctx.screen": "Strategy context method for running screen",
    "events.jsonl": "Execution results events newline-delimited JSON filename",
    "feed.auth_failed": "Journal event type for feed authentication failure",
    "feed.gap": "Journal event type for feed gap during market hours",
    "feed.disconnected": "Journal event type for feed disconnected",
    "strategy.error": "Journal event type for strategy error",
    "strategy.halted": "Journal event type for strategy halted",
    "strategy.stats": "Journal event type for strategy periodic stats",
    "market.closing": "Journal event type for market closing lifecycle transition",
    "run.stop_time": "Run configuration parameter for scheduled stop time",
    "timer.strategy": "Journal event type for strategy timer callback",
    "handoff.md": "Handoff markdown filename",
    "handoff_archive.md": "Handoff archive markdown filename",
    "algodesk.data": "Core data package name",
    "algodesk.results.screen_writer": "Screen results writer module",
    "skipped.csv": "Screen run skipped symbols CSV filename",
    "table.csv": "Screen run passed symbols CSV filename",
    "groups.import": "Journal event type for group imports",
    "groups.import-history": "Journal event type for history group imports",
    "ops.power": "Doctor diagnostic check ID for macOS power and sleep assertions",
    "results_index.db": "SQLite results index database filename",
    "system.keep_awake": "Journal event type for macOS caffeinate keep-awake guard",
    "system.suspended": "Journal event type for detected OS/process suspension",
    "readiness.json": "Backtest readiness report JSON filename",
    "fees.fallback_used": "Metrics count of trades using fallback fee schedule",
    "algodesk.results.metrics": "Pure function backtest performance metrics module",
    "backtest.oos_from": "Run configuration key for out-of-sample split date",
    "backtest.study": "Run configuration key for study name",
    "equity_daily.csv": "Daily mark-to-market equity curve CSV filename",
    "orders.csv": "Backtest orders log CSV filename",
    "round_trips.csv": "Closed round trips CSV filename",
    "killswitch.change": "Journal event type for kill-switch state transition",
    "killswitch.json": "Persisted kill-switch JSON state filename",
    "risk_state.json": "Persisted risk state JSON filename",
    "risk_profiles.toml": "Risk profile parameter defaults TOML filename",
    "test_replay_and_proofs.py": "Failure suite replay and architecture proof test module",
    "demo_paper_fast.toml": "Fast paper run configuration TOML filename",
    "demo_shadow.toml": "Shadow paper run configuration TOML filename",
    "paths.ready": "Doctor diagnostic check ID for workspace directory readiness",
    "runner.profile": "Doctor diagnostic check ID for runner profile activation",
    "runner.secrets_permissions": "Doctor diagnostic check ID for secrets file permissions",
    "runner.swap": "Doctor diagnostic check ID for Linux swap readiness",
    "runner.disk": "Doctor diagnostic check ID for free disk space",
    "runner.time_sync": "Doctor diagnostic check ID for Linux NTP synchronization",
    "runner.heartbeat": "Doctor diagnostic check ID for Healthchecks ping URL",
    "os.replace": "Python stdlib atomic file replacement function",
    "secrets.toml": "File secrets store TOML filename",
    "state.snapshot": "Journal event type for daily campaign state snapshot",
    "state.restore": "Journal event type for campaign state restoration at start",
    "state.mismatch": "Journal event type for campaign state verification failure",
    "corp_action.hold_block": "Journal event type and risk rule for corporate-action hold-block",
    "state_in.json": "Copied state-in snapshot JSON filename in session results folder",
    "campaign.start": "Journal event type for campaign start",
    "campaign.pause": "Journal event type for campaign pause",
    "campaign.resume": "Journal event type for campaign resume",
}

KNOWN_RUNTIME_PREFIXES = (
    "data/",
    "logs/",
    "results/",
    ".algodesk/",
    ".local/",
    ".venv/",
    "_workbench/",
)


def _gather_doc_files(root: Path) -> list[Path]:
    files = [root / "README.md"]
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        files.extend(sorted(docs_dir.glob("*.md")))
    return [f for f in files if f.is_file()]


def _extract_cli_command_tree(cli_root: Any) -> dict[str, set[str]]:
    tree: dict[str, set[str]] = {}

    def _walk(prefix: str, command: Any) -> None:
        if hasattr(command, "commands"):
            for sub_name, sub_cmd in command.commands.items():
                sub_prefix = f"{prefix} {sub_name}".strip()
                _walk(sub_prefix, sub_cmd)
        opts = {opt for param in command.params for opt in param.opts}
        if prefix:
            tree[prefix] = opts

    _walk("", cli_root)
    return tree


def test_every_documented_algodesk_command_exists_in_cli() -> None:
    """Step 6: Every algodesk command in code blocks or backticks exists in Typer CLI."""
    root = find_project_root()
    doc_files = _gather_doc_files(root)
    cli_root: Any = get_command(app)
    cli_tree = _extract_cli_command_tree(cli_root)
    root_global_opts = {opt for param in cli_root.params for opt in param.opts}

    command_pattern = re.compile(r"`(algodesk\s+[^`]+)`")
    extracted_commands: list[tuple[str, str]] = []

    for doc in doc_files:
        content = doc.read_text(encoding="utf-8")
        for match in command_pattern.finditer(content):
            extracted_commands.append((doc.name, match.group(1).strip()))

    assert len(extracted_commands) >= 20, "Expected at least 20 documented algodesk commands"

    for doc_name, full_cmd in extracted_commands:
        tokens = full_cmd.split()
        assert tokens[0] == "algodesk"
        cmd_tokens = tokens[1:]

        # Identify command path of arbitrary depth (e.g., 'doctor', 'param set', 'data trash purge')
        matched_cmd: str | None = None
        rest: list[str] = []
        for k in range(min(len(cmd_tokens), 4), 0, -1):
            candidate = " ".join(cmd_tokens[:k])
            if candidate in cli_tree:
                matched_cmd = candidate
                rest = cmd_tokens[k:]
                break

        assert matched_cmd is not None, (
            f"Document '{doc_name}' references unknown CLI command '{full_cmd}'. "
            f"Available: {sorted(cli_tree.keys())}"
        )

        # Validate options and flags
        cmd_opts = cli_tree[matched_cmd] | root_global_opts
        for token in rest:
            clean_token = token.strip("[](),\"'")
            if clean_token.startswith("-"):
                opt_name = clean_token.split("=")[0]
                assert opt_name in cmd_opts, (
                    f"Document '{doc_name}' references unknown flag '{opt_name}' "
                    f"in '{full_cmd}'. Expected one of {sorted(cmd_opts)}"
                )


def test_every_documented_parameter_name_exists_in_defaults_or_allow_list() -> None:
    """Step 7: Every dotted backtick identifier exists in shipped defaults or allow-list."""
    root = find_project_root()
    doc_files = _gather_doc_files(root)
    shipped_specs = load_defaults(root / "config" / "params")
    shipped_names = {s.name for s in shipped_specs}

    dotted_pattern = re.compile(r"`([a-z0-9_]+(?:\.[a-z0-9_]+)+)`")
    found_dotted: set[str] = set()

    for doc in doc_files:
        content = doc.read_text(encoding="utf-8")
        for match in dotted_pattern.finditer(content):
            found_dotted.add(match.group(1))

    assert len(found_dotted) > 0

    unresolved: dict[str, str] = {}
    for name in sorted(found_dotted):
        if name not in shipped_names and name not in ALLOWED_NON_PARAM_NAMES:
            unresolved[name] = "Not in shipped defaults and not in allow-list"

    assert not unresolved, f"Found unregistered dotted identifiers in docs: {unresolved}"


def test_every_documented_path_exists_or_is_known_runtime() -> None:
    """Step 8: Every backticked path in config/, src/, etc. exists or is valid runtime path."""
    root = find_project_root()
    doc_files = _gather_doc_files(root)
    repo_prefixes = ("config/", "src/", "scripts/", "tests/", "docs/", "plugins/")

    path_pattern = re.compile(r"`([^`]+)`")
    checked_repo_paths = 0
    checked_runtime_paths = 0

    for doc in doc_files:
        content = doc.read_text(encoding="utf-8")
        for match in path_pattern.finditer(content):
            token = match.group(1).strip()
            # Check repository code/config/doc paths
            if token == "config/instruments/zerodha_map.proposed.toml":
                checked_runtime_paths += 1
                continue
            for pfx in repo_prefixes:
                if token.startswith(pfx):
                    checked_repo_paths += 1
                    cleaned = token.rstrip("/").split("*")[0].split("<")[0]
                    target = root / cleaned
                    assert target.exists(), (
                        f"Document '{doc.name}' references non-existent path: '{token}' "
                        f"(checked '{cleaned}')"
                    )
                    break
            # Check runtime data/log/state paths
            for rpfx in KNOWN_RUNTIME_PREFIXES:
                if token.startswith(rpfx):
                    checked_runtime_paths += 1
                    break

    assert checked_repo_paths >= 8, f"Too few repo paths checked ({checked_repo_paths})"
    assert checked_runtime_paths >= 5, f"Too few runtime paths checked ({checked_runtime_paths})"


def test_documented_check_sh_steps_match_scripts_check_sh() -> None:
    """Step 9: Every documented check.sh step appears in scripts/check.sh."""
    root = find_project_root()
    check_sh = root / "scripts" / "check.sh"
    content = check_sh.read_text(encoding="utf-8")

    step_headers = re.findall(r"===\s+([^=]+)\s+===", content)
    assert len(step_headers) >= 8, "Expected at least 8 steps in check.sh"

    arch_doc = root / "docs" / "ARCHITECTURE.md"
    arch_content = arch_doc.read_text(encoding="utf-8")

    # Steps documented in ARCHITECTURE.md Section 7
    documented_steps = [
        ("isolation", ["isolation"]),
        ("ruff check", ["ruff check"]),
        ("ruff format check", ["ruff format"]),
        ("mypy", ["mypy"]),
        ("pytest", ["pytest"]),
        ("import-linter contracts", ["lint-imports", "import-linter"]),
        ("budget", ["budget"]),
        ("docs check", ["docs check"]),
        ("architecture lint", ["algodesk lint", "=== lint ==="]),
        ("secret scan", ["secrets scan", "secretscan"]),
    ]

    for doc_step, matching_patterns in documented_steps:
        # 1. Documented step is mentioned in docs/ARCHITECTURE.md
        keyword = doc_step.split()[0]
        assert keyword in arch_content, f"Documented step '{doc_step}' missing in ARCHITECTURE.md"

        # 2. Step appears in scripts/check.sh either as header or command
        matched = any(pattern in content for pattern in matching_patterns)
        assert matched, (
            f"Documented check.sh step '{doc_step}' does not appear in scripts/check.sh "
            f"(looked for {matching_patterns})"
        )


def test_docs_index_lists_exactly_all_docs_files() -> None:
    """Step 9: docs/INDEX.md lists exactly the files in docs/ (9 files incl. RUNNER.md)."""
    root = find_project_root()
    docs_dir = root / "docs"
    actual_files = {f.name for f in docs_dir.glob("*.md")}

    expected_exact = {
        "ARCHITECTURE.md",
        "DECISIONS.md",
        "INDEX.md",
        "PLUGINS.md",
        "PRD.md",
        "RISK.md",
        "RUNBOOK.md",
        "RUNNER.md",
        "STATUS.md",
    }
    assert actual_files == expected_exact, (
        f"docs/ must contain exactly 9 files. Found: {sorted(actual_files)}"
    )

    index_text = (docs_dir / "INDEX.md").read_text(encoding="utf-8")
    for fname in expected_exact:
        if fname == "INDEX.md":
            continue
        assert f"[{fname}]({fname})" in index_text, (
            f"docs/INDEX.md does not list expected document [{fname}]({fname})"
        )
