"""Unit tests for ExchangeCalendarPlugin."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from algodesk.api.errors import CalendarCoverageError
from algodesk.api.manifest import PluginManifest

from ..plugin import ExchangeCalendarPlugin


class DummyParams:
    def __init__(self, overrides: dict[str, Any] | None = None) -> None:
        self.overrides = overrides or {}

    def get(self, name: str, scope: str | None = None) -> Any:
        return self.overrides.get(name)


class DummyCtx:
    def __init__(self, params: Any = None) -> None:
        self.params = params


def _make_plugin(exchange: str, params: Any = None) -> ExchangeCalendarPlugin:
    manifest = PluginManifest(
        name="exchange",
        kind="calendar",  # type: ignore[arg-type]
        version="0.1.0",
        api_version=1,
        entry="plugin:ExchangeCalendarPlugin",
        capabilities={"holidays": True, "sessions": True, "special_sessions": True},
    )
    ctx = DummyCtx(params)
    return ExchangeCalendarPlugin(manifest, {"exchange": exchange}, ctx)


def test_mcx_trading_day_and_partial_closures() -> None:
    cal = _make_plugin("mcx")

    # Regular trading day (Wednesday 2026-10-21)
    assert cal.is_trading_day(date(2026, 10, 21), segment="com") is True

    # Morning-only closure: 2026-10-20 (Dussera) is still a trading day because evening is open!
    assert cal.is_trading_day(date(2026, 10, 20), segment="com") is True

    # Full closure: 2026-10-02 (Mahatma Gandhi Jayanti, closed = all)
    assert cal.is_trading_day(date(2026, 10, 2), segment="com") is False

    # Weekend (Sunday 2026-10-25)
    assert cal.is_trading_day(date(2026, 10, 25), segment="com") is False

    # Outside coverage raises CalendarCoverageError
    with pytest.raises(CalendarCoverageError):
        cal.is_trading_day(date(2025, 12, 31), segment="com")
    with pytest.raises(CalendarCoverageError):
        cal.is_trading_day(date(2027, 1, 1), segment="com")


def test_mcx_sessions_morning_and_evening() -> None:
    cal = _make_plugin("mcx")

    # 2026-10-22 (Thursday, normal day) -> 2 sessions (morning, evening)
    s_22 = cal.sessions(date(2026, 10, 22), segment="com")
    assert len(s_22) == 2
    assert s_22[0].name == "morning"
    assert s_22[1].name == "evening"

    # Morning session: 09:00 IST -> 03:30 UTC, 17:00 IST -> 11:30 UTC
    assert s_22[0].start == datetime(2026, 10, 22, 3, 30, tzinfo=UTC)
    assert s_22[0].end == datetime(2026, 10, 22, 11, 30, tzinfo=UTC)

    # Evening session: 17:00 IST -> 11:30 UTC, 23:30 IST -> 18:00 UTC
    assert s_22[1].start == datetime(2026, 10, 22, 11, 30, tzinfo=UTC)
    assert s_22[1].end == datetime(2026, 10, 22, 18, 0, tzinfo=UTC)

    # 2026-10-20 (Dussera, morning closed) -> evening ONLY!
    s_20 = cal.sessions(date(2026, 10, 20), segment="com")
    assert len(s_20) == 1
    assert s_20[0].name == "evening"
    assert s_20[0].start == datetime(2026, 10, 20, 11, 30, tzinfo=UTC)
    assert s_20[0].end == datetime(2026, 10, 20, 18, 0, tzinfo=UTC)


def test_nse_sessions_and_holidays() -> None:
    cal = _make_plugin("nse")

    # 16 declared holidays
    holidays = cal.holidays(year=2026)
    assert len(holidays) == 16

    # Normal day (2026-10-23)
    sessions = cal.sessions(date(2026, 10, 23), segment="eq")
    assert len(sessions) == 2
    assert sessions[0].name == "preopen"
    assert sessions[1].name == "regular"

    # Pre-open 09:00 IST -> 03:30 UTC
    assert sessions[0].start == datetime(2026, 10, 23, 3, 30, tzinfo=UTC)
    assert sessions[0].end == datetime(2026, 10, 23, 3, 45, tzinfo=UTC)

    # Regular 09:15 IST -> 03:45 UTC, 15:30 IST -> 10:00 UTC
    assert sessions[1].start == datetime(2026, 10, 23, 3, 45, tzinfo=UTC)
    assert sessions[1].end == datetime(2026, 10, 23, 10, 0, tzinfo=UTC)


def test_special_session_muhurat_2026_confirmed() -> None:
    cal = _make_plugin("nse")

    # 2026-11-08 is confirmed per NSE circular NSE/CMTR/76941 dated 2026-10-19
    pending = cal.pending_special_sessions()
    assert not any(p["date"] == date(2026, 11, 8) for p in pending)
    assert cal.is_special(date(2026, 11, 8)) is True
    assert cal.is_trading_day(date(2026, 11, 8), segment="eq") is True

    # Day before (Saturday 2026-11-07) closed; day after (Monday 2026-11-09) regular trading day
    assert cal.is_trading_day(date(2026, 11, 7), segment="eq") is False
    assert cal.is_trading_day(date(2026, 11, 9), segment="eq") is True

    sessions = cal.sessions(date(2026, 11, 8), segment="eq")
    by_name = {s.name: s for s in sessions}
    assert set(by_name.keys()) == {"preopen", "muhurat", "closing_auction", "post_close"}
    # Pre-open 14:05-14:20 IST -> 08:35-08:50 UTC (non-tradable)
    assert by_name["preopen"].start == datetime(2026, 11, 8, 8, 35, tzinfo=UTC)
    assert by_name["preopen"].end == datetime(2026, 11, 8, 8, 50, tzinfo=UTC)
    assert by_name["preopen"].tradable is False
    # Continuous Muhurat 14:20-15:30 IST -> 08:50-10:00 UTC (tradable)
    assert by_name["muhurat"].start == datetime(2026, 11, 8, 8, 50, tzinfo=UTC)
    assert by_name["muhurat"].end == datetime(2026, 11, 8, 10, 0, tzinfo=UTC)
    assert by_name["muhurat"].tradable is True
    # CAS 15:20-15:35 IST -> 09:50-10:05 UTC (non-tradable)
    assert by_name["closing_auction"].start == datetime(2026, 11, 8, 9, 50, tzinfo=UTC)
    assert by_name["closing_auction"].end == datetime(2026, 11, 8, 10, 5, tzinfo=UTC)
    assert by_name["closing_auction"].tradable is False
    # Post-close 15:50-16:00 IST -> 10:20-10:30 UTC (non-tradable)
    assert by_name["post_close"].start == datetime(2026, 11, 8, 10, 20, tzinfo=UTC)
    assert by_name["post_close"].end == datetime(2026, 11, 8, 10, 30, tzinfo=UTC)
    assert by_name["post_close"].tradable is False


def test_nse_muhurat_2026_metadata_and_other_specials_unchanged() -> None:
    cal = _make_plugin("nse")
    specials = cal._data["special"]
    target = next(s for s in specials if s["date"] == date(2026, 11, 8))
    assert target["timings_pending"] is False
    assert "NSE/CMTR/76941" in target["source"]
    assert target["evidence_date"] == date(2026, 10, 19)
    assert target["verified_on"] == date(2026, 12, 19)

    other_dates = {s["date"] for s in specials if s["date"] != date(2026, 11, 8)}
    assert other_dates == {
        date(2022, 10, 24),
        date(2023, 11, 12),
        date(2024, 1, 20),
        date(2024, 3, 2),
        date(2024, 5, 18),
        date(2024, 11, 1),
        date(2025, 2, 1),
        date(2025, 10, 21),
        date(2026, 2, 1),
    }


def test_nse_backtest_range_nov_2026_does_not_raise() -> None:
    cal = _make_plugin("nse")
    trading_days: list[date] = []
    for day in range(1, 16):
        d = date(2026, 11, day)
        if cal.is_trading_day(d, segment="eq"):
            trading_days.append(d)
            assert len(cal.sessions(d, segment="eq")) >= 1
    assert date(2026, 11, 8) in trading_days
    assert date(2026, 11, 7) not in trading_days
    assert date(2026, 11, 10) not in trading_days  # Diwali-Balipratipada holiday


def test_dynamic_param_change_effect() -> None:
    params = DummyParams({"market.nse.eq.regular.close": "16:00"})
    cal = _make_plugin("nse", params=params)

    s1 = cal.sessions(date(2026, 10, 23), segment="eq")
    assert s1[1].end == datetime(2026, 10, 23, 10, 30, tzinfo=UTC)  # 16:00 IST = 10:30 UTC

    # Dynamic change in params
    params.overrides["market.nse.eq.regular.close"] = "15:00"
    s2 = cal.sessions(date(2026, 10, 23), segment="eq")
    assert s2[1].end == datetime(2026, 10, 23, 9, 30, tzinfo=UTC)  # 15:00 IST = 09:30 UTC


def test_next_session() -> None:
    cal = _make_plugin("mcx")

    # Time before morning session on 2026-10-22
    t_before = datetime(2026, 10, 22, 2, 0, tzinfo=UTC)
    next_s = cal.next_session(t_before, segment="com")
    assert next_s.name == "morning"
    assert next_s.start == datetime(2026, 10, 22, 3, 30, tzinfo=UTC)

    # Time during morning session
    t_mid = datetime(2026, 10, 22, 5, 0, tzinfo=UTC)
    next_s2 = cal.next_session(t_mid, segment="com")
    assert next_s2.name == "morning"

    # Time after morning session, before evening session
    t_after_m = datetime(2026, 10, 22, 11, 35, tzinfo=UTC)
    next_s3 = cal.next_session(t_after_m, segment="com")
    assert next_s3.name == "evening"
