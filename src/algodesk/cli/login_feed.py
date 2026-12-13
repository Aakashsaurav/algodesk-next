"""Broker authentication and live market feed probing CLI commands."""

from __future__ import annotations

import importlib.util
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import click
import typer

from algodesk.api import AlgoDeskError, ConfigError, InstrumentId, resolve_secret_ref
from algodesk.api.kinds import Mode
from algodesk.cli.common import _open_rt, format_table, handle_cli_errors
from algodesk.cli.secrets import _resolve_secrets_provider
from algodesk.ops.context import build_context

login_app = typer.Typer(help="Manage broker authentication and credentials.")
feed_app = typer.Typer(help="Probe and inspect live market data feeds.")


@login_app.command("upstox")
@handle_cli_errors
def login_upstox(
    ctx: typer.Context,
    manual: bool = typer.Option(False, "--manual", help="Force manual browser login URL flow"),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
) -> None:
    """Authenticate with Upstox via automated loopback OAuth flow or manual URL."""
    with _open_rt(ctx, ensure=False) as rt:
        sec_prov = _resolve_secrets_provider(rt, run=run)
        p_ctx = build_context(Mode.RESEARCH, run_id="login_upstox", secrets=sec_prov)
        broker: Any = rt.plugins.create("broker", "upstox", config={}, ctx=p_ctx)
        if manual:
            req = broker.begin()
            typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
            typer.echo(f"\n  {req.url}\n")
            code = typer.prompt("Enter authorization code from redirect URL")
            broker.complete(code.strip())
            typer.echo("Successfully authenticated with Upstox! Access token stored.")
        else:
            typer.echo("Opening browser for Upstox OAuth login...")
            try:
                broker.begin_auto()
                typer.echo("Successfully authenticated with Upstox! Access token stored.")
            except Exception as exc:
                typer.echo(f"Automated flow failed ({exc}). Falling back to manual flow...")
                req = broker.begin()
                typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
                typer.echo(f"\n  {req.url}\n")
                code = typer.prompt("Enter authorization code from redirect URL")
                broker.complete(code.strip())
                typer.echo("Successfully authenticated with Upstox! Access token stored.")


def _load_zerodha_venue_modules(rt: Any, *, where: str = "cli.login_zerodha") -> str:
    """Load non-order Zerodha venue submodules without loading the order-capable plugin."""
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
                what="Failed to locate Zerodha venue package for auth",
                where=where,
                fix="Ensure plugins/venues/zerodha exists",
            )
        pkg_mod = importlib.util.module_from_spec(pkg_spec)
        pkg_mod.__path__ = [str(info.directory)]
        sys.modules[pkg_name] = pkg_mod

    for sub in ("config_schema", "auth", "transport", "probe"):
        full_name = f"{pkg_name}.{sub}"
        if full_name not in sys.modules:
            sub_spec = importlib.util.spec_from_file_location(
                full_name, str(info.directory / f"{sub}.py")
            )
            if sub_spec is None or sub_spec.loader is None:
                raise ConfigError(
                    what=f"Failed to load Zerodha {sub} module",
                    where=where,
                    fix=f"Ensure plugins/venues/zerodha/{sub}.py is valid",
                )
            sub_mod = importlib.util.module_from_spec(sub_spec)
            sys.modules[full_name] = sub_mod
            sub_spec.loader.exec_module(sub_mod)
    return pkg_name


def build_zerodha_auth_flow(rt: Any, p_ctx: Any) -> tuple[Any, Any]:
    """Build ZerodhaAuthFlow and manual token parser using shared non-order module loader."""
    pkg_name = _load_zerodha_venue_modules(rt, where="cli.zerodha")
    cfg_cls = sys.modules[f"{pkg_name}.config_schema"].ZerodhaVenueConfig
    auth_cls = sys.modules[f"{pkg_name}.auth"].ZerodhaAuthFlow
    parse_fn = sys.modules[f"{pkg_name}.auth"].parse_manual_token_input
    cfg = cfg_cls()
    return auth_cls(cfg, p_ctx), parse_fn


def _load_zerodha_auth_flow(rt: Any, p_ctx: Any) -> tuple[Any, Any]:
    """Load ZerodhaAuthFlow from plugins/venues/zerodha without loading the order-capable plugin."""
    return build_zerodha_auth_flow(rt, p_ctx)


def build_zerodha_probe_client(
    rt: Any,
    p_ctx: Any,
    auth_flow: Any,
    session: Any,
    translator: Any,
) -> tuple[Any, Any]:
    """Construct read-only KiteTransport and probe runner from shared ZerodhaVenueConfig."""
    pkg_name = _load_zerodha_venue_modules(rt, where="cli.zerodha_probe")
    transport_cls = sys.modules[f"{pkg_name}.transport"].KiteTransport
    probe_fn = sys.modules[f"{pkg_name}.probe"].run_zerodha_probe
    cfg = auth_flow.config
    api_key = resolve_secret_ref(cfg.api_key, p_ctx.secrets)
    transport = transport_cls(
        base_url=cfg.base_url,
        api_key=api_key or "",
        access_token=session.token,
        translator=translator,
        ctx=p_ctx,
        http_transport=getattr(p_ctx, "http_transport", None),
        state_dir=rt.paths.data / "state",
    )
    return transport, probe_fn


@login_app.command("zerodha")
@handle_cli_errors
def login_zerodha(
    ctx: typer.Context,
    manual: bool = typer.Option(False, "--manual", help="Force manual browser login URL flow"),
    force: bool = typer.Option(
        False, "--force", help="Force re-login even if today's token is valid"
    ),
    check_only: bool = typer.Option(
        False,
        "--check-only",
        help="Login, verify profile/margins, and discard token without storing",
    ),
    revoke: bool = typer.Option(
        False, "--revoke", help="Revoke the temporary session after --check-only"
    ),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
) -> None:
    """Authenticate with Zerodha Kite Connect v3 via loopback capture or manual URL."""
    try:
        with _open_rt(ctx, ensure=False) as rt:
            sec_prov = _resolve_secrets_provider(rt, run=run, operator_tool="login zerodha")
            p_ctx = build_context(
                Mode.RESEARCH, run_id="login_zerodha", params=rt.params, secrets=sec_prov
            )
            auth_flow, parse_manual = _load_zerodha_auth_flow(rt, p_ctx)
            storage_mode = auth_flow.token_storage_mode()

            if not check_only and storage_mode == "none":
                raise ConfigError(
                    what="zerodha.token_storage is 'none'; storing access_token is disabled",
                    where="cli.login_zerodha",
                    fix=(
                        "Pass --check-only to verify credentials without storing, or set "
                        "zerodha.token_storage=day"
                    ),
                )

            if not check_only and not force:
                valid_local, existing = auth_flow.is_stored_session_valid_locally()
                if valid_local and existing is not None and existing.expires_at is not None:
                    exp_ist = existing.expires_at.astimezone(ZoneInfo("Asia/Kolkata"))
                    typer.echo(
                        f"Already logged in until {exp_ist.strftime('%Y-%m-%d %H:%M IST')} "
                        "(use --force to re-login)."
                    )
                    return

            store_token = (not check_only) and (storage_mode == "day")
            if manual:
                req = auth_flow.begin()
                typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
                typer.echo(f"\n  {req.url}\n")
                raw_tok = typer.prompt("Paste redirected URL or bare request_token")
                req_token = parse_manual(raw_tok, expected_state=req.state)
                session = auth_flow.complete(req_token, store=store_token)
            else:
                typer.echo("Opening browser for Zerodha Kite login...")
                try:
                    session = auth_flow.begin_auto(store=store_token)
                except Exception as exc:
                    typer.echo(f"Automated flow failed ({exc}). Falling back to manual flow...")
                    req = auth_flow.begin()
                    typer.echo("Open the following URL in your browser to authorize AlgoDesk:")
                    typer.echo(f"\n  {req.url}\n")
                    raw_tok = typer.prompt("Paste redirected URL or bare request_token")
                    req_token = parse_manual(raw_tok, expected_state=req.state)
                    session = auth_flow.complete(req_token, store=store_token)

            if check_only:
                report = auth_flow.check_only_verify(session, revoke=revoke)
                rev_note = "revoked" if report.revoked else "discarded locally (not stored)"
                typer.echo(
                    f"Zerodha check-only OK: user={_mask_client_id(report.user_id)} "
                    f"margins={'ok' if report.margins_available else 'empty'} ({rev_note})"
                )
                return

            exp_str = (
                session.expires_at.astimezone(ZoneInfo("Asia/Kolkata")).strftime(
                    "%Y-%m-%d %H:%M IST"
                )
                if session.expires_at
                else "06:00 IST"
            )
            typer.echo(
                f"Successfully authenticated with Zerodha! Access token stored until {exp_str}."
            )
    except (typer.Exit, typer.Abort, click.exceptions.ClickException, AlgoDeskError):
        raise
    except Exception as exc:
        raise AlgoDeskError(
            what=f"{type(exc).__name__}: {exc}",
            where="cli.login_zerodha",
            fix="Check Zerodha credentials and configuration, or re-run with --debug",
        ) from exc


def _mask_client_id(client_id: str | None) -> str:
    raw = str(client_id or "").strip()
    if not raw:
        return "**"
    if len(raw) <= 2:
        return raw[0] + "*"
    return raw[:2] + ("*" * (len(raw) - 2))


@login_app.command("status")
@handle_cli_errors
def login_status(
    ctx: typer.Context,
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
) -> None:
    """Show authentication status and token validity for configured brokers."""
    with _open_rt(ctx, ensure=False) as rt:
        sec_prov = _resolve_secrets_provider(rt, run=run, operator_tool="login status")
        p_ctx = build_context(
            Mode.RESEARCH, run_id="login_status", params=rt.params, secrets=sec_prov
        )
        broker: Any = rt.plugins.create("broker", "upstox", config={}, ctx=p_ctx)

        headers = ["PROVIDER", "AUTH_TYPE", "CONFIGURED", "VALID", "EXPIRES", "USER"]
        rows: list[list[str]] = []

        # Analytics token check
        ana_tok = None
        try:
            ana_tok = resolve_secret_ref(broker._cfg.analytics_token, p_ctx.secrets)
        except Exception:
            pass
        if ana_tok:
            from algodesk.api import AuthSession

            sess = AuthSession(token=ana_tok)
            valid = broker.validate(sess)
            exp = broker.expires_at(sess)
            exp_str = exp.strftime("%Y-%m-%d") if exp else "never"
            rows.append(
                ["upstox", "analytics", "yes", "valid" if valid else "invalid", exp_str, "-"]
            )
        else:
            rows.append(["upstox", "analytics", "no", "-", "-", "-"])

        # OAuth access token check
        oauth_tok = None
        try:
            oauth_tok = resolve_secret_ref(broker._cfg.access_token, p_ctx.secrets)
        except Exception:
            pass
        if oauth_tok:
            from algodesk.api import AuthSession

            sess = AuthSession(token=oauth_tok)
            valid = broker.validate(sess)
            exp = broker.expires_at(sess)
            exp_str = exp.strftime("%Y-%m-%d %H:%M") if exp else "unknown"
            rows.append(["upstox", "oauth", "yes", "valid" if valid else "invalid", exp_str, "-"])
        else:
            rows.append(["upstox", "oauth", "no", "-", "-", "-"])

        # Zerodha Kite v3 token check (never prints token)
        z_keys_status = "keys: missing"
        z_tok_status = "not stored"
        try:
            k_val = resolve_secret_ref("secret:zerodha_api_key", p_ctx.secrets)
            s_val = resolve_secret_ref("secret:zerodha_api_secret", p_ctx.secrets)
            if k_val and str(k_val).strip() and s_val and str(s_val).strip():
                z_keys_status = "keys: stored in live store"
        except Exception:
            pass
        try:
            z_auth, _ = _load_zerodha_auth_flow(rt, p_ctx)
            z_valid, z_sess = z_auth.is_stored_session_valid_locally()
            if z_sess is not None:
                z_tok_status = "valid" if z_valid else "expired"
                z_exp = (
                    z_sess.expires_at.astimezone(ZoneInfo("Asia/Kolkata")).strftime(
                        "%Y-%m-%d %H:%M IST"
                    )
                    if z_sess.expires_at
                    else "unknown"
                )
                masked_uid = _mask_client_id(z_sess.user_id) if z_sess.user_id else "-"
                rows.append(
                    [
                        "zerodha",
                        "kite_v3",
                        "yes",
                        z_tok_status,
                        z_exp,
                        masked_uid,
                    ]
                )
            else:
                rows.append(["zerodha", "kite_v3", "no", "-", "-", "-"])
        except Exception:
            rows.append(["zerodha", "kite_v3", "no", "-", "-", "-"])

    typer.echo(format_table(headers, rows))
    typer.echo(f"Zerodha: {z_keys_status}, token: {z_tok_status}")


def _format_event_line(event: Any, depth: bool) -> list[str]:
    exch_ts = getattr(event, "exch_ts", None)
    recv_ts = getattr(event, "recv_ts", datetime.now(UTC))
    t_str = exch_ts.strftime("%H:%M:%S") if exch_ts else recv_ts.strftime("%H:%M:%S")
    ev_type = type(event).__name__
    inst = getattr(event, "instrument", "")
    if ev_type == "Quote":
        ltp = getattr(event, "ltp", "-")
        vol = getattr(event, "volume", "-")
        lines = [f"[{t_str}] QUOTE {inst} | LTP: {ltp} | Vol: {vol}"]
        if depth:
            bids = " | ".join(f"{b.price} x {b.qty}" for b in getattr(event, "bids", ()))
            asks = " | ".join(f"{a.price} x {a.qty}" for a in getattr(event, "asks", ()))
            lines.append(f"   Bids (L5): {bids or '-'}")
            lines.append(f"   Asks (L5): {asks or '-'}")
        return lines
    if ev_type == "Tick":
        ltp = getattr(event, "ltp", "-")
        qty = getattr(event, "ltq", "-")
        vol = getattr(event, "volume", "-")
        return [f"[{t_str}] TICK  {inst} | LTP: {ltp} | Qty: {qty} | Vol: {vol}"]
    if ev_type == "FeedStatus":
        return [f"[{t_str}] STATUS state={getattr(event, 'state', '-')}"]
    return []


def _track_latency(
    event: Any,
    latencies: dict[str, list[float]],
    gaps: dict[str, int],
    last_ts: dict[str, datetime],
) -> None:
    recv_ts = getattr(event, "recv_ts", datetime.now(UTC))
    inst_k = str(getattr(event, "instrument", ""))
    exch_ts = getattr(event, "exch_ts", None)
    if inst_k in latencies and exch_ts is not None:
        latencies[inst_k].append((recv_ts - exch_ts).total_seconds() * 1000.0)
        if inst_k in last_ts and (exch_ts - last_ts[inst_k]).total_seconds() > 5.0:
            gaps[inst_k] += 1
        last_ts[inst_k] = exch_ts


async def _run_feed_probe(
    broker: Any,
    inst_ids: list[InstrumentId],
    seconds: float,
    record: Path | None,
    live: bool = False,
    depth: bool = False,
) -> tuple[dict[str, list[float]], dict[str, int], list[list[str]], int]:
    import asyncio

    latencies: dict[str, list[float]] = {str(i): [] for i in inst_ids}
    gaps: dict[str, int] = {str(i): 0 for i in inst_ids}
    sample_rows: list[list[str]] = []
    rec_count, start_t = 0, datetime.now(UTC).timestamp()
    last_ts: dict[str, datetime] = {}
    if record is not None:
        record.mkdir(parents=True, exist_ok=True)

    stream_iter = broker.stream(inst_ids).__aiter__()
    while seconds <= 0 or (datetime.now(UTC).timestamp() - start_t) < seconds:
        t_out = (
            max(0.1, seconds - (datetime.now(UTC).timestamp() - start_t)) if seconds > 0 else 1.0
        )
        try:
            event = await asyncio.wait_for(stream_iter.__anext__(), timeout=t_out)
        except TimeoutError:
            continue
        except (StopAsyncIteration, asyncio.CancelledError):
            break

        _track_latency(event, latencies, gaps, last_ts)
        if live:
            for line in _format_event_line(event, depth):
                typer.echo(line)
        inst_k = str(getattr(event, "instrument", ""))
        if len(sample_rows) < 10 and inst_k:
            e_val = getattr(event, "exch_ts", None) or getattr(event, "recv_ts", None)
            t_str = e_val.strftime("%H:%M:%S") if isinstance(e_val, datetime) else "-"
            sample_rows.append(
                [t_str, inst_k, f"{getattr(event, 'ltp', '-')}", str(getattr(event, "volume", "-"))]
            )
        if record is not None:
            rec_count += 1
            (record / f"event_{rec_count:06d}.txt").write_text(str(event), encoding="utf-8")

    return latencies, gaps, sample_rows, rec_count


def _build_probe_summary(
    inst_ids: list[InstrumentId], lats: dict[str, list[float]], gaps: dict[str, int]
) -> list[list[str]]:
    import statistics

    rows: list[list[str]] = []
    for inst in inst_ids:
        k = str(inst)
        lat_list = lats.get(k, [])
        min_l = f"{min(lat_list):.1f}" if lat_list else "-"
        med_l = f"{statistics.median(lat_list):.1f}" if lat_list else "-"
        max_l = f"{max(lat_list):.1f}" if lat_list else "-"
        rows.append([k, str(len(lat_list)), min_l, med_l, max_l, str(gaps.get(k, 0))])
    return rows


class _FeedProbeCommand(typer.core.TyperCommand):
    """Custom command that defaults --record to data/probe when passed as a flag."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        new_args: list[str] = []
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "--record":
                new_args.append(arg)
                if i + 1 < len(args) and not args[i + 1].startswith("-"):
                    new_args.append(args[i + 1])
                    i += 2
                    continue
                new_args.append("data/probe")
                i += 1
                continue
            new_args.append(arg)
            i += 1
        return super().parse_args(ctx, new_args)


@feed_app.command("probe", cls=_FeedProbeCommand)
@handle_cli_errors
def feed_probe_cmd(
    ctx: typer.Context,
    symbols: str = typer.Option(..., "--symbols", help="Comma-separated symbols to probe"),
    seconds: float = typer.Option(5.0, "--seconds", help="Duration in seconds (0 for continuous)"),
    record: Path | None = typer.Option(
        None, "--record", help="Directory to save raw frames (defaults to data/probe/)"
    ),
    source: str = typer.Option("upstox", "--source", help="Data source broker plugin"),
    run: str | None = typer.Option(None, "--run", help="Run configuration name"),
    live: bool = typer.Option(False, "--live", help="Stream incoming events live to terminal"),
    depth: bool = typer.Option(
        False, "--depth", help="Include 5-level market depth for quote events"
    ),
) -> None:
    """Probe live market data feed latency, tick arrival, and gaps."""
    import asyncio

    raw_syms = [s.strip() for s in symbols.split(",") if s.strip()]
    if not raw_syms:
        raise typer.BadParameter("Symbols must not be empty", param_hint="--symbols")
    inst_ids = [InstrumentId(s if ":" in s else f"NSE:EQ:{s}") for s in raw_syms]

    with _open_rt(ctx, ensure=False) as rt:
        sec_prov = _resolve_secrets_provider(rt, run=run)
        p_ctx = build_context(Mode.RESEARCH, run_id="feed_probe", secrets=sec_prov)

        log_handle = None
        probe_run_id = f"feed_probe_{int(time.time())}"
        try:
            from algodesk.api.scrub import Scrubber
            from algodesk.logs.setup import get_logger, setup_logging

            log_dir = getattr(rt.paths, "logs", getattr(rt.paths, "logs_dir", None))
            if log_dir is not None:
                log_dir.mkdir(parents=True, exist_ok=True)
                log_handle = setup_logging(
                    level="INFO",
                    fmt="json",
                    log_dir=log_dir,
                    run_id=probe_run_id,
                    scrubber=getattr(rt, "scrubber", None) or Scrubber(),
                    retention_days=int(rt.params.get("logs.retention_days")) if rt.params else 30,
                )
                probe_logger = get_logger("feed_probe")
                probe_logger.info("Feed probe started for symbols: %s", raw_syms)
        except Exception:
            pass

        broker: Any = rt.plugins.create("broker", source, config={}, ctx=p_ctx)
        try:
            lats, gaps, samples, rec_count = asyncio.run(
                _run_feed_probe(broker, inst_ids, seconds, record, live=live, depth=depth)
            )
            try:
                total_ticks = sum(len(v) for v in lats.values())
                probe_logger = get_logger("feed_probe")
                probe_logger.info(
                    "Feed probe completed successfully: received %d tick(s) for symbols: %s",
                    total_ticks,
                    raw_syms,
                )
            except Exception:
                pass
        except KeyboardInterrupt:
            typer.echo("\nInterrupted by user.")
            return
        finally:
            if log_handle is not None:
                log_handle.close()

    headers = ["INSTRUMENT", "TICKS", "MIN_LAT_MS", "MED_LAT_MS", "MAX_LAT_MS", "GAPS"]
    typer.echo(format_table(headers, _build_probe_summary(inst_ids, lats, gaps)))
    if samples:
        typer.echo("\nSample rows:")
        typer.echo(format_table(["TIME", "INSTRUMENT", "LTP", "VOLUME"], samples))
    if record is not None:
        typer.echo(f"\nRecorded {rec_count} event(s) to {record}")
