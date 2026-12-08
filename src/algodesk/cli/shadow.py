"""CLI commands for inspecting shadow mode translation reports."""

from __future__ import annotations

import json
from typing import Any

import typer

from algodesk.cli.common import _open_rt, handle_cli_errors
from algodesk.cli.session import _resolve_target_dir
from algodesk.results.compare import _load_events_for_run
from algodesk.results.shadow import format_shadow_block, summarize_shadow_events

shadow_app = typer.Typer(help="Inspect shadow mode translation reports.")


def _param_int(params: Any, name: str, default: int) -> int:
    if params is None or not hasattr(params, "get"):
        return default
    try:
        val = params.get(name)
        if val is None:
            return default
        return int(val.value if hasattr(val, "value") else val)
    except Exception:
        return default


@shadow_app.command("report")
@handle_cli_errors
def shadow_report_cmd(
    ctx: typer.Context,
    run_id: str | None = typer.Argument(
        None, help="Run ID of the session (defaults to most recent run)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Print shadow translation summary for a paper run with [shadow] enabled."""
    with _open_rt(ctx, ensure=False) as rt:
        target_dir = _resolve_target_dir(rt.paths.results, run_id)
        events = _load_events_for_run(rt.paths.results.parent, target_dir.name, target_dir)
        int_min = _param_int(rt.params, "zerodha.orders_per_minute", 300)
        int_day = _param_int(rt.params, "zerodha.orders_per_day", 4000)
        summary = summarize_shadow_events(
            events,
            internal_per_min=int_min,
            internal_per_day=int_day,
        )

        if json_out or bool(getattr(ctx.obj, "json", False)):
            typer.echo(json.dumps({"run": target_dir.name, **summary}, indent=2))
            return

        typer.echo("=" * 60)
        typer.echo(f"Shadow Report: {target_dir.name}")
        typer.echo("=" * 60)
        if not summary["has_shadow"]:
            typer.echo("No shadow events recorded for this run.")
            return
        for line in format_shadow_block(summary):
            typer.echo(line)
        inv = summary.get("invalid_by_reason") or {}
        if inv:
            typer.echo("\nInvalid breakdown:")
            for reason, count in inv.items():
                typer.echo(f"  - {reason}: {count}")
        unmapped = summary.get("unmapped_instruments") or []
        if unmapped:
            typer.echo("\nInstruments without Zerodha mapping:")
            for sym in unmapped:
                typer.echo(f"  - {sym}")
