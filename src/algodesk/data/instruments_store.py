"""Daily instrument master versioned storage, checksumming, and diffing.

Stores instrument masters under:
  data/instruments/source=S/date=YYYY-MM-DD/master.json.gz
  data/instruments/source=S/date=YYYY-MM-DD/checksum.sha256
"""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from algodesk.api.errors import DataError
from algodesk.api.market import Instrument, InstrumentId, parse_id

UPSTOX_MASTER_SCHEMA_VERSION = 2


def _tick_paise_to_rupees(raw_val: Any) -> Decimal:
    """Convert Upstox raw tick_size (in paise) to rupees as a Decimal."""
    if raw_val is None or raw_val == "":
        return Decimal("0.05")
    try:
        paise = Decimal(str(raw_val))
    except Exception:
        return Decimal("0.05")
    if paise <= Decimal(0):
        return Decimal("0.05")
    rupees = paise / Decimal("100")
    if rupees == rupees.to_integral_value():
        return rupees.quantize(Decimal("1"))
    return rupees.normalize()


@dataclass(frozen=True, slots=True)
class InstrumentChange:
    id: InstrumentId
    changes: dict[str, tuple[Any, Any]]  # field_name -> (old_val, new_val)


@dataclass(frozen=True, slots=True)
class InstrumentDiffReport:
    source: str
    date_a: date
    date_b: date
    added: list[Instrument] = field(default_factory=list)
    removed: list[Instrument] = field(default_factory=list)
    changed: list[InstrumentChange] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def summary(self) -> str:
        return (
            f"Diff {self.source} ({self.date_a} -> {self.date_b}): "
            f"+{len(self.added)} added, -{len(self.removed)} removed, ~{len(self.changed)} changed"
        )


class InstrumentStore:
    """Manages versioned instrument master snapshots and daily diffs."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._master_cache: dict[tuple[str, date], list[Instrument]] = {}

    def _dir_path(self, source: str, dt: date) -> Path:
        return self._data_dir / "instruments" / f"source={source}" / f"date={dt.isoformat()}"

    def _schema_version(self, pdir: Path) -> int:
        meta_file = pdir / "meta.json"
        if not meta_file.is_file():
            return 1
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            return int(meta.get("schema_version", 1))
        except Exception:
            return 1

    def _normalize_upstox_raw_bytes(self, raw_bytes: bytes) -> bytes:
        decompressed = (
            gzip.decompress(raw_bytes) if raw_bytes.startswith(b"\x1f\x8b") else raw_bytes
        )
        try:
            parsed = json.loads(decompressed.decode("utf-8"))
        except Exception:
            return raw_bytes
        if not isinstance(parsed, list):
            return raw_bytes
        for item in parsed:
            if isinstance(item, dict) and "tick_size" in item:
                raw_ts = item.get("tick_size")
                if raw_ts is not None and raw_ts != "":
                    item["tick_size"] = str(_tick_paise_to_rupees(raw_ts))
        return json.dumps(parsed).encode("utf-8")

    def save_master(
        self,
        source: str,
        dt: date,
        raw_bytes: bytes,
        instruments: list[Instrument] | None = None,
    ) -> Path:
        """Store compressed daily master, schema metadata, and sha256 checksum."""
        pdir = self._dir_path(source, dt)
        pdir.mkdir(parents=True, exist_ok=True)

        payload_bytes = raw_bytes
        if source.lower() == "upstox":
            payload_bytes = self._normalize_upstox_raw_bytes(raw_bytes)

        # Ensure gzipped
        gz_bytes = (
            payload_bytes if payload_bytes.startswith(b"\x1f\x8b") else gzip.compress(payload_bytes)
        )
        master_file = pdir / "master.json.gz"
        master_file.write_bytes(gz_bytes)

        sha = hashlib.sha256(gz_bytes).hexdigest()
        (pdir / "checksum.sha256").write_text(f"{sha}  master.json.gz\n", encoding="utf-8")
        (pdir / "meta.json").write_text(
            json.dumps(
                {"schema_version": UPSTOX_MASTER_SCHEMA_VERSION, "tick_size_unit": "rupees"},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if instruments is not None:
            self._master_cache[(source, dt)] = list(instruments)
        else:
            self._master_cache.pop((source, dt), None)

        return pdir

    def list_dates(self, source: str = "upstox") -> list[date]:
        """List all snapshot dates stored for a source."""
        source_dir = self._data_dir / "instruments" / f"source={source}"
        if not source_dir.is_dir():
            return []
        dates: list[date] = []
        for p in source_dir.glob("date=*"):
            if p.is_dir():
                d_str = p.name.split("=", 1)[1]
                try:
                    dates.append(date.fromisoformat(d_str))
                except ValueError:
                    pass
        return sorted(dates)

    def latest_date(self, source: str = "upstox") -> date | None:
        """Return the latest stored master snapshot date for a source, or None."""
        dates = self.list_dates(source)
        return dates[-1] if dates else None

    def _read_master_payload(
        self, source: str, dt: date, parser: Any | None = None
    ) -> tuple[Any, bool]:
        pdir = self._dir_path(source, dt)
        master_file = pdir / "master.json.gz"
        if not master_file.is_file():
            master_file = pdir / "instruments.json.gz"
            if not master_file.is_file():
                raise DataError(
                    what=f"No instrument master snapshot found for {source} on {dt.isoformat()}",
                    where="InstrumentStore.load_master",
                    fix=f"Ensure daily master was recorded at {pdir}",
                )

        content = master_file.read_bytes()
        chk_file = pdir / "checksum.sha256"
        if chk_file.is_file():
            expected = chk_file.read_text(encoding="utf-8").strip().split()[0]
            actual = hashlib.sha256(content).hexdigest()
            if actual != expected:
                raise DataError(
                    what=(
                        f"Checksum mismatch for master snapshot at {master_file} "
                        f"({actual} vs {expected})"
                    ),
                    where="InstrumentStore.load_master",
                    fix="Re-fetch or restore corrupted snapshot",
                )

        decompressed = gzip.decompress(content) if content.startswith(b"\x1f\x8b") else content
        if parser is not None:
            return parser(decompressed), False

        schema_ver = self._schema_version(pdir)
        tick_in_paise = source.lower() == "upstox" and schema_ver < UPSTOX_MASTER_SCHEMA_VERSION
        return json.loads(decompressed.decode("utf-8")), tick_in_paise

    def _apply_optional_zerodha_map(self, instruments: list[Instrument]) -> list[Instrument]:
        z_map_path = self._data_dir.parent / "config" / "instruments" / "zerodha_map.toml"
        if z_map_path.is_file():
            from algodesk.data.zerodha_map import apply_zerodha_map, load_zerodha_map

            return apply_zerodha_map(instruments, load_zerodha_map(z_map_path))
        return instruments

    def load_master(
        self,
        source: str,
        dt: date,
        parser: Any | None = None,
        *,
        apply_map: bool = True,
    ) -> list[Instrument]:
        """Load instruments for a given date and source."""
        if parser is None and (source, dt) in self._master_cache:
            cached = list(self._master_cache[(source, dt)])
            return self._apply_optional_zerodha_map(cached) if apply_map else cached

        payload, tick_in_paise = self._read_master_payload(source, dt, parser=parser)
        if parser is not None:
            return cast(list[Instrument], payload)

        res: list[Instrument] = []
        for item in payload:
            inst = self._map_stored_record(item, tick_in_paise=tick_in_paise)
            if inst is not None:
                res.append(inst)
        self._master_cache[(source, dt)] = list(res)
        return self._apply_optional_zerodha_map(res) if apply_map else res

    def load_master_with_unusable(
        self,
        source: str,
        dt: date,
        *,
        apply_map: bool = True,
    ) -> tuple[list[Instrument], list[dict[str, str]]]:
        """Load valid instruments and unusable raw records (with reasons) for a snapshot."""
        payload, tick_in_paise = self._read_master_payload(source, dt)
        valid: list[Instrument] = []
        unusable: list[dict[str, str]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            inst, reason = self._inspect_stored_record(item, tick_in_paise=tick_in_paise)
            if inst is not None:
                valid.append(inst)
            else:
                tsym = str(
                    item.get("tradingsymbol")
                    or item.get("trading_symbol")
                    or item.get("symbol")
                    or ""
                ).upper()
                und = str(
                    item.get("underlying_symbol")
                    or item.get("asset_symbol")
                    or item.get("underlying")
                    or ""
                ).upper()
                itype = str(item.get("instrument_type") or "").upper()
                seg_raw = str(item.get("segment") or "").upper()
                if itype == "FUT":
                    u_seg = "FUT"
                elif itype in ("CE", "PE"):
                    u_seg = "OPT"
                elif itype == "INDEX" or "INDEX" in seg_raw:
                    u_seg = "INDEX"
                elif "EQ" in seg_raw or itype in ("EQ", "EQUITY"):
                    u_seg = "EQ"
                else:
                    u_seg = seg_raw or itype
                unusable.append(
                    {
                        "exchange": str(item.get("exchange") or "").upper(),
                        "segment": u_seg,
                        "symbol": str(item.get("symbol") or "").upper(),
                        "trading_symbol": tsym,
                        "underlying": und,
                        "expiry": str(item.get("expiry") or item.get("last_trading_date") or ""),
                        "reason": reason or "cannot form canonical id",
                    }
                )
        if apply_map:
            valid = self._apply_optional_zerodha_map(valid)
        return valid, unusable

    def _inspect_stored_record(
        self, item: dict[str, Any], *, tick_in_paise: bool = False
    ) -> tuple[Instrument | None, str | None]:
        inst = self._map_stored_record(item, tick_in_paise=tick_in_paise)
        if inst is None:
            return None, "invalid or unparseable instrument fields"
        if inst.segment in ("FUT", "OPT") and inst.expiry is None:
            return None, f"missing expiry for {inst.segment} contract"
        if inst.segment == "OPT" and (
            inst.strike is None or inst.strike <= Decimal(0) or inst.option_type not in ("CE", "PE")
        ):
            return None, "missing or invalid strike/option_type for OPT contract"
        try:
            parse_id(str(inst.id))
        except Exception as exc:
            return None, str(exc)
        return inst, None

    def _map_stored_record(
        self, item: dict[str, Any], *, tick_in_paise: bool = False
    ) -> Instrument | None:
        try:
            exch = str(item.get("exchange") or "NSE").upper()
            seg_raw = str(item.get("segment") or "EQ").upper()
            itype = str(item.get("instrument_type") or "").upper()
            raw_tsym = (
                item.get("tradingsymbol") or item.get("trading_symbol") or item.get("symbol") or ""
            )
            tsym = str(raw_tsym).upper()

            if itype == "FUT":
                seg = "FUT"
            elif itype in ("CE", "PE"):
                seg = "OPT"
            elif itype == "INDEX" or "INDEX" in seg_raw:
                seg = "INDEX"
            elif "EQ" in seg_raw or itype in ("EQ", "EQUITY"):
                seg = "EQ"
            else:
                seg = "EQ"

            expiry: date | None = None
            raw_exp = item.get("expiry") or item.get("last_trading_date")
            if raw_exp:
                if isinstance(raw_exp, (int, float)):
                    from datetime import datetime
                    from zoneinfo import ZoneInfo

                    expiry = datetime.fromtimestamp(
                        raw_exp / 1000.0, tz=ZoneInfo("Asia/Kolkata")
                    ).date()
                elif isinstance(raw_exp, str) and "-" in raw_exp:
                    expiry = date.fromisoformat(raw_exp)

            raw_und = (
                item.get("underlying_symbol")
                or item.get("asset_symbol")
                or item.get("underlying")
                or ""
            )
            und = str(raw_und).upper()
            if not und:
                und = tsym.split()[0] if tsym else "UNKNOWN"

            sym = und if seg in ("FUT", "OPT") else tsym
            strike_val: Decimal | None = None
            opt_type: str | None = None
            if seg == "OPT":
                raw_k = item.get("strike_price") or item.get("strike")
                if raw_k is not None:
                    k_dec = Decimal(str(raw_k))
                    if k_dec == k_dec.to_integral_value():
                        strike_val = Decimal(int(k_dec))
                    else:
                        strike_val = k_dec.normalize()
                opt_type = itype if itype in ("CE", "PE") else None

            lot = int(item.get("lot_size") or item.get("minimum_lot") or 1)
            if tick_in_paise:
                tick = _tick_paise_to_rupees(item.get("tick_size"))
            else:
                tick = Decimal(str(item.get("tick_size") or "0.05"))
            isin = str(item.get("isin") or "")

            return Instrument(
                exchange=exch,
                segment=seg,
                symbol=sym,
                underlying=und,
                expiry=expiry,
                strike=strike_val,
                option_type=opt_type,
                lot_size=lot if lot > 0 else 1,
                tick_size=tick if tick > Decimal(0) else Decimal("0.05"),
                isin=isin or None,
                trading_symbol=tsym,
            )
        except Exception:
            return None

    def diff(
        self,
        source: str,
        date_a: date,
        date_b: date,
        journal: Any | None = None,
    ) -> InstrumentDiffReport:
        """Compute diff between two snapshot dates: added, removed, and changed attributes."""
        insts_a = {str(i.id): i for i in self.load_master(source, date_a)}
        insts_b = {str(i.id): i for i in self.load_master(source, date_b)}

        added: list[Instrument] = [insts_b[k] for k in sorted(insts_b.keys() - insts_a.keys())]
        removed: list[Instrument] = [insts_a[k] for k in sorted(insts_a.keys() - insts_b.keys())]

        changed: list[InstrumentChange] = []
        common_ids = sorted(insts_a.keys() & insts_b.keys())
        for cid in common_ids:
            a = insts_a[cid]
            b = insts_b[cid]
            field_diffs: dict[str, tuple[Any, Any]] = {}
            if a.lot_size != b.lot_size:
                field_diffs["lot_size"] = (a.lot_size, b.lot_size)
            if a.tick_size != b.tick_size:
                field_diffs["tick_size"] = (a.tick_size, b.tick_size)
            if a.expiry != b.expiry:
                field_diffs["expiry"] = (a.expiry, b.expiry)
            if a.symbol != b.symbol:
                field_diffs["symbol"] = (a.symbol, b.symbol)
            if a.isin != b.isin:
                field_diffs["isin"] = (a.isin, b.isin)

            if field_diffs:
                changed.append(InstrumentChange(id=InstrumentId(cid), changes=field_diffs))

        report = InstrumentDiffReport(
            source=source,
            date_a=date_a,
            date_b=date_b,
            added=added,
            removed=removed,
            changed=changed,
        )

        if journal is not None:
            try:
                journal.append(
                    "instruments.diff",
                    {
                        "source": source,
                        "date_a": date_a.isoformat(),
                        "date_b": date_b.isoformat(),
                        "added_count": len(added),
                        "removed_count": len(removed),
                        "changed_count": len(changed),
                    },
                )
            except Exception:
                pass

        return report
