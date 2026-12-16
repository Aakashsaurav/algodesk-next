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
