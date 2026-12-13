"""Instrument inspection, master diff, and trading feasibility CLI commands."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import typer

from algodesk.api.errors import ConfigError, DataError
from algodesk.api.market import Instrument, InstrumentId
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
            sec_prov = _resolve_secrets_provider(
                rt, run=run, operator_tool="instruments zerodha-map --fetch"
            )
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


_KIND_TO_SEG = {
    "eq": "EQ",
    "equity": "EQ",
    "fut": "FUT",
    "future": "FUT",
    "opt": "OPT",
    "option": "OPT",
    "idx": "INDEX",
    "index": "INDEX",
}


def _parse_find_filters(
    kind: str | None,
    expiry_from: str | None,
    expiry_to: str | None,
) -> tuple[str | None, date | None, date | None]:
    seg_filter: str | None = None
    if kind is not None:
        seg_filter = _KIND_TO_SEG.get(kind.strip().lower())
        if seg_filter is None:
            raise ConfigError(
                what=f"Invalid --kind '{kind}'",
                where="instruments.find",
                fix="Use one of: eq, fut, opt, idx",
            )
    d_from = date.fromisoformat(expiry_from) if expiry_from else None
    d_to = date.fromisoformat(expiry_to) if expiry_to else None
    return seg_filter, d_from, d_to


def _matches_find_query(
    q: str,
    symbol: str,
    trading_symbol: str,
    underlying: str,
    exchange: str,
    segment: str,
    expiry: date | None,
    ex_filter: str | None,
    seg_filter: str | None,
    und_filter: str | None,
    d_from: date | None,
    d_to: date | None,
) -> bool:
    if q not in symbol.lower() and q not in trading_symbol.lower() and q not in underlying.lower():
        return False
    if ex_filter and exchange.upper() != ex_filter:
        return False
    if seg_filter and segment.upper() != seg_filter:
        return False
    if und_filter and underlying.upper() != und_filter:
        return False
    if d_from is not None and (expiry is None or expiry < d_from):
        return False
    if d_to is not None and (expiry is None or expiry > d_to):
        return False
    return True


def _filter_find_results(
    valid: list[Instrument],
    unusable: list[dict[str, str]],
    text: str,
    exchange: str | None,
    kind: str | None,
    underlying: str | None,
    expiry_from: str | None,
    expiry_to: str | None,
) -> tuple[list[Instrument], list[dict[str, str]]]:
    seg_filter, d_from, d_to = _parse_find_filters(kind, expiry_from, expiry_to)
    ex_filter = exchange.strip().upper() if exchange else None
    und_filter = underlying.strip().upper() if underlying else None
    q = text.strip().lower()

    matched: list[Instrument] = [
        inst
        for inst in valid
        if _matches_find_query(
            q,
            inst.symbol,
            inst.trading_symbol or "",
            inst.underlying or "",
            inst.exchange,
            inst.segment,
            inst.expiry,
            ex_filter,
            seg_filter,
            und_filter,
            d_from,
            d_to,
        )
    ]
    matched.sort(key=lambda i: (i.expiry or date.max, i.symbol, str(i.id)))

    matched_unusable: list[dict[str, str]] = []
    for u in unusable:
        u_exp: date | None = None
        if u.get("expiry"):
            try:
                u_exp = date.fromisoformat(u["expiry"])
            except ValueError:
                u_exp = None
        if _matches_find_query(
            q,
            u.get("symbol", ""),
            u.get("trading_symbol", ""),
            u.get("underlying", ""),
            u.get("exchange", ""),
            u.get("segment", ""),
            u_exp,
            ex_filter,
            seg_filter,
            und_filter,
            d_from,
            d_to,
        ):
            matched_unusable.append(u)
    return matched, matched_unusable


@instruments_app.command("find")
@handle_cli_errors
def instruments_find_cmd(
    ctx: typer.Context,
    text: str = typer.Argument(..., help="Search text (symbol, trading symbol, or underlying)"),
    exchange: str | None = typer.Option(None, "--exchange", "-e", help="Exchange (NSE|BSE|MCX)"),
    kind: str | None = typer.Option(None, "--kind", "-k", help="Kind (eq|fut|opt|idx)"),
    underlying: str | None = typer.Option(None, "--underlying", "-u", help="Underlying symbol"),
    expiry_from: str | None = typer.Option(None, "--expiry-from", help="Expiry >= YYYY-MM-DD"),
    expiry_to: str | None = typer.Option(None, "--expiry-to", help="Expiry <= YYYY-MM-DD"),
    limit: int = typer.Option(20, "--limit", "-n", help="Maximum results to display"),
    source: str = typer.Option("upstox", "--source", "-s", help="Broker master source"),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON"),
) -> None:
    """Find tradable contract ids from the latest stored instrument master (read-only)."""
    with _open_rt(ctx, ensure=False) as rt:
        store = InstrumentStore(rt.paths.data)
        latest = store.latest_date(source)
        if latest is None:
            raise DataError(
                what=f"No stored instrument master found for '{source}'",
                where="instruments.find",
                fix="run `algodesk run <run> --prepare` to download it",
            )
        valid, unusable = store.load_master_with_unusable(source, latest)

    matched, matched_unusable = _filter_find_results(
        valid, unusable, text, exchange, kind, underlying, expiry_from, expiry_to
    )
    shown = matched[: max(0, limit)]
    truncated = max(0, len(matched) - len(shown))

    if json_out:
        payload = {
            "source": source,
            "date": latest.isoformat(),
            "query": text,
            "total_matches": len(matched),
            "shown": len(shown),
            "truncated": truncated,
            "matches": [
                {
                    "id": str(i.id),
                    "trading_symbol": i.trading_symbol or i.symbol,
                    "symbol": i.symbol,
                    "underlying": i.underlying,
                    "kind": i.kind,
                    "expiry": i.expiry.isoformat() if i.expiry else None,
                    "lot_size": i.lot_size,
                    "tick_size": str(i.tick_size),
                    "exchange": i.exchange,
                    "segment": i.segment,
                }
                for i in shown
            ],
            "not_usable_as_ids": matched_unusable,
        }
        typer.echo(json.dumps(payload, indent=2))
        return

    if not shown and not matched_unusable:
        typer.echo(f"No instruments matched '{text}' in {source} master ({latest.isoformat()}).")
        return

    if shown:
        rows = [
            [
                str(i.id),
                i.trading_symbol or i.symbol,
                i.expiry.isoformat() if i.expiry else "-",
                str(i.lot_size),
                str(i.tick_size),
                f"{i.exchange}:{i.segment}",
            ]
            for i in shown
        ]
        headers = ["ID", "TRADING_SYMBOL", "EXPIRY", "LOT_SIZE", "TICK_SIZE", "EXCHANGE_SEGMENT"]
        typer.echo(format_table(headers, rows))
        if truncated > 0:
            typer.echo(f"{truncated} more not shown")

    if matched_unusable:
        typer.echo("not usable as ids:")
        for u in matched_unusable:
            label = u.get("trading_symbol") or u.get("symbol") or "?"
            ex_seg = f"{u.get('exchange', '')}:{u.get('segment', '')}".strip(":")
            typer.echo(f"  - {label} ({ex_seg}): {u.get('reason', 'invalid')}")
