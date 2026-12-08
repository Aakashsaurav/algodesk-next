"""CLI commands for Zerodha read-only diagnostics (`algodesk zerodha probe`)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import typer

from algodesk.api import Mode, PluginKind, resolve_secret_ref
from algodesk.api.errors import ConfigError
from algodesk.cli.common import _open_rt, handle_cli_errors
from algodesk.cli.login_feed import _load_zerodha_auth_flow
from algodesk.cli.secrets import _resolve_secrets_provider
from algodesk.oms.reconciler import Reconciler
from algodesk.ops.context import build_context

zerodha_app = typer.Typer(help="Zerodha Kite Connect read-only diagnostics.")


def _load_zerodha_probe_helpers(rt: Any) -> tuple[Any, Any]:
    """Load KiteTransport and run_zerodha_probe without loading the order-capable plugin."""
    info = rt.plugins.info("venue", "zerodha")
    pkg_name = "_algodesk_zerodha_auth_pkg"
    if pkg_name not in sys.modules:
        pkg_spec = importlib.util.spec_from_file_location(
            pkg_name,
            str(info.directory / "__init__.py")
            if (info.directory / "__init__.py").is_file()
            else None,
            submodule_search_locations=[str(info.directory)],
        )
        if pkg_spec is None:
            raise ConfigError(
                what="Failed to locate Zerodha venue package",
                where="cli.zerodha_probe",
                fix="Ensure plugins/venues/zerodha exists",
            )
        pkg_mod = importlib.util.module_from_spec(pkg_spec)
        pkg_mod.__path__ = [str(info.directory)]
        sys.modules[pkg_name] = pkg_mod

    for sub in ("transport", "probe"):
        full_name = f"{pkg_name}.{sub}"
        if full_name not in sys.modules:
            sub_spec = importlib.util.spec_from_file_location(
                full_name, str(info.directory / f"{sub}.py")
            )
            if sub_spec is None or sub_spec.loader is None:
                raise ConfigError(
                    what=f"Failed to load Zerodha {sub} module",
                    where="cli.zerodha_probe",
                    fix=f"Ensure plugins/venues/zerodha/{sub}.py is valid",
                )
            sub_mod = importlib.util.module_from_spec(sub_spec)
            sys.modules[full_name] = sub_mod
            sub_spec.loader.exec_module(sub_mod)

    transport_cls = sys.modules[f"{pkg_name}.transport"].KiteTransport
    probe_fn = sys.modules[f"{pkg_name}.probe"].run_zerodha_probe
    return transport_cls, probe_fn


@zerodha_app.command("probe")
@handle_cli_errors
def zerodha_probe_cmd(
    ctx: typer.Context,
    manual: bool = typer.Option(False, "--manual", help="Force manual browser login URL flow"),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    json_out: bool = typer.Option(False, "--json", help="Output sanitized report as JSON"),
) -> None:
    """Run a read-only probe of the Zerodha account and write sanitized payload shapes."""
    with _open_rt(ctx, ensure=False) as rt:
        sec_prov = _resolve_secrets_provider(rt, run=run)
        p_ctx = build_context(
            Mode.RESEARCH, run_id="zerodha_probe", params=rt.params, secrets=sec_prov
        )
        auth_flow, parse_manual = _load_zerodha_auth_flow(rt, p_ctx)
        storage_mode = auth_flow.token_storage_mode()

        session = None
        if storage_mode == "day":
            valid_local, existing = auth_flow.is_stored_session_valid_locally()
            if valid_local and existing is not None:
                session = existing

        if session is None:
            if manual:
                req = auth_flow.begin()
                typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
                typer.echo(f"\n  {req.url}\n")
                raw_tok = typer.prompt("Paste redirected URL or bare request_token")
                req_token = parse_manual(raw_tok, expected_state=req.state)
                session = auth_flow.complete(req_token, store=False)
            else:
                typer.echo("Opening browser for ephemeral Zerodha Kite login...")
                try:
                    session = auth_flow.begin_auto(store=False)
                except Exception as exc:
                    typer.echo(f"Automated flow failed ({exc}). Falling back to manual flow...")
                    req = auth_flow.begin()
                    typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
                    typer.echo(f"\n  {req.url}\n")
                    raw_tok = typer.prompt("Paste redirected URL or bare request_token")
                    req_token = parse_manual(raw_tok, expected_state=req.state)
                    session = auth_flow.complete(req_token, store=False)

        translator = rt.plugins.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=p_ctx)
        transport_cls, probe_fn = _load_zerodha_probe_helpers(rt)
        api_key = resolve_secret_ref(auth_flow.config.api_key_ref, sec_prov)
        transport = transport_cls(
            base_url=auth_flow.config.base_url,
            api_key=api_key or "",
            access_token=session.token,
            translator=translator,
            ctx=p_ctx,
            state_dir=rt.paths.data / "state",
        )

        report, recon_inputs = probe_fn(transport, translator)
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
