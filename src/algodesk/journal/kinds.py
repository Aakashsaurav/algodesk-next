"""Event kinds catalogue and registration for append-only journal.

INV-8: Append-only durability and tamper-evident audit trail.
M1 Design 8.1: Registered event catalogue.
"""

from __future__ import annotations

import re

_KIND_REGEX = re.compile(r"^[a-z][a-z0-9_.]*$")

M1_DESIGN_8_1_KINDS: frozenset[str] = frozenset(
    {
        "run.start",
        "config.effective",
        "registry.snapshot",
        "instruments.loaded",
        "instruments.tick_diff",
        "feed.connected",
        "tick.stats",
        "bar.stats",
        "signal",
        "intent",
        "risk.decision",
        "order.created",
        "order.event",
        "fill",
        "portfolio.snapshot",
        "error",
        "run.end",
    }
)

NEW_OBSERVABILITY_KINDS: frozenset[str] = frozenset(
    {
        "proc.stats",
        "latency.stats",
    }
)

REGISTERED_EVENT_KINDS: set[str] = {
    # Session lifecycle & configuration
    "run.start",
    "run.warmup_override",
    "config.effective",
    "registry.snapshot",
    "instruments.loaded",
    "instruments.diff",
    "instruments.tick_diff",
    "universe.frozen",
    "feed.connected",
    "feed.disconnected",
    "feed.auth_failed",
    "feed.no_session",
    "feed.gap",
    "feed.late_tick",
    "recorder.file",
    "recorder.disk_low",
    "tick.stats",
    "bar.stats",
    "bar.timer_close",
    "proc.stats",
    "latency.stats",
    "market.closing",
    "system.keep_awake",
    "system.suspended",
    "run.end",
    # Trading events
    "signal",
    "intent",
    "risk.decision",
    "order.created",
    "order.event",
    "order.duplicate_terminal",
    "fill",
    "position.change",
    "portfolio.snapshot",
    # Operational & risk events
    "alert.sent",
    "alert.failed",
    "killswitch.change",
    "killswitch.trip",
    "killswitch.clear",
    "risk.state",
    "risk.cleared",
    "guard.state",
    "order.unfilled_warn",
    "order.unfilled_cancel",
    "timer",
    "timer.strategy",
    "error",
    "strategy.error",
    "strategy.halted",
    "strategy.stats",
    "strategy.warmup_incomplete",
    # Screen & rotation events
    "screen.failed",
    "screen.missing_daily_bar",
    "screen.rebalance_skipped",
    # Recovery & data events
    "journal.run_recovered",
    "data.validation",
    "data.write",
    "data.quarantine",
    "data.accumulate",
    "data.actions",
    "data.closures.clear",
    "data.commit",
    "data.coverage.prune",
    "data.coverage.repair",
    "data.coverage_reset_empty",
    "data.deleted",
    "data.fetch",
    "data.fetch_empty_suspect",
    "data.import",
    "data.migrate_ids.file",
    "data.migrate_ids.finalized",
    "data.override",
    "data.phantom_bar_dropped",
    "data.rate_limit_pause",
    "data.refresh",
    "groups.import",
    # Remote control & runner events
    "control.command",
    "control.rejected",
    "control.poll_error",
    "control.stale_dropped",
    "login.attempt",
    "runner.pull",
    # Venue transport & auth events
    "venue.request",
    "venue.response",
    "venue.resolve",
    "venue.auth",
    "venue.authorisation_required",
    # Reconciliation & flatten events (M6-3)
    "recon.result",
    "recon.mismatch",
    "recon.ack",
    "recon.baseline",
    "flatten.request",
    # Shadow mode events (M6-4)
    "shadow.request",
    "shadow.cancel",
    "shadow.invalid",
    # Strategy lifecycle events (M8-1)
    "lifecycle.change",
    "lifecycle.override",
    # Campaign state, corporate-action hold & lifecycle events (M8-2, M8-4)
    "state.snapshot",
    "state.restore",
    "state.mismatch",
    "corp_action.hold_block",
    "campaign.start",
    "campaign.pause",
    "campaign.resume",
}


def register_event_kind(kind: str) -> None:
    """Register a new event kind into the valid catalogue."""
    if not isinstance(kind, str) or not _KIND_REGEX.match(kind):
        raise ValueError(f"Invalid event kind format: {kind!r}")
    REGISTERED_EVENT_KINDS.add(kind)


def is_registered_kind(kind: str) -> bool:
    """Check if an event kind is in the registered catalogue."""
    return kind in REGISTERED_EVENT_KINDS
