"""CLI commands for Zerodha read-only diagnostics (`algodesk zerodha probe`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import click
import typer

from algodesk.api import Mode, PluginKind
from algodesk.api.errors import AlgoDeskError, ConfigError
from algodesk.cli.common import _open_rt, handle_cli_errors
from algodesk.cli.login_feed import build_zerodha_auth_flow, build_zerodha_probe_client
from algodesk.cli.secrets import _resolve_secrets_provider
from algodesk.oms.reconciler import Reconciler
from algodesk.ops.context import build_context

zerodha_app = typer.Typer(help="Zerodha Kite Connect read-only diagnostics.")


def _is_auth_rejected_error(exc: Exception) -> bool:
    """Return True if an exception represents an HTTP 403 / TokenException auth rejection."""
    status = getattr(exc, "status_code", None)
    if status == 403:
        return True
    err_type = str(getattr(exc, "error_type", "") or "")
    if "TokenException" in err_type or "PermissionException" in err_type:
        return True
    text = f"{getattr(exc, 'what', '')} {exc}"
    return "403" in text or "TokenException" in text


def _obtain_probe_session(
    auth_flow: Any, parse_manual: Any, *, manual: bool, quiet: bool = False
) -> Any:
    """Acquire a read-only Zerodha session via stored token, loopback login, or manual fallback."""
    storage_mode = auth_flow.token_storage_mode()
    if storage_mode == "day":
        valid_local, existing = auth_flow.is_stored_session_valid_locally()
        if valid_local and existing is not None:
            return existing

    if manual:
        req = auth_flow.begin()
        typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
        typer.echo(f"\n  {req.url}\n")
        raw_tok = typer.prompt("Paste redirected URL or bare request_token")
        req_token = parse_manual(raw_tok, expected_state=req.state)
        return auth_flow.complete(req_token, store=False)

    if not quiet:
        typer.echo("Opening browser for ephemeral Zerodha Kite login...")
    try:
        return auth_flow.begin_auto(store=False)
    except Exception as exc:
        if not quiet:
            typer.echo(f"Automated flow failed ({exc}). Falling back to manual flow...")
        req = auth_flow.begin()
        typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
        typer.echo(f"\n  {req.url}\n")
        raw_tok = typer.prompt("Paste redirected URL or bare request_token")
        req_token = parse_manual(raw_tok, expected_state=req.state)
        return auth_flow.complete(req_token, store=False)


@zerodha_app.command("probe")
@handle_cli_errors
def zerodha_probe_cmd(
    ctx: typer.Context,
    manual: bool = typer.Option(False, "--manual", help="Force manual browser login URL flow"),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    json_out: bool = typer.Option(False, "--json", help="Output sanitized report as JSON"),
) -> None:
    """Run a read-only probe of the Zerodha account and write sanitized payload shapes."""
    try:
        is_json = json_out or bool(getattr(ctx.obj, "json", False))
        with _open_rt(ctx, ensure=False) as rt:
            sec_prov = _resolve_secrets_provider(rt, run=run, operator_tool="zerodha probe")
            p_ctx = build_context(
                Mode.RESEARCH, run_id="zerodha_probe", params=rt.params, secrets=sec_prov
            )
            auth_flow, parse_manual = build_zerodha_auth_flow(rt, p_ctx)
            session = _obtain_probe_session(auth_flow, parse_manual, manual=manual, quiet=is_json)

            translator = rt.plugins.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=p_ctx)
            transport, probe_fn = build_zerodha_probe_client(
                rt, p_ctx, auth_flow, session, translator
            )

            try:
                report, recon_inputs = probe_fn(transport, translator)
            except AlgoDeskError as exc:
                if _is_auth_rejected_error(exc):
                    raise ConfigError(
                        what="Zerodha access token was rejected (HTTP 403) during probe",
                        where="cli.zerodha_probe",
                        fix=(
                            "Run 'algodesk login zerodha --force' to refresh your session, "
                            "then re-run 'algodesk zerodha probe'"
                        ),
                    ) from exc
                raise

            recon_res = Reconciler().reconcile(
                local_orders={},
                local_positions={},
                local_reserved_funds=Decimal("0"),
                broker_orders=recon_inputs["broker_orders"],
                broker_positions=recon_inputs["broker_positions"],
                broker_funds=recon_inputs["broker_funds"],
            )
            report["reconciler"] = {
                "ok": recon_res.ok,
                "mismatches_count": len(recon_res.mismatches),
                "warnings_count": len(recon_res.warnings),
            }

            rt.paths.results.mkdir(parents=True, exist_ok=True)
            ts_slug = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            out_path = rt.paths.results / f"probe_{ts_slug}.json"
            out_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

            if json_out or bool(getattr(ctx.obj, "json", False)):
                typer.echo(json.dumps({"report_path": str(out_path), **report}, indent=2))
                return

            counts = report["counts"]
            dump = report["instruments_dump"]
            typer.echo(
                f"Zerodha probe complete: orders={counts['orders']}, trades={counts['trades']}, "
                f"positions={counts['positions']}, holdings={counts['holdings']}"
            )
            typer.echo(
                f"Instruments dump: reachable={dump.get('reachable')} "
                f"(status={dump.get('status_code')})"
            )
            typer.echo(
                f"Reconciler (empty local books): ok={recon_res.ok}, "
                f"mismatches={len(recon_res.mismatches)}, warnings={len(recon_res.warnings)}"
            )
            if report["parse_problems"]:
                typer.echo(f"Parse problems ({len(report['parse_problems'])}):")
                for prob in report["parse_problems"]:
                    typer.echo(f"  - {prob}")
            else:
                typer.echo("Parse problems: 0")
            typer.echo(f"Sanitized shape report written to: {out_path}")
    except (typer.Exit, typer.Abort, click.exceptions.ClickException, AlgoDeskError):
        raise
    except Exception as exc:
        raise AlgoDeskError(
            what=f"{type(exc).__name__}: {exc}",
            where="cli.zerodha_probe",
            fix="Check Zerodha credentials and configuration, or re-run with --debug",
        ) from exc
