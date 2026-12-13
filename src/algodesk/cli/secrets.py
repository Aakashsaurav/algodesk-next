"""Secret management and scanning CLI commands."""

from __future__ import annotations

import getpass
import sys
from typing import Any

import typer

from algodesk.api.kinds import Mode
from algodesk.cli.common import _get_cli_state, _open_rt, handle_cli_errors
from algodesk.ops.context import build_context

secrets_app = typer.Typer(help="Scan codebase for exposed secrets and tokens.")


@secrets_app.command("scan")
@handle_cli_errors
def secrets_scan_cmd(
    ctx: typer.Context,
    json_opt: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
) -> None:
    """Scan codebase for exposed secrets, tokens, and cloud keys."""
    from algodesk.devtools.secretscan import (
        format_secretscan_json,
        format_secretscan_text,
        run_secretscan,
    )

    state = _get_cli_state(ctx)
    is_json = json_opt or state.json
    with _open_rt(ctx, ensure=False) as rt:
        rep = run_secretscan(rt.root)

    if is_json:
        typer.echo(format_secretscan_json(rep))
    else:
        typer.echo(format_secretscan_text(rep))

    if rep.exit_code != 0:
        raise typer.Exit(code=rep.exit_code)


def _order_capable_names(rt: Any) -> set[str]:
    default = {
        "zerodha_api_key",
        "zerodha_api_secret",
        "zerodha_access_token",
        "zerodha_access_token_expires",
    }
    params = getattr(rt, "params", None)
    if params is not None:
        try:
            raw = params.get("secrets.order_capable_names")
            if raw is not None and str(raw).strip():
                return {n.strip() for n in str(raw).split(",") if n.strip()}
        except Exception:
            pass
    return default


def _resolve_secrets_provider(
    rt: Any,
    provider_name: str | None = None,
    run: str | None = None,
    *,
    store: str = "main",
    allow_live_secrets: bool = False,
    operator_tool: str | None = None,
    journal: Any = None,
) -> Any:
    if store not in ("main", "live"):
        raise typer.BadParameter("Store must be 'main' or 'live'")
    p_name = provider_name
    if not p_name and run:
        from algodesk.config.snapshot import build_effective

        eff_run = build_effective(
            rt.root,
            run_name=run,
            profile=getattr(getattr(rt, "effective", None), "profile", None),
        )
        if eff_run.run is not None and getattr(eff_run.run, "secrets", None) is not None:
            p_name = eff_run.run.secrets.plugin

    if not p_name:
        if rt.effective.run is not None and getattr(rt.effective.run, "secrets", None) is not None:
            p_name = rt.effective.run.secrets.plugin
        elif getattr(rt.effective, "profile_secrets_plugin", None):
            p_name = str(rt.effective.profile_secrets_plugin)
        elif store == "live":
            p_name = "file"
        elif sys.platform == "darwin":
            p_name = "keychain"
        else:
            p_name = "env"

    cfg: dict[str, Any] = {}
    if p_name == "file":
        cfg = {
            "store": store,
            "allow_live_secrets": allow_live_secrets or store == "live",
            "operator_tool": operator_tool,
        }
    elif store == "live":
        from algodesk.api.errors import ConfigError

        raise ConfigError(
            what=(
                f"--store live is only supported with the 'file' secrets provider (got '{p_name}')"
            ),
            where="cli.secrets",
            fix="Use '--provider file' or set ALGODESK_PROFILE=runner",
        )

    p_ctx = build_context(
        Mode.RESEARCH,
        run_id="secrets_cli",
        params=getattr(rt, "params", None),
        journal=journal,
    )
    return rt.plugins.create("secrets", p_name, config=cfg, ctx=p_ctx)


@secrets_app.command("set")
@handle_cli_errors
def secrets_set_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Secret name"),
    use_stdin: bool = typer.Option(False, "--stdin", help="Read secret value from stdin"),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    provider: str | None = typer.Option(None, "--provider", help="Secrets provider name"),
    store: str = typer.Option("main", "--store", help="Target store: 'main' or 'live'"),
) -> None:
    """Store a secret securely in the configured secrets provider."""
    if store not in ("main", "live"):
        raise typer.BadParameter("Store must be 'main' or 'live'")

    with _open_rt(ctx, ensure=False) as rt:
        if store != "live" and name in _order_capable_names(rt):
            from algodesk.api.errors import SafetyViolation

            raise SafetyViolation(
                what=f"Order-capable secret '{name}' cannot be stored in the main store",
                where="cli.secrets.set",
                fix=f"Run: algodesk secrets set --store live {name}",
            )

        if use_stdin:
            val = sys.stdin.read().strip()
        else:
            val = getpass.getpass(f"Enter secret value for '{name}': ").strip()

        if not val:
            raise typer.BadParameter("Secret value cannot be empty")

        prov = _resolve_secrets_provider(rt, provider_name=provider, run=run, store=store)
        prov.set(name, val)
    typer.echo(f"Secret '{name}' stored successfully.")


@secrets_app.command("list")
@handle_cli_errors
def secrets_list_cmd(
    ctx: typer.Context,
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    provider: str | None = typer.Option(None, "--provider", help="Secrets provider name"),
    store: str = typer.Option("main", "--store", help="Target store: 'main' or 'live'"),
) -> None:
    """List stored secret names (names only, values never displayed)."""
    with _open_rt(ctx, ensure=False) as rt:
        prov = _resolve_secrets_provider(rt, provider_name=provider, run=run, store=store)
        names = prov.names()
    for n in sorted(names):
        typer.echo(n)


@secrets_app.command("delete")
@handle_cli_errors
def secrets_delete_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Secret name to delete"),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    provider: str | None = typer.Option(None, "--provider", help="Secrets provider name"),
    store: str = typer.Option("main", "--store", help="Target store: 'main' or 'live'"),
) -> None:
    """Delete a secret from the configured secrets provider."""
    with _open_rt(ctx, ensure=False) as rt:
        prov = _resolve_secrets_provider(rt, provider_name=provider, run=run, store=store)
        prov.delete(name)
    typer.echo(f"Secret '{name}' deleted.")
