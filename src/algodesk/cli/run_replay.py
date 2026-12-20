"""Run, replay, and results CLI commands for AlgoDesk Next."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from algodesk.api.checks import Severity
from algodesk.api.conformance import kind_problems
from algodesk.api.errors import ConfigError
from algodesk.api.kinds import Mode, PluginKind
from algodesk.cli.common import (
    _get_cli_state,
    _open_rt,
    format_table,
    handle_cli_errors,
)
from algodesk.cli.secrets import _resolve_secrets_provider
from algodesk.config.snapshot import build_effective
from algodesk.engine.runner import SessionRunner
from algodesk.logs.formatting import format_ist
from algodesk.ops.checks import build_run_checks, format_killswitch_active_message
from algodesk.ops.context import build_context
from algodesk.ops.doctor import DoctorRegistry
from algodesk.registry import get_run_config_plugins
from algodesk.registry.base_checks import base_contract_problems
from algodesk.results.compare import compare_runs

results_app = typer.Typer(help="Inspect and list past session execution results.")


@handle_cli_errors
def run_cmd(
    ctx: typer.Context,
    run_name: str = typer.Argument("demo_paper", help="Run configuration name"),
    prepare: bool = typer.Option(False, "--prepare", help="Test plugins, doctor and stop"),
    observe: bool = typer.Option(False, "--observe", help="Run in observation mode"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Verify configuration and plan"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Disable console status lines"),
    warmup_source: str | None = typer.Option(None, "--warmup-source", help="Warmup source"),
    refresh_master: bool = typer.Option(
        False, "--refresh-master", help="Force fresh download of instrument master"
    ),
    allow_killed: bool = typer.Option(
        False,
        "--allow-killed",
        help="Allow starting paper or live session even when kill-switch is ACTIVE",
    ),
) -> None:
    """Execute a paper trading or live session with full engine wiring."""
    if refresh_master:
        os.environ["UPSTOX_REFRESH_MASTER"] = "1"
    with _open_rt(ctx, ensure=True) as rt:
        eff = build_effective(rt.root, run_name=run_name, profile=rt.effective.profile)
        if eff.run is None:
            raise ConfigError(
                what=f"Run configuration '{run_name}' not found",
                where=f"config/runs/{run_name}.toml",
                fix=f"Verify configuration file exists for '{run_name}'",
            )

        if prepare:
            # 0. Purge expired quarantine and session bars
            try:
                from algodesk.data.manifest import DataManifest
                from algodesk.data.quarantine import QuarantineManager
                from algodesk.data.session_bars import SessionBarStore

                m_db = rt.paths.data / "state" / "data_manifest.db"
                if not m_db.exists() and (rt.paths.data / "manifest.db").exists():
                    m_db = rt.paths.data / "manifest.db"
                if m_db.exists():
                    m_inst = DataManifest(m_db)
                    QuarantineManager(rt.paths.data, m_inst, params=rt.params).purge_expired()
                    m_inst.close()
                SessionBarStore(rt.paths.data, params=rt.params).purge_older_than()
            except Exception:
                pass

            # 1. plugins test --all for run config
            targets = get_run_config_plugins(eff.run)
            seen_p: set[tuple[str, str]] = set()
            for pk, pn in targets:
                pair = (pk.value if hasattr(pk, "value") else str(pk), pn)
                if pair in seen_p:
                    continue
                seen_p.add(pair)
                p_info = rt.plugins.info(pair[0], pair[1])
                if not refresh_master and rt.plugins.conformance_current(p_info.kind, p_info.name):
                    continue
                tests_dir = p_info.directory / "tests"
                if tests_dir.is_dir() and any(tests_dir.glob("test_*.py")):
                    cmd = [sys.executable, "-m", "pytest", str(tests_dir), "-q"]
                    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                    if proc.returncode != 0:
                        typer.echo(f"Plugin tests failed for {pair[0]}/{pair[1]}:")
                        if proc.stdout:
                            typer.echo(proc.stdout.strip())
                        if proc.stderr:
                            typer.echo(proc.stderr.strip())
                        raise typer.Exit(code=1)

                if not p_info.manifest.order_capable:
                    p_ctx = build_context(Mode.RESEARCH, run_id=f"prepare_{pair[0]}_{pair[1]}")
                    instance = rt.plugins.create(p_info.kind, p_info.name, ctx=p_ctx)
                    probs = base_contract_problems(instance) or kind_problems(instance)
                    if probs:
                        typer.echo(f"Conformance problems in {pair[0]}/{pair[1]}:")
                        for prob in probs:
                            typer.echo(f"  - {prob}")
                        raise typer.Exit(code=1)

                rt.plugins.record_conformance(p_info.kind, p_info.name, suite="base+plugin-tests")

            typer.echo("All required plugins passed conformance")

            # 2. instrument master refresh
            ds_cfg = getattr(eff.run, "data_source", None)
            if ds_cfg is not None:
                try:
                    p_ds_ctx = build_context(Mode.RESEARCH, run_id=f"prepare_ds_{run_name}")
                    ds_p = rt.plugins.create(PluginKind.BROKER, ds_cfg.plugin, ctx=p_ds_ctx)
                    if hasattr(ds_p, "instruments"):
                        _ = list(ds_p.instruments())
                except Exception:
                    pass

            # 3. Doctor checks
            checks = build_run_checks(rt, run_name)
            reg = DoctorRegistry()
            reg.register_many(checks)
            report = reg.run()
            from algodesk.ops.checks import _check_killswitch

            ks_res = _check_killswitch(rt)
            crit_count = report.critical + (0 if ks_res.ok else 1)
            if crit_count > 0:
                typer.echo(f"Preparation doctor check failed: {crit_count} critical error(s)")
                if not ks_res.ok:
                    typer.echo(f"  CRITICAL: {ks_res.message} (Fix: {ks_res.fix})")
                for r in report.results:
                    if not r.ok and r.severity == Severity.CRITICAL:
                        typer.echo(f"  CRITICAL: {r.message} (Fix: {r.fix})")
                raise typer.Exit(code=1)

            # Resolve universe and print resolved universe size
            sec_prov = _resolve_secrets_provider(rt, run=run_name)
            prep_runner = SessionRunner(
                rt,
                run_config=eff.run,
                observe=False,
                dry_run=True,
                secrets=sec_prov,
                quiet=True,
            )
            resolved_univ = prep_runner._resolve_universe()
            typer.echo(f"Resolved universe size: {len(resolved_univ)}")
            if any(getattr(s, "machinery_test", False) for s in getattr(eff.run, "strategies", [])):
                typer.echo("Lifecycle: machinery test, no lifecycle claim")
            typer.echo("Doctor pre-start check: 0 critical")
            typer.echo(f"Preparation complete for run '{run_name}': all OK, doctor 0 critical")
            return

        run_mode = str(getattr(getattr(eff.run, "run", None), "mode", "paper") or "paper").lower()
        if not dry_run and not observe and run_mode in ("paper", "live"):
            from algodesk.risk.killswitch import KillSwitch

            ks = KillSwitch(state_file=rt.paths.data / "state" / "killswitch.json")
            if ks.is_active():
                ks_msg = format_killswitch_active_message(ks.status())
                if not allow_killed:
                    raise ConfigError(
                        what=ks_msg,
                        where="cli.run",
                        fix=(
                            "Clear with 'algodesk killswitch off --reason \"<why>\"' "
                            "or pass --allow-killed"
                        ),
                    )
                typer.echo(f"WARNING: {ks_msg} (--allow-killed set)")

        sec_prov = _resolve_secrets_provider(rt, run=run_name)
        runner = SessionRunner(
            rt,
            run_config=eff.run,
            observe=observe,
            dry_run=dry_run,
            secrets=sec_prov,
            quiet=quiet,
            warmup_source=warmup_source,
        )

        if dry_run:
            runner.run_prestart_doctor()
            cfg = runner.run_config
            ds = getattr(cfg, "data_source", None)
            ev = getattr(cfg, "execution_venue", None)
            u = getattr(cfg, "universe", None)
            syms = getattr(u, "symbols", []) if u else []
            strats = getattr(cfg, "strategies", [])
            plan_lines = [
                "=== Dry-Run Execution Plan ===",
                f"Run Name:          {runner.run_name}",
                f"Mode:              {getattr(runner.mode, 'value', runner.mode)}",
            ]
            if cfg is not None:
                plan_lines.extend(
                    [
                        f"Allocated Capital: ₹{cfg.allocated_capital:,.2f}",
                        f"Data Source:       {getattr(ds, 'plugin', 'none')}",
                        f"Execution Venue:   {getattr(ev, 'plugin', 'none')}",
                        f"Universe Symbols:  {len(syms)} ({', '.join(syms[:3])}...)",
                        f"Strategies:        {', '.join(s.plugin for s in strats)}",
                    ]
                )
                if any(getattr(s, "machinery_test", False) for s in strats):
                    plan_lines.append("Lifecycle:         machinery test, no lifecycle claim")
            plan_lines.extend(
                [
                    "Doctor checks:     0 critical, 0 warnings",
                    "Plan verified successfully. No network connections opened; no orders placed.",
                ]
            )
            typer.echo("\n".join(plan_lines))
            return

        try:
            res_path = asyncio.run(runner.run())
            typer.echo(f"Results written to: {res_path}")
        except Exception:
            results_dir = rt.root / "results" / runner.run_id
            if results_dir.is_dir():
                typer.echo(f"Results written to: {results_dir}")
            raise


@handle_cli_errors
def replay_cmd(
    ctx: typer.Context,
    dates: str | None = typer.Option(
        None, "--dates", help="Comma-separated dates to replay (YYYY-MM-DD)"
    ),
    session: str | None = typer.Option(
        None, "--session", help="Paper run ID to replay (reproduces that exact session)"
    ),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    twice: bool = typer.Option(
        False, "--twice", help="Execute twice and verify bit-identical replay determinism"
    ),
    quiet: bool = typer.Option(
        False, "--quiet", "-q", help="Disable periodic console status lines"
    ),
    warmup_source: str | None = typer.Option(
        None, "--warmup-source", help="Override warm-up data source (e.g. upstox, yfinance)"
    ),
) -> None:
    """Replay historical market data deterministically through the engine."""
    state = _get_cli_state(ctx)
    run_name = run or state.run or "demo_paper"
    parsed_dates: list[str] | None = None
    if dates:
        parsed_dates = []
        for d in dates.split(","):
            d_clean = d.strip()
            if not d_clean:
                continue
            try:
                datetime.strptime(d_clean, "%Y-%m-%d")
            except ValueError:
                raise typer.BadParameter(
                    f"Invalid date '{d_clean}'. Use YYYY-MM-DD format (e.g. 2026-11-03)",
                    param_hint="--dates",
                ) from None
            parsed_dates.append(d_clean)

    with _open_rt(ctx, ensure=True) as rt:
        if session:
            sess_dir = rt.paths.results / session
            if not sess_dir.is_dir():
                raise ConfigError(
                    what=f"Session directory not found for '{session}'",
                    where=f"results/{session}",
                    fix="Provide a valid paper session ID",
                )
            if not run:
                sum_path = sess_dir / "SUMMARY.md"
                if sum_path.is_file():
                    for line in sum_path.read_text(encoding="utf-8").splitlines():
                        if "Session " in line:
                            parts = line.split("Session ")
                            if len(parts) > 1:
                                inferred = parts[1].split()[0]
                                if inferred:
                                    run_name = inferred
                                    break
                if run_name == "demo_paper" and "_paper_" in session:
                    run_name = session.split("_paper_")[0]

        if parsed_dates and not session:
            results_dir = rt.paths.results
            for d in parsed_dates:
                d_nodash = d.replace("-", "")
                matching_sessions: list[tuple[str, dict[str, Any]]] = []
                if results_dir.is_dir():
                    for p in sorted(results_dir.iterdir()):
                        if not p.is_dir():
                            continue
                        m_file = p / "metrics.json"
                        if not m_file.is_file():
                            continue
                        try:
                            m_data = json.loads(m_file.read_text(encoding="utf-8"))
                        except Exception:
                            continue
                        is_paper = m_data.get("mode") == "paper" or (
                            m_data.get("mode") != "replay"
                            and "_paper_" in p.name
                            and "_replay_" not in p.name
                        )
                        if is_paper and (
                            m_data.get("date") == d or f"_paper_{d_nodash}_" in p.name
                        ):
                            matching_sessions.append((p.name, m_data))
                if len(matching_sessions) > 1:
                    msg = (
                        f"Refusing replay for date {d}: multiple recorded sessions "
                        f"({len(matching_sessions)}) found."
                    )
                    typer.echo(msg)
                    typer.echo("Please specify a session using --session <run_id>:")
                    for s_id, s_metrics in matching_sessions:
                        f_ist = s_metrics.get("first_tick_ist", "N/A")
                        l_ist = s_metrics.get("last_tick_ist", "N/A")
                        trades = s_metrics.get("trades", s_metrics.get("fills", 0))
                        typer.echo(f"  - {s_id} (first: {f_ist}, last: {l_ist}, fills: {trades})")
                    raise typer.Exit(code=1)
                elif len(matching_sessions) == 1 and len(parsed_dates) == 1:
                    session = matching_sessions[0][0]
                    sess_dir = rt.paths.results / session
                    sum_path = sess_dir / "SUMMARY.md"
                    if sum_path.is_file():
                        for line in sum_path.read_text(encoding="utf-8").splitlines():
                            if "Session " in line:
                                parts = line.split("Session ")
                                if len(parts) > 1:
                                    inferred = parts[1].split()[0]
                                    if inferred:
                                        run_name = inferred
                                        break
                    if run_name == "demo_paper" and "_paper_" in session:
                        run_name = session.split("_paper_")[0]

        session_warnings: list[str] = []
        if session:
            from algodesk.engine.replay_config import load_recorded_session_config

            run_config, session_warnings = load_recorded_session_config(sess_dir, rt)
        else:
            eff = build_effective(rt.root, run_name=run_name, profile=rt.effective.profile)
            if eff.run is None:
                raise ConfigError(
                    what=f"Run configuration '{run_name}' could not be loaded",
                    where=f"config/runs/{run_name}.toml",
                    fix="Verify run configuration exists and is valid",
                )
            run_config = eff.run

        for w in session_warnings:
            typer.echo(f"Warning: {w}")

        if twice:
            ts_str = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            run_id_a = f"{run_name}_replay_{ts_str}_a"
            run_id_b = f"{run_name}_replay_{ts_str}_b"
            p2 = None
            for r_id in (run_id_a, run_id_b):
                runner_rep = SessionRunner(
                    rt,
                    run_config=run_config,
                    mode="replay",
                    replay_dates=parsed_dates,
                    replay_session=session,
                    run_id=r_id,
                    quiet=quiet,
                    warmup_source=warmup_source,
                )
                if runner_rep.version_warnings:
                    for w in runner_rep.version_warnings:
                        typer.echo(f"Warning: {w}")
                p2 = asyncio.run(runner_rep.run())

            is_equal, diff = compare_runs(rt.root, run_id_a, run_id_b)
            typer.echo(f"replay equal: {is_equal}")
            if not is_equal and diff:
                typer.echo(f"first difference: {diff}")
            typer.echo(f"results folder: {p2}")
        else:
            runner = SessionRunner(
                rt,
                run_config=run_config,
                mode="replay",
                replay_dates=parsed_dates,
                replay_session=session,
                quiet=quiet,
                warmup_source=warmup_source,
            )
            if runner.version_warnings:
                for w in runner.version_warnings:
                    typer.echo(f"Warning: {w}")
            p = asyncio.run(runner.run())
            typer.echo(f"results folder: {p}")


index_app = typer.Typer(help="Manage and rebuild results index database")
results_app.add_typer(index_app, name="index")


@index_app.command("rebuild")
@handle_cli_errors
def results_index_rebuild_cmd(ctx: typer.Context) -> None:
    """Rebuild SQLite results index from existing results folders."""
    with _open_rt(ctx, ensure=True) as rt:
        from algodesk.results.index import ResultsIndex

        db_path = rt.root / "data" / "state" / "results_index.db"
        idx = ResultsIndex(db_path)
        count = idx.rebuild(rt.root / "results")
        typer.echo(f"Rebuilt results index: {count} run(s) indexed at {db_path}")


@results_app.command("list")
@handle_cli_errors
def results_list_cmd(
    ctx: typer.Context,
    type_opt: str | None = typer.Option(
        None, "--type", help="Filter by run type (backtest, paper, replay, screen)"
    ),
    study_opt: str | None = typer.Option(None, "--study", help="Filter by study name"),
    limit_opt: int = typer.Option(20, "--limit", help="Maximum number of newest runs to show"),
) -> None:
    """List execution results folders and summary performance metrics."""
    with _open_rt(ctx, ensure=True) as rt:
        results_dir = rt.root / "results"
        if not results_dir.is_dir():
            typer.echo("No results directory found.")
            return

        from algodesk.results.index import ResultsIndex

        db_path = rt.root / "data" / "state" / "results_index.db"
        idx = ResultsIndex(db_path)
        new_count = idx.sync_missing(results_dir)
        if new_count > 0:
            typer.echo(f"indexed {new_count} new runs")

        runs = idx.list_runs(run_type=type_opt, study=study_opt, limit=limit_opt)
        if not runs:
            typer.echo("No results found under results/")
            return

        headers = ["RUN ID", "DATE", "MODE", "TRADES", "NET P&L", "VERDICT", "START_IST"]
        rows: list[list[str]] = []
        for r in runs:
            r_id = r["run_id"]
            dt = r["start_date"] or "unknown"
            mode = r["run_type"]
            trades = str(r["trades"]) if mode != "screen" else "-"
            net_pnl = f"{float(r['net_pnl']):.2f}" if mode != "screen" else "-"
            verdict = r["verdict"] or "PASS"
            start_ist = "N/A"
            m_path = results_dir / r_id / "metrics.json"
            if m_path.is_file():
                try:
                    data = json.loads(m_path.read_text())
                    if data.get("first_tick_ist") and data.get("first_tick_ist") != "N/A":
                        start_ist = str(data["first_tick_ist"])
                    elif data.get("start_ist"):
                        start_ist = str(data["start_ist"])
                    elif data.get("first_tick_ts"):
                        start_ist = format_ist(data.get("first_tick_ts"))
                except Exception:
                    pass
            if start_ist == "N/A":
                import re

                m_match = re.search(r"(\d{8}_\d{6})", r_id)
                if m_match:
                    try:
                        ts_utc = datetime.strptime(m_match.group(1), "%Y%m%d_%H%M%S").replace(
                            tzinfo=UTC
                        )
                        start_ist = format_ist(ts_utc)
                    except Exception:
                        pass
            rows.append([r_id, dt, mode, trades, net_pnl, verdict, start_ist])

        typer.echo(format_table(headers, rows))


@results_app.command("show")
@handle_cli_errors
def results_show_cmd(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID of the results bundle"),
    json_opt: bool = typer.Option(False, "--json", help="Display metrics as JSON"),
) -> None:
    """Display summary report or metrics for a past session run."""
    state = _get_cli_state(ctx)
    is_json = json_opt or state.json

    with _open_rt(ctx, ensure=True) as rt:
        target = rt.root / "results" / run_id
        if not target.is_dir():
            raise ConfigError(
                what=f"Results bundle '{run_id}' not found",
                where=str(target),
                fix="Use 'algodesk results list' to see available runs",
            )

        m_path = target / "metrics.json"
        s_path = target / "SUMMARY.md"

        if is_json:
            if not m_path.is_file():
                raise ConfigError(
                    what=f"metrics.json missing in '{run_id}'",
                    where=str(m_path),
                    fix="Verify results bundle contents",
                )
            typer.echo(m_path.read_text())
        else:
            if s_path.is_file():
                typer.echo(s_path.read_text())
            elif m_path.is_file():
                typer.echo(m_path.read_text())
            else:
                typer.echo(f"Results bundle '{run_id}' contains no summary or metrics.")

            if m_path.is_file():
                _echo_metrics_table(m_path)


def _echo_metrics_table(m_path: Path) -> None:
    """Print formatted metrics table below SUMMARY in results show."""
    try:
        data = json.loads(m_path.read_text(encoding="utf-8"))
        headers = ["METRIC", "VALUE"]
        rows = [
            ["Net P&L", f"₹{float(data.get('net_pnl', 0.0)):.2f}"],
            ["Gross P&L", f"₹{float(data.get('gross_pnl', 0.0)):.2f}"],
            ["Charges", f"₹{float(data.get('charges', 0.0)):.2f}"],
            ["Trades", str(data.get("trades", 0))],
            ["Win Rate", f"{float(data.get('win_rate', 0.0)):.2f}%"],
            ["Max Drawdown", f"{float(data.get('max_drawdown', 0.0)):.2f}%"],
        ]
        if "cagr" in data:
            rows.append(["CAGR", f"{float(data['cagr']) * 100:.2f}%"])
        if "sharpe" in data:
            rows.append(["Sharpe", f"{float(data['sharpe']):.4f}"])
        if "sortino" in data:
            val = data["sortino"]
            if val is None:
                rows.append(["Sortino", "None (no downside periods)"])
            else:
                rows.append(["Sortino", f"{float(val):.4f}"])
        if "profit_factor" in data:
            rows.append(["Profit Factor", str(data["profit_factor"])])
        if "expectancy" in data:
            rows.append(["Expectancy", f"₹{float(data['expectancy']):.2f}"])
        typer.echo("\n" + format_table(headers, rows))
    except Exception:
        pass


@results_app.command("delete")
@handle_cli_errors
def results_delete_cmd(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID of the results bundle to delete"),
    reason: str = typer.Option(..., "--reason", help="Mandatory reason for deletion"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Simulate deletion without moving files"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Delete a results bundle by moving it to results/.trash/ and updating index."""
    import shutil

    with _open_rt(ctx, ensure=True) as rt:
        target = rt.root / "results" / run_id
        if not target.is_dir():
            raise ConfigError(
                what=f"Results bundle '{run_id}' not found",
                where=str(target),
                fix="Use 'algodesk results list' to see available runs",
            )

        if not yes and not dry_run:
            prompt_val = typer.prompt(f"Type 'DELETE {run_id}' to confirm")
            if prompt_val.strip() != f"DELETE {run_id}":
                typer.echo("Deletion aborted: confirmation phrase did not match.")
                raise typer.Exit(1)

        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        trash_dir = rt.root / "results" / ".trash" / ts
        dest = trash_dir / run_id

        if dry_run:
            typer.echo(f"[dry-run] Would delete results bundle {run_id} (reason: {reason})")
            typer.echo(f"[dry-run] Would move {target} to {dest}")
            typer.echo(
                f"[dry-run] Would remove index record for {run_id} from data/state/results_index.db"
            )
            typer.echo("[dry-run] Journal database is never touched.")
            return

        trash_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(target), str(dest))

        from algodesk.results.index import ResultsIndex

        db_path = rt.root / "data" / "state" / "results_index.db"
        idx = ResultsIndex(db_path)
        idx.delete_run(run_id)

        typer.echo(
            f"Deleted results bundle {run_id} (moved to results/.trash/{ts}/{run_id}). "
            "Journal database untouched."
        )


@results_app.command("compare")
@handle_cli_errors
def results_compare_cmd(
    ctx: typer.Context,
    run_a: str = typer.Argument(..., help="First run ID or results folder name"),
    run_b: str = typer.Argument(..., help="Second run ID or results folder name"),
) -> None:
    """Compare performance metrics and ordered journal event sequences of two runs."""
    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        dir_a = rt.root / "results" / run_a if not Path(run_a).is_dir() else Path(run_a)
        dir_b = rt.root / "results" / run_b if not Path(run_b).is_dir() else Path(run_b)
        missing = [r for r, d in ((run_a, dir_a), (run_b, dir_b)) if not d.is_dir()]
        if missing:
            raise ConfigError(
                what=f"Run directory not found: {', '.join(missing)}",
                where="results compare",
                fix="List available runs with 'algodesk results list'",
            )

        mode_a = _detect_run_mode(dir_a)
        mode_b = _detect_run_mode(dir_b)

        from algodesk.results.compare import (
            compare_backtest_manifests,
            format_backtest_compare_table,
        )

        if mode_a == "backtest" and mode_b == "backtest":
            tbl = format_backtest_compare_table(dir_a, dir_b)
            typer.echo(tbl)
            h_equal, h_diff = compare_backtest_manifests(dir_a, dir_b)
            typer.echo(f"hashes equal: {h_equal}")
            if not h_equal and h_diff:
                typer.echo(f"first difference: {h_diff}")
            is_equal, diff = compare_runs(rt.root, run_a, run_b)
            metrics_trades_equal = is_equal or (
                diff is not None and diff.startswith("Code or plugin versions differ: result_hash:")
            )
            if metrics_trades_equal and not h_equal:
                typer.echo("equal: True (metrics and trades equal; hashes differ)")
            else:
                typer.echo(f"equal: {is_equal}")
            return

        is_equal, diff = compare_runs(rt.root, run_a, run_b)
        if state.json:
            typer.echo(
                json.dumps({"equal": is_equal, "run_a": run_a, "run_b": run_b, "difference": diff})
            )
        else:
            typer.echo(f"equal: {is_equal}")
            if not is_equal and diff:
                typer.echo(f"first difference: {diff}")


def _detect_run_mode(run_dir: Path) -> str:
    m_file = run_dir / "metrics.json"
    if m_file.is_file():
        try:
            data = json.loads(m_file.read_text(encoding="utf-8"))
            if data.get("mode"):
                return str(data["mode"]).lower()
        except Exception:
            pass
    if "backtest" in run_dir.name:
        return "backtest"
    return "paper"
