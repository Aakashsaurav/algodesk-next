"""Instrument inspection, master diff, and trading feasibility CLI commands."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import typer

from algodesk.api.errors import ConfigError
from algodesk.api.market import InstrumentId
from algodesk.cli.common import _open_rt, format_table, handle_cli_errors
from algodesk.data.aliases import resolve_alias
from algodesk.data.groups import get_group, list_group_details
from algodesk.data.instruments_store import InstrumentStore

instruments_app = typer.Typer(help="Inspect, diff, and verify tradable instruments.")


@instruments_app.command("diff")
@handle_cli_errors
def instruments_diff_cmd(
    ctx: typer.Context,
    date_a: str | None = typer.Argument(None, help="Base snapshot date YYYY-MM-DD"),
    date_b: str | None = typer.Argument(None, help="Target snapshot date YYYY-MM-DD"),
    source: str = typer.Option("upstox", "--source", "-s", help="Broker source name"),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON"),
) -> None:
    """Compare daily instrument master snapshots.

    Reports added, removed, and changed instruments.
    """
    with _open_rt(ctx, ensure=False) as rt:
        store = InstrumentStore(rt.paths.data)
        dates = store.list_dates(source)

        # Also check local cache for seeding if empty
        if not dates:
            cache_p = Path(".local/cache/instruments")
            if cache_p.is_dir():
                for cp in sorted(cache_p.glob("upstox_master_*.json.gz")):
                    d_str = cp.stem.replace("upstox_master_", "").replace(".json", "")
                    try:
                        dt = date.fromisoformat(d_str)
                        store.save_master(source, dt, cp.read_bytes())
                    except Exception:
                        pass
                dates = store.list_dates(source)

        if not dates:
            typer.echo(f"No instrument master snapshots found for {source}.")
            return

        dt_b: date
        dt_a: date
        if date_b is not None:
            dt_b = date.fromisoformat(date_b)
        else:
            dt_b = dates[-1]

        if date_a is not None:
            dt_a = date.fromisoformat(date_a)
        elif len(dates) >= 2:
            dt_a = dates[-2]
        else:
            dt_a = dt_b

        report = store.diff(source, dt_a, dt_b, journal=getattr(rt, "journal", None))
        if json_out:
            typer.echo(
                json.dumps(
                    {
                        "source": source,
                        "date_a": dt_a.isoformat(),
                        "date_b": dt_b.isoformat(),
                        "added": [str(i.id) for i in report.added],
                        "removed": [str(i.id) for i in report.removed],
                        "changed": [
                            {
                                "id": str(c.id),
                                "changes": {
                                    k: [str(v[0]), str(v[1])] for k, v in c.changes.items()
                                },
                            }
                            for c in report.changed
                        ],
                    },
                    indent=2,
                )
            )
            return

        typer.echo(report.summary())
        if report.added:
            typer.echo(f"\nAdded ({len(report.added)}):")
            for inst in report.added[:20]:
                typer.echo(f"  + {inst.id}")
            if len(report.added) > 20:
                typer.echo(f"  ... and {len(report.added) - 20} more")

        if report.removed:
            typer.echo(f"\nRemoved ({len(report.removed)}):")
            for inst in report.removed[:20]:
                typer.echo(f"  - {inst.id}")
            if len(report.removed) > 20:
                typer.echo(f"  ... and {len(report.removed) - 20} more")

        if report.changed:
            typer.echo(f"\nChanged ({len(report.changed)}):")
            for c in report.changed[:20]:
                diff_strs = [f"{k}: {v[0]} -> {v[1]}" for k, v in c.changes.items()]
                typer.echo(f"  ~ {c.id}: {', '.join(diff_strs)}")
            if len(report.changed) > 20:
                typer.echo(f"  ... and {len(report.changed) - 20} more")


def _find_latest_close_price(dm: Any, data_dir: Path, instrument: InstrumentId) -> Decimal | None:
    """Find the latest recorded close/LTP price for an instrument from catalog parts or ticks."""
    try:
        import pyarrow.parquet as pq

        from algodesk.data.aliases import resolve_alias

        canonical_str = str(resolve_alias(instrument))
        latest_ts: str = ""
        latest_px: Decimal | None = None

        # 1. Check parts (bars)
        for p in dm.get_parts():
            if canonical_str in p.dataset_id or str(instrument) in p.dataset_id:
                p_path = Path(p.path)
                if not p_path.is_absolute():
                    p_path = data_dir / p_path
                if p_path.is_file():
                    tbl = pq.read_table(p_path)
                    if "close" in tbl.column_names and len(tbl) > 0:
                        ts = str(p.last_ts or "")
                        if ts >= latest_ts:
                            latest_ts = ts
                            latest_px = Decimal(str(tbl["close"][-1].as_py()))

        # 2. Check files (ticks)
        for f in dm.get_files():
            if str(resolve_alias(f.instrument)) == canonical_str:
                f_path = Path(f.path)
                if not f_path.is_absolute():
                    f_path = data_dir / f_path
                if f_path.is_file():
                    tbl = pq.read_table(f_path)
                    for col in ("close", "ltp", "price"):
                        if col in tbl.column_names and len(tbl) > 0:
                            ts = str(f.last_ts or f.date or "")
                            if ts >= latest_ts:
                                latest_ts = ts
                                latest_px = Decimal(str(tbl[col][-1].as_py()))
                            break

        # 3. Direct layout path fallback for 1d bars
        if latest_px is None:
            from algodesk.data.layout import instrument_partition_path

            part_rel = instrument_partition_path(canonical_str)
            bars_dir = data_dir / "bars"
            if bars_dir.is_dir():
                for p_file in bars_dir.glob(f"*/timeframe=1d/{part_rel}/*/daily.parquet"):
                    if p_file.is_file():
                        tbl = pq.read_table(p_file)
                        if "close" in tbl.column_names and len(tbl) > 0:
                            latest_px = Decimal(str(tbl["close"][-1].as_py()))
                            break

        return latest_px
    except Exception:
        return None


@instruments_app.command("feasibility")
@handle_cli_errors
def instruments_feasibility_cmd(
    ctx: typer.Context,
    group: str = typer.Option(..., "--group", "-g", help="Configured instrument group name"),
    capital: float = typer.Option(..., "--capital", "-c", help="Allocated capital in INR"),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON"),
) -> None:
    """Evaluate trading feasibility and lot capital requirements for an instrument group."""
    with _open_rt(ctx, ensure=False) as rt:
        groups_dir = rt.root / "config" / "groups"
        members = get_group(group, groups_dir)
        if members is None:
            details = list_group_details(groups_dir)
            raise ConfigError(
                what=f"Instrument group '{group}' not found",
                where=f"config/groups/{group}.toml",
                fix=f"Available groups: {', '.join(details.keys())}",
            )

        cap_dec = Decimal(str(capital))
        rows: list[list[str]] = []
        json_rows: list[dict[str, Any]] = []

        from algodesk.api.kinds import Mode, PluginKind
        from algodesk.ops.context import build_context

        broker = None
        try:
            p_ctx = build_context(Mode.RESEARCH, run_id="instruments_feasibility")
            broker = rt.plugins.create(PluginKind.BROKER, "upstox", config={}, ctx=p_ctx)
            if hasattr(broker, "instruments"):
                # Ensure loaded
                _ = broker.instruments()
        except Exception:
            pass

        from algodesk.data.manifest import DataManifest

        m_path = rt.paths.data / "state" / "data_manifest.db"
        if not m_path.exists() and (rt.paths.data / "manifest.db").exists():
            m_path = rt.paths.data / "manifest.db"
        dm = DataManifest(m_path)

        for raw_sym in members:
            canonical_id = resolve_alias(raw_sym)
            lot_size = 1
            if broker and hasattr(broker, "_instrument_manager"):
                try:
                    inst = broker._instrument_manager.resolve(canonical_id)
                    lot_size = inst.lot_size
                except Exception:
                    pass

            close_px = _find_latest_close_price(dm, rt.paths.data, canonical_id)
            if close_px is not None:
                lot_value = Decimal(str(lot_size)) * close_px
                fits = "YES" if lot_value <= cap_dec else "NO"
                px_str = f"₹{close_px:,.2f}"
                val_str = f"₹{lot_value:,.2f}"
            else:
                lot_value = None
                fits = "UNKNOWN"
                px_str = "no price"
                val_str = "no price"

            rows.append([str(canonical_id), str(lot_size), px_str, val_str, fits])
            json_rows.append(
                {
                    "instrument": str(canonical_id),
                    "lot_size": lot_size,
                    "close_price": float(close_px) if close_px else None,
                    "lot_value": float(lot_value) if lot_value else None,
                    "fits": fits,
                }
            )

        if json_out:
            typer.echo(
                json.dumps(
                    {
                        "group": group,
                        "capital": float(capital),
                        "instruments": json_rows,
                        "margin_estimated": False,
                    },
                    indent=2,
                )
            )
            return

        headers = [
            "INSTRUMENT",
            "LOT SIZE",
            "CLOSE PRICE",
            "LOT VALUE",
            f"FITS (CAPITAL: ₹{capital:,.0f})",
        ]
        typer.echo(format_table(headers, rows))
        typer.echo(
            "\nNote: Margin is not estimated; calculation is based on full lot notional value."
        )


@instruments_app.command("zerodha-map")
@handle_cli_errors
def instruments_zerodha_map_cmd(
    ctx: typer.Context,
    check: bool = typer.Option(
        False, "--check", help="List universe instruments lacking a Zerodha map entry"
    ),
    fetch: bool = typer.Option(
        False,
        "--fetch",
        help="Download Zerodha /instruments dump read-only and propose missing mappings",
    ),
    manual: bool = typer.Option(
        False, "--manual", help="Force manual browser login URL flow when using --fetch"
    ),
    run: str | None = typer.Option(None, "--run", help="Specific run configuration name"),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON"),
) -> None:
    """Inspect, check, or fetch-propose Zerodha instrument mappings against run universes."""
    import sys
    import tomllib

    from algodesk.api import Mode, PluginKind
    from algodesk.cli.login_feed import build_zerodha_auth_flow, build_zerodha_probe_client
    from algodesk.cli.secrets import _resolve_secrets_provider
    from algodesk.cli.zerodha import _obtain_probe_session
    from algodesk.config.loader import load_run
    from algodesk.data.zerodha_map import (
        build_zerodha_map_proposal,
        extract_tick_differences_from_proposed,
        is_equity_derived,
        load_zerodha_map,
        parse_zerodha_instruments_csv,
        render_proposed_zerodha_map,
    )
    from algodesk.ops.context import build_context

    with _open_rt(ctx, ensure=False) as rt:
        root = rt.paths.data.parent
        map_path = root / "config" / "instruments" / "zerodha_map.toml"
        proposed_path = root / "config" / "instruments" / "zerodha_map.proposed.toml"
        z_map = load_zerodha_map(map_path)
        p_map = load_zerodha_map(proposed_path)

        symbols: set[str] = set()
        runs_dir = root / "config" / "runs"
        if run:
            cfg = load_run(root, run)
            for s in cfg.universe.symbols or []:
                symbols.add(str(resolve_alias(s)))
            if cfg.universe.group:
                try:
                    for s in get_group(cfg.universe.group) or []:
                        symbols.add(str(resolve_alias(s)))
                except Exception:
                    pass
        elif runs_dir.is_dir():
            for toml_path in sorted(runs_dir.glob("*.toml")):
                try:
                    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
                    uni = raw.get("universe") or {}
                    for s in uni.get("symbols") or []:
                        symbols.add(str(resolve_alias(s)))
                    grp = uni.get("group")
                    if grp:
                        for s in get_group(str(grp)) or []:
                            symbols.add(str(resolve_alias(s)))
                except Exception:
                    continue

        is_json = json_out or bool(getattr(ctx.obj, "json", False))

        if fetch:
            sec_prov = _resolve_secrets_provider(rt, run=run)
            p_ctx = build_context(
                Mode.RESEARCH, run_id="zerodha_map_fetch", params=rt.params, secrets=sec_prov
            )
            auth_flow, parse_manual = build_zerodha_auth_flow(rt, p_ctx)
            session = _obtain_probe_session(auth_flow, parse_manual, manual=manual, quiet=is_json)
            translator = rt.plugins.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=p_ctx)
            transport, _ = build_zerodha_probe_client(rt, p_ctx, auth_flow, session, translator)

            # Strictly read-only GET /instruments via ProbeTransport
            probe_mod = sys.modules["_algodesk_zerodha_auth_pkg.probe"]
            probe_tp = probe_mod.ProbeTransport(transport)
            csv_text = probe_tp.get("/instruments")
            if not isinstance(csv_text, str):
                csv_text = str(csv_text or "")

            dump_rows = parse_zerodha_instruments_csv(csv_text)

            store = InstrumentStore(rt.paths.data)
            stored_map: dict[str, Any] = {}
            dates = store.list_dates("upstox")
            if dates:
                for inst in store.load_master("upstox", dates[-1], apply_map=False):
                    stored_map[str(inst.id)] = inst

            fetch_res = build_zerodha_map_proposal(
                universe_symbols=sorted(symbols),
                existing_map=z_map,
                dump_rows=dump_rows,
                stored_instruments=stored_map,
            )

            has_conflicts = bool(
                fetch_res.tick_differences
                or fetch_res.lot_differences
                or fetch_res.ambiguous
                or fetch_res.missing
            )
            if fetch_res.proposed or has_conflicts:
                proposed_path.parent.mkdir(parents=True, exist_ok=True)
                proposed_path.write_text(
                    render_proposed_zerodha_map(
                        fetch_res.proposed,
                        tick_differences=fetch_res.tick_differences,
                        lot_differences=fetch_res.lot_differences,
                        ambiguous=fetch_res.ambiguous,
                        missing=fetch_res.missing,
                    ),
                    encoding="utf-8",
                )

            if is_json:
                typer.echo(
                    json.dumps(
                        {
                            "proposed_path": str(proposed_path),
                            "dump_rows": len(dump_rows),
                            "verified_equities": fetch_res.verified_equities,
                            "unverified_equities": fetch_res.unverified_equities,
                            "proposed": sorted(fetch_res.proposed.keys()),
                            "tick_differences": fetch_res.tick_differences,
                            "lot_differences": fetch_res.lot_differences,
                            "mismatches": fetch_res.mismatches,
                            "ambiguous": fetch_res.ambiguous,
                            "missing": fetch_res.missing,
                        },
                        indent=2,
                    )
                )
                return

            typer.echo(
                f"Fetched {len(dump_rows)} Zerodha instruments: "
                f"{len(fetch_res.verified_equities)} equities verified, "
                f"{len(fetch_res.proposed)} proposed, "
                f"{len(fetch_res.tick_differences)} tick differences, "
                f"{len(fetch_res.lot_differences)} lot differences, "
                f"{len(fetch_res.ambiguous)} ambiguous, "
                f"{len(fetch_res.missing)} missing"
            )
            if fetch_res.proposed or has_conflicts:
                typer.echo(f"Wrote proposals to {proposed_path} (review and copy to {map_path}).")
            for m in fetch_res.tick_differences:
                typer.echo(f"  TICK DIFF: {m}")
            for m in fetch_res.lot_differences:
                typer.echo(f"  LOT DIFF (hard review): {m}")
            for a in fetch_res.ambiguous:
                typer.echo(f"  AMBIGUOUS: {a}")
            for u in fetch_res.unverified_equities:
                typer.echo(f"  UNVERIFIED EQUITY: {u}")
            for ms in fetch_res.missing:
                typer.echo(f"  MISSING: {ms}")
            if fetch_res.tick_differences and not fetch_res.lot_differences:
                typer.echo(
                    f"WARNING: {len(fetch_res.tick_differences)} tick-size difference(s) found; "
                    f"exiting 0 (see {proposed_path.name})."
                )
            return

        derived = sorted(s for s in symbols if s not in z_map and is_equity_derived(s))
        proposed = sorted(
            s for s in symbols if s not in z_map and not is_equity_derived(s) and s in p_map
        )
        missing = sorted(
            s for s in symbols if s not in z_map and not is_equity_derived(s) and s not in p_map
        )
        mapped = sorted(z_map.keys())
        tick_policy = "Upstox master stored in rupees (paise/100); Zerodha map validated on load."
        known_tick_diffs = extract_tick_differences_from_proposed(proposed_path)

        if is_json:
            typer.echo(
                json.dumps(
                    {
                        "map_path": str(map_path),
                        "proposed_path": str(proposed_path),
                        "derived_count": len(derived),
                        "need_mapping_count": len(missing),
                        "proposed_count": len(proposed),
                        "mapped_count": len(mapped),
                        "universe_count": len(symbols),
                        "derived": derived,
                        "proposed": proposed,
                        "missing": missing,
                        "tick_size_policy": tick_policy,
                        "tick_differences": known_tick_diffs,
                        "check": check,
                    },
                    indent=2,
                )
            )
            return

        typer.echo(
            f"{len(derived)} equities derived, {len(missing)} need mapping, "
            f"{len(mapped)} mapped (proposed: {len(proposed)})"
        )
        if proposed:
            typer.echo(f"Proposed ({len(proposed)}, in {proposed_path.name}):")
            for sym in proposed:
                typer.echo(f"  - {sym}")
        if missing:
            typer.echo(f"Needs mapping ({len(missing)}):")
            for sym in missing:
                typer.echo(f"  - {sym}")
        elif not proposed:
            typer.echo("All non-equity universe instruments have a Zerodha map entry.")
        typer.echo(f"Tick-size policy: {tick_policy}")
        if known_tick_diffs:
            typer.echo(f"Known tick differences from last fetch ({len(known_tick_diffs)}):")
            for td in known_tick_diffs:
                typer.echo(f"  - {td}")
        else:
            typer.echo("Known tick differences from last fetch: none")
