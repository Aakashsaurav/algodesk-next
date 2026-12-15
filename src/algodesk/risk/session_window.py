"""Session-window helpers for health guards and feed-delay statistics."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.market import parse_id

_IST = ZoneInfo("Asia/Kolkata")


def session_for_tick(
    instrument: str,
    ts: datetime,
    *,
    session_manager: Any = None,
    calendar: Any = None,
    require_running: bool = False,
) -> Any | None:
    """Return the tradable TradingSession containing ts for instrument, or None."""
    ts_utc = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    if session_manager is not None:
        session = session_manager.session_for(instrument, ts_utc)
        if session is None or not getattr(session, "tradable", True):
            return None
        if require_running:
            m_key = session_manager.market_key(instrument)
            if str(session_manager.state(m_key)) != "RUNNING":
                return None
        return session

    if calendar is not None:
        parts = parse_id(instrument)
        exch = parts.exchange.upper()
        seg = parts.segment.lower()
        cal = calendar.get(exch) if isinstance(calendar, Mapping) else calendar
        if cal is None:
            return None
        trading_date = ts_utc.astimezone(_IST).date()
        if not cal.is_trading_day(trading_date, segment=seg):
            return None
        for session in cal.sessions(trading_date, segment=seg):
            if session.start <= ts_utc < session.end and getattr(session, "tradable", True):
                return session
        return None

    return None


def is_guard_window_open(
    instrument: str,
    ts: datetime,
    *,
    session_manager: Any = None,
    calendar: Any = None,
    grace_seconds: float = 0.0,
) -> bool:
    """Return True when health guards may evaluate instrument at ts."""
    if session_manager is None and calendar is None:
        return True
    if (
        session_manager is not None
        and session_manager.get_calendar(parse_id(instrument).exchange) is None
    ):
        return True
    session = session_for_tick(
        instrument,
        ts,
        session_manager=session_manager,
        calendar=calendar,
        require_running=session_manager is not None,
    )
    if session is None:
        return False
    ts_utc = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    return bool(ts_utc >= session.start + timedelta(seconds=max(0.0, float(grace_seconds))))


def is_tick_in_session(
    instrument: str,
    exch_ts: datetime,
    recv_ts: datetime,
    *,
    session_manager: Any = None,
    calendar: Any = None,
) -> bool:
    """Return True when both exch_ts and recv_ts fall inside a tradable session."""
    if session_manager is None and calendar is None:
        return True
    if (
        session_manager is not None
        and session_manager.get_calendar(parse_id(instrument).exchange) is None
    ):
        return True
    return (
        session_for_tick(instrument, exch_ts, session_manager=session_manager, calendar=calendar)
        is not None
        and session_for_tick(
            instrument, recv_ts, session_manager=session_manager, calendar=calendar
        )
        is not None
    )
