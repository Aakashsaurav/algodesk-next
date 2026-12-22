"""Tests for M8-10b per-run backtest bar cache in DataServiceScreenAdapter."""

from __future__ import annotations

import random
import time
import tracemalloc
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.api.errors import NotSupported
from algodesk.api.kinds import Mode
from algodesk.api.market import Bar, CoverageStatus, DataGap, DataSlice, InstrumentId, SeriesKey
from algodesk.api.screens import ScreenBars, ScreenRefusal, SkipReason
from algodesk.data.manifest import CoverageDayRecord, DataManifest
from algodesk.data.service import DataService
from algodesk.data.store import BarStore
from algodesk.ops.screens import (
    DataServiceScreenAdapter,
    _BarSeriesCacheEntry,
    _dt_to_us,
    _us_to_dt,
    build_screen_runner,
)
from algodesk.screens.models import TomlScreenModel
from algodesk.screens.runner import ScreenRunner

IST = ZoneInfo("Asia/Kolkata")


def _make_daily_bars(
    symbol: str,
    days: list[date],
    *,
    base_price: float = 100.0,
    garbage_after: date | None = None,
) -> tuple[Bar, ...]:
    inst = InstrumentId(f"NSE:EQ:{symbol}")
    out: list[Bar] = []
    for idx, d in enumerate(days):
        s_ts = datetime.combine(d, dt_time(9, 15), tzinfo=IST).astimezone(UTC)
        e_ts = datetime.combine(d, dt_time(15, 30), tzinfo=IST).astimezone(UTC)
        if garbage_after is not None and d > garbage_after:
            price = 999_999.0 + idx * 10_000.0
            out.append(
                Bar.create_unchecked(
                    inst, "1d", s_ts, e_ts, price, price + 500.0, price - 500.0, price, 999_999_999
                )
            )
        else:
            p = base_price + idx * 0.5
            out.append(
                Bar.create_unchecked(
                    inst, "1d", s_ts, e_ts, p, p + 2.0, p - 1.5, p + 0.75, 1000 + idx
                )
            )
    return tuple(out)


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


class _FakeManifest:
    def __init__(self, days_by_ds: dict[str, list[CoverageDayRecord]]) -> None:
        self._days = days_by_ds

    def get_coverage_days(
        self,
        dataset_id: str,
        start_day: str | None = None,
        end_day: str | None = None,
    ) -> list[CoverageDayRecord]:
        recs = list(self._days.get(dataset_id, []))
        if start_day:
            recs = [r for r in recs if r.day >= start_day]
        if end_day:
            recs = [r for r in recs if r.day <= end_day]
        recs.sort(key=lambda r: r.day)
        return recs


class _FakeDataService:
    def __init__(
        self,
        bars_by_key: dict[tuple[str, str, str], tuple[Bar, ...]],
        *,
        gaps_by_key: dict[tuple[str, str, str], tuple[DataGap, ...]] | None = None,
        manifest: _FakeManifest | None = None,
        raise_on_key: dict[tuple[str, str, str], Exception] | None = None,
    ) -> None:
        self._bars_by_key = bars_by_key
        self._gaps_by_key = gaps_by_key or {}
        self._raise_on_key = raise_on_key or {}
        self._exchange_tz = IST
        self._default_source = "upstox"
        self.calls: list[tuple[SeriesKey, datetime, datetime, str, bool]] = []
        self._store = SimpleNamespace(
            manifest=manifest,
            dataset_id=lambda k: f"bars:{k.source}:{k.timeframe}:{k.instrument}:{k.adjustment}",
        )

    def get(
        self,
        series: SeriesKey,
        start: datetime,
        end: datetime,
        download: str = "raw",
        adjust: str | None = "splits",
        fill_only: bool = False,
        source: str | None = None,
        accept_unverified: bool = False,
        cache_only: bool = True,
        columns: tuple[str, ...] | None = None,
    ) -> DataSlice:
        self.calls.append((series, start, end, str(adjust), accept_unverified))
        lookup = (str(series.instrument), str(adjust), str(series.source))
        if lookup in self._raise_on_key:
            raise self._raise_on_key[lookup]
        all_bars = self._bars_by_key.get(lookup, ())
        s_d = start.astimezone(IST).date()
        e_d = end.astimezone(IST).date()
        sliced = tuple(b for b in all_bars if s_d <= b.start_ts.astimezone(IST).date() <= e_d)
        all_gaps = self._gaps_by_key.get(lookup, ())
        gaps = tuple(g for g in all_gaps if s_d <= g.day <= e_d)
        return DataSlice(
            key=series,
            start=start,
            end=end,
            bars=sliced,
            gaps=gaps,
            source=series.source,
            adjustment=download,
            provenance={"source": series.source, "adjust": adjust},
        )


def _window_utc(start_d: date, end_d: date) -> tuple[datetime, datetime]:
    return (
        datetime.combine(start_d, dt_time(0, 0), tzinfo=IST).astimezone(UTC),
        datetime.combine(end_d, dt_time(23, 59, 59), tzinfo=IST).astimezone(UTC),
    )


def _cov_records(
    ds_id: str, days: list[date], status: CoverageStatus = CoverageStatus.COMPLETE
) -> dict[str, list[CoverageDayRecord]]:
    now_iso = datetime.now(UTC).isoformat()
    return {
        ds_id: [
            CoverageDayRecord(
                dataset_id=ds_id,
                day=d.isoformat(),
                status=str(status),
                rows=1,
                expected_rows=1,
                part_path="",
                fetched_at=now_iso,
            )
            for d in days
        ]
    }


def _seed_store(
    tmp_path: Path, symbols: list[str], days: list[date]
) -> tuple[DataService, BarStore, DataManifest]:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    store = BarStore(data_dir, manifest)
    for idx, sym in enumerate(symbols):
        inst = InstrumentId(f"NSE:EQ:{sym}")
        key = SeriesKey(
            instrument=inst, kind="bars", timeframe="1d", adjustment="raw", source="upstox"
        )
        bars = _make_daily_bars(sym, days, base_price=100.0 + idx)
        store.commit(key, list(bars))
    ds = DataService(
        sources={},
        default_source="upstox",
        store=store,
        limiter=None,
        calendar=None,
        params=None,
    )
    return ds, store, manifest


def test_cached_equals_uncached_random_as_of_sequence() -> None:
    days = _trading_days(date(2023, 1, 2), 200)
    ds_id = "bars:upstox:1d:NSE:EQ:RELIANCE:raw"
    bars = _make_daily_bars("RELIANCE", days)
    manifest = _FakeManifest(_cov_records(ds_id, days))
    ds_u = _FakeDataService({("NSE:EQ:RELIANCE", "splits", "upstox"): bars}, manifest=manifest)
    ds_c = _FakeDataService({("NSE:EQ:RELIANCE", "splits", "upstox"): bars}, manifest=manifest)

    uncached = DataServiceScreenAdapter(ds_u, cache_bars=False)
    cached = DataServiceScreenAdapter(ds_c, cache_bars=True)

    rng = random.Random(42)
    indices = [rng.randint(60, len(days) - 1) for _ in range(30)]
    for idx in indices:
        s_dt, e_dt = _window_utc(days[idx - 50], days[idx])
        r_u = uncached.get_bars("RELIANCE", "1d", s_dt, e_dt, adjust="splits")
        r_c = cached.get_bars("RELIANCE", "1d", s_dt, e_dt, adjust="splits")
        assert isinstance(r_u, ScreenBars) and isinstance(r_c, ScreenBars)
        assert r_c.bars == r_u.bars
        assert r_c.provenance == r_u.provenance

    assert len(ds_c.calls) == 1
    assert cached.cache_misses == 1
    assert cached.cache_hits == 29
    assert len(ds_u.calls) == 30


def test_no_lookahead_garbage_after_as_of() -> None:
    days = _trading_days(date(2023, 1, 2), 120)
    as_of = days[80]
    ds_id = "bars:upstox:1d:NSE:EQ:TCS:raw"
    manifest = _FakeManifest(_cov_records(ds_id, days))
    clean_bars = _make_daily_bars("TCS", days, base_price=3500.0)
    garbage_bars = _make_daily_bars("TCS", days, base_price=3500.0, garbage_after=as_of)

    ds_clean = _FakeDataService({("NSE:EQ:TCS", "splits", "upstox"): clean_bars}, manifest=manifest)
    ds_garbage = _FakeDataService(
        {("NSE:EQ:TCS", "splits", "upstox"): garbage_bars}, manifest=manifest
    )

    ad_clean = DataServiceScreenAdapter(ds_clean, cache_bars=True)
    ad_garbage = DataServiceScreenAdapter(ds_garbage, cache_bars=True)

    s_dt, e_dt = _window_utc(days[10], as_of)
    r_clean = ad_clean.get_bars("TCS", "1d", s_dt, e_dt, adjust="splits")
    r_garbage = ad_garbage.get_bars("TCS", "1d", s_dt, e_dt, adjust="splits")

    assert isinstance(r_clean, ScreenBars) and isinstance(r_garbage, ScreenBars)
    assert r_garbage.bars == r_clean.bars
    assert all(b.start_ts.astimezone(IST).date() <= as_of for b in r_garbage.bars)
    assert max(b.close for b in r_garbage.bars) < 10_000.0


def test_skip_reason_gap_in_window_matches_uncached() -> None:
    days = _trading_days(date(2024, 1, 2), 60)
    gap_day = days[30]
    bars = _make_daily_bars("INFY", [d for d in days if d != gap_day])
    gap = DataGap(day=gap_day, status=CoverageStatus.MISSING, reason="missing")
    ds_id = "bars:upstox:1d:NSE:EQ:INFY:raw"
    manifest = _FakeManifest(_cov_records(ds_id, [d for d in days if d != gap_day]))
    data = {("NSE:EQ:INFY", "splits", "upstox"): bars}
    gaps = {("NSE:EQ:INFY", "splits", "upstox"): (gap,)}

    u = DataServiceScreenAdapter(_FakeDataService(data, gaps_by_key=gaps, manifest=manifest))
    c = DataServiceScreenAdapter(
        _FakeDataService(data, gaps_by_key=gaps, manifest=manifest), cache_bars=True
    )

    # First call strictly before gap succeeds and warms cache
    s1, e1 = _window_utc(days[0], days[20])
    assert isinstance(u.get_bars("INFY", "1d", s1, e1), ScreenBars)
    assert isinstance(c.get_bars("INFY", "1d", s1, e1), ScreenBars)

    # Second call includes gap_day -> identical GAP_IN_WINDOW refusal
    s2, e2 = _window_utc(days[10], days[40])
    ru = u.get_bars("INFY", "1d", s2, e2)
    rc = c.get_bars("INFY", "1d", s2, e2)
    assert isinstance(ru, ScreenRefusal) and isinstance(rc, ScreenRefusal)
    assert rc.reason == SkipReason.GAP_IN_WINDOW
    assert rc == ru


def test_skip_reason_no_data_matches_uncached() -> None:
    days = _trading_days(date(2024, 1, 2), 10)
    s_dt, e_dt = _window_utc(days[0], days[-1])
    u = DataServiceScreenAdapter(_FakeDataService({}))
    c = DataServiceScreenAdapter(_FakeDataService({}), cache_bars=True)

    ru = u.get_bars("EMPTY", "1d", s_dt, e_dt)
    rc = c.get_bars("EMPTY", "1d", s_dt, e_dt)
    assert isinstance(ru, ScreenRefusal) and isinstance(rc, ScreenRefusal)
    assert rc.reason == SkipReason.NO_DATA
    assert rc == ru


def test_skip_reason_insufficient_history_matches_uncached() -> None:
    days = _trading_days(date(2024, 1, 2), 15)
    bars = _make_daily_bars("SHORT", days)
    ds_id = "bars:upstox:1d:NSE:EQ:SHORT:raw"
    manifest = _FakeManifest(_cov_records(ds_id, days))
    data = {("NSE:EQ:SHORT", "splits", "upstox"): bars}

    screen = TomlScreenModel.model_validate(
        {
            "name": "short_test",
            "timeframe": "1d",
            "adjust": "splits",
            "require": [
                {
                    "left": {"field": "close"},
                    "op": ">",
                    "right": {"ind": "sma", "period": 50},
                }
            ],
        }
    )

    class _DummyResolver:
        def get_indicator(self, name: str, **params: Any) -> Any:
            return SimpleNamespace(
                name=name, warmup=int(params.get("period", 1)), compute=lambda b: []
            )

    r_u = ScreenRunner(
        data_reader=DataServiceScreenAdapter(_FakeDataService(data, manifest=manifest)),
        indicator_resolver=_DummyResolver(),
    )
    r_c = ScreenRunner(
        data_reader=DataServiceScreenAdapter(
            _FakeDataService(data, manifest=manifest), cache_bars=True
        ),
        indicator_resolver=_DummyResolver(),
    )
    res_u = r_u.run(screen=screen, symbols=["SHORT"], as_of=days[-1])
    res_c = r_c.run(screen=screen, symbols=["SHORT"], as_of=days[-1])
    assert res_c.skipped == res_u.skipped
    assert res_c.skipped[0][1] == SkipReason.INSUFFICIENT_HISTORY


def test_skip_reason_adjustment_refused_matches_uncached() -> None:
    days = _trading_days(date(2024, 1, 2), 10)
    s_dt, e_dt = _window_utc(days[0], days[-1])
    err = {
        ("NSE:EQ:BAD", "total", "upstox"): NotSupported(what="bad adjust", where="test", fix="fix")
    }
    u = DataServiceScreenAdapter(_FakeDataService({}, raise_on_key=err))
    ds_c = _FakeDataService({}, raise_on_key=err)
    c = DataServiceScreenAdapter(ds_c, cache_bars=True)

    ru = u.get_bars("BAD", "1d", s_dt, e_dt, adjust="total")
    rc = c.get_bars("BAD", "1d", s_dt, e_dt, adjust="total")
    assert isinstance(ru, ScreenRefusal) and isinstance(rc, ScreenRefusal)
    assert rc.reason == SkipReason.ADJUSTMENT_REFUSED
    assert rc == ru
    # Exceptions are not cached
    rc2 = c.get_bars("BAD", "1d", s_dt, e_dt, adjust="total")
    assert isinstance(rc2, ScreenRefusal) and len(ds_c.calls) == 2


def test_cache_key_isolates_instrument_adjust_source() -> None:
    days = _trading_days(date(2024, 1, 2), 20)
    s_dt, e_dt = _window_utc(days[0], days[-1])
    bars_a = _make_daily_bars("SYM_A", days, base_price=100.0)
    bars_b = _make_daily_bars("SYM_B", days, base_price=500.0)
    ds = _FakeDataService(
        {
            ("NSE:EQ:SYM_A", "splits", "upstox"): bars_a,
            ("NSE:EQ:SYM_A", "total", "upstox"): bars_b,
            ("NSE:EQ:SYM_B", "splits", "upstox"): bars_b,
        }
    )
    ad = DataServiceScreenAdapter(ds, cache_bars=True)
    ra_splits = ad.get_bars("SYM_A", "1d", s_dt, e_dt, adjust="splits")
    ra_total = ad.get_bars("SYM_A", "1d", s_dt, e_dt, adjust="total")
    rb_splits = ad.get_bars("SYM_B", "1d", s_dt, e_dt, adjust="splits")
    ra_unver = ad.get_bars("SYM_A", "1d", s_dt, e_dt, adjust="splits", accept_unverified=True)

    assert isinstance(ra_splits, ScreenBars) and ra_splits.bars[0].open == 100.0
    assert isinstance(ra_total, ScreenBars) and ra_total.bars[0].open == 500.0
    assert isinstance(rb_splits, ScreenBars) and rb_splits.bars[0].open == 500.0
    assert isinstance(ra_unver, ScreenBars)
    assert len(ds.calls) == 4
    assert ad.cache_misses == 4


def test_cache_reads_once_per_symbol_with_manifest_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(date(2024, 1, 2), 80)
    symbols = ["AAA", "BBB", "CCC"]
    ds, _store, _manifest = _seed_store(tmp_path, symbols, days)
    calls = 0
    orig_get = DataService.get

    def _counting_get(self: DataService, *args: Any, **kwargs: Any) -> DataSlice:
        nonlocal calls
        calls += 1
        return orig_get(self, *args, **kwargs)

    monkeypatch.setattr(DataService, "get", _counting_get)
    ad = DataServiceScreenAdapter(ds, cache_bars=True)

    for end_idx in (30, 45, 60, 79):
        s_dt, e_dt = _window_utc(days[end_idx - 25], days[end_idx])
        for sym in symbols:
            res = ad.get_bars(sym, "1d", s_dt, e_dt, adjust="splits")
            assert isinstance(res, ScreenBars)
            assert len(res.bars) == 26

    assert calls == len(symbols)
    assert ad.cache_misses == len(symbols)
    assert ad.cache_hits == len(symbols) * 3


def test_cache_expands_on_wider_window_without_manifest() -> None:
    days = _trading_days(date(2024, 1, 2), 50)
    bars = _make_daily_bars("EXP", days)
    ds = _FakeDataService({("NSE:EQ:EXP", "splits", "upstox"): bars}, manifest=None)
    ad = DataServiceScreenAdapter(ds, cache_bars=True)

    s1, e1 = _window_utc(days[10], days[25])
    r1 = ad.get_bars("EXP", "1d", s1, e1)
    assert isinstance(r1, ScreenBars) and len(r1.bars) == 16

    s2, e2 = _window_utc(days[15], days[20])
    r2 = ad.get_bars("EXP", "1d", s2, e2)
    assert isinstance(r2, ScreenBars) and len(r2.bars) == 6
    assert ad.cache_hits == 1

    s3, e3 = _window_utc(days[5], days[40])
    r3 = ad.get_bars("EXP", "1d", s3, e3)
    assert isinstance(r3, ScreenBars) and len(r3.bars) == 36
    assert ad.cache_misses == 2


def test_default_adapter_and_build_screen_runner_never_cache() -> None:
    ds = _FakeDataService({})
    ad = DataServiceScreenAdapter(ds)
    assert ad._cache_bars is False

    rt = SimpleNamespace(
        plugins=SimpleNamespace(list=lambda: []),
        params=None,
        paths=SimpleNamespace(data=Path("nonexistent")),
    )
    runner = build_screen_runner(rt, data_service=ds)  # type: ignore[arg-type]
    assert isinstance(runner.data_reader, DataServiceScreenAdapter)
    assert runner.data_reader._cache_bars is False


def test_paper_shadow_live_and_screen_cli_never_cache() -> None:
    runner_src = Path("src/algodesk/engine/runner.py").read_text(encoding="utf-8")
    assert "cache_bars=(self.mode == Mode.BACKTEST)" in runner_src
    assert runner_src.count("cache_bars=") == 1

    cli_screen_src = Path("src/algodesk/cli/screen.py").read_text(encoding="utf-8")
    assert "cache_bars=True" not in cli_screen_src

    cli_campaign_src = Path("src/algodesk/cli/campaign.py").read_text(encoding="utf-8")
    assert "cache_bars=True" not in cli_campaign_src

    assert Mode.RESEARCH != Mode.BACKTEST
    assert Mode.PAPER != Mode.BACKTEST
    assert Mode.LIVE != Mode.BACKTEST


def test_memory_bound_500_symbols_1000_bars_under_100mb() -> None:
    base = datetime(2021, 1, 1, 3, 45, tzinfo=UTC)
    cache: dict[str, _BarSeriesCacheEntry] = {}
    tracemalloc.start()
    try:
        for i in range(500):
            inst = InstrumentId(f"NSE:EQ:SYM{i:03d}")
            bars = tuple(
                Bar.create_unchecked(
                    inst,
                    "1d",
                    base + timedelta(days=d),
                    base + timedelta(days=d, hours=6, minutes=15),
                    100.0 + d,
                    105.0 + d,
                    99.0 + d,
                    102.0 + d,
                    10_000 + d,
                )
                for d in range(1000)
            )
            cache[str(inst)] = _BarSeriesCacheEntry.from_bars(
                instrument=inst,
                timeframe="1d",
                covered_start=base,
                covered_end=base + timedelta(days=999),
                bars=bars,
                gaps=(),
                provenance={},
                exch_tz=IST,
            )
        cur, _peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(cache) == 500
    assert cur < 100 * 1024 * 1024, f"Cache used {cur / (1024 * 1024):.2f} MB (>= 100 MB)"


def test_second_evaluation_500_symbols_at_least_10x_faster(tmp_path: Path) -> None:
    days = _trading_days(date(2024, 1, 2), 60)
    symbols = [f"S{i:03d}" for i in range(500)]
    ds, _store, _manifest = _seed_store(tmp_path, symbols, days)
    ad = DataServiceScreenAdapter(ds, cache_bars=True)
    s_dt, e_dt = _window_utc(days[10], days[59])

    t0 = time.perf_counter()
    for sym in symbols:
        res = ad.get_bars(sym, "1d", s_dt, e_dt, adjust="splits")
        assert isinstance(res, ScreenBars)
    t_first = time.perf_counter() - t0

    t1 = time.perf_counter()
    for sym in symbols:
        res = ad.get_bars(sym, "1d", s_dt, e_dt, adjust="splits")
        assert isinstance(res, ScreenBars)
    t_second = time.perf_counter() - t1

    assert ad.cache_misses == 500
    assert ad.cache_hits == 500
    assert t_second * 10.0 <= t_first, (
        f"Expected >=10x speedup; first={t_first:.3f}s second={t_second:.3f}s"
    )


def test_microsecond_roundtrip_and_flags_exact() -> None:
    ts = datetime(2024, 6, 15, 9, 15, 30, 123456, tzinfo=UTC)
    assert _us_to_dt(_dt_to_us(ts)) == ts

    inst = InstrumentId("NSE:EQ:ROUND")
    bar = Bar.create_unchecked(
        inst,
        "1d",
        ts,
        ts + timedelta(hours=6),
        123.456789,
        125.987654,
        120.111222,
        124.333444,
        987654,
        complete=True,
        synthetic=True,
    )
    entry = _BarSeriesCacheEntry.from_bars(
        instrument=inst,
        timeframe="1d",
        covered_start=ts - timedelta(days=1),
        covered_end=ts + timedelta(days=1),
        bars=(bar,),
        gaps=(),
        provenance={"k": "v"},
        exch_tz=IST,
    )
    sliced = entry.slice_bars(ts - timedelta(days=1), ts + timedelta(days=1), IST)
    assert sliced == (bar,)
