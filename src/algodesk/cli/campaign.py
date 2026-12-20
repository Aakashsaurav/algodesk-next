"""Campaign plan CLI commands (M8-1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from algodesk.api.errors import ConfigError
from algodesk.api.kinds import PluginKind
from algodesk.cli.common import _get_cli_state, _open_rt, handle_cli_errors
from algodesk.results.campaign_plan import validate_campaign_plan_file

campaign_app = typer.Typer(
    name="campaign",
    help="Inspect and validate paper trading campaign plans.",
    no_args_is_help=True,
)
campaign_plan_app = typer.Typer(
    name="plan",
    help="Validate campaign plan TOML files.",
    no_args_is_help=True,
)
campaign_app.add_typer(campaign_plan_app, name="plan")

campaign_state_app = typer.Typer(
    name="state",
    help="Inspect and verify campaign state snapshots.",
    no_args_is_help=True,
)
campaign_app.add_typer(campaign_state_app, name="state")


@campaign_plan_app.command("check")
@handle_cli_errors
def campaign_plan_check_cmd(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="Path to campaign plan TOML file")],
) -> None:
    """Validate a campaign plan TOML file and print its canonical sha256 hash."""
    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        known_strats = {p.name for p in rt.plugins.list(PluginKind.STRATEGY)}
        known_profiles: set[str] = set()
        _hash, params_map = rt.params.snapshot()
        for key in params_map:
            if isinstance(key, str) and key.startswith("risk."):
                parts = key.split(".")
                if len(parts) >= 3:
                    known_profiles.add(parts[1])

        res = validate_campaign_plan_file(
            file,
            root=rt.root,
            known_strategies=known_strats,
            known_risk_profiles=known_profiles,
        )

        if state.json:
            typer.echo(
                json.dumps(
                    {
                        "ok": res.ok,
                        "file": str(file),
                        "hash": res.plan_hash,
                        "errors": [{"location": loc, "message": msg} for loc, msg in res.errors],
                        "warnings": [
                            {"location": loc, "message": msg} for loc, msg in res.warnings
                        ],
                    },
                    indent=2,
                )
            )
            if not res.ok:
                raise typer.Exit(code=1)
            return

        if not res.ok:
            lines = [f"{loc}: {msg}" for loc, msg in res.errors]
            raise ConfigError(
                what=f"Campaign plan validation failed: {'; '.join(lines)}",
                where=str(file),
                fix=f"Fix the reported keys in {file}",
            )

        assert res.plan is not None
        typer.echo(f"Campaign plan OK: {res.plan.name}")
        typer.echo(
            f"Strategy: {res.plan.strategy} | Run: {res.plan.run} | Risk: {res.plan.risk_profile}"
        )
        typer.echo(f"Hash: {res.plan_hash}")
        for loc, msg in res.warnings:
            typer.echo(f"WARNING ({loc}): {msg}")


@campaign_state_app.command("show")
@handle_cli_errors
def campaign_state_show_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Campaign name")],
) -> None:
    """Show the latest state snapshot for a campaign."""
    from algodesk.results.campaign_state import CampaignStateStore

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        store = CampaignStateStore(rt.root, name)
        latest = store.load_latest()
        if latest is None:
            if state.json:
                typer.echo(json.dumps({"campaign": name, "snapshots": 0, "latest": None}, indent=2))
            else:
                typer.echo(f"No snapshots found for campaign '{name}'.")
            return
        if state.json:
            typer.echo(json.dumps(latest, indent=2))
            return
        ledger = latest.get("ledger", {})
        ctrl = latest.get("control", {})
        blocks = ctrl.get("risk_state", {}).get("blocks", [])
        typer.echo(f"Campaign: {name} | Date: {latest.get('date')} | Run: {latest.get('run_id')}")
        typer.echo(f"Hash: {latest.get('snapshot_hash')}")
        typer.echo(f"Prev: {latest.get('previous_snapshot_hash')}")
        typer.echo(
            f"Cash: {ledger.get('cash')} | Positions: {len(ledger.get('positions', []))} "
            f"| Active blocks: {len(blocks)}"
        )


@campaign_state_app.command("verify")
@handle_cli_errors
def campaign_state_verify_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Campaign name")],
    plan: Annotated[Path | None, typer.Option("--plan", help="Optional campaign plan TOML")] = None,
) -> None:
    """Verify the hash chain of all state snapshots for a campaign."""
    from algodesk.results.campaign_plan import load_campaign_plan
    from algodesk.results.campaign_state import CampaignStateStore

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        expected_plan_hash: str | None = None
        if plan is not None:
            p_path = plan if plan.is_absolute() else rt.root / plan
            _, expected_plan_hash = load_campaign_plan(p_path)
        store = CampaignStateStore(rt.root, name)
        files = store.list_snapshot_files()
        ok, errors, latest = store.verify_chain(expected_plan_hash=expected_plan_hash)
        if state.json:
            typer.echo(
                json.dumps(
                    {
                        "ok": ok,
                        "campaign": name,
                        "count": len(files),
                        "latest_date": latest.get("date") if latest else None,
                        "latest_hash": latest.get("snapshot_hash") if latest else None,
                        "errors": errors,
                    },
                    indent=2,
                )
            )
            if not ok:
                raise typer.Exit(code=1)
            return
        if not ok:
            raise ConfigError(
                what=f"Campaign '{name}' state verification failed: {'; '.join(errors)}",
                where=str(store.state_dir),
                fix="Inspect the corrupted or mismatched snapshot file.",
            )
        if not files:
            typer.echo(f"Campaign '{name}': no snapshots yet (0 files).")
            return
        assert latest is not None
        typer.echo(
            f"Campaign '{name}' state OK ({len(files)} snapshots, latest={latest.get('date')}, "
            f"hash={str(latest.get('snapshot_hash', ''))[:12]})"
        )


@campaign_app.command("ack-action")
@handle_cli_errors
def campaign_ack_action_cmd(
    ctx: typer.Context,
    instrument: Annotated[str, typer.Argument(help="Instrument ID (e.g. NSE:EQ:RELIANCE)")],
    reason: Annotated[
        str, typer.Option("--reason", "-r", help="Mandatory reason for acknowledgement")
    ],
) -> None:
    """Clear a corporate-action hold-block for an instrument and journal the acknowledgement."""
    from algodesk.journal.writer import Journal, JournalSettings
    from algodesk.risk.state import RiskState

    if not reason.strip():
        raise ConfigError(
            what="Acknowledgement reason cannot be empty",
            where="campaign ack-action --reason",
            fix="Provide a non-empty --reason explaining the corporate action verification.",
        )

    state = _get_cli_state(ctx)
    inst_norm = instrument.strip().upper()
    with _open_rt(ctx, ensure=True) as rt:

        def _p(key: str, default: int) -> int:
            try:
                v = rt.params.get(key)
                return int(getattr(v, "value", v)) if v is not None else default
            except Exception:
                return default

        jrn = Journal(
            rt.state.journal_db,
            settings=JournalSettings(
                flush_interval_ms=_p("journal.flush_interval_ms", 100),
                max_buffer_events=_p("journal.max_buffer_events", 1000),
                backpressure_timeout_ms=_p("journal.backpressure_timeout_ms", 5000),
            ),
        )
        with jrn:
            jrn.start_run("cli", "0.1.0", "cli", "core")
            rs = RiskState(
                state_file=rt.paths.data / "state" / "risk_state.json",
                journal=jrn,
            )
            cleared = rs.clear_target(
                rule="corp_action.hold_block",
                target=inst_norm,
                reason=reason.strip(),
                by="cli",
            )
            jrn.end_run("ok")

        if state.json:
            typer.echo(
                json.dumps(
                    {
                        "instrument": inst_norm,
                        "cleared": cleared,
                        "reason": reason.strip(),
                    },
                    indent=2,
                )
            )
            return
        if cleared == 0:
            typer.echo(f"No active corp_action.hold_block for {inst_norm}.")
        else:
            typer.echo(
                f"Cleared {cleared} corp_action.hold_block(s) for {inst_norm}: {reason.strip()}"
            )


def _campaign_param(rt: object, key: str, default: object) -> object:
    params = getattr(rt, "params", None)
    if params is None:
        return default
    try:
        v = params.get(key)
        return getattr(v, "value", v) if v is not None else default
    except Exception:
        return default


def _campaign_param_int(rt: object, key: str, default: int) -> int:
    val = _campaign_param(rt, key, default)
    try:
        return int(str(val))
    except Exception:
        return default


def _journal_campaign_event(rt: object, kind: str, payload: dict[str, object]) -> None:
    from algodesk.journal.writer import Journal, JournalSettings

    state_obj = getattr(rt, "state", None)
    db_path = getattr(state_obj, "journal_db", None)
    if db_path is None:
        return
    jrn = Journal(
        db_path,
        settings=JournalSettings(
            flush_interval_ms=_campaign_param_int(rt, "journal.flush_interval_ms", 100),
            max_buffer_events=_campaign_param_int(rt, "journal.max_buffer_events", 1000),
            backpressure_timeout_ms=_campaign_param_int(
                rt, "journal.backpressure_timeout_ms", 5000
            ),
        ),
    )
    with jrn:
        jrn.start_run("cli", "0.1.0", "cli", "core")
        jrn.append(kind, payload)
        jrn.end_run("ok")


def _has_daily_bars_for_group(rt: object, group: str) -> bool:
    """Return True if at least one daily bar parquet file exists for the group."""
    paths = getattr(rt, "paths", None)
    data_dir = getattr(paths, "data", None)
    if data_dir is None:
        return False
    bars_dir = Path(data_dir) / "bars"
    if not bars_dir.is_dir():
        return False
    if (bars_dir / "timeframe=1d").is_dir():
        return any((bars_dir / "timeframe=1d").rglob("*.parquet"))
    return any(bars_dir.rglob("*1d*.parquet"))


@campaign_app.command("start")
@handle_cli_errors
def campaign_start_cmd(
    ctx: typer.Context,
    plan: Annotated[Path, typer.Argument(help="Path to campaign plan TOML file")],
    machine: Annotated[
        str | None, typer.Option("--machine", help="Optional machine label for campaign.json")
    ] = None,
) -> None:
    """Run preflight checks and start a paper campaign (writes campaign.json)."""
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from algodesk.api.kinds import Mode
    from algodesk.ops.context import build_context
    from algodesk.results.campaign_registry import CampaignRegistry, validate_campaign_start
    from algodesk.results.lifecycle import LifecycleStore

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        p_path = plan if plan.is_absolute() else rt.root / plan
        known_strats = {p.name: p for p in rt.plugins.list(PluginKind.STRATEGY)}
        known_profiles: set[str] = set()
        _hash, params_map = rt.params.snapshot()
        for key in params_map:
            if isinstance(key, str) and key.startswith("risk."):
                parts = key.split(".")
                if len(parts) >= 3:
                    known_profiles.add(parts[1])

        cal = None
        try:
            p_ctx = build_context(Mode.RESEARCH, run_id="campaign_start", params=rt.params)
            cal = rt.plugins.create(
                PluginKind.CALENDAR, "exchange", config={"exchange": "nse"}, ctx=p_ctx
            )
        except Exception:
            cal = None

        lookahead = _campaign_param_int(rt, "campaign.calendar_lookahead_sessions", 10)
        lc_store = LifecycleStore(rt.paths.data / "state" / "strategies.db")
        today_ist = datetime.now(UTC).astimezone(ZoneInfo("Asia/Kolkata")).date()
        chk = validate_campaign_start(
            rt.root,
            p_path,
            known_strategies=known_strats,
            known_risk_profiles=known_profiles,
            lifecycle_store=lc_store,
            calendar=cal,
            lookahead_sessions=lookahead,
            today_ist=today_ist,
            has_daily_bars_fn=lambda grp: _has_daily_bars_for_group(rt, grp),
        )
        if not chk.ok or chk.plan is None or chk.plan_hash is None:
            fix = chk.accumulate_cmd or "Fix the reported preflight failures and retry."
            raise ConfigError(
                what=f"Campaign start preflight failed: {'; '.join(chk.errors)}",
                where=str(p_path),
                fix=fix,
            )

        reg = CampaignRegistry(rt.root, chk.plan.name)
        meta = reg.start(
            plan=chk.plan,
            plan_hash=chk.plan_hash,
            plan_path=str(plan),
            start_date=today_ist,
            machine=machine,
        )
        _journal_campaign_event(
            rt,
            "campaign.start",
            {
                "campaign": chk.plan.name,
                "plan_hash": chk.plan_hash,
                "start_date": meta["start_date"],
                "machine": meta["machine"],
            },
        )
        if state.json:
            typer.echo(
                json.dumps({"ok": True, "campaign": meta, "warnings": list(chk.warnings)}, indent=2)
            )
            return
        typer.echo(f"Campaign started: {chk.plan.name} (start_date={meta['start_date']})")
        typer.echo(f"Plan hash: {chk.plan_hash} | Machine: {meta['machine']}")
        for w in chk.warnings:
            typer.echo(f"WARNING: {w}")


@campaign_app.command("status")
@handle_cli_errors
def campaign_status_cmd(
    ctx: typer.Context,
    name: Annotated[str | None, typer.Argument(help="Optional campaign name")] = None,
) -> None:
    """Show campaign day number, counted/missed days, rebalances, and pause state."""
    from dataclasses import asdict

    from algodesk.results.campaign_registry import CampaignRegistry, list_campaigns

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        names = [name] if name is not None else list_campaigns(rt.root)
        if not names:
            if state.json:
                typer.echo(json.dumps({"campaigns": []}, indent=2))
            else:
                typer.echo("No campaigns started.")
            return
        statuses = [CampaignRegistry(rt.root, n).status() for n in names]
        if state.json:
            typer.echo(json.dumps([asdict(s) for s in statuses], indent=2))
            return
        for s in statuses:
            if not s.started:
                typer.echo(f"Campaign '{s.name}': not started")
                continue
            typer.echo(
                f"Campaign '{s.name}': status={s.status} | day={s.day_number} "
                f"| counted={s.counted_days} | missed={s.missed_days} | paused={s.paused_days}"
            )
            typer.echo(
                f"  Rebalances: {s.rebalances_done} | Deferred: {s.deferred_days} "
                f"| Flagged: {s.flagged_days} | Next rebalance: {s.next_rebalance_date or 'n/a'}"
            )
            if s.pause_reason:
                typer.echo(f"  Pause reason: {s.pause_reason}")


@campaign_app.command("pause")
@handle_cli_errors
def campaign_pause_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Campaign name")],
    reason: Annotated[str, typer.Option("--reason", "-r", help="Reason for pausing campaign")],
) -> None:
    """Pause a campaign and journal the pause event."""
    from algodesk.results.campaign_registry import CampaignRegistry

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        reg = CampaignRegistry(rt.root, name)
        meta = reg.pause(reason)
        _journal_campaign_event(
            rt, "campaign.pause", {"campaign": name, "status": meta["status"], "reason": reason}
        )
        if state.json:
            typer.echo(json.dumps(meta, indent=2))
            return
        typer.echo(f"Campaign '{name}' paused: {reason.strip()}")


@campaign_app.command("resume")
@handle_cli_errors
def campaign_resume_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Campaign name")],
    note: Annotated[str, typer.Option("--note", "-n", help="Resolution note to resume campaign")],
) -> None:
    """Resume a paused or review_required campaign and journal the resolution note."""
    from algodesk.results.campaign_registry import CampaignRegistry

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        reg = CampaignRegistry(rt.root, name)
        meta = reg.resume(note)
        _journal_campaign_event(
            rt, "campaign.resume", {"campaign": name, "status": meta["status"], "note": note}
        )
        if state.json:
            typer.echo(json.dumps(meta, indent=2))
            return
        typer.echo(f"Campaign '{name}' resumed: {note.strip()}")


def _load_report_trade_rows(results_dir: Path, run_id: str | None) -> list[dict[str, object]]:
    import csv

    if not run_id:
        return []
    t_path = results_dir / run_id / "trades.csv"
    if not t_path.is_file():
        return []
    rows: list[dict[str, object]] = []
    with open(t_path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            ts_str = str(r.get("ts_ist") or r.get("ts") or "")[:10]
            px_raw = r.get("price") or r.get("fill_price") or 0
            rows.append(
                {
                    "session_date": ts_str,
                    "instrument": r.get("instrument", ""),
                    "side": r.get("side", ""),
                    "price": float(px_raw or 0.0),
                    "net_pnl": float(r["net_pnl"]) if r.get("net_pnl") not in (None, "") else None,
                    "is_exit": str(r.get("is_exit", "")).lower() in ("true", "1", "yes"),
                }
            )
    return rows


def _run_cache_only_backtest_for_campaign(
    runtime: object,
    plan_name: str,
    plan_backtest_run: str | None,
    *,
    start_date: str,
    end_date: str,
    allocated_capital: float | None = None,
    backtest_run_name: str | None = None,
) -> Path:
    """Run the plan's backtest template cache-only over the campaign window."""
    from algodesk.config.snapshot import build_effective
    from algodesk.engine.backtest import BacktestRunner
    from algodesk.ops.runtime import Runtime

    assert isinstance(runtime, Runtime)
    bt_name = backtest_run_name or plan_backtest_run
    if not bt_name:
        raise ConfigError(
            what=f"Campaign plan '{plan_name}' has no backtest_run template configured",
            where="campaign.report",
            fix=(
                "Set backtest_run = '<name>' in config/campaigns/<plan>.toml or pass --backtest-run"
            ),
        )
    eff = build_effective(runtime.root, run_name=bt_name, profile=runtime.effective.profile)
    if eff.run is None or eff.run.backtest is None:
        raise ConfigError(
            what=f"Backtest template '{bt_name}' not found or missing [backtest] section",
            where=f"config/runs/{bt_name}.toml",
            fix="Provide a valid backtest run config.",
        )
    updates: dict[str, object] = {
        "backtest": eff.run.backtest.model_copy(update={"start": start_date, "end": end_date})
    }
    if allocated_capital is not None:
        updates["allocated_capital"] = allocated_capital
    override_cfg = eff.run.model_copy(update=updates)
    runner = BacktestRunner(runtime=runtime, run_config=override_cfg, run_name=bt_name, quiet=True)
    return runner.run()


def _replay_campaign_session(
    rt: object,
    run_id: str | None,
    *,
    day_record: dict[str, object] | None = None,
) -> dict[str, object]:
    """Replay one recorded campaign session in-process and compare with its paper run."""
    import asyncio

    from algodesk.engine.replay_config import load_recorded_session_config
    from algodesk.engine.runner import SessionRunner
    from algodesk.ops.runtime import Runtime
    from algodesk.results.compare import compare_runs

    assert isinstance(rt, Runtime)
    date_val = day_record.get("date") if day_record else None
    if not run_id:
        return {
            "date": date_val,
            "run_id": None,
            "checked": False,
            "equal": None,
            "difference": "missing run_id",
        }
    sess_dir = rt.paths.results / run_id
    if not sess_dir.is_dir():
        return {
            "date": date_val,
            "run_id": run_id,
            "checked": False,
            "equal": None,
            "difference": f"session folder not found: {run_id}",
        }
    day_num = int(str(day_record.get("day_number") or 0)) if day_record else 0
    if day_num > 1 and not (sess_dir / "state_in.json").is_file():
        return {
            "date": date_val,
            "run_id": run_id,
            "checked": False,
            "equal": None,
            "difference": "missing state_in.json",
        }
    man_path = sess_dir / "manifest.json"
    if man_path.is_file():
        try:
            man = json.loads(man_path.read_text(encoding="utf-8"))
            datasets = man.get("datasets") or []
            if isinstance(datasets, list) and datasets:
                any_exists = any(
                    (Path(str(ds)) if Path(str(ds)).is_absolute() else rt.root / str(ds)).is_file()
                    for ds in datasets
                )
                if not any_exists:
                    return {
                        "date": date_val,
                        "run_id": run_id,
                        "checked": False,
                        "equal": None,
                        "difference": "missing recorded ticks",
                    }
        except Exception:
            pass
    try:
        run_config, _warnings = load_recorded_session_config(sess_dir, rt)
        runner = SessionRunner(
            rt,
            run_config=run_config,
            mode="replay",
            replay_session=run_id,
            quiet=True,
        )
        replay_dir = asyncio.run(runner.run())
        is_equal, diff = compare_runs(rt.root, run_id, replay_dir.name)
        first_diff = None
        if not is_equal:
            first_diff = diff.splitlines()[0] if diff else "mismatch"
        return {
            "date": date_val,
            "run_id": run_id,
            "replay_run_id": replay_dir.name,
            "checked": True,
            "equal": bool(is_equal),
            "difference": first_diff,
        }
    except Exception as exc:
        return {
            "date": date_val,
            "run_id": run_id,
            "checked": False,
            "equal": None,
            "difference": str(exc),
        }


@campaign_app.command("report")
@handle_cli_errors
def campaign_report_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Campaign name")],
    week: Annotated[str | None, typer.Option("--week", help="ISO week filter YYYY-Www")] = None,
    final: Annotated[bool, typer.Option("--final", help="Generate final promotion report")] = False,
    replay: Annotated[
        bool, typer.Option("--replay", help="Replay each campaign session on this machine")
    ] = False,
    backtest_run: Annotated[
        str | None, typer.Option("--backtest-run", help="Override backtest template run name")
    ] = None,
) -> None:
    """Generate weekly or final campaign report with drift and promotion criteria."""
    from algodesk.results.campaign_plan import load_campaign_plan
    from algodesk.results.campaign_registry import CampaignRegistry
    from algodesk.results.campaign_report import (
        _filter_days_by_week,
        compute_campaign_drift,
        generate_campaign_report,
    )

    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        reg = CampaignRegistry(rt.root, name)
        meta = reg.load()
        plan_ref = Path(str(meta.get("plan_path") or f"config/campaigns/{name}.toml"))
        plan_path = plan_ref if plan_ref.is_absolute() else rt.root / plan_ref
        plan_obj, plan_hash = load_campaign_plan(plan_path)
        reg.verify_plan_hash(plan_hash)

        days = reg.list_day_records()
        window_days = _filter_days_by_week(days, week)
        period = "final" if final else (week or "all")
        paper_trades: list[dict[str, object]] = []
        replay_results: list[dict[str, object]] = []
        try:
            progress_every = max(1, int(rt.params.get("cli.progress_every") or 25))
        except Exception:
            progress_every = 25
        total_w = len(window_days)
        for idx, d in enumerate(window_days, 1):
            rid = d.get("run_id")
            if rid:
                paper_trades.extend(_load_report_trade_rows(rt.paths.results, str(rid)))
            if replay:
                if idx == 1 or idx % progress_every == 0 or idx == total_w:
                    typer.echo(
                        f"Replaying session {idx}/{total_w}: {rid or d.get('date')}",
                        err=True,
                    )
                replay_results.append(
                    _replay_campaign_session(rt, str(rid) if rid else None, day_record=d)
                )

        drift = None
        bt_name = backtest_run or plan_obj.backtest_run
        if bt_name and days:
            dates = sorted(str(d.get("date", ""))[:10] for d in days if d.get("date"))
            try:
                bt_dir = _run_cache_only_backtest_for_campaign(
                    rt,
                    plan_obj.name,
                    plan_obj.backtest_run,
                    start_date=dates[0],
                    end_date=dates[-1],
                    backtest_run_name=bt_name,
                )
                bt_trades = _load_report_trade_rows(rt.paths.results, bt_dir.name)
                drift = compute_campaign_drift(
                    paper_trades,
                    paper_trades,
                    bt_trades,
                    bt_trades,
                    day_records=days,
                    start_date=str(meta.get("start_date") or ""),
                )
            except Exception as exc:
                typer.echo(f"WARNING: drift backtest skipped ({exc})")

        out_dir = generate_campaign_report(
            results_dir=rt.paths.results,
            plan=plan_obj,
            plan_hash=plan_hash,
            day_records=days,
            period=period,
            is_final=final,
            week=week,
            replay_results=replay_results,
            drift=drift,
            trades_count=len(paper_trades),
        )
        if state.json:
            typer.echo(json.dumps({"ok": True, "report_dir": str(out_dir)}, indent=2))
            return
        typer.echo(f"Campaign report written: {out_dir}")
