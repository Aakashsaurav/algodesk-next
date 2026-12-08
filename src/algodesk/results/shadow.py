"""Shadow mode and live venue event summarization for session and shadow reports."""

from __future__ import annotations

import json
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")
_DEFAULT_BROKER_PER_MIN = 400
_DEFAULT_BROKER_PER_DAY = 5000


def _parse_payload(ev: Mapping[str, Any]) -> dict[str, Any]:
    raw = ev.get("payload_json", ev.get("payload", {}))
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _parse_ts(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip())
            return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except Exception:
            return None
    return None


def summarize_shadow_events(
    events: Sequence[Mapping[str, Any]],
    *,
    internal_per_min: int = 300,
    zerodha_per_min: int = _DEFAULT_BROKER_PER_MIN,
    internal_per_day: int = 4000,
    zerodha_per_day: int = _DEFAULT_BROKER_PER_DAY,
) -> dict[str, Any]:
    """Aggregate shadow.request, shadow.cancel, and shadow.invalid journal events."""
    requests_total = 0
    cancels_total = 0
    invalid_total = 0
    by_type_product: Counter[str] = Counter()
    invalid_by_reason: Counter[str] = Counter()
    sim_accepted_zerodha_rejected = 0
    max_tag_len = 0
    unmapped_instruments: set[str] = set()
    order_timestamps: list[datetime] = []
    orders_by_ist_day: Counter[str] = Counter()

    for ev in events:
        kind = str(ev.get("kind") or "")
        if kind not in ("shadow.request", "shadow.cancel", "shadow.invalid"):
            continue
        payload = _parse_payload(ev)
        ts = _parse_ts(payload.get("ts") or ev.get("ts_utc"))

        if kind == "shadow.request":
            requests_total += 1
            ot = str(payload.get("order_type") or "?")
            prod = str(payload.get("product") or "?")
            by_type_product[f"{ot}/{prod}"] += 1
            tag = payload.get("tag")
            if isinstance(tag, str):
                max_tag_len = max(max_tag_len, len(tag))
            if ts is not None:
                order_timestamps.append(ts)
                orders_by_ist_day[ts.astimezone(_IST).date().isoformat()] += 1
        elif kind == "shadow.cancel":
            cancels_total += 1
            tag = payload.get("tag")
            if isinstance(tag, str):
                max_tag_len = max(max_tag_len, len(tag))
            if ts is not None:
                order_timestamps.append(ts)
                orders_by_ist_day[ts.astimezone(_IST).date().isoformat()] += 1
        elif kind == "shadow.invalid":
            invalid_total += 1
            if payload.get("sim_accepted"):
                sim_accepted_zerodha_rejected += 1
            inst = str(payload.get("instrument") or "")
            problems = payload.get("problems") or []
            if isinstance(problems, list):
                for prob in problems:
                    p_str = str(prob)
                    invalid_by_reason[p_str] += 1
                    if "broker_keys" in p_str and inst:
                        unmapped_instruments.add(inst)

    order_timestamps.sort()
    peak_per_min = 0
    window: deque[datetime] = deque()
    for ts in order_timestamps:
        window.append(ts)
        while window and (ts - window[0]).total_seconds() > 60.0:
            window.popleft()
        if len(window) > peak_per_min:
            peak_per_min = len(window)

    orders_per_day_max = max(orders_by_ist_day.values(), default=0)

    return {
        "has_shadow": (requests_total + cancels_total + invalid_total) > 0,
        "requests_total": requests_total,
        "cancels_total": cancels_total,
        "invalid_total": invalid_total,
        "by_type_product": dict(sorted(by_type_product.items())),
        "invalid_by_reason": dict(sorted(invalid_by_reason.items())),
        "sim_accepted_zerodha_rejected": sim_accepted_zerodha_rejected,
        "peak_orders_per_min": peak_per_min,
        "orders_per_day_max": orders_per_day_max,
        "internal_per_min": internal_per_min,
        "zerodha_per_min": zerodha_per_min,
        "internal_per_day": internal_per_day,
        "zerodha_per_day": zerodha_per_day,
        "max_tag_len": max_tag_len,
        "unmapped_instruments": sorted(unmapped_instruments),
    }


def format_shadow_block(summary: Mapping[str, Any]) -> list[str]:
    """Render a compact Shadow block (at most 12 lines) for session report."""
    if not summary.get("has_shadow"):
        return []

    tp = summary.get("by_type_product") or {}
    tp_str = ", ".join(f"{k}={v}" for k, v in tp.items()) if tp else "none"

    inv_reasons = summary.get("invalid_by_reason") or {}
    reasons_str = (
        ", ".join(f"{k} ({v})" for k, v in list(inv_reasons.items())[:4]) if inv_reasons else "none"
    )
    if len(inv_reasons) > 4:
        reasons_str += f" (+{len(inv_reasons) - 4} more)"

    unmapped = summary.get("unmapped_instruments") or []
    unmapped_str = ", ".join(unmapped[:5]) if unmapped else "none"
    if len(unmapped) > 5:
        unmapped_str += f" (+{len(unmapped) - 5} more)"

    lines = [
        "Shadow:",
        (
            f"  Requests:           {summary.get('requests_total', 0)} "
            f"(cancels={summary.get('cancels_total', 0)}) | {tp_str}"
        ),
        (
            f"  Invalid:            {summary.get('invalid_total', 0)} "
            f"(sim-accepted/zerodha-rejected={summary.get('sim_accepted_zerodha_rejected', 0)})"
        ),
        f"  Invalid Reasons:    {reasons_str}",
        (
            f"  Peak Rate:          {summary.get('peak_orders_per_min', 0)}/min "
            f"(limits: internal={summary.get('internal_per_min', 300)}, "
            f"zerodha={summary.get('zerodha_per_min', 400)}) | "
            f"{summary.get('orders_per_day_max', 0)}/day "
            f"(limits: internal={summary.get('internal_per_day', 4000)}, "
            f"zerodha={summary.get('zerodha_per_day', 5000)})"
        ),
        f"  Max Tag Length:     {summary.get('max_tag_len', 0)}/20",
        f"  Unmapped Symbols:   {unmapped_str}",
    ]
    return lines


def summarize_venue_events(
    events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Aggregate venue.request, venue.response, and venue.resolve journal events."""
    venue_requests = 0
    rate_limits_429 = 0
    resolve_attempts = 0
    rejects_by_reason: Counter[str] = Counter()

    for ev in events:
        kind = str(ev.get("kind") or "")
        payload = _parse_payload(ev)
        if kind == "venue.request":
            venue_requests += 1
        elif kind == "venue.resolve":
            resolve_attempts += 1
        elif kind == "venue.response":
            http_status = payload.get("http_status") or payload.get("status_code")
            err_type = str(payload.get("error_type") or "")
            if http_status == 429 or err_type == "RateLimited":
                rate_limits_429 += 1
            if payload.get("status") == "error" or err_type:
                msg = str(payload.get("message") or err_type or "venue_error")
                rejects_by_reason[msg] += 1
        elif kind == "order.event" and str(payload.get("kind") or "").lower() == "reject":
            reason = str(payload.get("reason") or "rejected")
            rejects_by_reason[reason] += 1

    has_venue = (venue_requests + rate_limits_429 + resolve_attempts) > 0
    return {
        "has_venue": has_venue,
        "venue_requests": venue_requests,
        "rate_limits_429": rate_limits_429,
        "resolve_attempts": resolve_attempts,
        "rejects_by_reason": dict(sorted(rejects_by_reason.items())),
    }


def format_venue_block(summary: Mapping[str, Any]) -> list[str]:
    """Render Venue block for session report when the run used a reporting venue."""
    if not summary.get("has_venue"):
        return []
    rej = summary.get("rejects_by_reason") or {}
    rej_str = ", ".join(f"{k} ({v})" for k, v in list(rej.items())[:5]) if rej else "none"
    if len(rej) > 5:
        rej_str += f" (+{len(rej) - 5} more)"
    return [
        "Venue:",
        (
            f"  Requests:           {summary.get('venue_requests', 0)} | "
            f"429s: {summary.get('rate_limits_429', 0)} | "
            f"Resolve attempts: {summary.get('resolve_attempts', 0)}"
        ),
        f"  Rejects by Reason:  {rej_str}",
    ]
