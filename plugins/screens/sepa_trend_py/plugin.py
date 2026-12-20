"""SEPA trend template screen plugin in Python (our definition from secondary sources)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, TypeGuard

from algodesk.api.plugin import PluginBase
from algodesk.api.screens import FeatureView, ScreenRow, ScreenSpec

from .config_schema import SepaTrendConfig

_OUTPUT_COLUMNS = (
    "close",
    "sma_50",
    "sma_150",
    "sma_200",
    "sma_200_lag",
    "low_52w",
    "high_52w",
    "roc_126",
    "roc_126_pct",
    "cond_1",
    "cond_2",
    "cond_3",
    "cond_4",
    "cond_5",
    "cond_6",
    "cond_7",
    "cond_8",
)


def _build_spec(cfg: SepaTrendConfig) -> ScreenSpec:
    return ScreenSpec(
        name="sepa_trend_py",
        description=(
            "SEPA trend template (our definition from secondary sources; "
            "Not verified against Minervini's own text)"
        ),
        timeframe=cfg.timeframe,
        parameters_schema=SepaTrendConfig,
        output_columns=_OUTPUT_COLUMNS,
        adjust=cfg.adjust,
        required_indicators=(
            {"ind": "sma", "params": {"n": cfg.sma_short}},
            {"ind": "sma", "params": {"n": cfg.sma_mid}},
            {"ind": "sma", "params": {"n": cfg.sma_long}},
            {"ind": "sma", "params": {"n": cfg.sma_long}, "lag": cfg.sma200_lag},
            {"ind": "rolling_hl", "params": {"n": cfg.hl_window}},
            {"ind": "roc", "params": {"n": cfg.roc_n}},
        ),
    )


def _is_finite(val: float | None) -> TypeGuard[float]:
    return val is not None and math.isfinite(val)


def _cond_flag(ok: bool | None) -> float | None:
    if ok is None:
        return None
    return 1.0 if ok else 0.0


def _compute_percentiles(roc_by_sym: Mapping[str, float]) -> dict[str, float]:
    total = len(roc_by_sym)
    if total == 0:
        return {}
    all_vals = list(roc_by_sym.values())
    return {
        sym: round((sum(1 for v in all_vals if v <= val) / total) * 100.0, 4)
        for sym, val in roc_by_sym.items()
    }


class SepaTrendPyPlugin(PluginBase):
    """Screen plugin implementing our 8-condition SEPA trend template."""

    spec = _build_spec(SepaTrendConfig())

    def __init__(
        self,
        manifest: Any = None,
        config: Mapping[str, object] | None = None,
        ctx: Any = None,
    ) -> None:
        super().__init__(manifest, config or {}, ctx)
        self._cfg = SepaTrendConfig.model_validate(config or {})
        self.spec = _build_spec(self._cfg)

    def evaluate(self, features: FeatureView) -> Sequence[ScreenRow]:
        """Evaluate all 8 SEPA trend conditions across the universe."""
        cfg = self._cfg
        raw_by_sym: dict[str, dict[str, float | None]] = {}
        roc_valid: dict[str, float] = {}

        for sym in features.symbols:
            sv = features.for_symbol(sym)
            close = sv.close
            sma50 = sv.get_indicator("sma", n=cfg.sma_short)
            sma150 = sv.get_indicator("sma", n=cfg.sma_mid)
            sma200 = sv.get_indicator("sma", n=cfg.sma_long)
            sma200_lag = sv.get_indicator("sma", lag=cfg.sma200_lag, n=cfg.sma_long)
            low_52w = sv.get_indicator("rolling_hl", output="low", n=cfg.hl_window)
            high_52w = sv.get_indicator("rolling_hl", output="high", n=cfg.hl_window)
            roc_val = sv.get_indicator("roc", n=cfg.roc_n)

            raw_by_sym[sym] = {
                "close": close,
                "sma_50": sma50,
                "sma_150": sma150,
                "sma_200": sma200,
                "sma_200_lag": sma200_lag,
                "low_52w": low_52w,
                "high_52w": high_52w,
                "roc_126": roc_val,
            }
            if _is_finite(roc_val):
                assert roc_val is not None
                roc_valid[sym] = float(roc_val)

        percentiles = _compute_percentiles(roc_valid)
        rows: list[ScreenRow] = []
        for sym in features.symbols:
            d = raw_by_sym[sym]
            pct = percentiles.get(sym)
            conds = self._eval_conditions(d, pct)
            passed = all(c == 1.0 for c in conds.values())
            values: dict[str, float | None] = {**d, "roc_126_pct": pct, **conds}
            score = float(pct) if pct is not None else 0.0
            rows.append(ScreenRow(symbol=sym, passed=passed, score=score, values=values))
        return rows

    def _eval_conditions(
        self,
        d: Mapping[str, float | None],
        pct: float | None,
    ) -> dict[str, float | None]:
        cfg = self._cfg
        close = d["close"]
        sma50 = d["sma_50"]
        sma150 = d["sma_150"]
        sma200 = d["sma_200"]
        sma200_lag = d["sma_200_lag"]
        low_52w = d["low_52w"]
        high_52w = d["high_52w"]

        c1 = (
            _cond_flag(close > sma150 and close > sma200)
            if _is_finite(close) and _is_finite(sma150) and _is_finite(sma200)
            else None
        )
        c2 = _cond_flag(sma150 > sma200) if _is_finite(sma150) and _is_finite(sma200) else None
        c3 = (
            _cond_flag(sma200 > sma200_lag)
            if _is_finite(sma200) and _is_finite(sma200_lag)
            else None
        )
        c4 = (
            _cond_flag(sma50 > sma150 and sma50 > sma200)
            if _is_finite(sma50) and _is_finite(sma150) and _is_finite(sma200)
            else None
        )
        c5 = _cond_flag(close > sma50) if _is_finite(close) and _is_finite(sma50) else None
        c6 = (
            _cond_flag(close >= cfg.low_mult * low_52w)
            if _is_finite(close) and _is_finite(low_52w)
            else None
        )
        c7 = (
            _cond_flag(close >= cfg.high_mult * high_52w)
            if _is_finite(close) and _is_finite(high_52w)
            else None
        )
        c8 = _cond_flag(pct >= cfg.rank_min) if _is_finite(pct) else None

        return {
            "cond_1": c1,
            "cond_2": c2,
            "cond_3": c3,
            "cond_4": c4,
            "cond_5": c5,
            "cond_6": c6,
            "cond_7": c7,
            "cond_8": c8,
        }
