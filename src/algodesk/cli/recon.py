"""CLI commands for live reconciliation inspection, acknowledgement, and flatten (M6-3)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import typer

from algodesk.api import Mode, PluginKind, Quote
from algodesk.api.protocols import SystemClock
from algodesk.cli.common import _open_rt, handle_cli_errors
from algodesk.config.loader import load_run
from algodesk.engine.bus import EventBus
from algodesk.engine.flatten import build_flatten_plan, execute_flatten
from algodesk.fees.engine import FeeEngine
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.oms.manager import OrderManager
from algodesk.oms.reconciler import ReconState
from algodesk.ops.context import build_context
from algodesk.ops.paths import find_project_root
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import RiskState
from algodesk.risk.view import RiskViewContext

recon_app = typer.Typer(help="Inspect live broker reconciliation and acknowledge foreign orders.")


def _has_reconcilable_venue(root: Path) -> bool:
    """Check read-only if the configured run venue declares capability reconcilable."""
    for candidate in (root / "config" / "run.toml", root / "configs" / "live.toml"):
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8")
                if 'plugin = "zerodha"' in text or "plugin = 'zerodha'" in text:
                    return True
            except Exception:
                pass
    return False


@recon_app.command("status")
@handle_cli_errors
def recon_status(
    ctx: typer.Context,
    json_flag: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Show current broker reconciliation status and daily acknowledgements (read-only)."""
    root = getattr(ctx.obj, "root", None) or find_project_root()
    recon_file = Path(root) / "data" / "state" / "recon_state.json"
    risk_file = Path(root) / "data" / "state" / "risk_state.json"
    use_json = json_flag or bool(getattr(ctx.obj, "json", False))

    if not recon_file.exists() and not _has_reconcilable_venue(Path(root)):
        info: dict[str, Any] = {
            "applicable": False,
            "reason": "no reconcilable venue configured",
        }
        if use_json:
            typer.echo(json.dumps(info, indent=2))
        else:
            typer.echo("Reconciliation: not applicable (no reconcilable venue in paper/config).")
        return

    r_state = ReconState(recon_file)
    status = r_state.status()
    rs = RiskState(state_file=risk_file)
    recon_blocks = [
        b for b in rs.status().get("blocks", []) if str(b.get("rule", "")).startswith("recon.")
    ]
    status["applicable"] = True
    status["active_blocks"] = recon_blocks

    if use_json:
        typer.echo(json.dumps(status, indent=2))
        return

    lr = status.get("last_result")
    if lr is None:
        typer.echo("Reconciliation: no runs recorded today.")
    else:
        state_lbl = "OK" if lr.get("ok") else "MISMATCH/FAIL"
        scope_lbl = lr.get("scope", "universe")
        fo_orders = lr.get("foreign_other_orders_count", 0)
        fo_pos = lr.get("foreign_other_positions_count", 0)
        typer.echo(
            f"Reconciliation: {state_lbl} at {lr.get('ts')} "
            f"(scope={scope_lbl}, orders={lr.get('broker_orders_count')}, "
            f"pos={lr.get('broker_positions_count')}, "
            f"ignored_other_orders={fo_orders}, ignored_other_pos={fo_pos}, "
            f"failures={status.get('consecutive_failures', 0)})"
        )
    if status.get("baseline_set"):
        b_map = status.get("baseline") or {}
        b_items = ", ".join(f"{k}={v}" for k, v in b_map.items()) if b_map else "none (flat)"
        typer.echo(f"Baseline today: {b_items}")
    if recon_blocks:
        typer.echo(f"Active recon blocks ({len(recon_blocks)}):")
        for b in recon_blocks:
            typer.echo(f"  - [{b['action']}] {b['rule']}: {b['reason']}")
    acks = status.get("acked_orders") or {}
    if acks:
        typer.echo(f"Acknowledged foreign orders today ({len(acks)}):")
        for oid, meta in acks.items():
            typer.echo(f"  - {oid}: {meta.get('reason', '')} (by {meta.get('by', '')})")


def _journal_settings(rt: Any) -> JournalSettings:
    def _p(key: str, default: int) -> int:
        if rt.params is None:
            return default
        try:
            v = rt.params.get(key)
            return int(getattr(v, "value", v)) if v is not None else default
        except Exception:
            return default

    return JournalSettings(
        flush_interval_ms=_p("journal.flush_interval_ms", 100),
        max_buffer_events=_p("journal.max_buffer_events", 1000),
        backpressure_timeout_ms=_p("journal.backpressure_timeout_ms", 5000),
    )


@recon_app.command("ack")
@handle_cli_errors
def recon_ack(
    ctx: typer.Context,
    order_id: str = typer.Argument(..., help="Broker order_id of the foreign order"),
    reason: str = typer.Option(..., "--reason", "-r", help="Mandatory reason for acknowledgement"),
) -> None:
    """Acknowledge a foreign broker order for today and clear its unknown_at_broker block."""
    root = getattr(ctx.obj, "root", None) or find_project_root()
    recon_file = Path(root) / "data" / "state" / "recon_state.json"
    risk_file = Path(root) / "data" / "state" / "risk_state.json"

    r_state = ReconState(recon_file)
    r_state.ack_order(order_id, reason=reason, by="cli")

    rs = RiskState(state_file=risk_file)
    cleared = rs.clear(
        rule="recon.unknown_at_broker", reason=f"acked {order_id}: {reason}", by="cli"
    )

    with _open_rt(ctx, ensure=True) as rt:
        j = Journal(rt.state.journal_db, settings=_journal_settings(rt))
        try:
            j.start_run("cli", "0.1.0", "cli", "cli")
            j.append("recon.ack", {"order_id": order_id, "reason": reason, "by": "cli"})
            j.end_run("ok")
        finally:
            j.close()

    typer.echo(
        f"Acknowledged foreign order {order_id} for today (reason: {reason}; "
        f"cleared_blocks={cleared})."
    )


@handle_cli_errors
def flatten_cmd(
    ctx: typer.Context,
    strategy: str | None = typer.Option(None, "--strategy", "-s", help="Filter by strategy"),
    instrument: str | None = typer.Option(None, "--instrument", "-i", help="Filter by instrument"),
    reason: str = typer.Option(..., "--reason", "-r", help="Mandatory reason for flattening"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation phrase prompt"),
    run_name: str | None = typer.Option(None, "--run", help="Run config name"),
) -> None:
    """Cancel open orders and place reducing-only MARKET orders for open positions (INV-12)."""
    with _open_rt(ctx, ensure=True) as rt:
        run_cfg = (
            load_run(rt.root, run_name)
            if run_name
            else (rt.effective.run or load_run(rt.root, "demo_paper"))
        )
        clock = SystemClock()
        mode_raw = getattr(rt.effective, "mode", None) or getattr(run_cfg, "default_mode", "paper")
        mode = mode_raw if isinstance(mode_raw, Mode) else Mode(str(mode_raw))
        j = Journal(rt.state.journal_db, settings=_journal_settings(rt))
        try:
            j.start_run("cli", "0.1.0", "cli", "cli")
            p_ctx = build_context(
                mode=mode,
                run_id="cli_flatten",
                params=rt.params,
                journal=j,
                secrets=getattr(rt, "secrets", None),
                scrubber=getattr(rt, "scrubber", None),
            )
            v_name = run_cfg.execution_venue.plugin
            venue: Any = rt.plugins.create(PluginKind.VENUE, v_name, config={}, ctx=p_ctx)
            positions = venue.positions()
            plan = build_flatten_plan(positions, instrument=instrument, strategy=strategy)
            if not plan:
                typer.echo("No open positions to flatten.")
                j.end_run("ok")
                return

            typer.echo(f"Flatten plan ({len(plan)} position(s)):")
            for item in plan:
                typer.echo(
                    f"  - {item.instrument}  {item.side.value} {item.qty}  [{item.product.value}]"
                )

            expected = f"FLATTEN {len(plan)} positions"
            if not yes:
                typed = typer.prompt(f"Type '{expected}' to confirm")
                if typed.strip() != expected:
                    typer.echo("Aborted: confirmation phrase did not match.")
                    j.end_run("aborted")
                    raise typer.Exit(code=1)

            ks = KillSwitch(state_file=rt.root / "data" / "state" / "killswitch.json")
            rs = RiskState(state_file=rt.root / "data" / "state" / "risk_state.json")
            risk_engine = RiskEngine(killswitch=ks, journal=j, risk_state=rs)
            fee_plugin: Any = rt.plugins.create(PluginKind.FEES, run_cfg.fees.schedule, ctx=p_ctx)
            fee_sch = fee_plugin.schedule()
            params_obj: Any = rt.params if rt.params is not None else {}
            oms = OrderManager(
                bus=EventBus(),
                journal=j,
                clock=clock,
                venue=venue,
                fee_engine=FeeEngine(),
                schedule=fee_sch,
                params=params_obj,
                run_id="cli_flatten",
            )

            def _rv(_strat: str = "") -> RiskViewContext:
                now_ts = clock.now()
                quotes = {
                    p.instrument: Quote(
                        instrument=p.instrument,
                        exch_ts=now_ts,
                        recv_ts=now_ts,
                        bids=(),
                        asks=(),
                        ltp=float(p.avg_price) if p.avg_price > 0 else 1.0,
                        volume=0,
                    )
                    for p in positions
                }
                prof = getattr(getattr(run_cfg, "risk", None), "profile", None) or getattr(
                    run_cfg, "risk_profile", "conservative"
                )
                return RiskViewContext(
                    clock=clock,
                    positions={f"{p.instrument}:{p.product.value}": p for p in positions},
                    open_orders=list(oms.orders.values()),
                    latest_quotes=quotes,
                    params=params_obj,
                    profile=str(prof),
                )

            outcome = asyncio.run(
                execute_flatten(
                    positions=positions,
                    oms=oms,
                    risk_engine=risk_engine,
                    risk_view_builder=_rv,
                    journal=j,
                    venue=venue,
                    who="cli",
                    reason=reason,
                    instrument=instrument,
                    strategy=strategy,
                )
            )
            typer.echo(
                f"Flatten complete: cancelled={len(outcome.cancelled_refs)}, "
                f"submitted={len(outcome.submitted_refs)}, rejected={len(outcome.rejected)}"
            )
            for inst_s, rej_msg in outcome.rejected:
                typer.echo(f"  rejected {inst_s}: {rej_msg}")
            j.end_run("ok")
        finally:
            j.close()
