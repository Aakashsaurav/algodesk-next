"""Tick partition merge helper for combining recorded ticks across machines."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from algodesk.api.errors import DataError
from algodesk.data.layout import parse_tick_file_path
from algodesk.data.manifest import DataManifest, FileRecord


@dataclass(frozen=True, slots=True)
class TickMergeResult:
    """Result of merging incoming tick files into a target instrument-date partition."""

    instrument: str
    date: str
    target_path: Path
    existing_rows: int
    incoming_rows: int
    merged_rows: int
    added_rows: int
    skipped_duplicates: int


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _deduplicate_by_session_seq(table: pa.Table) -> tuple[pa.Table, int]:
    """Deduplicate rows by (session_id, seq) preserving first occurrence."""
    if "session_id" not in table.column_names or "seq" not in table.column_names:
        return table, 0
    sessions = table["session_id"].to_pylist()
    seqs = table["seq"].to_pylist()
    seen: set[tuple[Any, Any]] = set()
    keep_indices: list[int] = []
    dups = 0
    for idx, (sid, seq) in enumerate(zip(sessions, seqs, strict=True)):
        if sid is not None and seq is not None:
            key = (sid, seq)
            if key in seen:
                dups += 1
                continue
            seen.add(key)
        keep_indices.append(idx)
    if dups == 0:
        return table, 0
    return table.take(keep_indices), dups


def _sort_tick_table(table: pa.Table) -> pa.Table:
    """Sort tick table deterministically using Recorder compaction order."""
    if "session_id" in table.column_names and "seq" in table.column_names:
        sort_keys = [("session_id", "ascending"), ("seq", "ascending")]
    elif "seq" in table.column_names:
        sort_keys = [("seq", "ascending")]
    else:
        sort_keys = [("recv_ts", "ascending"), ("exch_ts", "ascending")]
    indices = pa.compute.sort_indices(table, sort_keys=sort_keys)
    return table.take(indices)


def derive_instrument_and_date(partition_dir: Path) -> tuple[str, str]:
    """Extract canonical instrument ID and date string from a tick partition directory."""
    sample_file = partition_dir / "day.parquet"
    info = parse_tick_file_path(sample_file)
    if info and "instrument" in info and "date" in info:
        return str(info["instrument"]), str(info["date"])
    exch, seg, sym, d_str = "", "", "", ""
    for part in partition_dir.parts:
        if part.startswith("exchange="):
            exch = part.split("=", 1)[1]
        elif part.startswith("segment="):
            seg = part.split("=", 1)[1]
        elif part.startswith("symbol="):
            sym = part.split("=", 1)[1]
        elif part.startswith("date="):
            d_str = part.split("=", 1)[1]
    return f"{exch}:{seg}:{sym}".upper(), d_str


def merge_tick_partition(
    target_date_dir: Path,
    incoming_files: Sequence[Path],
    manifest: DataManifest | None = None,
    *,
    instrument: str | None = None,
    date_str: str | None = None,
    source: str = "runner_merge",
    dry_run: bool = False,
) -> TickMergeResult:
    """Merge incoming tick Parquet files into target_date_dir/day.parquet idempotently."""
    inst_val, d_val = derive_instrument_and_date(target_date_dir)
    inst_str = instrument or inst_val
    d_str = date_str or d_val

    day_file = target_date_dir / "day.parquet"
    existing_parts = sorted(target_date_dir.glob("part-*.parquet"))
    tables: list[pa.Table] = []
    existing_rows = 0

    if day_file.is_file():
        t_day = pq.read_table(day_file)
        existing_rows += len(t_day)
        tables.append(t_day)
    for p in existing_parts:
        t_part = pq.read_table(p)
        existing_rows += len(t_part)
        tables.append(t_part)

    incoming_rows = 0
    for inc in sorted(incoming_files):
        if inc.is_file():
            t_inc = pq.read_table(inc)
            incoming_rows += len(t_inc)
            tables.append(t_inc)

    if not tables:
        return TickMergeResult(
            instrument=inst_str,
            date=d_str,
            target_path=day_file,
            existing_rows=0,
            incoming_rows=0,
            merged_rows=0,
            added_rows=0,
            skipped_duplicates=0,
        )

    combined = pa.concat_tables(tables, promote_options="default")
    if len(combined) != existing_rows + incoming_rows:
        raise DataError(
            what=(
                f"Tick merge row count mismatch for {inst_str} {d_str}: "
                f"expected {existing_rows + incoming_rows}, got {len(combined)}"
            ),
            where="data.tick_merge.merge_tick_partition",
            fix="Inspect incoming and existing Parquet files for schema corruption",
        )

    deduped, dups = _deduplicate_by_session_seq(combined)
    sorted_table = _sort_tick_table(deduped)
    merged_rows = len(sorted_table)
    added_rows = merged_rows - existing_rows

    if dry_run:
        return TickMergeResult(
            instrument=inst_str,
            date=d_str,
            target_path=day_file,
            existing_rows=existing_rows,
            incoming_rows=incoming_rows,
            merged_rows=merged_rows,
            added_rows=added_rows,
            skipped_duplicates=dups,
        )

    target_date_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = target_date_dir / "day.parquet.tmp"
    try:
        pq.write_table(sorted_table, tmp_file, compression="zstd")
        verified = pq.read_table(tmp_file)
        if len(verified) != merged_rows:
            raise DataError(
                what=f"Written day.parquet row count mismatch: {len(verified)} != {merged_rows}",
                where="data.tick_merge.merge_tick_partition",
                fix="Retry merge or check disk space",
            )
        sha256 = _compute_sha256(tmp_file)
        size_bytes = tmp_file.stat().st_size
        tmp_file.replace(day_file)
    except Exception:
        if tmp_file.exists():
            tmp_file.unlink()
        raise

    for p in existing_parts:
        try:
            p.unlink()
        except OSError:
            pass

    if manifest is not None and merged_rows > 0:
        first_ts = sorted_table["exch_ts"][0].as_py().isoformat()
        last_ts = sorted_table["exch_ts"][-1].as_py().isoformat()
        day_rec = FileRecord(
            path=day_file.as_posix(),
            instrument=inst_str,
            kind="ticks",
            timeframe="tick",
            date=d_str,
            rows=merged_rows,
            bytes=size_bytes,
            first_ts=first_ts,
            last_ts=last_ts,
            sha256=sha256,
            source=source,
            state="day",
            created_ts=datetime.now(UTC).isoformat(),
        )
        part_paths = [p.as_posix() for p in existing_parts]
        manifest.replace_parts_with_day(inst_str, d_str, part_paths, day_rec)

    return TickMergeResult(
        instrument=inst_str,
        date=d_str,
        target_path=day_file,
        existing_rows=existing_rows,
        incoming_rows=incoming_rows,
        merged_rows=merged_rows,
        added_rows=added_rows,
        skipped_duplicates=dups,
    )
