"""Data readiness verification for backtest execution conforming to FR-BKT-2 and ADR-081."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.market import InstrumentId, SeriesKey
from algodesk.data.aliases import resolve_alias
from algodesk.data.coverage import is_empty_record_final, is_trading_session
from algodesk.data.layout import dataset_id_for_key
from algodesk.data.manifest import CoverageDayRecord, DataManifest, PartRecord, QuarantineRecord
from algodesk.data.service import DataService

_DEFAULT_EXCH_TZ = ZoneInfo("Asia/Kolkata")
_VALID_COV_STATUSES = (
    "COMPLETE",
    "CoverageStatus.COMPLETE",
    "PENDING",
    "CoverageStatus.PENDING",
    "EMPTY",
    "CoverageStatus.EMPTY",
)


@dataclass
class _ReadinessCache:
    """Preloaded manifest snapshot for O(1) per-symbol readiness evaluation."""

    aliases: dict[str, str] = field(default_factory=dict)
    datasets_by_inst_tf: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    parts_by_ds: dict[str, list[PartRecord]] = field(default_factory=dict)
    part_day_bounds: dict[str, tuple[date, date]] = field(default_factory=dict)
    ds_with_coverage: set[str] = field(default_factory=set)
    coverage_by_ds: dict[str, list[CoverageDayRecord]] = field(default_factory=dict)
    quarantined: list[QuarantineRecord] = field(default_factory=list)
    closures: dict[str, Any] = field(default_factory=dict)
    exch_tz: Any = _DEFAULT_EXCH_TZ


def _is_cov_status(rec: Any, name: str) -> bool:
    st = str(rec.status)
    if st in (name, f"CoverageStatus.{name}"):
        return True
    return getattr(rec.status, "name", "") == name


def _resolve_exch_tz(data_service: Any, calendar: Any) -> Any:
    tz = (
        getattr(data_service, "_exchange_tz", None)
        or getattr(getattr(data_service, "store", None), "exchange_tz", None)
        or getattr(getattr(data_service, "store", None), "_exchange_tz", None)
        or getattr(calendar, "tz", None)
        or getattr(calendar, "_tz", None)
        or _DEFAULT_EXCH_TZ
    )
    return tz() if callable(tz) else tz


def _parse_ts_day(ts_str: str, exch_tz: Any) -> date | None:
    if not ts_str:
        return None
    try:
        raw = ts_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        res: date = dt.astimezone(exch_tz).date()
        return res
    except Exception:
        try:
            return date.fromisoformat(ts_str[:10])
        except Exception:
            return None


def _build_readiness_cache(
    symbols: list[str],
    manifest: Any,
    data_service: Any,
    calendar: Any,
    start: date,
    end: date,
    timeframe: str,
    source: str,
    warmup_bars_count: int,
) -> _ReadinessCache:
    """Preload manifest metadata in bulk (bounded SQLite statements) for all symbols."""
    exch_tz = _resolve_exch_tz(data_service, calendar)
    cache = _ReadinessCache(exch_tz=exch_tz)
    if manifest is None:
        return cache

    if hasattr(manifest, "list_aliases"):
        try:
            cache.aliases = dict(manifest.list_aliases())
        except Exception:
            cache.aliases = {}

    if hasattr(manifest, "list_datasets"):
        try:
            for ds in manifest.list_datasets(timeframe=timeframe):
                key_t = (ds.instrument, ds.timeframe)
                cache.datasets_by_inst_tf.setdefault(key_t, []).append(ds.dataset_id)
        except Exception:
            pass

    if hasattr(manifest, "get_parts"):
        try:
            all_parts = manifest.get_parts()
            for p in all_parts:
                cache.parts_by_ds.setdefault(p.dataset_id, []).append(p)
                if p.rows > 0:
                    d_first = _parse_ts_day(p.first_ts, exch_tz)
                    d_last = _parse_ts_day(p.last_ts, exch_tz)
                    if d_first is not None and d_last is not None:
                        prev = cache.part_day_bounds.get(p.dataset_id)
                        if prev is None:
                            cache.part_day_bounds[p.dataset_id] = (d_first, d_last)
                        else:
                            cache.part_day_bounds[p.dataset_id] = (
                                min(prev[0], d_first),
                                max(prev[1], d_last),
                            )
        except Exception:
            pass

    if hasattr(manifest, "get_dataset_ids_with_coverage"):
        try:
            cache.ds_with_coverage = manifest.get_dataset_ids_with_coverage(_VALID_COV_STATUSES)
        except Exception:
            cache.ds_with_coverage = set()

    if hasattr(manifest, "get_quarantine"):
        try:
            cache.quarantined = list(manifest.get_quarantine(status="quarantined"))
        except Exception:
            cache.quarantined = []

    if hasattr(manifest, "list_market_closures"):
        try:
            closures = manifest.list_market_closures(
                exchange="NSE",
                start_day=start.isoformat(),
                end_day=end.isoformat(),
            )
            cache.closures = {mc.day: mc for mc in closures}
        except Exception:
            cache.closures = {}

    if hasattr(manifest, "get_coverage_days_bulk"):
        cand_ids: set[str] = set()
        for sym in symbols:
            canon = _resolve_alias_cached(sym, manifest=manifest, cache=cache)
            inst_s = str(canon)
            for adj in ("raw", "adjusted"):
                cand_ids.add(dataset_id_for_key(SeriesKey(canon, "bars", timeframe, adj, source)))
            cand_ids.add(f"{inst_s}_{timeframe}_{source}")
        cov_start = start
        if warmup_bars_count > 0:
            mult = 3 if timeframe == "1d" else 1
            cov_start = start - timedelta(days=max(10, warmup_bars_count * mult) + 1)
        try:
            cache.coverage_by_ds = manifest.get_coverage_days_bulk(
                sorted(cand_ids),
                start_day=cov_start.isoformat(),
                end_day=end.isoformat(),
            )
        except Exception:
            cache.coverage_by_ds = {}

    return cache


def _resolve_alias_cached(
    raw_str: str,
    manifest: Any = None,
    cache: _ReadinessCache | None = None,
) -> InstrumentId:
    """Resolve alias using bulk preloaded alias map when available."""
    cleaned = str(raw_str).strip()
    if cache is not None:
        hit = cache.aliases.get(cleaned)
        if hit:
            return InstrumentId(str(hit).upper())
        try:
            res = resolve_alias(cleaned, manifest=None)
            return InstrumentId(str(res).upper())
        except Exception:
            return InstrumentId(cleaned.upper())
    if manifest is not None and isinstance(manifest, DataManifest):
        try:
            res = resolve_alias(cleaned, manifest=manifest)
            return InstrumentId(str(res).upper())
        except Exception:
            return InstrumentId(cleaned.upper())
    try:
        res = resolve_alias(cleaned)
        return InstrumentId(str(res).upper())
    except Exception:
        return InstrumentId(cleaned.upper())


@dataclass
class ResolvedSeries:
    """Resolved data series parameters for backtest execution and readiness check."""

    instrument: InstrumentId
    timeframe: str
    source: str
    adjustment: str
    adjust: str
    dataset_id: str
    warnings: list[str] = field(default_factory=list)
    cleanup_commands: list[str] = field(default_factory=list)


def resolve_backtest_series(
    instrument: InstrumentId | str,
    timeframe: str = "1d",
    source: str = "upstox",
    adjust: str = "splits",
    manifest: Any = None,
    store: Any = None,
    _cache: _ReadinessCache | None = None,
) -> ResolvedSeries:
    """Resolve single authoritative series for backtest execution and readiness (ADR-084)."""
    canonical_inst = _resolve_alias_cached(str(instrument), manifest=manifest, cache=_cache)
    inst_str = str(canonical_inst)
    adj_mode = adjust if adjust in ("none", "splits", "total") else "splits"
    pref_download = "raw" if adj_mode in ("splits", "none") else "adjusted"
    fb_download = "adjusted" if pref_download == "raw" else "raw"

    pref_key = SeriesKey(canonical_inst, "bars", timeframe, pref_download, source)
    pref_ds_id = dataset_id_for_key(pref_key)
    fb_key = SeriesKey(canonical_inst, "bars", timeframe, fb_download, source)
    fb_ds_id = dataset_id_for_key(fb_key)

    legacy_id = f"{inst_str}_{timeframe}_{source}"
    pref_exists = _series_partition_exists(
        pref_ds_id, pref_key, manifest, store, legacy_id=legacy_id, cache=_cache
    )
    fb_exists = _series_partition_exists(fb_ds_id, fb_key, manifest, store, cache=_cache)

    chosen_download = pref_download if (pref_exists or not fb_exists) else fb_download
    chosen_ds_id = pref_ds_id if chosen_download == pref_download else fb_ds_id

    warnings, cleanup_cmds = _collect_partition_warnings(
        inst_str,
        canonical_inst,
        timeframe,
        chosen_ds_id,
        chosen_download,
        pref_download,
        fb_ds_id,
        fb_download,
        fb_exists,
        source,
        manifest,
        cache=_cache,
    )
    return ResolvedSeries(
        instrument=canonical_inst,
        timeframe=timeframe,
        source=source,
        adjustment=chosen_download,
        adjust=adj_mode,
        dataset_id=chosen_ds_id,
        warnings=warnings,
        cleanup_commands=cleanup_cmds,
    )


def _series_partition_exists(
    ds_id: str,
    key: SeriesKey,
    manifest: Any,
    store: Any,
    legacy_id: str | None = None,
    cache: _ReadinessCache | None = None,
) -> bool:
    """Check if partition exists in manifest or store directory."""
    if cache is not None:
        if cache.parts_by_ds.get(ds_id):
            return True
        if legacy_id and cache.parts_by_ds.get(legacy_id):
            return True
        if ds_id in cache.ds_with_coverage:
            return True
        if legacy_id and key.adjustment == "raw" and legacy_id in cache.ds_with_coverage:
            return True
        if store is not None and hasattr(store, "data_dir"):
            from algodesk.data.layout import bar_file_path

            try:
                if bar_file_path(store.data_dir, key, datetime.now(UTC)).exists():
                    return True
            except Exception:
                pass
        return False

    if manifest is not None:
        try:
            if hasattr(manifest, "get_parts"):
                if manifest.get_parts(dataset_id=ds_id):
                    return True
                if legacy_id and manifest.get_parts(dataset_id=legacy_id):
                    return True
        except Exception:
            pass
        try:
            if hasattr(manifest, "get_coverage_days"):
                cov = manifest.get_coverage_days(ds_id)
                if not cov and legacy_id and key.adjustment == "raw":
                    cov = manifest.get_coverage_days(legacy_id)
                if any(
                    str(r.status) in _VALID_COV_STATUSES
                    or getattr(r.status, "name", "") in ("COMPLETE", "PENDING", "EMPTY")
                    for r in cov
                ):
                    return True
        except Exception:
            pass
    if store is not None and hasattr(store, "data_dir"):
        from algodesk.data.layout import bar_file_path

        try:
            if bar_file_path(store.data_dir, key, datetime.now(UTC)).exists():
                return True
        except Exception:
            pass
    return False


def _collect_partition_warnings(
    inst_str: str,
    canonical_inst: InstrumentId,
    timeframe: str,
    chosen_ds_id: str,
    chosen_download: str,
    pref_download: str,
    fb_ds_id: str,
    fb_download: str,
    fb_exists: bool,
    source: str,
    manifest: Any,
    cache: _ReadinessCache | None = None,
) -> tuple[list[str], list[str]]:
    """Collect non-blocking info warning for other partitions/sources."""
    warnings: list[str] = []
    cleanup_cmds: list[str] = []
    seen_other_ids: set[str] = set()
    if cache is not None:
        for ds_id in cache.datasets_by_inst_tf.get((inst_str, timeframe), ()):
            if ds_id != chosen_ds_id:
                seen_other_ids.add(ds_id)
    elif manifest is not None:
        try:
            for ds in manifest.list_datasets():
                if (
                    ds.instrument == inst_str
                    and ds.timeframe == timeframe
                    and ds.dataset_id != chosen_ds_id
                ):
                    seen_other_ids.add(ds.dataset_id)
        except Exception:
            pass
    if chosen_download == pref_download and fb_exists:
        if fb_ds_id != chosen_ds_id:
            seen_other_ids.add(fb_ds_id)

    if seen_other_ids:
        count = len(seen_other_ids)
        warnings.append(f"{count} other series exist, not used by this run")
    return warnings, cleanup_cmds


@dataclass
class SymbolReadiness:
    """Readiness status and detailed diagnosis for a single symbol."""

    symbol: str
    instrument_id: str
    first_stored_day: date | None = None
    last_stored_day: date | None = None
    missing_sessions: list[date] = field(default_factory=list)
    pending_empty_days: list[date] = field(default_factory=list)
    quarantined_days: list[str] = field(default_factory=list)
    coverage_without_bars: list[date] = field(default_factory=list)
    insufficient_warmup: bool = False
    warmup_bars_found: int = 0
    warmup_bars_needed: int = 0
    problems: list[str] = field(default_factory=list)
    fix_commands: list[str] = field(default_factory=list)
    resolved_series: str = ""
    warnings: list[str] = field(default_factory=list)
    warning_cleanup_commands: list[str] = field(default_factory=list)

    @property
    def is_ready(self) -> bool:
        return len(self.problems) == 0

    @property
    def primary_skip_reason(self) -> str | None:
        if not self.problems:
            return None
        if self.coverage_without_bars:
            return "coverage_without_bars"
        if self.quarantined_days:
            return "quarantined"
        if self.pending_empty_days:
            return "pending_empty"
        if self.insufficient_warmup:
            return "insufficient_warmup"
        if self.missing_sessions:
            return "missing_sessions"
        return "data_problem"


@dataclass
class ReadinessReport:
    """Aggregated readiness check report across an evaluated universe."""

    version: int = 1
    start: date = field(default_factory=date.today)
    end: date = field(default_factory=date.today)
    group: str | None = None
    as_of: str = ""
    universe_hash: str = ""
    members: list[str] = field(default_factory=list)
    with_data: list[str] = field(default_factory=list)
    coverage_pct: float = 0.0
    missing_pct: float = 0.0
    skipped: list[dict[str, str]] = field(default_factory=list)
    problems: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    symbol_reports: dict[str, SymbolReadiness] = field(default_factory=dict)
    remediation_commands: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize readiness report conforming to readiness.json schema."""
        return {
            "version": self.version,
            "range": {
                "start": self.start.isoformat(),
                "end": self.end.isoformat(),
            },
            "universe": {
                "group": self.group,
                "as_of": self.as_of,
                "hash": self.universe_hash,
                "members": self.members,
                "with_data": self.with_data,
                "coverage_pct": self.coverage_pct,
                "skipped": self.skipped,
            },
            "missing_pct": self.missing_pct,
            "problems": self.problems,
            "warnings": self.warnings,
        }


def _lookup_cov_range(
    ds_id: str,
    start: date,
    end: date,
    manifest: DataManifest,
    cache: _ReadinessCache | None,
) -> list[CoverageDayRecord]:
    s_iso = start.isoformat()
    e_iso = end.isoformat()
    if cache is not None:
        recs = cache.coverage_by_ds.get(ds_id, [])
        return [r for r in recs if s_iso <= r.day <= e_iso]
    return manifest.get_coverage_days(ds_id, start_day=s_iso, end_day=e_iso)


def _lookup_symbol_coverage(
    canonical_inst: InstrumentId,
    inst_str: str,
    resolved: ResolvedSeries,
    timeframe: str,
    start: date,
    end: date,
    manifest: DataManifest,
    cache: _ReadinessCache | None,
) -> tuple[list[CoverageDayRecord], str]:
    dataset_id = resolved.dataset_id
    cov_recs = _lookup_cov_range(dataset_id, start, end, manifest, cache)
    if cov_recs:
        return cov_recs, dataset_id
    alt_id = f"{inst_str}_{timeframe}_{resolved.source}"
    cov_recs = _lookup_cov_range(alt_id, start, end, manifest, cache)
    if cov_recs:
        return cov_recs, alt_id
    alt_adj = "raw" if resolved.adjustment == "adjusted" else "adjusted"
    alt_ds_id = dataset_id_for_key(
        SeriesKey(canonical_inst, "bars", timeframe, alt_adj, resolved.source)
    )
    cov_recs = _lookup_cov_range(alt_ds_id, start, end, manifest, cache)
    if cov_recs:
        return cov_recs, alt_ds_id
    return [], dataset_id


def _part_bounds_for_series(
    chosen_ds_id: str,
    legacy_id: str,
    cache: _ReadinessCache,
) -> tuple[date, date] | None:
    b1 = cache.part_day_bounds.get(chosen_ds_id)
    b2 = cache.part_day_bounds.get(legacy_id)
    if b1 and b2:
        return (min(b1[0], b2[0]), max(b1[1], b2[1]))
    return b1 or b2


def _try_stored_days_from_manifest(
    cov_map: dict[str, CoverageDayRecord],
    expected_sessions: list[date],
    chosen_ds_id: str,
    legacy_id: str,
    cache: _ReadinessCache | None,
) -> set[date] | None:
    """Derive stored days from manifest without opening parquet when manifest is decisive."""
    if cache is None or not cov_map:
        return None
    if any(s.isoformat() not in cov_map for s in expected_sessions):
        return None
    bounds = _part_bounds_for_series(chosen_ds_id, legacy_id, cache)
    stored: set[date] = set()
    for d_str, r in cov_map.items():
        if _is_cov_status(r, "COMPLETE"):
            if r.rows <= 0 or bounds is None:
                return None
            d = date.fromisoformat(d_str)
            if not (bounds[0] <= d <= bounds[1]):
                return None
            stored.add(d)
    return stored


def _try_warmup_count_from_manifest(
    cov_ds_id: str,
    chosen_ds_id: str,
    legacy_id: str,
    w_start_date: date,
    start: date,
    cache: _ReadinessCache | None,
) -> int | None:
    """Derive warmup bar count from manifest when parts cover the full warmup range."""
    if cache is None:
        return None
    recs = cache.coverage_by_ds.get(cov_ds_id)
    if not recs:
        return None
    bounds = _part_bounds_for_series(chosen_ds_id, legacy_id, cache)
    if bounds is None:
        return None
    w_iso = w_start_date.isoformat()
    s_iso = start.isoformat()
    w_recs = [r for r in recs if w_iso <= r.day < s_iso]
    if not w_recs:
        return None
    total = 0
    for r in w_recs:
        if _is_cov_status(r, "COMPLETE"):
            if r.rows <= 0:
                return None
            d = date.fromisoformat(r.day)
            if not (bounds[0] <= d <= bounds[1]):
                return None
            total += int(r.rows)
    return total


def check_symbol_readiness(
    symbol: str,
    data_service: DataService,
    manifest: DataManifest,
    calendar: Any,
    expected_sessions: list[date],
    start: date,
    end: date,
    timeframe: str = "1d",
    source: str = "upstox",
    warmup_bars_count: int = 50,
    group: str | None = None,
    params: Any = None,
    adjust: str = "splits",
    _cache: _ReadinessCache | None = None,
) -> SymbolReadiness:
    """Inspect readiness for a single symbol using local cache only (no network)."""
    canonical_inst = _resolve_alias_cached(symbol, manifest=manifest, cache=_cache)
    inst_str = str(canonical_inst)

    resolved = resolve_backtest_series(
        canonical_inst,
        timeframe=timeframe,
        source=source,
        adjust=adjust,
        manifest=manifest,
        store=getattr(data_service, "store", None),
        _cache=_cache,
    )

    report = SymbolReadiness(
        symbol=symbol,
        instrument_id=inst_str,
        resolved_series=resolved.dataset_id,
        warnings=list(resolved.warnings),
        warning_cleanup_commands=list(resolved.cleanup_commands),
    )
    series_key = f"{inst_str}:{timeframe}"
    legacy_id = f"{inst_str}_{timeframe}_{resolved.source}"

    exch_tz = _cache.exch_tz if _cache is not None else _resolve_exch_tz(data_service, calendar)
    start_dt = datetime.combine(start, time(0, 0), tzinfo=exch_tz).astimezone(UTC)
    end_dt = datetime.combine(end, time(23, 59, 59, 999999), tzinfo=exch_tz).astimezone(UTC)

    def _bar_date(b: Any) -> date:
        ts: datetime = b.start_ts
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        res_date: date = ts.astimezone(exch_tz).date()
        return res_date

    # 1. Coverage records inspection (bulk cache when available)
    cov_recs, cov_ds_id = _lookup_symbol_coverage(
        canonical_inst, inst_str, resolved, timeframe, start, end, manifest, _cache
    )
    cov_map = {r.day: r for r in cov_recs}

    # 2. Stored bars inspection (manifest fast path; parquet fallback only when needed)
    manifest_days = _try_stored_days_from_manifest(
        cov_map, expected_sessions, resolved.dataset_id, legacy_id, _cache
    )
    if manifest_days is not None:
        stored_days_set = manifest_days
    else:
        stored_bars = []
        try:
            data_slice = data_service.get(
                series_key,
                start=start_dt,
                end=end_dt,
                source=resolved.source,
                download=resolved.adjustment,
                cache_only=True,
                adjust=resolved.adjust,
            )
            stored_bars = [b for b in data_slice.bars if start <= _bar_date(b) <= end]
        except Exception:
            stored_bars = []
        stored_days_set = {_bar_date(b) for b in stored_bars}

    if stored_days_set:
        report.first_stored_day = min(stored_days_set)
        report.last_stored_day = max(stored_days_set)

    # 3. Check coverage_without_bars (COMPLETE in coverage but no bars stored)
    for c_day_str, r in sorted(cov_map.items()):
        if _is_cov_status(r, "COMPLETE"):
            d = date.fromisoformat(c_day_str)
            if d not in stored_days_set:
                report.coverage_without_bars.append(d)

    # 4. Check PENDING or non-final EMPTY days
    for c_day_str, r in sorted(cov_map.items()):
        d = date.fromisoformat(c_day_str)
        if _is_cov_status(r, "PENDING"):
            report.pending_empty_days.append(d)
        elif _is_cov_status(r, "EMPTY"):
            if not is_empty_record_final(
                r,
                calendar=calendar,
                manifest=manifest,
                params=params,
                preloaded_coverage=cov_map,
            ):
                report.pending_empty_days.append(d)

    # 5. Check quarantined records
    q_records = (
        _cache.quarantined if _cache is not None else manifest.get_quarantine(status="quarantined")
    )
    for q in q_records:
        if symbol in q.chunk or inst_str in q.chunk or symbol in q.id:
            report.quarantined_days.append(f"{q.id} ({q.reason})")

    # 6. Missing sessions
    for sess in expected_sessions:
        if sess not in stored_days_set:
            rec = cov_map.get(sess.isoformat())
            if rec and _is_cov_status(rec, "EMPTY"):
                if is_empty_record_final(
                    rec,
                    calendar=calendar,
                    manifest=manifest,
                    params=params,
                    preloaded_coverage=cov_map,
                ):
                    continue
            report.missing_sessions.append(sess)

    # 7. Warm-up bars inspection
    if warmup_bars_count > 0:
        mult = 3 if timeframe == "1d" else 1
        w_days = max(10, warmup_bars_count * mult)
        w_start_dt = start_dt - timedelta(days=w_days)
        w_start_date = start - timedelta(days=w_days)
        w_count = _try_warmup_count_from_manifest(
            cov_ds_id, resolved.dataset_id, legacy_id, w_start_date, start, _cache
        )
        if w_count is not None:
            report.warmup_bars_found = w_count
        else:
            w_bars = []
            try:
                w_slice = data_service.get(
                    series_key,
                    start=w_start_dt,
                    end=start_dt,
                    source=resolved.source,
                    download=resolved.adjustment,
                    cache_only=True,
                    adjust=resolved.adjust,
                )
                w_bars = [b for b in w_slice.bars if b.end_ts <= start_dt]
            except Exception:
                w_bars = []
            report.warmup_bars_found = len(w_bars)
        report.warmup_bars_needed = warmup_bars_count
        if report.warmup_bars_found < warmup_bars_count:
            report.insufficient_warmup = True

    # 8. Compile problems and exact fix commands
    today = date.today()
    earliest_missing_date: date | None = None
    if report.missing_sessions:
        earliest_missing_date = min(report.missing_sessions)
        report.problems.append(
            f"Missing {len(report.missing_sessions)} sessions between {start} and {end} "
            f"(earliest: {earliest_missing_date.isoformat()})"
        )

    if report.pending_empty_days:
        p_earliest = min(report.pending_empty_days)
        if earliest_missing_date is None or p_earliest < earliest_missing_date:
            earliest_missing_date = p_earliest
        report.problems.append(
            f"Found {len(report.pending_empty_days)} PENDING or non-final EMPTY days"
        )

    if report.coverage_without_bars:
        c_earliest = min(report.coverage_without_bars)
        if earliest_missing_date is None or c_earliest < earliest_missing_date:
            earliest_missing_date = c_earliest
        report.problems.append(
            f"Found {len(report.coverage_without_bars)} COMPLETE coverage days without stored bars"
        )

    if report.quarantined_days:
        report.problems.append(f"Quarantined data: {'; '.join(report.quarantined_days)}")

    if report.insufficient_warmup:
        w_start_date = start - timedelta(days=max(10, warmup_bars_count * 3))
        if earliest_missing_date is None or w_start_date < earliest_missing_date:
            earliest_missing_date = w_start_date
        report.problems.append(
            f"Insufficient history for warm-up: found {report.warmup_bars_found} bars, "
            f"need {report.warmup_bars_needed}"
        )

    if report.problems:
        uncovered_missing = [
            s for s in report.missing_sessions if s not in report.coverage_without_bars
        ]
        if (
            report.coverage_without_bars
            and not uncovered_missing
            and not report.pending_empty_days
            and not report.insufficient_warmup
        ):
            target = f"--group {group}" if group else f"--symbols {symbol}"
            cmd = (
                f"algodesk data coverage repair {target} --source {source} --timeframe {timeframe}"
            )
            report.fix_commands.append(cmd)
        else:
            ref_date = earliest_missing_date if earliest_missing_date is not None else start
            days_n = max(7, (today - ref_date).days + 1)
            target = f"--group {group}" if group else f"--symbols {symbol}"
            cmd = (
                f"algodesk data accumulate {target} --source {source} "
                f"--timeframe {timeframe} --days {days_n}"
            )
            report.fix_commands.append(cmd)

    return report


def check_backtest_readiness(
    symbols: list[str],
    start: date,
    end: date,
    data_service: DataService,
    manifest: DataManifest,
    calendar: Any,
    timeframe: str = "1d",
    source: str = "upstox",
    warmup_bars_count: int = 50,
    group: str | None = None,
    as_of: str = "",
    universe_hash: str = "",
    params: Any = None,
    adjust: str = "splits",
) -> ReadinessReport:
    """Execute complete readiness check across all symbols in the universe."""
    cache = _build_readiness_cache(
        symbols=symbols,
        manifest=manifest,
        data_service=data_service,
        calendar=calendar,
        start=start,
        end=end,
        timeframe=timeframe,
        source=source,
        warmup_bars_count=warmup_bars_count,
    )

    # Resolve expected trading sessions between start and end using preloaded closures
    expected_sessions: list[date] = []
    curr = start
    while curr <= end:
        if is_trading_session(curr, calendar=calendar, manifest=manifest, closures=cache.closures):
            expected_sessions.append(curr)
        curr += timedelta(days=1)

    report = ReadinessReport(
        start=start,
        end=end,
        group=group,
        as_of=as_of or start.isoformat(),
        universe_hash=universe_hash,
        members=list(symbols),
    )

    remed_commands_set: set[str] = set()

    for sym in symbols:
        sym_rep = check_symbol_readiness(
            symbol=sym,
            data_service=data_service,
            manifest=manifest,
            calendar=calendar,
            expected_sessions=expected_sessions,
            start=start,
            end=end,
            timeframe=timeframe,
            source=source,
            warmup_bars_count=warmup_bars_count,
            group=group,
            params=params,
            adjust=adjust,
            _cache=cache,
        )
        report.symbol_reports[sym] = sym_rep

        for warn in sym_rep.warnings:
            fix = sym_rep.warning_cleanup_commands[0] if sym_rep.warning_cleanup_commands else ""
            report.warnings.append({"symbol": sym, "warning": warn, "fix": fix})

        if sym_rep.is_ready:
            report.with_data.append(sym)
        else:
            reason = sym_rep.primary_skip_reason or "unknown"
            report.skipped.append({"symbol": sym, "reason": reason})
            for prob in sym_rep.problems:
                fix_cmd = sym_rep.fix_commands[0] if sym_rep.fix_commands else ""
                report.problems.append(
                    {
                        "symbol": sym,
                        "problem": prob,
                        "fix": fix_cmd,
                    }
                )
            for cmd in sym_rep.fix_commands:
                remed_commands_set.add(cmd)

    total = len(symbols)
    ready_count = len(report.with_data)
    skipped_count = len(report.skipped)

    report.coverage_pct = round((ready_count / total * 100.0), 2) if total > 0 else 0.0
    report.missing_pct = round((skipped_count / total * 100.0), 2) if total > 0 else 0.0
    report.remediation_commands = sorted(list(remed_commands_set))

    return report
