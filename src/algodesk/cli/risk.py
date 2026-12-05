"""CLI commands for managing killswitch and risk controls."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from algodesk.cli.common import handle_cli_errors
from algodesk.ops.paths import find_project_root
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import RiskState

killswitch_app = typer.Typer(help="Inspect and manage emergency trading kill-switch.")
risk_app = typer.Typer(help="Inspect persisted risk state and active blocks.")


def _get_killswitch(ctx: typer.Context) -> KillSwitch:
    root = getattr(ctx.obj, "root", None) or find_project_root()
    state_file = Path(root) / "data" / "state" / "killswitch.json"
    return KillSwitch(state_file=state_file)


@killswitch_app.command("on")
@handle_cli_errors
def killswitch_on(
    ctx: typer.Context,
    reason: str = typer.Option(..., "--reason", "-r", help="Mandatory reason for tripping"),
) -> None:
    """Trip the kill-switch to block all order submissions."""
    ks = _get_killswitch(ctx)
    ks.trip(reason=reason, by="cli")
    typer.echo(f"Kill-switch ACTIVATED: {reason}")


@killswitch_app.command("off")
@handle_cli_errors
def killswitch_off(
    ctx: typer.Context,
    reason: str = typer.Option(..., "--reason", "-r", help="Mandatory reason for clearing"),
) -> None:
    """Clear the kill-switch to permit order submissions."""
    ks = _get_killswitch(ctx)
    ks.clear(reason=reason, by="cli")
    typer.echo(f"Kill-switch CLEARED: {reason}")


@killswitch_app.command("status")
@handle_cli_errors
def killswitch_status(ctx: typer.Context) -> None:
    """Show current kill-switch status."""
    ks = _get_killswitch(ctx)
    info = ks.status()
    json_opt = getattr(ctx.obj, "json", False)

    if json_opt:
        typer.echo(json.dumps(info, indent=2))
        return

    if info.get("active"):
        reason = info.get("reason")
        by = info.get("by")
        ts = info.get("ts")
        typer.echo(f"Kill-switch: ACTIVE (reason: {reason}, by: {by}, at: {ts})")
    else:
        reason = info.get("reason")
        ts = info.get("ts")
        typer.echo(f"Kill-switch: CLEARED (last reason: {reason}, at: {ts})")


@risk_app.command("status")
@handle_cli_errors
def risk_status(
    ctx: typer.Context,
    json_flag: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Show current persisted risk state (read-only)."""
    root = getattr(ctx.obj, "root", None) or find_project_root()
    state_file = Path(root) / "data" / "state" / "risk_state.json"
    rs = RiskState(state_file=state_file)
    info = rs.status()
    use_json = json_flag or bool(getattr(ctx.obj, "json", False))
    if use_json:
        typer.echo(json.dumps(info, indent=2))
        return

    if info["corrupt"]:
        typer.echo(f"Risk state: CORRUPT ({info['error']})")
        return
    blocks = info["blocks"]
    if not blocks:
        typer.echo("Risk state: CLEAR (no active blocks)")
        return
    typer.echo(f"Risk state: {len(blocks)} active block(s) (effective: {info['effective_action']})")
    for b in blocks:
        target = f" target={b['target']}" if b.get("target") else ""
        exp = f", expires={b['expires_at']}" if b.get("expires_at") else ""
        typer.echo(
            f"  - [{b['action']}] {b['rule']} (scope={b['scope']}{target}, "
            f"reset={b['reset_rule']}, session={b['session_date']}{exp}): {b['reason']}"
        )
