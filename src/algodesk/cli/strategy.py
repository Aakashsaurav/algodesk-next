"""Strategy lifecycle CLI commands (M8-1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer

from algodesk.api.errors import ConfigError, PluginError, SafetyViolation
from algodesk.api.kinds import Mode, PluginKind
from algodesk.cli.common import _get_cli_state, _open_rt, format_table, handle_cli_errors
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.ops.context import build_context
from algodesk.ops.runtime import Runtime
from algodesk.results.campaign_plan import validate_campaign_plan_file
from algodesk.results.lifecycle import (
    LifecycleState,
    LifecycleStore,
    evaluate_backtest_evidence,
    is_machinery_plugin,
)

strategy_app = typer.Typer(
    name="strategy",
    help="Manage strategy lifecycle states, evidence, and promotions.",
    no_args_is_help=True,
)


def _lifecycle_store(rt: Runtime) -> LifecycleStore:
    return LifecycleStore(rt.paths.data / "state" / "strategies.db")


def _known_strategies(rt: Runtime) -> dict[str, Any]:
    return {p.name: p for p in rt.plugins.list(PluginKind.STRATEGY)}


def _known_risk_profiles(rt: Runtime) -> set[str]:
    profiles: set[str] = set()
    try:
        _hash, params_map = rt.params.snapshot()
        for key in params_map:
            if isinstance(key, str) and key.startswith("risk."):
                parts = key.split(".")
                if len(parts) >= 3:
                    profiles.add(parts[1])
    except Exception:
        pass
    return profiles


def _journal_lifecycle(rt: Runtime, kind: str, payload: dict[str, Any]) -> None:
    def _p(key: str, default: int) -> int:
        if rt.params is None:
            return default
        try:
            v = rt.params.get(key)
            return int(getattr(v, "value", v)) if v is not None else default
        except Exception:
            return default

    settings = JournalSettings(
        flush_interval_ms=_p("journal.flush_interval_ms", 100),
        max_buffer_events=_p("journal.max_buffer_events", 1000),
        backpressure_timeout_ms=_p("journal.backpressure_timeout_ms", 5000),
    )
    j = Journal(rt.state.journal_db, settings=settings)
    try:
        j.start_run("cli", "0.1.0", "cli", "cli")
        j.append(kind, payload)
        j.end_run("ok")
    finally:
        j.close()


def _send_override_telegram(rt: Runtime, name: str, to_state: str, reason: str) -> None:
    """Best-effort Telegram notice on lifecycle override; never blocks, never raises."""
    try:
        from algodesk.api.protocols import Message

        notifiers = [p for p in rt.plugins.list(PluginKind.NOTIFIER) if p.name == "telegram"]
        if not notifiers:
            return
        ctx = build_context(Mode.RESEARCH, run_id="lifecycle_override", params=rt.params)
        notifier: Any = rt.plugins.create(PluginKind.NOTIFIER, "telegram", ctx=ctx)
        notifier.send(
            Message(
                title="Strategy Lifecycle Override",
                text=f"Strategy '{name}' promoted to '{to_state}' via OVERRIDE: {reason}",
                severity="WARNING",
            )
        )
    except Exception:
        pass


def _require_strategy_plugin(rt: Runtime, name: str) -> Any:
    strats = _known_strategies(rt)
    if name not in strats:
        known = ", ".join(sorted(strats)) or "none"
        raise PluginError(
            what=f"Unknown strategy plugin '{name}'",
            where="cli.strategy",
            fix=f"Use a discovered strategy plugin ({known})",
        )
    return strats[name]


@strategy_app.command("status")
@handle_cli_errors
def strategy_status_cmd(
    ctx: typer.Context,
    name: Annotated[str | None, typer.Argument(help="Optional strategy plugin name")] = None,
) -> None:
    """Show stored and effective lifecycle status for strategy plugins."""
    state = _get_cli_state(ctx)
    with _open_rt(ctx, ensure=True) as rt:
        strats = _known_strategies(rt)
        if name is not None and name not in strats:
            _require_strategy_plugin(rt, name)

        store = _lifecycle_store(rt)
        targets = [name] if name is not None else sorted(strats)
        rows_data: list[dict[str, Any]] = []
        for s_name in targets:
            p_info = strats[s_name]
            eff = store.effective_status(s_name, p_info.code_hash)
            machinery = is_machinery_plugin(s_name, rt.params)
            rows_data.append(
                {
                    "strategy": s_name,
                    "stored_state": eff.stored_state.value,
                    "effective_state": eff.effective_label,
                    "needs_repromotion": eff.needs_repromotion,
                    "machinery_only": machinery,
                    "current_hash": p_info.code_hash,
                    "stored_hash": eff.stored_hash,
                    "since": eff.since,
                    "note": eff.note,
                }
            )

        if state.json:
            typer.echo(json.dumps(rows_data, indent=2))
            return

        headers = ["Strategy", "Stored", "Effective", "Hash", "Since", "Note"]
        table_rows: list[list[str]] = []
        for r in rows_data:
            eff_col = r["effective_state"]
            if r["machinery_only"]:
                eff_col = f"{eff_col} (machinery_only)"
            table_rows.append(
                [
                    r["strategy"],
                    r["stored_state"],
                    eff_col,
                    str(r["current_hash"])[:12],
                    str(r["since"] or "-"),
                    str(r["note"] or "-"),
                ]
            )
        typer.echo(format_table(headers, table_rows))


@strategy_app.command("evidence")
@handle_cli_errors
def strategy_evidence_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Strategy plugin name")],
    run_id: Annotated[str | None, typer.Option("--run", help="Candidate backtest run ID")] = None,
    plan: Annotated[Path | None, typer.Option("--plan", help="Candidate campaign plan")] = None,
) -> None:
    """List present and missing lifecycle promotion evidence for a strategy."""
    with _open_rt(ctx, ensure=True) as rt:
        p_info = _require_strategy_plugin(rt, name)
        store = _lifecycle_store(rt)
        eff = store.effective_status(name, p_info.code_hash)
        machinery = is_machinery_plugin(name, rt.params)

        typer.echo(f"Strategy: {name}")
        typer.echo(f"Stored state: {eff.stored_state.value}")
        typer.echo(f"Effective state: {eff.effective_label}")
        typer.echo(f"Current code hash: {p_info.code_hash}")
        if machinery:
            typer.echo("Machinery-only: yes (cannot be promoted)")

        min_trades_raw = rt.params.get("report.min_trades") if rt.params is not None else 0
        min_trades = int(getattr(min_trades_raw, "value", min_trades_raw) or 0)
        bt_res, _ = evaluate_backtest_evidence(
            results_dir=rt.paths.results,
            index_db_path=rt.paths.data / "state" / "results_index.db",
            plugin_name=name,
            current_code_hash=p_info.code_hash,
            run_id=run_id or (eff.evidence.get("run_id") if eff.evidence else None),
            min_trades=min_trades,
        )
        typer.echo("\n[draft -> backtested]")
        typer.echo(f"  Present: {json.dumps(bt_res.present, sort_keys=True)}")
        typer.echo(f"  Missing: {', '.join(bt_res.missing) if bt_res.missing else 'none'}")

        paper_missing: list[str] = []
        paper_present: dict[str, Any] = {}
        if eff.stored_state != LifecycleState.BACKTESTED or eff.needs_repromotion:
            paper_missing.append("stored state must be current 'backtested'")
        else:
            paper_present["backtested_current"] = True
        if plan is None:
            paper_missing.append("--plan <FILE> (valid campaign plan)")
        else:
            p_res = validate_campaign_plan_file(
                plan,
                root=rt.root,
                known_strategies=set(_known_strategies(rt)),
                known_risk_profiles=_known_risk_profiles(rt),
            )
            if not p_res.ok or p_res.plan is None:
                paper_missing.extend(f"{k}: {msg}" for k, msg in p_res.errors)
            elif p_res.plan.strategy != name:
                paper_missing.append(f"plan strategy '{p_res.plan.strategy}' != '{name}'")
            else:
                paper_present["plan_hash"] = p_res.plan_hash
                paper_present["risk_profile"] = p_res.plan.risk_profile
        typer.echo("\n[backtested -> paper]")
        typer.echo(f"  Present: {json.dumps(paper_present, sort_keys=True)}")
        typer.echo(f"  Missing: {', '.join(paper_missing) if paper_missing else 'none'}")

        typer.echo("\n[paper -> live_candidate]")
        from algodesk.results.campaign_report import evaluate_live_candidate_evidence

        lc_camp_name: str | None = None
        if eff.evidence and eff.evidence.get("plan_name"):
            lc_camp_name = str(eff.evidence["plan_name"])
        lc_res, _ = evaluate_live_candidate_evidence(
            results_dir=rt.paths.results,
            campaign_name=lc_camp_name,
            expected_plan_hash=(eff.evidence.get("plan_hash") if eff.evidence else None),
        )
        typer.echo(f"  Present: {json.dumps(lc_res.present, sort_keys=True)}")
        typer.echo(f"  Missing: {', '.join(lc_res.missing) if lc_res.missing else 'none'}")

        typer.echo("\n[-> live]")
        typer.echo("  Missing: M9 gates, PRD 8.5")


@strategy_app.command("promote")
@handle_cli_errors
def strategy_promote_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Strategy plugin name")],
    to: Annotated[str, typer.Option("--to", help="Target lifecycle state")],
    note: Annotated[str, typer.Option("--note", help="Promotion note/rationale")],
    run_id: Annotated[str | None, typer.Option("--run", help="Backtest run ID")] = None,
    plan: Annotated[Path | None, typer.Option("--plan", help="Campaign plan TOML")] = None,
    campaign: Annotated[
        str | None, typer.Option("--campaign", help="Campaign name for --to live_candidate")
    ] = None,
    accept_campaign_failures: Annotated[
        str | None,
        typer.Option(
            "--accept-campaign-failures",
            help="Written reason accepting failed campaign report criteria",
        ),
    ] = None,
    ack_low_trades: Annotated[
        str | None, typer.Option("--ack-low-trades", help="Acknowledge low trade count")
    ] = None,
    accept_fee_fallback: Annotated[
        bool, typer.Option("--accept-fee-fallback", help="Accept fee fallback usage")
    ] = False,
    override: Annotated[
        str | None, typer.Option("--override", help="Override missing gates with reason")
    ] = None,
) -> None:
    """Promote a strategy plugin to a higher lifecycle state after verifying evidence."""
    with _open_rt(ctx, ensure=True) as rt:
        p_info = _require_strategy_plugin(rt, name)

        if is_machinery_plugin(name, rt.params, root=rt.root):
            raise SafetyViolation(
                what=(
                    f"Strategy '{name}' is machinery-only (lifecycle.machinery_only) "
                    "and cannot be promoted"
                ),
                where="cli.strategy.promote",
                fix="Use machinery_test = true in [[strategies]] for test runs only",
            )

        to_lower = to.strip().lower()
        if to_lower == "live":
            raise SafetyViolation(
                what="Promotion to 'live' is always refused",
                where="cli.strategy.promote",
                fix="M9 gates, PRD 8.5",
            )
        if to_lower not in ("backtested", "paper", "live_candidate"):
            raise ConfigError(
                what=f"Unsupported promotion target '{to}'",
                where="cli.strategy.promote",
                fix="Use --to backtested | paper | live_candidate",
            )

        target_state = LifecycleState(to_lower)
        store = _lifecycle_store(rt)
        eff = store.effective_status(name, p_info.code_hash)

        is_override = override is not None
        if is_override:
            clean_override = (override or "").strip()
            if not clean_override:
                raise SafetyViolation(
                    what="--override requires a non-empty reason",
                    where="cli.strategy.promote",
                    fix='Pass --override "<reason>"',
                )
            typed = typer.prompt(f"Type 'OVERRIDE {name}' to confirm")
            if typed.strip() != f"OVERRIDE {name}":
                raise SafetyViolation(
                    what=f"Override confirmation failed: expected 'OVERRIDE {name}'",
                    where="cli.strategy.promote",
                    fix=f"Re-run and type 'OVERRIDE {name}' exactly",
                )
            evidence_payload: dict[str, Any] = {
                "override": True,
                "override_reason": clean_override,
                "previous_state": eff.stored_state.value,
                "run_id": run_id,
                "plan": str(plan) if plan else None,
            }
            rec = store.record_transition(
                plugin_name=name,
                to_state=target_state,
                plugin_code_hash=p_info.code_hash,
                note=note,
                evidence=evidence_payload,
                action="override",
            )
            _journal_lifecycle(
                rt,
                "lifecycle.override",
                {
                    "plugin_name": name,
                    "from_state": eff.stored_state.value,
                    "to_state": target_state.value,
                    "code_hash": p_info.code_hash,
                    "note": note,
                    "reason": clean_override,
                },
            )
            _send_override_telegram(rt, name, target_state.value, clean_override)
            typer.echo(
                f"Promoted '{name}' -> {rec.state.value} "
                f"(OVERRIDE recorded, hash {rec.plugin_code_hash[:12]})"
            )
            return

        if target_state == LifecycleState.BACKTESTED:
            min_trades_raw = rt.params.get("report.min_trades") if rt.params is not None else 0
            min_trades = int(getattr(min_trades_raw, "value", min_trades_raw) or 0)
            ev_res, ev_payload = evaluate_backtest_evidence(
                results_dir=rt.paths.results,
                index_db_path=rt.paths.data / "state" / "results_index.db",
                plugin_name=name,
                current_code_hash=p_info.code_hash,
                run_id=run_id,
                min_trades=min_trades,
                accept_fee_fallback=accept_fee_fallback,
                ack_low_trades=ack_low_trades,
            )
            if not ev_res.ok:
                raise SafetyViolation(
                    what=f"Missing backtested evidence for '{name}': {'; '.join(ev_res.missing)}",
                    where="cli.strategy.promote",
                    fix=f"Run 'algodesk strategy evidence {name}' to inspect requirements",
                )
        elif target_state == LifecycleState.PAPER:
            if eff.stored_state != LifecycleState.BACKTESTED or eff.needs_repromotion:
                raise SafetyViolation(
                    what=(
                        f"Strategy '{name}' must be current 'backtested' before promoting "
                        f"to 'paper' (current: '{eff.effective_label}')"
                    ),
                    where="cli.strategy.promote",
                    fix=(
                        f"Promote to backtested first: algodesk strategy promote {name} "
                        '--to backtested --run <RUN_ID> --note "..."'
                    ),
                )
            if plan is None:
                raise SafetyViolation(
                    what="--plan <FILE> is required to promote to 'paper'",
                    where="cli.strategy.promote",
                    fix="Pass --plan config/campaigns/<name>.toml",
                )
            p_res = validate_campaign_plan_file(
                plan,
                root=rt.root,
                known_strategies=set(_known_strategies(rt)),
                known_risk_profiles=_known_risk_profiles(rt),
            )
            if not p_res.ok or p_res.plan is None or p_res.plan_hash is None:
                errs = "; ".join(f"{k}: {m}" for k, m in p_res.errors)
                raise SafetyViolation(
                    what=f"Invalid campaign plan '{plan}': {errs}",
                    where="cli.strategy.promote",
                    fix=f"Run 'algodesk campaign plan check {plan}'",
                )
            if p_res.plan.strategy != name:
                raise SafetyViolation(
                    what=(
                        f"Campaign plan '{plan}' is for strategy '{p_res.plan.strategy}', "
                        f"not '{name}'"
                    ),
                    where="cli.strategy.promote",
                    fix="Provide a campaign plan targeting this strategy",
                )
            ev_payload = {
                "plan_file": str(plan),
                "plan_name": p_res.plan.name,
                "plan_hash": p_res.plan_hash,
                "risk_profile": p_res.plan.risk_profile,
                "run": p_res.plan.run,
            }
        else:  # live_candidate
            from algodesk.results.campaign_report import evaluate_live_candidate_evidence

            if eff.stored_state != LifecycleState.PAPER or eff.needs_repromotion:
                raise SafetyViolation(
                    what=(
                        f"Strategy '{name}' must be current 'paper' before promoting "
                        f"to 'live_candidate' (current: '{eff.effective_label}')"
                    ),
                    where="cli.strategy.promote",
                    fix=(
                        f"Promote to paper first: algodesk strategy promote {name} "
                        '--to paper --plan config/campaigns/<plan>.toml --note "..."'
                    ),
                )
            expected_hash = (
                str(eff.evidence["plan_hash"])
                if eff.evidence and eff.evidence.get("plan_hash")
                else None
            )
            lc_res, ev_payload = evaluate_live_candidate_evidence(
                results_dir=rt.paths.results,
                campaign_name=campaign,
                expected_plan_hash=expected_hash,
                accept_failures=accept_campaign_failures,
            )
            if not lc_res.ok:
                raise SafetyViolation(
                    what=(
                        f"Campaign evidence failed for '{name}' -> live_candidate: "
                        f"{'; '.join(lc_res.missing)}"
                    ),
                    where="cli.strategy.promote",
                    fix=(
                        "Run 'algodesk campaign report <NAME> --final' and ensure criteria pass, "
                        'or pass --accept-campaign-failures "<reason>"'
                    ),
                )

        rec = store.record_transition(
            plugin_name=name,
            to_state=target_state,
            plugin_code_hash=p_info.code_hash,
            note=note,
            evidence=ev_payload,
            action="promote",
        )
        _journal_lifecycle(
            rt,
            "lifecycle.change",
            {
                "plugin_name": name,
                "action": "promote",
                "from_state": eff.stored_state.value,
                "to_state": rec.state.value,
                "code_hash": p_info.code_hash,
                "note": note,
            },
        )
        typer.echo(f"Promoted '{name}' -> {rec.state.value} (hash {rec.plugin_code_hash[:12]})")


@strategy_app.command("demote")
@handle_cli_errors
def strategy_demote_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Strategy plugin name")],
    reason: Annotated[str, typer.Option("--reason", help="Reason for demotion")],
) -> None:
    """Demote a strategy one lifecycle step."""
    with _open_rt(ctx, ensure=True) as rt:
        p_info = _require_strategy_plugin(rt, name)
        clean_reason = reason.strip()
        if not clean_reason:
            raise ConfigError(
                what="Demotion requires a non-empty --reason",
                where="cli.strategy.demote",
                fix='Pass --reason "<why>"',
            )
        store = _lifecycle_store(rt)
        eff = store.effective_status(name, p_info.code_hash)
        demote_map = {
            LifecycleState.LIVE_CANDIDATE: LifecycleState.PAPER,
            LifecycleState.PAPER: LifecycleState.BACKTESTED,
            LifecycleState.BACKTESTED: LifecycleState.DRAFT,
        }
        if eff.stored_state not in demote_map:
            raise SafetyViolation(
                what=f"Cannot demote '{name}' from state '{eff.stored_state.value}'",
                where="cli.strategy.demote",
                fix="Only backtested, paper, or live_candidate strategies can be demoted",
            )
        target = demote_map[eff.stored_state]
        rec = store.record_transition(
            plugin_name=name,
            to_state=target,
            plugin_code_hash=p_info.code_hash,
            note=clean_reason,
            evidence={"reason": clean_reason, "from_state": eff.stored_state.value},
            action="demote",
        )
        _journal_lifecycle(
            rt,
            "lifecycle.change",
            {
                "plugin_name": name,
                "action": "demote",
                "from_state": eff.stored_state.value,
                "to_state": rec.state.value,
                "code_hash": p_info.code_hash,
                "reason": clean_reason,
            },
        )
        typer.echo(f"Demoted '{name}': {eff.stored_state.value} -> {rec.state.value}")


@strategy_app.command("retire")
@handle_cli_errors
def strategy_retire_cmd(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Strategy plugin name")],
    reason: Annotated[str, typer.Option("--reason", help="Reason for retirement")],
) -> None:
    """Retire a strategy plugin with a recorded reason."""
    with _open_rt(ctx, ensure=True) as rt:
        p_info = _require_strategy_plugin(rt, name)
        clean_reason = reason.strip()
        if not clean_reason:
            raise ConfigError(
                what="Retirement requires a non-empty --reason",
                where="cli.strategy.retire",
                fix='Pass --reason "<why>"',
            )
        store = _lifecycle_store(rt)
        eff = store.effective_status(name, p_info.code_hash)
        rec = store.record_transition(
            plugin_name=name,
            to_state=LifecycleState.RETIRED,
            plugin_code_hash=p_info.code_hash,
            note=clean_reason,
            evidence={"reason": clean_reason, "from_state": eff.stored_state.value},
            action="retire",
        )
        _journal_lifecycle(
            rt,
            "lifecycle.change",
            {
                "plugin_name": name,
                "action": "retire",
                "from_state": eff.stored_state.value,
                "to_state": rec.state.value,
                "code_hash": p_info.code_hash,
                "reason": clean_reason,
            },
        )
        typer.echo(f"Retired '{name}' (was {eff.stored_state.value})")
