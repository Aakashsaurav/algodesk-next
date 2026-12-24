"""Tests for M8-12: bulk readiness check speed, equivalence, and concise CLI output."""

from __future__ import annotations

import random
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from algodesk.api.manifest import PluginManifest
from algodesk.api.market import Bar, CoverageStatus, InstrumentId, SeriesKey
from algodesk.cli import app
from algodesk.data.layout import dataset_id_for_key
from algodesk.data.manifest import (
    CoverageDayRecord,
    DataManifest,
    DatasetRecord,
    QuarantineRecord,
)
from algodesk.data.readiness import (
    check_backtest_readiness,
    check_symbol_readiness,
    resolve_backtest_series,
)
from algodesk.data.service import DataService
from algodesk.data.store import BarStore

runner = CliRunner()


class _FakeSrc:
    def __init__(self) -> None:
        self.manifest = PluginManifest(
            name="upstox",
            version="1.0.0",
            kind="broker",
            api_version=1,
            entry="fake:Broker",
            capabilities={"history": True},
            retention={"1d": 36500},
            max_span={"1d": 3650},
            candles_adjustment_basis="splits",
        )

    def history(self, key: SeriesKey, start: datetime, end: datetime) -> list[Bar]:
        return []

    def instruments(self) -> list[Any]:
        return []

    def stream(self, insts: Any) -> Any:
        raise NotImplementedError


class _FakeCal:
    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5


def _trading_days(start: date, end: date) -> list[date]:
    days: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _make_bar(inst: InstrumentId, d: date, price: float = 100.0) -> Bar:
    return Bar(
        instrument=inst,
        timeframe="1d",
        start_ts=datetime(d.year, d.month, d.day, 3, 45, tzinfo=UTC),
        end_ts=datetime(d.year, d.month, d.day, 10, 0, tzinfo=UTC),
        open=price,
        high=price + 2.0,
        low=price - 1.0,
        close=price + 1.0,
        volume=1000,
        complete=True,
        synthetic=False,
    )


def _make_setup(tmp_path: Path) -> tuple[DataService, DataManifest, _FakeCal]:
    data_dir = tmp_path / "data"
    m_path = data_dir / "state" / "data_manifest.db"
    m_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = DataManifest(m_path)
    store = BarStore(data_dir=data_dir, manifest=manifest)
    ds = DataService(sources={"upstox": _FakeSrc()}, default_source="upstox", store=store)
    return ds, manifest, _FakeCal()


def _populate_symbol_complete(
    store: BarStore,
    manifest: DataManifest,
    sym: str,
    days: list[date],
    *,
    adjustment: str = "raw",
    add_alt_series: bool = False,
) -> str:
    inst = InstrumentId(sym)
    key = SeriesKey(inst, "bars", "1d", adjustment, "upstox")
    ds_id = dataset_id_for_key(key)
    manifest.record_dataset(
        DatasetRecord(
            dataset_id=ds_id,
            instrument=sym,
            kind="bars",
            timeframe="1d",
            adjustment=adjustment,
            source="upstox",
            schema_version=1,
            created_at="2025-01-01T00:00:00Z",
        )
    )
    store.commit(key, [_make_bar(inst, d) for d in days])
    manifest.record_coverage_days(
        [
            CoverageDayRecord(
                dataset_id=ds_id,
                day=d.isoformat(),
                status=str(CoverageStatus.COMPLETE),
                rows=1,
                expected_rows=1,
                part_path="part.parquet",
                fetched_at=f"{d.isoformat()}T16:00:00Z",
                note="",
            )
            for d in days
        ]
    )
    if add_alt_series:
        alt_adj = "adjusted" if adjustment == "raw" else "raw"
        alt_key = SeriesKey(inst, "bars", "1d", alt_adj, "upstox")
        manifest.record_dataset(
            DatasetRecord(
                dataset_id=dataset_id_for_key(alt_key),
                instrument=sym,
                kind="bars",
                timeframe="1d",
                adjustment=alt_adj,
                source="upstox",
                schema_version=1,
                created_at="2025-01-01T00:00:00Z",
            )
        )
    return ds_id


def _run_uncached_per_symbol(
    symbols: list[str],
    start: date,
    end: date,
    ds: DataService,
    manifest: DataManifest,
    cal: _FakeCal,
    warmup_bars_count: int = 0,
    group: str | None = None,
) -> dict[str, Any]:
    expected = _trading_days(start, end)
    with_data: list[str] = []
    skipped: list[dict[str, str]] = []
    remed: set[str] = set()
    sym_reps: dict[str, Any] = {}
    for sym in symbols:
        sr = check_symbol_readiness(
            symbol=sym,
            data_service=ds,
            manifest=manifest,
            calendar=cal,
            expected_sessions=expected,
            start=start,
            end=end,
            timeframe="1d",
            source="upstox",
            warmup_bars_count=warmup_bars_count,
            group=group,
            _cache=None,
        )
        sym_reps[sym] = sr
        if sr.is_ready:
            with_data.append(sym)
        else:
            skipped.append({"symbol": sym, "reason": sr.primary_skip_reason or "unknown"})
            remed.update(sr.fix_commands)
    total = len(symbols)
    return {
        "with_data": with_data,
        "skipped": skipped,
        "coverage_pct": round((len(with_data) / total * 100.0), 2) if total else 0.0,
        "missing_pct": round((len(skipped) / total * 100.0), 2) if total else 0.0,
        "remediation_commands": sorted(remed),
        "symbol_reports": sym_reps,
    }


def _setup_cli_project(
    tmp_project: Path,
    run_name: str,
    symbols: list[str],
    start: str = "2025-01-06",
    end: str = "2025-01-08",
    max_missing_pct: float = 50.0,
) -> tuple[DataStorePlaceholder, DataManifest, BarStore]:
    runs_dir = tmp_project / "config" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    syms_toml = ", ".join(f'"{s}"' for s in symbols)
    (runs_dir / f"{run_name}.toml").write_text(
        f"""allocated_capital = 100000

[run]
name = "{run_name}"
mode = "backtest"

[backtest]
start = "{start}"
end = "{end}"
fidelity = "bar"
timeframe = "1d"
adjust = "splits"
warmup_bars = 0
max_missing_pct = {max_missing_pct}

[data_source]
plugin = "upstox"

[execution_venue]
plugin = "sim"
seed = 42

[fees]
schedule = "zerodha_nse"
fallback = "earliest"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "keychain"

[universe]
symbols = [{syms_toml}]
membership = "at_start"

[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
params = {{ timeframe = "1d", fast = 2, slow = 5, qty = 1, product = "CNC" }}
""",
        encoding="utf-8",
    )
    data_dir = tmp_project / "data"
    m_path = data_dir / "state" / "data_manifest.db"
    m_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = DataManifest(m_path)
    store = BarStore(data_dir=data_dir, manifest=manifest)
    return DataStorePlaceholder(data_dir), manifest, store


class DataStorePlaceholder:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir


def test_equivalence_bulk_vs_per_symbol_random_states(tmp_path: Path) -> None:
    """Bulk readiness matches uncached per-symbol path across random coverage states."""
    rng = random.Random(42)
    ds, manifest, cal = _make_setup(tmp_path)
    start = date(2025, 1, 6)
    end = date(2025, 1, 17)
    days = _trading_days(start, end)
    states = [
        "complete",
        "complete_alt",
        "missing_one",
        "pending",
        "non_final_empty",
        "final_empty_pre",
        "ghost",
        "quarantined",
        "no_data",
    ]
    symbols: list[str] = []
    for i in range(45):
        sym = f"NSE:EQ:RAND{i:02d}"
        symbols.append(sym)
        st = states[i % len(states)] if i < len(states) else rng.choice(states)
        inst = InstrumentId(sym)
        key = SeriesKey(inst, "bars", "1d", "raw", "upstox")
        ds_id = dataset_id_for_key(key)
        if st == "complete":
            _populate_symbol_complete(ds.store, manifest, sym, days)
        elif st == "complete_alt":
            _populate_symbol_complete(ds.store, manifest, sym, days, add_alt_series=True)
        elif st == "missing_one":
            subset = [d for d in days if d != days[len(days) // 2]]
            _populate_symbol_complete(ds.store, manifest, sym, subset)
        elif st == "pending":
            _populate_symbol_complete(ds.store, manifest, sym, days[:-1])
            manifest.record_coverage_day(
                CoverageDayRecord(
                    dataset_id=ds_id,
                    day=days[-1].isoformat(),
                    status=str(CoverageStatus.PENDING),
                    rows=0,
                    expected_rows=1,
                    part_path="",
                    fetched_at=f"{days[-1].isoformat()}T04:00:00Z",
                    note="",
                )
            )
        elif st == "non_final_empty":
            manifest.record_coverage_days(
                [
                    CoverageDayRecord(
                        dataset_id=ds_id,
                        day=d.isoformat(),
                        status=str(CoverageStatus.EMPTY),
                        rows=0,
                        expected_rows=0,
                        part_path="",
                        fetched_at=f"{d.isoformat()}T04:00:00Z",
                        note="",
                    )
                    for d in days
                ]
            )
        elif st == "final_empty_pre":
            _populate_symbol_complete(ds.store, manifest, sym, days[1:])
            manifest.record_coverage_day(
                CoverageDayRecord(
                    dataset_id=ds_id,
                    day=days[0].isoformat(),
                    status=str(CoverageStatus.EMPTY),
                    rows=0,
                    expected_rows=0,
                    part_path="",
                    fetched_at=f"{days[0].isoformat()}T16:00:00Z",
                    note="pre-listing",
                )
            )
        elif st == "ghost":
            manifest.record_coverage_days(
                [
                    CoverageDayRecord(
                        dataset_id=ds_id,
                        day=d.isoformat(),
                        status=str(CoverageStatus.COMPLETE),
                        rows=1,
                        expected_rows=1,
                        part_path="ghost.parquet",
                        fetched_at=f"{d.isoformat()}T16:00:00Z",
                        note="",
                    )
                    for d in days
                ]
            )
        elif st == "quarantined":
            _populate_symbol_complete(ds.store, manifest, sym, days)
            manifest.record_quarantine(
                QuarantineRecord(
                    id=f"q_{i}",
                    chunk=f"{sym} 1d",
                    reason="Bad bar",
                    report_path="r.json",
                    created="2025-01-10T00:00:00Z",
                )
            )

    new_rep = check_backtest_readiness(
        symbols=symbols,
        start=start,
        end=end,
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        timeframe="1d",
        source="upstox",
        warmup_bars_count=0,
        group="rand_grp",
    )
    old_rep = _run_uncached_per_symbol(
        symbols, start, end, ds, manifest, cal, warmup_bars_count=0, group="rand_grp"
    )

    assert new_rep.with_data == old_rep["with_data"]
    assert new_rep.skipped == old_rep["skipped"]
    assert new_rep.coverage_pct == old_rep["coverage_pct"]
    assert new_rep.missing_pct == old_rep["missing_pct"]
    assert new_rep.remediation_commands == old_rep["remediation_commands"]
    for sym in symbols:
        n_sr = new_rep.symbol_reports[sym]
        o_sr = old_rep["symbol_reports"][sym]
        assert n_sr.is_ready == o_sr.is_ready
        assert n_sr.primary_skip_reason == o_sr.primary_skip_reason
        assert n_sr.first_stored_day == o_sr.first_stored_day
        assert n_sr.last_stored_day == o_sr.last_stored_day
        assert n_sr.missing_sessions == o_sr.missing_sessions
        assert n_sr.pending_empty_days == o_sr.pending_empty_days
        assert n_sr.coverage_without_bars == o_sr.coverage_without_bars
        assert n_sr.quarantined_days == o_sr.quarantined_days
        assert n_sr.warnings == o_sr.warnings
        assert n_sr.fix_commands == o_sr.fix_commands


def test_500_symbols_fast_bounded_sql_zero_parquet_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """500-symbol cache finishes < 10s with <= 20 SQLite statements and 0 parquet opens."""
    ds, manifest, cal = _make_setup(tmp_path)
    start = date(2025, 1, 1)
    end = date(2025, 1, 31)
    days = _trading_days(start, end)
    symbols = [f"NSE:EQ:SYM{i:03d}" for i in range(500)]
    for i, sym in enumerate(symbols):
        _populate_symbol_complete(ds.store, manifest, sym, days, add_alt_series=(i % 3 == 0))

    sql_count = 0
    manifest._conn.set_trace_callback(lambda _s: _inc_nonlocal())

    def _inc_nonlocal() -> None:
        nonlocal sql_count
        sql_count += 1

    pq_opens = 0
    orig_read_table = pq.read_table
    orig_parquet_file = pq.ParquetFile

    def _count_read(*a: Any, **kw: Any) -> Any:
        nonlocal pq_opens
        pq_opens += 1
        return orig_read_table(*a, **kw)

    def _count_pf(*a: Any, **kw: Any) -> Any:
        nonlocal pq_opens
        pq_opens += 1
        return orig_parquet_file(*a, **kw)

    monkeypatch.setattr(pq, "read_table", _count_read)
    monkeypatch.setattr(pq, "ParquetFile", _count_pf)

    t0 = time.perf_counter()
    report = check_backtest_readiness(
        symbols=symbols,
        start=start,
        end=end,
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        timeframe="1d",
        source="upstox",
        warmup_bars_count=0,
        group="nifty500_tmp",
    )
    elapsed = time.perf_counter() - t0
    manifest._conn.set_trace_callback(None)

    assert len(report.with_data) == 500
    assert len(report.skipped) == 0
    assert len(report.warnings) == 167
    assert elapsed < 10.0, f"Expected < 10s, got {elapsed:.3f}s"
    assert sql_count <= 20, f"Expected <= 20 SQLite statements, got {sql_count}"
    assert pq_opens == 0, f"Expected 0 parquet opens, got {pq_opens}"


def test_warmup_fast_path_zero_parquet_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When manifest covers warmup range and parts cover it, warmup opens 0 parquet files."""
    ds, manifest, cal = _make_setup(tmp_path)
    pre_days = _trading_days(date(2024, 12, 1), date(2025, 1, 5))
    run_days = _trading_days(date(2025, 1, 6), date(2025, 1, 10))
    _populate_symbol_complete(ds.store, manifest, "NSE:EQ:WARMFAST", pre_days + run_days)

    pq_opens = 0
    orig_read_table = pq.read_table

    def _count_read(*a: Any, **kw: Any) -> Any:
        nonlocal pq_opens
        pq_opens += 1
        return orig_read_table(*a, **kw)

    monkeypatch.setattr(pq, "read_table", _count_read)
    rep = check_backtest_readiness(
        symbols=["NSE:EQ:WARMFAST"],
        start=date(2025, 1, 6),
        end=date(2025, 1, 10),
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        timeframe="1d",
        source="upstox",
        warmup_bars_count=10,
    )
    sr = rep.symbol_reports["NSE:EQ:WARMFAST"]
    assert sr.is_ready
    assert sr.warmup_bars_found >= 10
    assert pq_opens == 0


def test_warmup_fallback_reads_parquet_when_no_warmup_coverage(tmp_path: Path) -> None:
    """Without warmup coverage records, readiness falls back to parquet and finds bars."""
    ds, manifest, cal = _make_setup(tmp_path)
    inst = InstrumentId("NSE:EQ:WARMFB")
    key = SeriesKey(inst, "bars", "1d", "raw", "upstox")
    pre_days = _trading_days(date(2024, 12, 1), date(2025, 1, 5))
    run_days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    ds.store.commit(key, [_make_bar(inst, d) for d in pre_days + run_days])

    rep = check_backtest_readiness(
        symbols=[str(inst)],
        start=date(2025, 1, 6),
        end=date(2025, 1, 8),
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        timeframe="1d",
        source="upstox",
        warmup_bars_count=10,
    )
    sr = rep.symbol_reports[str(inst)]
    assert sr.is_ready
    assert sr.warmup_bars_found >= 10


def test_fallback_detects_coverage_without_bars_ghost(tmp_path: Path) -> None:
    """COMPLETE coverage row with no parts falls back to parquet and flags ghost day."""
    ds, manifest, cal = _make_setup(tmp_path)
    inst = InstrumentId("NSE:EQ:GHOST2")
    d = date(2025, 1, 6)
    ds_id = dataset_id_for_key(SeriesKey(inst, "bars", "1d", "raw", "upstox"))
    manifest.record_coverage_day(
        CoverageDayRecord(
            dataset_id=ds_id,
            day=d.isoformat(),
            status=str(CoverageStatus.COMPLETE),
            rows=1,
            expected_rows=1,
            part_path="missing.parquet",
            fetched_at="2025-01-06T16:00:00Z",
            note="",
        )
    )
    rep = check_backtest_readiness(
        symbols=[str(inst)],
        start=d,
        end=d,
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        warmup_bars_count=0,
    )
    sr = rep.symbol_reports[str(inst)]
    assert not sr.is_ready
    assert sr.primary_skip_reason == "coverage_without_bars"


def test_fallback_on_complete_row_with_zero_rows(tmp_path: Path) -> None:
    """COMPLETE coverage row with rows=0 forces parquet fallback rather than trusting manifest."""
    ds, manifest, cal = _make_setup(tmp_path)
    d = date(2025, 1, 6)
    inst = InstrumentId("NSE:EQ:ZERO")
    key = SeriesKey(inst, "bars", "1d", "raw", "upstox")
    ds_id = dataset_id_for_key(key)
    ds.store.commit(key, [_make_bar(inst, d)])
    manifest.record_coverage_day(
        CoverageDayRecord(
            dataset_id=ds_id,
            day=d.isoformat(),
            status=str(CoverageStatus.COMPLETE),
            rows=0,
            expected_rows=1,
            part_path="p.parquet",
            fetched_at="2025-01-06T16:00:00Z",
            note="",
        )
    )
    rep = check_backtest_readiness(
        symbols=[str(inst)],
        start=d,
        end=d,
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        warmup_bars_count=0,
    )
    assert rep.symbol_reports[str(inst)].is_ready
    assert rep.symbol_reports[str(inst)].first_stored_day == d


def test_fallback_when_expected_session_absent_from_cov_map(tmp_path: Path) -> None:
    """Partial coverage map falls back to parquet so stored bars without coverage still pass."""
    ds, manifest, cal = _make_setup(tmp_path)
    days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    inst = InstrumentId("NSE:EQ:PARTCOV")
    key = SeriesKey(inst, "bars", "1d", "raw", "upstox")
    ds_id = dataset_id_for_key(key)
    ds.store.commit(key, [_make_bar(inst, d) for d in days])
    manifest.record_coverage_day(
        CoverageDayRecord(
            dataset_id=ds_id,
            day=days[0].isoformat(),
            status=str(CoverageStatus.COMPLETE),
            rows=1,
            expected_rows=1,
            part_path="p.parquet",
            fetched_at="2025-01-06T16:00:00Z",
            note="",
        )
    )
    rep = check_backtest_readiness(
        symbols=[str(inst)],
        start=days[0],
        end=days[-1],
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        warmup_bars_count=0,
    )
    assert rep.symbol_reports[str(inst)].is_ready


def test_manifest_get_dataset_ids_with_coverage(tmp_path: Path) -> None:
    """get_dataset_ids_with_coverage returns distinct dataset IDs for requested statuses."""
    _, manifest, _ = _make_setup(tmp_path)
    manifest.record_coverage_days(
        [
            CoverageDayRecord("ds_a", "2025-01-06", "COMPLETE", 1, 1, "p", "t", ""),
            CoverageDayRecord("ds_a", "2025-01-07", "COMPLETE", 1, 1, "p", "t", ""),
            CoverageDayRecord("ds_b", "2025-01-06", "EMPTY", 0, 0, "", "t", ""),
            CoverageDayRecord("ds_c", "2025-01-06", "MISSING", 0, 1, "", "t", ""),
        ]
    )
    ids = manifest.get_dataset_ids_with_coverage()
    assert "ds_a" in ids
    assert "ds_b" in ids
    assert "ds_c" not in ids


def test_resolve_backtest_series_cached_matches_uncached(tmp_path: Path) -> None:
    """resolve_backtest_series produces identical result and warnings with or without cache."""
    from algodesk.data.readiness import _build_readiness_cache

    ds, manifest, cal = _make_setup(tmp_path)
    days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    _populate_symbol_complete(ds.store, manifest, "NSE:EQ:SER1", days, add_alt_series=True)
    cache = _build_readiness_cache(
        ["NSE:EQ:SER1"],
        manifest,
        ds,
        cal,
        date(2025, 1, 6),
        date(2025, 1, 8),
        "1d",
        "upstox",
        0,
    )
    r_uncached = resolve_backtest_series("NSE:EQ:SER1", manifest=manifest, store=ds.store)
    r_cached = resolve_backtest_series(
        "NSE:EQ:SER1", manifest=manifest, store=ds.store, _cache=cache
    )
    assert r_cached == r_uncached
    assert any("other series exist" in w for w in r_cached.warnings)


def test_backtest_check_cli_compact_all_ok_and_grouped_warnings(tmp_project: Path) -> None:
    """Default output omits OK rows and groups 'other series exist' warnings into one line."""
    syms = ["NSE:EQ:OK1", "NSE:EQ:OK2", "NSE:EQ:OK3"]
    _, manifest, store = _setup_cli_project(tmp_project, "m812_ok", syms)
    days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    for s in syms:
        _populate_symbol_complete(store, manifest, s, days, add_alt_series=True)

    res = runner.invoke(app, ["--root", str(tmp_project), "backtest", "check", "m812_ok"])
    assert res.exit_code == 0
    assert "All 3 symbols OK" in res.stdout
    assert "3 symbols: other series exist, not used by this run" in res.stdout
    assert "e.g. NSE:EQ:OK1" in res.stdout
    # OK2 and OK3 should not be listed individually in default output
    assert "NSE:EQ:OK2" not in res.stdout
    assert "NSE:EQ:OK3" not in res.stdout


def test_backtest_check_cli_verbose_shows_full_table_and_warnings(tmp_project: Path) -> None:
    """--verbose prints every symbol row and every individual warning."""
    syms = ["NSE:EQ:OK1", "NSE:EQ:OK2", "NSE:EQ:OK3"]
    _, manifest, store = _setup_cli_project(tmp_project, "m812_verb", syms)
    days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    for s in syms:
        _populate_symbol_complete(store, manifest, s, days, add_alt_series=True)

    res = runner.invoke(
        app, ["--root", str(tmp_project), "backtest", "check", "m812_verb", "--verbose"]
    )
    assert res.exit_code == 0
    for s in syms:
        assert s in res.stdout
    assert res.stdout.count("1 other series exist, not used by this run") == 3


def test_backtest_check_cli_mixed_shows_only_non_ok_in_table(tmp_project: Path) -> None:
    """When some symbols fail, default output lists only non-OK symbols in the table."""
    syms = ["NSE:EQ:GOOD", "NSE:EQ:BAD"]
    _, manifest, store = _setup_cli_project(tmp_project, "m812_mix", syms, max_missing_pct=60.0)
    days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    _populate_symbol_complete(store, manifest, "NSE:EQ:GOOD", days)

    res = runner.invoke(app, ["--root", str(tmp_project), "backtest", "check", "m812_mix"])
    assert res.exit_code == 0
    assert "NSE:EQ:BAD" in res.stdout
    assert "SKIPPED" in res.stdout
    assert "NSE:EQ:GOOD" not in res.stdout
    assert "With Data: 1" in res.stdout
    assert "Missing: 50.0%" in res.stdout


def test_manifest_alias_resolved_identically_with_cache(tmp_path: Path) -> None:
    """Alias registered in manifest resolves identically via bulk cache and uncached lookup."""
    ds, manifest, cal = _make_setup(tmp_path)
    days = _trading_days(date(2025, 1, 6), date(2025, 1, 8))
    _populate_symbol_complete(ds.store, manifest, "NSE:EQ:NEWNAME", days)
    manifest.add_alias("NSE:EQ:OLDNAME", "NSE:EQ:NEWNAME")

    rep_bulk = check_backtest_readiness(
        symbols=["NSE:EQ:OLDNAME"],
        start=date(2025, 1, 6),
        end=date(2025, 1, 8),
        data_service=ds,
        manifest=manifest,
        calendar=cal,
        warmup_bars_count=0,
    )
    rep_old = _run_uncached_per_symbol(
        ["NSE:EQ:OLDNAME"], date(2025, 1, 6), date(2025, 1, 8), ds, manifest, cal
    )
    assert rep_bulk.symbol_reports["NSE:EQ:OLDNAME"].instrument_id == "NSE:EQ:NEWNAME"
    assert (
        rep_bulk.symbol_reports["NSE:EQ:OLDNAME"].is_ready
        == rep_old["symbol_reports"]["NSE:EQ:OLDNAME"].is_ready
    )
