"""Kite Connect v3 HTTP transport, envelope parser, rate limiting, and daily order counter."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from algodesk.api import PluginContext
from algodesk.api.translator import NetworkError

_IST = ZoneInfo("Asia/Kolkata")


class LocalLimitExceeded(Exception):
    """Raised when a local rate or daily order limit is exceeded before sending."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass
class DailyOrderCounter:
    """Atomic IST-date-keyed daily order counter persisted to disk.

    If the state file is corrupt or unreadable, it reports the day's quota as exhausted
    (fail-closed).
    """

    path: Path
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)

    def _today_ist(self) -> str:
        return self.now_fn().astimezone(_IST).date().isoformat()

    def read_count(self) -> tuple[int, bool]:
        """Return (count_today, is_corrupt). Corrupt files read as exhausted."""
        today = self._today_ist()
        if not self.path.exists():
            return 0, False
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                return 0, True
            file_date = data.get("date")
            count = data.get("count")
            if (
                not isinstance(file_date, str)
                or not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
            ):
                return 0, True
            if file_date != today:
                return 0, False
            return count, False
        except Exception:
            return 0, True

    def check_and_increment(self, daily_cap: int) -> tuple[bool, int, str]:
        """Check if under daily_cap; if so increment and persist atomically."""
        today = self._today_ist()
        count, corrupt = self.read_count()
        if corrupt:
            return (
                False,
                daily_cap,
                "Daily order counter file is corrupt; treating daily quota as exhausted",
            )
        if count >= daily_cap:
            return False, count, f"Daily order limit reached ({count}/{daily_cap} orders today)"
        new_count = count + 1
        self._write_atomic(today, new_count)
        return True, new_count, ""

    def _write_atomic(self, date_str: str, count: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = json.dumps({"date": date_str, "count": count}, sort_keys=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)


class _FallbackLimiter:
    """Minimal thread-safe sliding-window limiter used only when ctx.rate_limiter is absent."""

    def __init__(self, clock_fn: Callable[[], float] | None = None) -> None:
        self._clock = clock_fn or time.monotonic
        self._lock = threading.Lock()
        self._paused_until: dict[tuple[str, str], float] = {}
        self._calls: dict[tuple[str, str], deque[float]] = {}
        self._errors: dict[tuple[str, str], int] = {}

    def is_paused(self, source: str, endpoint: str) -> bool:
        with self._lock:
            return self._clock() < self._paused_until.get((source, endpoint), 0.0)

    def acquire(self, source: str, endpoint: str) -> None:
        with self._lock:
            q = self._calls.setdefault((source, endpoint), deque())
            q.append(self._clock())

    def record_rate_error(self, source: str, endpoint: str, exc: Exception | None = None) -> float:
        _ = exc
        with self._lock:
            key = (source, endpoint)
            errs = self._errors.get(key, 0) + 1
            self._errors[key] = errs
            delay = float(min(30.0, 1.0 * (2 ** min(errs - 1, 5))))
            self._paused_until[key] = self._clock() + delay
            return delay

    def record_success(self, source: str, endpoint: str) -> None:
        with self._lock:
            self._errors[(source, endpoint)] = 0


class KiteTransport:
    """Authenticated Kite Connect v3 HTTP transport with rate limits and journaling."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        access_token: str,
        translator: Any,
        ctx: PluginContext | None = None,
        http_transport: httpx.BaseTransport | None = None,
        state_dir: Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
        mono_fn: Callable[[], float] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._access_token = access_token
        self._translator = translator
        self._ctx = ctx
        self._http_transport = http_transport
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._mono_fn = mono_fn or time.monotonic

        s_dir = state_dir
        if s_dir is None and ctx is not None and getattr(ctx, "state_dir", None) is not None:
            s_dir = Path(ctx.state_dir)
        if s_dir is None:
            s_dir = Path("data/state")
        self._daily_counter = DailyOrderCounter(
            path=s_dir / "zerodha_orders_today.json",
            now_fn=self._now_fn,
        )

        self._limiter: Any = (
            getattr(ctx, "rate_limiter", None) if ctx is not None else None
        ) or _FallbackLimiter(clock_fn=self._mono_fn)

        self._lock = threading.Lock()
        self._order_timestamps: deque[float] = deque()
        self._other_timestamps: deque[float] = deque()

        if ctx is not None and getattr(ctx, "scrubber", None) is not None:
            scrubber = ctx.scrubber
            if hasattr(scrubber, "register"):
                if api_key:
                    scrubber.register(api_key)
                if access_token:
                    scrubber.register(access_token)

    def set_access_token(self, access_token: str) -> None:
        """Update active access token and register with scrubber."""
        self._access_token = access_token
        if self._ctx is not None and getattr(self._ctx, "scrubber", None) is not None:
            scrubber = self._ctx.scrubber
            if hasattr(scrubber, "register") and access_token:
                scrubber.register(access_token)

    def _param(self, name: str, default: Any) -> Any:
        if self._ctx is not None and getattr(self._ctx, "params", None) is not None:
            try:
                val = self._ctx.params.get(name)
                return val if val is not None else default
            except Exception:
                return default
        return default

    def _journal(self, kind: str, payload: Mapping[str, object]) -> None:
        if self._ctx is not None and getattr(self._ctx, "journal", None) is not None:
            try:
                self._ctx.journal.append(kind, payload)
            except Exception:
                pass

    def _headers(self) -> dict[str, str]:
        return {
            "X-Kite-Version": "3",
            "Authorization": f"token {self._api_key}:{self._access_token}",
        }

    def _check_order_limits(self) -> None:
        if self._limiter.is_paused("zerodha", "orders"):
            raise LocalLimitExceeded(
                "Zerodha orders endpoint is paused due to 429 rate-limit backoff"
            )

        ops_s = int(self._param("zerodha.orders_per_second", 8))
        ops_m = int(self._param("zerodha.orders_per_minute", 300))
        ops_d = int(self._param("zerodha.orders_per_day", 4000))

        now = self._mono_fn()
        with self._lock:
            while self._order_timestamps and self._order_timestamps[0] < now - 60.0:
                self._order_timestamps.popleft()
            count_1s = sum(1 for t in self._order_timestamps if t >= now - 1.0)
            if count_1s >= ops_s:
                raise LocalLimitExceeded(
                    f"Zerodha orders_per_second limit exceeded ({count_1s}/{ops_s})"
                )
            count_60s = len(self._order_timestamps)
            if count_60s >= ops_m:
                raise LocalLimitExceeded(
                    f"Zerodha orders_per_minute limit exceeded ({count_60s}/{ops_m})"
                )

            ok_day, _, day_reason = self._daily_counter.check_and_increment(ops_d)
            if not ok_day:
                raise LocalLimitExceeded(day_reason)
            self._order_timestamps.append(now)

        self._limiter.acquire("zerodha", "orders")

    def _check_other_limits(self) -> None:
        if self._limiter.is_paused("zerodha", "other"):
            raise LocalLimitExceeded(
                "Zerodha other endpoint is paused due to 429 rate-limit backoff"
            )
        other_s = int(self._param("zerodha.other_per_second", 8))
        now = self._mono_fn()
        with self._lock:
            while self._other_timestamps and self._other_timestamps[0] < now - 1.0:
                self._other_timestamps.popleft()
            n_calls = len(self._other_timestamps)
            if n_calls >= other_s:
                raise LocalLimitExceeded(
                    f"Zerodha other_per_second limit exceeded ({n_calls}/{other_s})"
                )
            self._other_timestamps.append(now)
        self._limiter.acquire("zerodha", "other")

    def request(
        self,
        method: str,
        path: str,
        *,
        form: Mapping[str, str] | None = None,
        is_order: bool = False,
        is_read: bool = False,
    ) -> Any:
        """Send an authenticated Kite Connect request, parse envelope, and map errors."""
        endpoint = "orders" if is_order else "other"
        if is_order:
            self._check_order_limits()
        else:
            self._check_other_limits()

        url = f"{self._base_url}{path}"
        req_timeout = float(self._param("zerodha.request_timeout_s", 10.0))

        self._journal(
            "venue.request",
            {
                "venue": "zerodha",
                "method": method.upper(),
                "path": path,
                "endpoint": endpoint,
                "tag": form.get("tag") if form else None,
            },
        )

        try:
            with httpx.Client(transport=self._http_transport, timeout=req_timeout) as client:
                resp = client.request(
                    method.upper(),
                    url,
                    headers=self._headers(),
                    data=dict(form) if form is not None else None,
                )
        except httpx.TimeoutException as exc:
            raise NetworkError(
                what=f"Request timeout on {method.upper()} {path}: {exc}",
                where="venues/zerodha:transport",
                fix="Resolve unknown outcome via GET /orders",
                retryable=is_read,
            ) from exc
        except httpx.TransportError as exc:
            raise NetworkError(
                what=f"Transport error on {method.upper()} {path}: {exc}",
                where="venues/zerodha:transport",
                fix="Check network connectivity and resolve unknown outcome via GET /orders",
                retryable=is_read,
            ) from exc

        raw_body: Any
        try:
            raw_body = resp.json()
        except Exception:
            raw_body = resp.text

        if resp.status_code == 429:
            err = self._translator.map_error(resp.status_code, raw_body, is_read=is_read)
            delay = self._limiter.record_rate_error("zerodha", endpoint, err)
            self._journal(
                "venue.response",
                {
                    "venue": "zerodha",
                    "method": method.upper(),
                    "path": path,
                    "status_code": 429,
                    "rate_limited": True,
                    "backoff_s": round(delay, 3),
                },
            )
            raise err

        if resp.status_code >= 400 or (
            isinstance(raw_body, Mapping) and raw_body.get("status") == "error"
        ):
            err = self._translator.map_error(resp.status_code, raw_body, is_read=is_read)
            self._journal(
                "venue.response",
                {
                    "venue": "zerodha",
                    "method": method.upper(),
                    "path": path,
                    "status_code": resp.status_code,
                    "error_type": getattr(err, "error_type", ""),
                },
            )
            raise err

        self._limiter.record_success("zerodha", endpoint)
        self._journal(
            "venue.response",
            {
                "venue": "zerodha",
                "method": method.upper(),
                "path": path,
                "status_code": resp.status_code,
                "status": "success",
            },
        )
        if isinstance(raw_body, Mapping):
            return raw_body.get("data")
        return raw_body
