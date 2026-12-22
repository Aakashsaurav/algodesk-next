"""Runner host initialization CLI commands."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

import typer

from algodesk.api.kinds import Mode
from algodesk.cli.common import _open_rt, handle_cli_errors
from algodesk.ops.runner_probe import (
    OverheadResult,
    format_probe_compare,
    normalize_overhead_result,
    run_probe,
)
from algodesk.ops.runner_sync import (
    backup_runner_dbs,
    build_runner_manifest,
    format_preflight_table,
    merge_runner_inbox,
    preflight_runner_pull,
    pull_from_runner,
)

runner_app = typer.Typer(help="Runner host setup and initialization commands.")


def init_runner_dirs(
    root: Path, dirs_with_modes: list[tuple[str, Path, int | None]]
) -> list[tuple[str, Path, str]]:
    """Create missing runner directories idempotently without touching existing files."""
    results: list[tuple[str, Path, str]] = []
    for label, path, mode in dirs_with_modes:
        if path.exists():
            results.append((label, path, "left alone"))
            continue
        if mode is not None:
            path.mkdir(mode=mode, parents=True, exist_ok=True)
            os.chmod(path, mode)
        else:
            path.mkdir(parents=True, exist_ok=True)
        results.append((label, path, "created"))
    return results


@runner_app.command("init")
@handle_cli_errors
def runner_init_cmd(ctx: typer.Context) -> None:
    """Create data, logs, results, .local, and .algodesk (mode 700) directories idempotently."""
    with _open_rt(ctx, ensure=False) as rt:
        targets: list[tuple[str, Path, int | None]] = [
            ("data", rt.paths.data, 0o700),
            ("logs", rt.paths.logs, 0o700),
            ("results", rt.paths.results, 0o700),
            ("local", rt.paths.local, 0o700),
            (".algodesk", rt.root / ".algodesk", 0o700),
        ]
        outcomes = init_runner_dirs(rt.root, targets)

    for label, path, status in outcomes:
        typer.echo(f"{status}: {label} ({path})")
    if sys.platform.startswith("linux"):
        typer.echo("Add to ~/.bashrc to enable the runner profile by default:")
        typer.echo("  export ALGODESK_PROFILE=runner")


@runner_app.command("manifest")
@handle_cli_errors
def runner_manifest_cmd(
    ctx: typer.Context,
    since: str | None = typer.Option(
        None, "--since", help="Only include files modified on or after YYYY-MM-DD (IST)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """List allow-listed transferable files (results, ticks, backups) with sha256."""
    since_date: date | None = None
    if since is not None:
        try:
            since_date = datetime.strptime(since.strip(), "%Y-%m-%d").date()
        except ValueError:
            raise typer.BadParameter(
                f"Invalid date '{since}'. Use YYYY-MM-DD format.",
                param_hint="--since",
            ) from None

    with _open_rt(ctx, ensure=False) as rt:
        manifest = build_runner_manifest(rt.root, since=since_date)

    if json_out:
        typer.echo(json.dumps(manifest, indent=2))
        return

    files = manifest["files"]
    total_bytes = sum(int(f["bytes"]) for f in files)
    typer.echo(f"Manifest files: {len(files)}, total bytes: {total_bytes}")
    for f in files:
        typer.echo(f"  {f['path']}  ({f['bytes']} B)  sha256={f['sha256'][:12]}")


@runner_app.command("backup-db")
@handle_cli_errors
def runner_backup_db_cmd(ctx: typer.Context) -> None:
    """Safely back up SQLite state databases via online backup API with integrity check."""
    with _open_rt(ctx, ensure=True) as rt:
        keep_days = 14
        if rt.params is not None:
            val = rt.params.get("runner.backup_keep_days")
            if val is not None:
                keep_days = int(val)
        summary = backup_runner_dbs(rt.root, data_dir=rt.paths.data, keep_days=keep_days)

    typer.echo(f"Backup directory: {summary.backup_dir}")
    for f in summary.files:
        if f.status == "ok":
            sha_short = (f.sha256 or "")[:12]
            typer.echo(f"  {f.name}: ok ({f.bytes} B, sha256={sha_short})")
        else:
            typer.echo(f"  {f.name}: {f.status}")
    if summary.pruned_dirs:
        typer.echo(f"Pruned old backups: {', '.join(summary.pruned_dirs)}")


def _journal_runner_pull(rt: object, payload: dict[str, object]) -> None:
    """Journal runner.pull through the runtime journal without failing if unavailable."""
    try:
        from algodesk.journal.kinds import register_event_kind
        from algodesk.journal.writer import Journal, JournalSettings

        register_event_kind("runner.pull")
        p = getattr(rt, "params", None)
        s = JournalSettings(
            flush_interval_ms=int(p.get("journal.flush_interval_ms")) if p else 50,
            max_buffer_events=int(p.get("journal.max_buffer_events")) if p else 1000,
            backpressure_timeout_ms=int(p.get("journal.backpressure_timeout_ms")) if p else 5000,
        )
        state = getattr(rt, "state", None)
        if state is None:
            return
        with Journal(state.journal_db, settings=s) as jnl:
            jnl.start_run("research", "core", "maint", "runner_pull")
            jnl.append("runner.pull", payload, durable=True)
            jnl.end_run("ok")
    except Exception:
        pass


@runner_app.command("pull")
@handle_cli_errors
def runner_pull_cmd(
    ctx: typer.Context,
    since: str | None = typer.Option(
        None, "--since", help="Only fetch files modified on or after YYYY-MM-DD (IST)"
    ),
    what: str | None = typer.Option(
        None, "--what", help="Comma-separated categories: ticks,results,backup"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show planned transfer without running rsync"
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Run SSH, remote directory, wrapper, rsync, and manifest preflight checks",
    ),
) -> None:
    """Fetch allow-listed files from remote runner into data/runner_inbox/<host>/ and verify."""
    since_date: date | None = None
    if since is not None:
        try:
            since_date = datetime.strptime(since.strip(), "%Y-%m-%d").date()
        except ValueError:
            raise typer.BadParameter(
                f"Invalid date '{since}'. Use YYYY-MM-DD format.",
                param_hint="--since",
            ) from None

    with _open_rt(ctx, ensure=not (dry_run or check)) as rt:
        ssh_host = "runner"
        remote_dir = "algodesk-next"
        remote_script = "scripts/runner_exec.sh"
        if rt.params is not None:
            h_val = rt.params.get("runner.ssh_host")
            if h_val:
                ssh_host = str(h_val)
            d_val = rt.params.get("runner.remote_dir")
            if d_val:
                remote_dir = str(d_val)
            s_val = rt.params.get("runner.remote_script")
            if s_val:
                remote_script = str(s_val)

        if check:
            preflight = preflight_runner_pull(
                ssh_host=ssh_host,
                remote_dir=remote_dir,
                remote_script=remote_script,
            )
            typer.echo(format_preflight_table(preflight))
            if not preflight.all_ok:
                raise typer.Exit(code=1)
            return

        summary = pull_from_runner(
            rt.root,
            data_dir=rt.paths.data,
            ssh_host=ssh_host,
            remote_dir=remote_dir,
            remote_script=remote_script,
            since=since_date,
            what=what,
            dry_run=dry_run,
        )
        if not dry_run:
            _journal_runner_pull(
                rt,
                {
                    "host": summary.ssh_host,
                    "since": since_date.isoformat() if since_date else None,
                    "what": what or "ticks,results,backup",
                    "files": summary.total_files,
                    "transferred": summary.transferred_files,
                    "bytes": summary.total_bytes,
                    "verified": summary.verified_files,
                },
            )

    prefix = "[dry-run] " if summary.dry_run else ""
    typer.echo(
        f"{prefix}Runner pull ({summary.ssh_host} -> {summary.inbox_dir}): "
        f"files={summary.total_files} (pending/transferred={summary.transferred_files}), "
        f"bytes={summary.total_bytes}, verified={summary.verified_files}"
    )


@runner_app.command("merge")
@handle_cli_errors
def runner_merge_cmd(
    ctx: typer.Context,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show planned merges without modifying local stores"
    ),
) -> None:
    """Merge verified ticks and new results from data/runner_inbox/ into Mac stores."""
    with _open_rt(ctx, ensure=not dry_run) as rt:
        summary = merge_runner_inbox(
            rt.root,
            data_dir=rt.paths.data,
            results_dir=rt.paths.results,
            dry_run=dry_run,
        )

    prefix = "[dry-run] " if summary.dry_run else ""
    typer.echo(f"{prefix}Tick partitions merged: {len(summary.tick_partitions)}")
    for tp in summary.tick_partitions:
        typer.echo(
            f"  {tp.instrument} {tp.date}: existing={tp.existing_rows}, "
            f"incoming={tp.incoming_rows}, merged={tp.merged_rows} "
            f"(+{tp.added_rows}, dedup={tp.skipped_duplicates})"
        )
    typer.echo(f"{prefix}Results copied: {len(summary.results_copied)}")
    for r_id in summary.results_copied:
        typer.echo(f"  + {r_id}")
    if summary.results_skipped:
        typer.echo(f"{prefix}Results skipped (already present): {len(summary.results_skipped)}")
    typer.echo(f"{prefix}Backups left in inbox: {summary.backups_left_in_inbox}")


def measure_pipeline_overhead(root: Path) -> OverheadResult:
    """Run the real pipeline offline on a deterministic synthetic recording in a temp project."""
    from algodesk.data.manifest import DataManifest
    from algodesk.data.synth import synth_ticks
    from algodesk.engine.runner import SessionRunner
    from algodesk.ops.runtime import open_runtime

    with tempfile.TemporaryDirectory() as tmp_dir_str:
        proj = Path(tmp_dir_str) / "probe_proj"
        proj.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / "pyproject.toml", proj / "pyproject.toml")
        shutil.copytree(root / "config", proj / "config")
        shutil.copytree(root / "plugins", proj / "plugins")
        for sub in ("data", "logs", "results", ".algodesk"):
            (proj / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(proj / ".algodesk", 0o700)
        conf_json = root / ".algodesk" / "conformance.json"
        if conf_json.is_file():
            shutil.copyfile(conf_json, proj / ".algodesk" / "conformance.json")

        (proj / "data" / "state").mkdir(parents=True, exist_ok=True)
        man = DataManifest(proj / "data" / "state" / "data_manifest.db")
        try:
            synth_ticks(
                ["NSE:EQ:RELIANCE"],
                days=1,
                rows_per_day=800,
                seed=42,
                data_dir=proj / "data",
                manifest=man,
                pattern="trend",
            )
        finally:
            man.close()

        cfg_path = proj / "config" / "runs" / "probe_overhead.toml"
        cfg_path.write_text(
            """allocated_capital = 100000.0

[run]
name = "probe_overhead"
mode = "paper"

[data_source]
plugin = "upstox"

[execution_venue]
plugin = "sim"
seed = 42

[fees]
schedule = "zerodha_nse"
fallback = "earliest"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "file"

[universe]
symbols = ["NSE:EQ:RELIANCE"]

[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
machinery_test = true
params = { timeframe = "1m", fast = 3, slow = 7, qty = 1, product = "MIS" }
""",
            encoding="utf-8",
        )

        prev_profile = os.environ.pop("ALGODESK_PROFILE", None)
        try:
            with open_runtime(proj, run="probe_overhead", ensure=True) as rt:
                sr = SessionRunner(
                    runtime=rt,
                    run_config=rt.effective.run,
                    mode=Mode.PAPER,
                    replay_dates=["2026-10-26"],
                    quiet=True,
                )
                asyncio.run(sr.run())
                metrics_path = rt.paths.results / sr.run_id / "metrics.json"
                if not metrics_path.is_file():
                    return OverheadResult(False, None, 0, 0)
                metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        finally:
            if prev_profile is not None:
                os.environ["ALGODESK_PROFILE"] = prev_profile

        bars_map = metrics.get("bars_by_timeframe") or {}
        bars = sum(int(v) for v in bars_map.values()) if isinstance(bars_map, dict) else 0
        intents = int(metrics.get("signals", 0) or 0)
        plat = metrics.get("platform_p95_ms")
        return normalize_overhead_result(
            OverheadResult(
                measured=bars > 0 and intents > 0 and plat is not None,
                platform_p95_ms=float(plat) if plat is not None else None,
                bars=bars,
                intents=intents,
            )
        )


@runner_app.command("probe")
@handle_cli_errors
def runner_probe_cmd(
    ctx: typer.Context,
    samples: int = typer.Option(10, "--samples", help="Unauthenticated GET samples per host"),
    session: str | None = typer.Option(
        None, "--session", help="Recorded session ID for per-exchange feed delay stats"
    ),
    json_path: Path | None = typer.Option(
        None, "--json", help="Output JSON path (default results/probe_runner_<UTC>.json)"
    ),
    compare: tuple[Path, Path] | None = typer.Option(
        None, "--compare", help="Compare two probe JSON files side-by-side"
    ),
    overhead: bool = typer.Option(
        False,
        "--overhead",
        help="Run offline synthetic pipeline benchmark for platform overhead",
    ),
) -> None:
    """Measure runner network, memory, clock offset, optional overhead, and feed delay."""
    if compare is not None:
        typer.echo(format_probe_compare(compare[0], compare[1]))
        return

    with _open_rt(ctx, ensure=False) as rt:
        hosts: tuple[str, ...] = ("api.kite.trade", "api.upstox.com")
        if rt.params is not None:
            raw_hosts = rt.params.get("runner.probe_hosts")
            if raw_hosts:
                parsed = tuple(h.strip() for h in str(raw_hosts).split(",") if h.strip())
                if parsed:
                    hosts = parsed

        payload, out_path = run_probe(
            rt.root,
            data_dir=rt.paths.data,
            results_dir=rt.paths.results,
            hosts=hosts,
            samples=samples,
            session_id=session,
            json_path=json_path,
            overhead_fn=(lambda: measure_pipeline_overhead(rt.root)) if overhead else None,
        )

    m = payload["machine"]
    mem = payload["memory"]
    typer.echo(
        f"Machine: {m['architecture']}, {m['cores']} cores, "
        f"RAM={mem['total_mb']} MB, RSS={mem['probe_rss_mb']} MB"
    )
    ov = payload["overhead"]
    if not ov["requested"]:
        ov_str = "not measured (use --overhead)"
    elif not ov["measured"] or ov["platform_p95_ms"] is None:
        ov_str = f"not measured (bars={ov['bars']}, intents={ov['intents']})"
    else:
        ov_str = (
            f"{ov['platform_p95_ms']} ms (offline replay overhead, not a live latency; "
            f"bars={ov['bars']}, intents={ov['intents']})"
        )
    typer.echo(f"Clock offset: {payload['clock_offset_ms']} ms | Platform overhead p95: {ov_str}")
    for h in payload["hosts"]:
        typer.echo(
            f"  {h['host']}: ok={h['ok_samples']}/{h['samples']} "
            f"connect_p50={h['connect_p50_ms']}ms total_p50={h['total_p50_ms']}ms "
            f"total_p95={h['total_p95_ms']}ms"
        )
    if "feed_delay_by_exchange" in payload:
        for exch, stats in payload["feed_delay_by_exchange"].items():
            typer.echo(
                f"  Feed delay {exch}: p50={stats['p50_ms']}ms "
                f"p95={stats['p95_ms']}ms p99={stats['p99_ms']}ms"
            )
    typer.echo("Note: these are read timings, not order timings.")
    typer.echo(f"Probe JSON written to: {out_path}")


@runner_app.command("morning")
@handle_cli_errors
def runner_morning_cmd(
    ctx: typer.Context,
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print plan and start nothing"),
) -> None:
    """Unattended morning startup: calendar check, prepare, readiness wait, and session run."""
    from algodesk.cli.secrets import _resolve_secrets_provider
    from algodesk.config.snapshot import build_effective
    from algodesk.engine.runner import SessionRunner
    from algodesk.ops.runner_morning import run_morning

    def _run_session(rt_obj: object, name: str) -> int:
        eff = build_effective(rt_obj.root, run_name=name, profile=rt_obj.effective.profile)  # type: ignore[attr-defined]
        sec_prov = _resolve_secrets_provider(rt_obj, run=name)
        sr = SessionRunner(
            rt_obj,  # type: ignore[arg-type]
            run_config=eff.run,
            observe=False,
            dry_run=False,
            secrets=sec_prov,
            quiet=False,
        )
        asyncio.run(sr.run())
        return 0

    def _resolve_universe(rt_obj: object, name: str) -> list[str]:
        eff = build_effective(rt_obj.root, run_name=name, profile=rt_obj.effective.profile)  # type: ignore[attr-defined]
        sec_prov = _resolve_secrets_provider(rt_obj, run=name)
        prep_runner = SessionRunner(
            rt_obj,  # type: ignore[arg-type]
            run_config=eff.run,
            observe=False,
            dry_run=True,
            secrets=sec_prov,
            quiet=True,
        )
        return [str(k) for k in prep_runner._resolve_universe().keys()]

    with _open_rt(ctx, ensure=not dry_run) as rt:
        target_run = run
        if target_run is None:
            raw_def = rt.params.get("runner.default_run") if rt.params is not None else None
            target_run = str(raw_def or "demo_shadow")
        res = run_morning(
            rt,
            run_name=run,
            dry_run=dry_run,
            run_fn=lambda name: _run_session(rt, name),
            resolve_universe_fn=lambda: _resolve_universe(rt, target_run),
            echo_fn=typer.echo,
        )
    if res.exit_code != 0:
        raise typer.Exit(code=res.exit_code)


@runner_app.command("heartbeat")
@handle_cli_errors
def runner_heartbeat_cmd(
    ctx: typer.Context,
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print ping status without HTTP call"),
) -> None:
    """Send a single Healthchecks dead-man ping from read-only journal inspection."""
    from algodesk.ops.runner_heartbeat import run_heartbeat

    with _open_rt(ctx, ensure=False) as rt:
        res = run_heartbeat(rt, run_name=run, dry_run=dry_run, echo_fn=typer.echo)
    if res.exit_code != 0:
        raise typer.Exit(code=res.exit_code)


@runner_app.command("status")
@handle_cli_errors
def runner_status_cmd(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Show one-screen runner operational status (units, session, restarts, heartbeat, host)."""
    from algodesk.ops.runner_heartbeat import collect_runner_status, format_runner_status

    with _open_rt(ctx, ensure=False) as rt:
        st = collect_runner_status(rt)
    if json_out:
        import json

        typer.echo(json.dumps(st, indent=2))
    else:
        typer.echo(format_runner_status(st))


runner_login_app = typer.Typer(help="Remote Telegram login ceremonies on runner hosts.")
runner_app.add_typer(runner_login_app, name="login")


@runner_login_app.command("zerodha")
@handle_cli_errors
def runner_login_zerodha_cmd(
    ctx: typer.Context,
    timeout_minutes: float = typer.Option(
        10.0, "--timeout-minutes", help="Minutes to wait for Telegram /login completion"
    ),
    force: bool = typer.Option(
        False, "--force", help="Force re-login even if today's token is valid"
    ),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
) -> None:
    """Run Zerodha daily login ceremony via Telegram (standalone poll loop)."""
    from algodesk.api.errors import ConfigError
    from algodesk.api.kinds import PluginKind
    from algodesk.api.services import resolve_secret_ref
    from algodesk.cli.secrets import _resolve_secrets_provider
    from algodesk.ops.context import build_context
    from algodesk.ops.login_ceremony import (
        LoginCeremony,
        load_zerodha_auth_flow,
        run_standalone_zerodha_login,
    )

    with _open_rt(ctx, ensure=False) as rt:
        sec_prov = _resolve_secrets_provider(rt, run=run, operator_tool="runner login zerodha")
        scrubber = getattr(rt, "scrubber", None)
        p_ctx = build_context(
            Mode.RESEARCH,
            run_id="runner_login_zerodha",
            params=rt.params,
            secrets=sec_prov,
            scrubber=scrubber,
        )
        auth_flow, parse_fn, mask_fn = load_zerodha_auth_flow(rt, p_ctx)
        notifier = rt.plugins.create(PluginKind.NOTIFIER, "telegram", config={}, ctx=p_ctx)
        try:
            chat_id = resolve_secret_ref("secret:telegram_chat_id", sec_prov)
        except Exception as exc:
            raise ConfigError(
                what="telegram_chat_id secret is not configured",
                where="runner.login.zerodha",
                fix="Run: algodesk secrets set telegram_chat_id",
            ) from exc
        if not str(chat_id or "").strip():
            raise ConfigError(
                what="telegram_chat_id secret is empty",
                where="runner.login.zerodha",
                fix="Run: algodesk secrets set telegram_chat_id",
            )
        if scrubber is not None and hasattr(scrubber, "register"):
            scrubber.register(str(chat_id).strip())

        ceremony = LoginCeremony(
            auth_flow=auth_flow,
            parse_manual_fn=parse_fn,
            params=rt.params,
            notifier=notifier,
            scrubber=scrubber,
            mask_client_id_fn=mask_fn,
        )
        try:
            rc = run_standalone_zerodha_login(
                ceremony,
                notifier,
                allowed_chat_id=str(chat_id).strip(),
                timeout_minutes=timeout_minutes,
                force=force,
                echo_fn=typer.echo,
            )
        finally:
            if hasattr(notifier, "close"):
                notifier.close()
    if rc != 0:
        raise typer.Exit(code=rc)
