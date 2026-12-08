"""Manual Zerodha instrument map loader, validator, and Instrument.broker_keys applier."""

from __future__ import annotations

import dataclasses
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
