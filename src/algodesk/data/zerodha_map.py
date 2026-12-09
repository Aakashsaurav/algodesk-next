"""Manual Zerodha instrument map loader, validator, and Instrument.broker_keys applier."""

from __future__ import annotations

import csv
import dataclasses
import io
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from algodesk.api.errors import DataError
from algodesk.api.market import Instrument


@dataclass(frozen=True, slots=True)
class ZerodhaInstrumentEntry:
    """Single canonical-id -> Zerodha tradingsymbol mapping entry."""

    canonical_id: str
    exchange: str
    tradingsymbol: str
    lot_size: int
    tick_size: Decimal


def load_zerodha_map(path: Path) -> dict[str, ZerodhaInstrumentEntry]:
    """Load and validate Zerodha instrument mappings from a TOML file."""
    if not path.is_file():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DataError(
            what=f"Failed to parse Zerodha instrument map {path}: {exc}",
            where="data.zerodha_map",
            fix=f"Fix TOML syntax in {path}",
        ) from exc

    entries: dict[str, ZerodhaInstrumentEntry] = {}
    for canonical_id, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            raise DataError(
                what=f"Invalid entry for '{canonical_id}' in {path}: expected table",
                where="data.zerodha_map",
                fix=f"Define [{canonical_id!r}] as a TOML table",
            )
        exch = str(cfg.get("exchange") or "").strip().upper()
        tsym = str(cfg.get("tradingsymbol") or "").strip()
        if not exch or not tsym:
            raise DataError(
                what=f"Entry '{canonical_id}' in {path} missing 'exchange' or 'tradingsymbol'",
                where="data.zerodha_map",
                fix="Provide non-empty exchange and tradingsymbol",
            )
        try:
            lot = int(cfg["lot_size"])
            tick = Decimal(str(cfg["tick_size"]))
        except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
            raise DataError(
                what=f"Entry '{canonical_id}' in {path} has invalid lot_size or tick_size: {exc}",
                where="data.zerodha_map",
                fix="Provide integer lot_size and decimal/string tick_size",
            ) from exc
        entries[str(canonical_id)] = ZerodhaInstrumentEntry(
            canonical_id=str(canonical_id),
            exchange=exch,
            tradingsymbol=tsym,
            lot_size=lot,
            tick_size=tick,
        )
    return entries


def apply_zerodha_map_to_instrument(
    inst: Instrument,
    z_map: Mapping[str, ZerodhaInstrumentEntry],
) -> Instrument:
    """Validate lot/tick size and attach broker_keys['zerodha'] if mapped."""
    entry = z_map.get(str(inst.id))
    if entry is None:
        return inst
    if inst.lot_size != entry.lot_size:
        raise DataError(
            what=(
                f"Zerodha map lot_size mismatch for {inst.id}: "
                f"stored instrument has {inst.lot_size}, map has {entry.lot_size}"
            ),
            where="data.zerodha_map",
            fix="Update config/instruments/zerodha_map.toml or the stored instrument master",
        )
    if inst.tick_size != entry.tick_size:
        raise DataError(
            what=(
                f"Zerodha map tick_size mismatch for {inst.id}: "
                f"stored instrument has {inst.tick_size}, map has {entry.tick_size}"
            ),
            where="data.zerodha_map",
            fix="Update config/instruments/zerodha_map.toml or the stored instrument master",
        )
    keys = dict(inst.broker_keys)
    keys["zerodha"] = entry.tradingsymbol
    return dataclasses.replace(inst, broker_keys=keys)


def is_equity_derived(canonical_id: str) -> bool:
    """Return True when Zerodha translator derives the tradingsymbol without manual mapping."""
    parts = [p.strip().upper() for p in str(canonical_id).split(":")]
    if len(parts) < 3:
        return False
    exch, seg, sym = parts[0], parts[1], parts[2]
    return exch in ("NSE", "BSE") and seg in ("EQ", "EQUITY") and bool(sym)


def apply_zerodha_map(
    instruments: Sequence[Instrument],
    z_map: Mapping[str, ZerodhaInstrumentEntry],
) -> list[Instrument]:
    """Apply Zerodha instrument mappings to a sequence of Instruments."""
    if not z_map:
        return list(instruments)
    return [apply_zerodha_map_to_instrument(inst, z_map) for inst in instruments]


@dataclass(frozen=True, slots=True)
class ZerodhaDumpRow:
    """Single row parsed from Kite Connect GET /instruments CSV dump."""

    row_number: int
    instrument_token: str
    exchange_token: str
    tradingsymbol: str
    name: str
    last_price: str
    expiry: str
    strike: str
    tick_size: Decimal
    lot_size: int
    instrument_type: str
    segment: str
    exchange: str


@dataclass(frozen=True, slots=True)
class ZerodhaMapFetchResult:
    """Outcome of matching universe instruments against a Zerodha /instruments CSV dump."""

    verified_equities: list[str] = field(default_factory=list)
    unverified_equities: list[str] = field(default_factory=list)
    proposed: dict[str, tuple[ZerodhaInstrumentEntry, ZerodhaDumpRow]] = field(default_factory=dict)
    tick_differences: list[str] = field(default_factory=list)
    lot_differences: list[str] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


_REQUIRED_DUMP_COLUMNS = frozenset(
    {"exchange", "tradingsymbol", "instrument_type", "expiry", "tick_size", "lot_size"}
)


def parse_zerodha_instruments_csv(csv_text: str) -> list[ZerodhaDumpRow]:
    """Parse Kite Connect GET /instruments CSV dump into typed ZerodhaDumpRow records."""
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames or not _REQUIRED_DUMP_COLUMNS.issubset(set(reader.fieldnames)):
        missing_cols = sorted(_REQUIRED_DUMP_COLUMNS - set(reader.fieldnames or ()))
        raise DataError(
            what=f"Zerodha instruments CSV missing required columns: {missing_cols}",
            where="data.zerodha_map.parse_zerodha_instruments_csv",
            fix="Ensure CSV follows Kite Connect /instruments dump format",
        )
    rows: list[ZerodhaDumpRow] = []
    for idx, raw in enumerate(reader, start=2):
        exch = str(raw.get("exchange") or "").strip().upper()
        tsym = str(raw.get("tradingsymbol") or "").strip()
        if not exch or not tsym:
            continue
        try:
            tick = Decimal(str(raw.get("tick_size") or "0"))
            lot = int(str(raw.get("lot_size") or "0"))
        except (ValueError, InvalidOperation) as exc:
            raise DataError(
                what=f"Invalid tick_size/lot_size at dump row {idx} ({exch}:{tsym}): {exc}",
                where="data.zerodha_map.parse_zerodha_instruments_csv",
                fix="Verify /instruments CSV dump integrity",
            ) from exc
        rows.append(
            ZerodhaDumpRow(
                row_number=idx,
                instrument_token=str(raw.get("instrument_token") or "").strip(),
                exchange_token=str(raw.get("exchange_token") or "").strip(),
                tradingsymbol=tsym,
                name=str(raw.get("name") or "").strip(),
                last_price=str(raw.get("last_price") or "").strip(),
                expiry=str(raw.get("expiry") or "").strip(),
                strike=str(raw.get("strike") or "").strip(),
                tick_size=tick,
                lot_size=lot,
                instrument_type=str(raw.get("instrument_type") or "").strip().upper(),
                segment=str(raw.get("segment") or "").strip().upper(),
                exchange=exch,
            )
        )
    return rows


def _matches_future_underlying(row: ZerodhaDumpRow, underlying: str) -> bool:
    if row.name.upper() == underlying:
        return True
    tsym_u = row.tradingsymbol.upper()
    if tsym_u.startswith(underlying) and len(tsym_u) > len(underlying):
        return tsym_u[len(underlying)].isdigit()
    return False


def match_canonical_in_dump(
    canonical_id: str, rows: Sequence[ZerodhaDumpRow]
) -> tuple[ZerodhaDumpRow | None, str | None]:
    """Match a canonical InstrumentId against parsed Zerodha dump rows."""
    parts = [p.strip().upper() for p in str(canonical_id).split(":")]
    if len(parts) < 3:
        return None, f"{canonical_id}: invalid canonical ID format"
    exch, seg, sym = parts[0], parts[1], parts[2]

    if seg in ("EQ", "EQUITY"):
        matches = [
            r
            for r in rows
            if r.exchange == exch and r.tradingsymbol.upper() == sym and r.instrument_type == "EQ"
        ]
    elif seg == "FUT" and len(parts) >= 4:
        expiry = parts[3]
        matches = [
            r
            for r in rows
            if r.exchange == exch
            and r.instrument_type == "FUT"
            and r.expiry == expiry
            and _matches_future_underlying(r, sym)
        ]
    elif seg in ("OPT", "CE", "PE") and len(parts) >= 6:
        expiry, strike_s, opt_type = parts[3], parts[4], parts[5]
        try:
            strike_d = Decimal(strike_s)
        except InvalidOperation:
            return None, f"{canonical_id}: invalid strike {strike_s!r}"
        matches = []
        for r in rows:
            if r.exchange == exch and r.instrument_type == opt_type and r.expiry == expiry:
                try:
                    if (
                        r.strike
                        and Decimal(r.strike) == strike_d
                        and _matches_future_underlying(r, sym)
                    ):
                        matches.append(r)
                except InvalidOperation:
                    continue
    else:
        return None, f"{canonical_id}: unsupported canonical segment/format for dump matching"

    if not matches:
        return None, f"{canonical_id}: not found in Zerodha instrument dump"
    if len(matches) > 1:
        cands = ", ".join(f"{r.exchange}:{r.tradingsymbol} (row {r.row_number})" for r in matches)
        return None, f"{canonical_id}: ambiguous match ({len(matches)} candidates): {cands}"
    return matches[0], None


def _record_instrument_mismatches(
    sym: str,
    inst: Instrument,
    row: ZerodhaDumpRow,
    res: ZerodhaMapFetchResult,
) -> bool:
    """Record lot/tick mismatches between stored Instrument and Zerodha dump row.

    Returns True if any mismatch was recorded.
    """
    has_lot = inst.lot_size != row.lot_size
    has_tick = inst.tick_size != row.tick_size
    if has_lot:
        msg = (
            f"{sym} ({row.exchange}:{row.tradingsymbol}, row {row.row_number}): "
            f"lot_size mismatch (stored={inst.lot_size}, dump={row.lot_size})"
        )
        res.lot_differences.append(msg)
        res.mismatches.append(msg)
    if has_tick:
        msg = (
            f"{sym} ({row.exchange}:{row.tradingsymbol}, row {row.row_number}): "
            f"tick_size mismatch (stored={inst.tick_size}, dump={row.tick_size})"
        )
        res.tick_differences.append(msg)
        res.mismatches.append(msg)
    return has_lot or has_tick


def build_zerodha_map_proposal(
    *,
    universe_symbols: Sequence[str],
    existing_map: Mapping[str, ZerodhaInstrumentEntry],
    dump_rows: Sequence[ZerodhaDumpRow],
    stored_instruments: Mapping[str, Instrument] | None = None,
) -> ZerodhaMapFetchResult:
    """Verify derived equities and build validated proposals for unmapped universe symbols."""
    res = ZerodhaMapFetchResult()
    stored = stored_instruments or {}

    for sym in sorted(set(universe_symbols)):
        if is_equity_derived(sym):
            row, _err = match_canonical_in_dump(sym, dump_rows)
            if row is not None:
                res.verified_equities.append(sym)
                inst = stored.get(sym)
                if inst is not None:
                    _record_instrument_mismatches(sym, inst, row, res)
            else:
                res.unverified_equities.append(sym)
            continue

        if sym in existing_map:
            continue

        row, err = match_canonical_in_dump(sym, dump_rows)
        if row is None:
            if err and "ambiguous match" in err:
                res.ambiguous.append(err)
            else:
                res.missing.append(sym)
            continue

        inst = stored.get(sym)
        if inst is not None and _record_instrument_mismatches(sym, inst, row, res):
            continue

        entry = ZerodhaInstrumentEntry(
            canonical_id=sym,
            exchange=row.exchange,
            tradingsymbol=row.tradingsymbol,
            lot_size=row.lot_size,
            tick_size=row.tick_size,
        )
        res.proposed[sym] = (entry, row)

    return res


def render_proposed_zerodha_map(
    proposed: Mapping[str, tuple[ZerodhaInstrumentEntry, ZerodhaDumpRow]],
    *,
    tick_differences: Sequence[str] = (),
    lot_differences: Sequence[str] = (),
    ambiguous: Sequence[str] = (),
    missing: Sequence[str] = (),
) -> str:
    """Render proposed Zerodha instrument map entries as a reviewable TOML file."""
    lines = [
        "# config/instruments/zerodha_map.proposed.toml",
        "# Generated by 'algodesk instruments zerodha-map --fetch'.",
        "# Review each entry and copy accepted tables into config/instruments/zerodha_map.toml.",
        "",
    ]
    for cid in sorted(proposed):
        entry, row = proposed[cid]
        lines.append(
            f"# From dump row {row.row_number}: exchange={row.exchange} "
            f"tradingsymbol={row.tradingsymbol} expiry={row.expiry or '-'} "
            f"segment={row.segment or '-'}"
        )
        lines.append(f'["{cid}"]')
        lines.append(f'exchange = "{entry.exchange}"')
        lines.append(f'tradingsymbol = "{entry.tradingsymbol}"')
        lines.append(f"lot_size = {entry.lot_size}")
        lines.append(f'tick_size = "{entry.tick_size}"')
        lines.append("")

    if tick_differences or lot_differences or ambiguous or missing:
        lines.append("# Conflicting / unresolved instruments (not auto-proposed):")
        for item in tick_differences:
            lines.append(f"# TICK_DIFF: {item}")
        for item in lot_differences:
            lines.append(f"# LOT_DIFF: {item}")
        for item in ambiguous:
            lines.append(f"# AMBIGUOUS: {item}")
        for item in missing:
            lines.append(f"# MISSING: {item}")
        lines.append("")

    return "\n".join(lines)


def extract_tick_differences_from_proposed(path: Path) -> list[str]:
    """Read known TICK_DIFF comments written by --fetch in zerodha_map.proposed.toml."""
    if not path.is_file():
        return []
    prefix = "# TICK_DIFF:"
    diffs: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix):
            diffs.append(line[len(prefix) :].strip())
    return diffs
