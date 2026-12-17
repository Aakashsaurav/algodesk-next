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
