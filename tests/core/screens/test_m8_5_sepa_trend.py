"""Tests for M8-5: FeatureView lag, warm-up derivation, and sepa_trend_py screen."""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest
from plugins.indicators.builtin.plugin import BuiltinIndicatorsPlugin
from plugins.screens.sepa_trend_py.config_schema import SepaTrendConfig
from plugins.screens.sepa_trend_py.plugin import SepaTrendPyPlugin

from algodesk.api.conformance import screen_problems
from algodesk.api.manifest import parse_manifest
from algodesk.api.market import Bar
from algodesk.api.screens import ScreenBars, ScreenRefusal, SkipReason
from algodesk.screens.features import (
    InMemoryFeatureView,
    InMemorySymbolFeatureView,
    build_feature_view,
)
from algodesk.screens.models import OperandModel, RequireRule, TomlScreenModel
from algodesk.screens.runner import ScreenRunner, _compute_max_warmup


class FakeBuiltinResolver:
    def get_indicator(self, name: str, **params: Any) -> Any:
        return BuiltinIndicatorsPlugin.get_indicator(name, **params)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bars(
    closes: Sequence[float],
    *,
    highs: Sequence[float] | None = None,
    lows: Sequence[float] | None = None,
    start_date: date = date(2025, 1, 1),
) -> list[Bar]:
    bars: list[Bar] = []
    cur = start_date
    inst = "NSE:EQ:SYM"
    for i, c in enumerate(closes):
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        ts = datetime.combine(cur, time(10, 0), tzinfo=UTC)
        h = float(highs[i]) if highs is not None else float(c)
        lo = float(lows[i]) if lows is not None else float(c)
        bars.append(
            Bar(
                instrument=inst,
                timeframe="1d",
                start_ts=ts,
                end_ts=ts + timedelta(minutes=1),
                open=float(c),
                high=h,
                low=lo,
                close=float(c),
                volume=1000,
                complete=True,
            )
        )
        cur += timedelta(days=1)
    return bars


class _DictDataReader:
    def __init__(self, bars_by_symbol: Mapping[str, Sequence[Bar]]) -> None:
        self._bars = dict(bars_by_symbol)

    def get_bars(
        self,
        instrument: Any,
        timeframe: str,
        start: datetime,
        end: datetime,
        adjust: str = "splits",
        accept_unverified: bool = False,
    ) -> ScreenBars | ScreenRefusal:
        sym = str(instrument)
        if sym not in self._bars:
            return ScreenRefusal(SkipReason.NO_DATA, f"No data for {sym}")
        filtered = [b for b in self._bars[sym] if start <= b.end_ts <= end]
        return ScreenBars(bars=filtered, provenance={"source": "fake", "adjust": adjust})


def _make_uptrend_series(n: int = 260, start: float = 100.0, step: float = 1.0) -> list[float]:
    return [start + i * step for i in range(n)]


def _make_single_symbol_view(
    sym: str,
    *,
    close: float,
    sma50: float,
    sma150: float,
    sma200: float,
    sma200_lag: float,
    low_52w: float,
    high_52w: float,
    roc_126: float | None = 0.5,
) -> InMemoryFeatureView:
    bars = _make_bars([close])
    indicators: dict[tuple[str, tuple[tuple[str, Any], ...]], dict[str, Sequence[float | None]]] = {
        ("sma", (("n", 50),)): {"value": [sma50]},
        ("sma", (("n", 150),)): {"value": [sma150]},
        ("sma", (("n", 200),)): {"value": [sma200_lag] + [None] * 21 + [sma200]},
        ("rolling_hl", (("n", 252),)): {"high": [high_52w], "low": [low_52w]},
        ("roc", (("n", 126),)): {"roc": [roc_126], "value": [roc_126]},
    }
    # Pad bars to 23 so lag=22 resolves to index 0
    padded_bars = _make_bars([close] * 23)
    padded_indicators: dict[
        tuple[str, tuple[tuple[str, Any], ...]], dict[str, Sequence[float | None]]
    ] = {
        ("sma", (("n", 50),)): {"value": [None] * 22 + [sma50]},
        ("sma", (("n", 150),)): {"value": [None] * 22 + [sma150]},
        ("sma", (("n", 200),)): {"value": [sma200_lag] + [None] * 21 + [sma200]},
        ("rolling_hl", (("n", 252),)): {
            "high": [None] * 22 + [high_52w],
            "low": [None] * 22 + [low_52w],
        },
        ("roc", (("n", 126),)): {
            "roc": [None] * 22 + [roc_126],
            "value": [None] * 22 + [roc_126],
        },
    }
    _ = bars, indicators
    sv = InMemorySymbolFeatureView(sym, padded_bars, padded_indicators)
    return InMemoryFeatureView([sym], {sym: sv})


def _make_multi_roc_view(rocs: Mapping[str, float | None]) -> InMemoryFeatureView:
    views: dict[str, InMemorySymbolFeatureView] = {}
    for sym, roc_val in rocs.items():
        bars = _make_bars([200.0] * 23)
        inds: dict[tuple[str, tuple[tuple[str, Any], ...]], dict[str, Sequence[float | None]]] = {
            ("sma", (("n", 50),)): {"value": [None] * 22 + [190.0]},
            ("sma", (("n", 150),)): {"value": [None] * 22 + [180.0]},
            ("sma", (("n", 200),)): {"value": [160.0] + [None] * 21 + [170.0]},
            ("rolling_hl", (("n", 252),)): {
                "high": [None] * 22 + [210.0],
                "low": [None] * 22 + [100.0],
            },
            ("roc", (("n", 126),)): {
                "roc": [None] * 22 + [roc_val],
                "value": [None] * 22 + [roc_val],
            },
        }
        views[sym] = InMemorySymbolFeatureView(sym, bars, inds)
    return InMemoryFeatureView(list(rocs.keys()), views)


# ---------------------------------------------------------------------------
# CP1: FeatureView lag & warm-up derivation
# ---------------------------------------------------------------------------


def test_feature_view_lag_zero_is_today() -> None:
    bars = _make_bars([float(i) for i in range(1, 21)])
    fv = build_feature_view(
        ["A"],
        {"A": bars},
        [{"ind": "sma", "params": {"n": 3}}],
        FakeBuiltinResolver(),
    )
    assert fv.get_indicator("A", "sma", lag=0, n=3) == pytest.approx(19.0)
    assert fv.for_symbol("A").get_indicator("sma", lag=0, n=3) == pytest.approx(19.0)


def test_feature_view_lag_k_reads_completed_bars_back() -> None:
    bars = _make_bars([float(i) for i in range(1, 31)])
    fv = build_feature_view(
        ["A"],
        {"A": bars},
        [{"ind": "sma", "params": {"n": 5}}],
        FakeBuiltinResolver(),
    )
    # Last bar close=30 -> SMA(5)=28; 2 bars ago close=28 -> SMA(5)=26
    assert fv.get_indicator("A", "sma", lag=2, n=5) == pytest.approx(26.0)


def test_feature_view_lag_negative_returns_none() -> None:
    bars = _make_bars([10.0] * 10)
    fv = build_feature_view(["A"], {"A": bars}, [], FakeBuiltinResolver())
    assert fv.get_indicator("A", "sma", lag=-1, n=3) is None


def test_feature_view_lag_too_long_returns_none() -> None:
    bars = _make_bars([10.0] * 10)
    fv = build_feature_view(["A"], {"A": bars}, [], FakeBuiltinResolver())
    assert fv.get_indicator("A", "sma", lag=10, n=3) is None
    assert fv.get_indicator("A", "sma", lag=8, n=3) is None  # warmup not met at idx=1


def test_feature_view_unknown_indicator_returns_none() -> None:
    bars = _make_bars([10.0] * 10)
    fv = build_feature_view(["A"], {"A": bars}, [], FakeBuiltinResolver())
    assert fv.get_indicator("A", "no_such_indicator", lag=0, n=3) is None


def test_compute_max_warmup_includes_lag() -> None:
    resolver = FakeBuiltinResolver()
    req = [{"ind": "sma", "params": {"n": 200}, "lag": 22}]
    assert _compute_max_warmup(req, resolver) == 222


def test_compute_max_warmup_toml_bars_ago_included() -> None:
    resolver = FakeBuiltinResolver()
    screen = TomlScreenModel(
        name="lag_test",
        description="test",
        timeframe="1d",
        adjust="splits",
        require=[
            RequireRule(
                left=OperandModel(ind="sma", params={"n": 200}),
                op=">",
                right=OperandModel(ind="sma", params={"n": 200}, bars_ago=22),
            )
        ],
    )
    runner = ScreenRunner(_DictDataReader({}), resolver)
    from algodesk.screens.runner import _extract_required_indicators

    req = _extract_required_indicators(screen)
    assert _compute_max_warmup(req, resolver) == 222
    _ = runner


def test_runner_skips_insufficient_history_with_exact_missing_count() -> None:
    bars = _make_bars(_make_uptrend_series(240))
    as_of = bars[-1].end_ts.date()
    runner = ScreenRunner(_DictDataReader({"SYM": bars}), FakeBuiltinResolver())
    plugin = SepaTrendPyPlugin()
    res = runner.run(plugin, symbols=["SYM"], as_of=as_of)
    assert len(res.rows) == 0
    assert len(res.skipped) == 1
    sym, reason, detail = res.skipped[0]
    assert sym == "SYM"
    assert reason == SkipReason.INSUFFICIENT_HISTORY
    assert "252" in detail
    assert "missing 12" in detail


# ---------------------------------------------------------------------------
# CP2: SEPA 8 conditions at the boundary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("close", "sma150", "sma200", "expected"),
    [
        (151.0, 150.0, 140.0, 1.0),
        (150.0, 150.0, 140.0, 0.0),  # equal fails
        (149.0, 150.0, 140.0, 0.0),  # below sma150
        (155.0, 150.0, 155.0, 0.0),  # equal to sma200
        (155.0, 150.0, 160.0, 0.0),  # below sma200
    ],
)
def test_cond1_close_above_sma150_and_sma200(
    close: float, sma150: float, sma200: float, expected: float
) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=close,
        sma50=140.0,
        sma150=sma150,
        sma200=sma200,
        sma200_lag=130.0,
        low_52w=100.0,
        high_52w=160.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_1"] == expected


@pytest.mark.parametrize(
    ("sma150", "sma200", "expected"),
    [
        (141.0, 140.0, 1.0),
        (140.0, 140.0, 0.0),  # equal fails
        (139.0, 140.0, 0.0),  # below fails
    ],
)
def test_cond2_sma150_above_sma200(sma150: float, sma200: float, expected: float) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=200.0,
        sma50=180.0,
        sma150=sma150,
        sma200=sma200,
        sma200_lag=130.0,
        low_52w=100.0,
        high_52w=210.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_2"] == expected


@pytest.mark.parametrize(
    ("sma200", "sma200_lag", "expected"),
    [
        (140.1, 140.0, 1.0),  # rising
        (140.0, 140.0, 0.0),  # flat / equal fails
        (139.9, 140.0, 0.0),  # falling
    ],
)
def test_cond3_sma200_rising_over_22_sessions(
    sma200: float, sma200_lag: float, expected: float
) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=200.0,
        sma50=180.0,
        sma150=160.0,
        sma200=sma200,
        sma200_lag=sma200_lag,
        low_52w=100.0,
        high_52w=210.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_3"] == expected


@pytest.mark.parametrize(
    ("sma50", "sma150", "sma200", "expected"),
    [
        (161.0, 160.0, 150.0, 1.0),
        (160.0, 160.0, 150.0, 0.0),  # equal fails
        (159.0, 160.0, 150.0, 0.0),  # below sma150
        (165.0, 160.0, 165.0, 0.0),  # equal to sma200
        (165.0, 160.0, 170.0, 0.0),  # below sma200
    ],
)
def test_cond4_sma50_above_sma150_and_sma200(
    sma50: float, sma150: float, sma200: float, expected: float
) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=200.0,
        sma50=sma50,
        sma150=sma150,
        sma200=sma200,
        sma200_lag=140.0,
        low_52w=100.0,
        high_52w=210.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_4"] == expected


@pytest.mark.parametrize(
    ("close", "sma50", "expected"),
    [
        (180.1, 180.0, 1.0),
        (180.0, 180.0, 0.0),  # equal fails
        (179.9, 180.0, 0.0),  # below fails
    ],
)
def test_cond5_close_above_sma50(close: float, sma50: float, expected: float) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=close,
        sma50=sma50,
        sma150=160.0,
        sma200=150.0,
        sma200_lag=140.0,
        low_52w=100.0,
        high_52w=210.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_5"] == expected


@pytest.mark.parametrize(
    ("close", "low_52w", "expected"),
    [
        (130.0, 100.0, 1.0),  # exact 1.30x passes
        (131.0, 100.0, 1.0),  # above passes
        (129.99, 100.0, 0.0),  # below fails
    ],
)
def test_cond6_close_at_least_130_pct_52w_low(
    close: float, low_52w: float, expected: float
) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=close,
        sma50=120.0,
        sma150=110.0,
        sma200=105.0,
        sma200_lag=100.0,
        low_52w=low_52w,
        high_52w=140.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_6"] == expected


@pytest.mark.parametrize(
    ("close", "high_52w", "expected"),
    [
        (150.0, 200.0, 1.0),  # exact 0.75x passes
        (151.0, 200.0, 1.0),  # above passes
        (149.99, 200.0, 0.0),  # below fails
    ],
)
def test_cond7_close_at_least_75_pct_52w_high(
    close: float, high_52w: float, expected: float
) -> None:
    fv = _make_single_symbol_view(
        "A",
        close=close,
        sma50=140.0,
        sma150=130.0,
        sma200=120.0,
        sma200_lag=110.0,
        low_52w=100.0,
        high_52w=high_52w,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["cond_7"] == expected


def test_cond8_percentile_boundary_70() -> None:
    # 10 symbols with distinct ROCs: ranks 10, 20, ..., 100
    rocs = {f"S{i}": float(i) for i in range(1, 11)}
    fv = _make_multi_roc_view(rocs)
    rows = {r.symbol: r for r in SepaTrendPyPlugin().evaluate(fv)}
    assert rows["S7"].score == 70.0
    assert rows["S7"].values["cond_8"] == 1.0
    assert rows["S7"].passed is True
    assert rows["S6"].score == 60.0
    assert rows["S6"].values["cond_8"] == 0.0
    assert rows["S6"].passed is False


# ---------------------------------------------------------------------------
# CP2: 52-week window, ties, N=1, failed values, config, conformance, no look-ahead
# ---------------------------------------------------------------------------


def test_52w_window_is_exactly_252_sessions() -> None:
    closes = _make_uptrend_series(260, start=100.0, step=1.0)
    highs = list(closes)
    lows = list(closes)
    # Put an extreme high/low at index 7 (253 bars back from index 259 -> outside 252 window)
    highs[7] = 9999.0
    lows[7] = 1.0
    bars = _make_bars(closes, highs=highs, lows=lows)
    fv = build_feature_view(
        ["A"],
        {"A": bars},
        SepaTrendPyPlugin().spec.required_indicators,
        FakeBuiltinResolver(),
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    # Window is indices 8..259 (252 bars): low=108.0, high=359.0
    assert row.values["low_52w"] == pytest.approx(108.0)
    assert row.values["high_52w"] == pytest.approx(359.0)


def test_52w_window_includes_252nd_bar_back() -> None:
    closes = _make_uptrend_series(260, start=100.0, step=1.0)
    highs = list(closes)
    lows = list(closes)
    # Index 8 is exactly 252 bars including current (259 - 251 = 8)
    highs[8] = 500.0
    lows[8] = 50.0
    bars = _make_bars(closes, highs=highs, lows=lows)
    fv = build_feature_view(
        ["A"],
        {"A": bars},
        SepaTrendPyPlugin().spec.required_indicators,
        FakeBuiltinResolver(),
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.values["low_52w"] == pytest.approx(50.0)
    assert row.values["high_52w"] == pytest.approx(500.0)


def test_percentile_with_ties() -> None:
    rocs = {"A": 0.1, "B": 0.2, "C": 0.2, "D": 0.5}
    fv = _make_multi_roc_view(rocs)
    rows = {r.symbol: r for r in SepaTrendPyPlugin().evaluate(fv)}
    assert rows["A"].score == pytest.approx(25.0)
    assert rows["B"].score == pytest.approx(75.0)
    assert rows["C"].score == pytest.approx(75.0)
    assert rows["D"].score == pytest.approx(100.0)


def test_percentile_with_n_equals_1() -> None:
    fv = _make_multi_roc_view({"ONLY": 0.15})
    rows = SepaTrendPyPlugin().evaluate(fv)
    assert len(rows) == 1
    assert rows[0].score == pytest.approx(100.0)
    assert rows[0].values["cond_8"] == 1.0
    assert rows[0].passed is True


def test_failed_symbol_shows_which_conditions_failed() -> None:
    fv = _make_single_symbol_view(
        "FAIL",
        close=145.0,
        sma50=150.0,  # cond_5 fails (close <= sma50)
        sma150=140.0,
        sma200=130.0,
        sma200_lag=135.0,  # cond_3 fails (falling sma200)
        low_52w=100.0,
        high_52w=160.0,
    )
    row = SepaTrendPyPlugin().evaluate(fv)[0]
    assert row.passed is False
    assert row.values["cond_1"] == 1.0
    assert row.values["cond_2"] == 1.0
    assert row.values["cond_3"] == 0.0
    assert row.values["cond_5"] == 0.0


def test_missing_roc_sets_score_zero_and_fails_cond8() -> None:
    fv = _make_multi_roc_view({"A": None, "B": 0.2})
    rows = {r.symbol: r for r in SepaTrendPyPlugin().evaluate(fv)}
    assert rows["A"].score == 0.0
    assert rows["A"].values["cond_8"] is None
    assert rows["A"].passed is False


def test_custom_parameters_override_defaults() -> None:
    plugin = SepaTrendPyPlugin(
        config={
            "sma_short": 10,
            "sma_mid": 20,
            "sma_long": 30,
            "sma200_lag": 5,
            "hl_window": 40,
            "low_mult": 1.1,
            "high_mult": 0.9,
            "roc_n": 15,
            "rank_min": 50.0,
        }
    )
    assert plugin.spec.required_indicators[3] == {"ind": "sma", "params": {"n": 30}, "lag": 5}
    assert _compute_max_warmup(plugin.spec.required_indicators, FakeBuiltinResolver()) == 40


def test_config_rejects_extra_fields() -> None:
    with pytest.raises((ValueError, TypeError)):
        SepaTrendConfig.model_validate({"unknown_param": 1})


def test_manifest_has_verified_on_and_secondary_sources_note() -> None:
    p_toml = Path("plugins/screens/sepa_trend_py/plugin.toml")
    with open(p_toml, "rb") as f:
        manifest = parse_manifest(tomllib.load(f), str(p_toml))
    assert manifest.verified_on == date(2026, 12, 18)
    assert len(manifest.sources) >= 4
    assert all("secondary, Not verified" in s for s in manifest.sources)


def test_conformance_suite_passes_for_sepa_trend_py() -> None:
    p_toml = Path("plugins/screens/sepa_trend_py/plugin.toml")
    with open(p_toml, "rb") as f:
        manifest = parse_manifest(tomllib.load(f), str(p_toml))
    plugin = SepaTrendPyPlugin(manifest=manifest)
    assert screen_problems(plugin) == []


def test_determinism_and_result_hash_stable() -> None:
    bars_a = _make_bars(_make_uptrend_series(260, start=100.0, step=1.0))
    bars_b = _make_bars(_make_uptrend_series(260, start=100.0, step=0.5))
    as_of = bars_a[-1].end_ts.date()
    reader = _DictDataReader({"AAA": bars_a, "BBB": bars_b})
    runner = ScreenRunner(reader, FakeBuiltinResolver())
    plugin = SepaTrendPyPlugin()
    r1 = runner.run(plugin, symbols=["AAA", "BBB"], as_of=as_of)
    r2 = runner.run(plugin, symbols=["AAA", "BBB"], as_of=as_of)
    assert r1.result_hash == r2.result_hash
    assert r1.rows == r2.rows


def test_no_lookahead_future_bars_change_nothing() -> None:
    base = _make_uptrend_series(260, start=100.0, step=1.0)
    as_of_bars = _make_bars(base)
    as_of = as_of_bars[-1].end_ts.date()

    # Append crashed future bars after as_of
    future_closes = base + [1.0, 1.0, 1.0, 1.0, 1.0]
    future_bars = _make_bars(future_closes)

    r_clean = ScreenRunner(_DictDataReader({"AAA": as_of_bars}), FakeBuiltinResolver()).run(
        SepaTrendPyPlugin(), symbols=["AAA"], as_of=as_of
    )
    r_future = ScreenRunner(_DictDataReader({"AAA": future_bars}), FakeBuiltinResolver()).run(
        SepaTrendPyPlugin(), symbols=["AAA"], as_of=as_of
    )
    assert r_clean.result_hash == r_future.result_hash
    assert r_clean.rows == r_future.rows


def test_timing_500_symbols_under_60s() -> None:
    closes = _make_uptrend_series(260, start=100.0, step=0.5)
    base_bars = _make_bars(closes)
    as_of = base_bars[-1].end_ts.date()
    bars_by_sym = {f"SYM{i:03d}": base_bars for i in range(500)}
    runner = ScreenRunner(_DictDataReader(bars_by_sym), FakeBuiltinResolver())
    plugin = SepaTrendPyPlugin()

    t0 = perf_counter()
    res = runner.run(plugin, symbols=list(bars_by_sym.keys()), as_of=as_of)
    elapsed = perf_counter() - t0

    assert len(res.rows) == 500
    assert len(res.skipped) == 0
    assert elapsed < 60.0
    for r in res.rows:
        assert math.isfinite(r.score)
