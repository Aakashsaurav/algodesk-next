"""Configuration schema and parameter bounds for sepa_trend_py screen plugin."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_ALLOWED_KEYS = frozenset(
    {
        "sma_short",
        "sma_mid",
        "sma_long",
        "sma200_lag",
        "hl_window",
        "low_mult",
        "high_mult",
        "roc_n",
        "rank_min",
        "adjust",
        "timeframe",
    }
)


def _check_int_range(name: str, val: object, lo: int, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer, got {val!r}")
    if val < lo or val > hi:
        raise ValueError(f"{name} must be in [{lo}, {hi}], got {val}")
    return val


def _check_float_range(
    name: str, val: object, lo: float, hi: float, *, strict_lo: bool = False
) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be numeric, got {val!r}")
    fval = float(val)
    too_low = fval <= lo if strict_lo else fval < lo
    if too_low or fval > hi:
        op = ">" if strict_lo else ">="
        raise ValueError(f"{name} must satisfy {op} {lo} and <= {hi}, got {val}")
    return fval


class SepaTrendConfig:
    """Parameters and bounds for the SEPA trend template screen."""

    sma_short: int
    sma_mid: int
    sma_long: int
    sma200_lag: int
    hl_window: int
    low_mult: float
    high_mult: float
    roc_n: int
    rank_min: float
    adjust: str
    timeframe: str

    __slots__ = (
        "adjust",
        "high_mult",
        "hl_window",
        "low_mult",
        "rank_min",
        "roc_n",
        "sma200_lag",
        "sma_long",
        "sma_mid",
        "sma_short",
        "timeframe",
    )

    def __init__(
        self,
        *,
        sma_short: int = 50,
        sma_mid: int = 150,
        sma_long: int = 200,
        sma200_lag: int = 22,
        hl_window: int = 252,
        low_mult: float = 1.30,
        high_mult: float = 0.75,
        roc_n: int = 126,
        rank_min: float = 70.0,
        adjust: str = "splits",
        timeframe: str = "1d",
    ) -> None:
        object.__setattr__(self, "sma_short", _check_int_range("sma_short", sma_short, 1, 500))
        object.__setattr__(self, "sma_mid", _check_int_range("sma_mid", sma_mid, 1, 500))
        object.__setattr__(self, "sma_long", _check_int_range("sma_long", sma_long, 1, 1000))
        object.__setattr__(self, "sma200_lag", _check_int_range("sma200_lag", sma200_lag, 1, 252))
        object.__setattr__(self, "hl_window", _check_int_range("hl_window", hl_window, 1, 1000))
        object.__setattr__(self, "low_mult", _check_float_range("low_mult", low_mult, 1.0, 10.0))
        object.__setattr__(
            self,
            "high_mult",
            _check_float_range("high_mult", high_mult, 0.0, 1.0, strict_lo=True),
        )
        object.__setattr__(self, "roc_n", _check_int_range("roc_n", roc_n, 1, 500))
        object.__setattr__(self, "rank_min", _check_float_range("rank_min", rank_min, 0.0, 100.0))
        if adjust not in ("splits", "total", "raw"):
            raise ValueError(f"adjust must be one of splits/total/raw, got {adjust!r}")
        if timeframe != "1d":
            raise ValueError(f"timeframe must be '1d', got {timeframe!r}")
        object.__setattr__(self, "adjust", adjust)
        object.__setattr__(self, "timeframe", timeframe)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    @classmethod
    def model_validate(cls, data: Mapping[str, Any]) -> SepaTrendConfig:
        """Validate a config mapping, rejecting unknown keys."""
        if not isinstance(data, Mapping):
            raise ValueError("Config must be a mapping")
        unknown = sorted(set(data.keys()) - _ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"Unknown configuration key(s): {unknown}")
        return cls(**dict(data))
