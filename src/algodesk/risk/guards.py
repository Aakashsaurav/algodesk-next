"""Health guards on TripPolicy (stale_receive, stale_exchange, feed_delay_p95, etc.)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from algodesk.api.errors import ConfigError
from algodesk.api.protocols import Clock, SystemClock
from algodesk.api.services import JournalWriter, ParamReader
from algodesk.api.trading import OrderSpec, OrderType, PlaceOrder, Product, Side
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy


@dataclass
class GuardEvent:
    """Recorded guard transition lifecycle event for metrics and reporting."""

    rule: str
    scope: str
    target: str
    action: str
    start_time: str
    values: dict[str, Any] = field(default_factory=dict)
    end_time: str | None = None
    duration_s: float | None = None
    ended_by: str | None = None
    wall_clock: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary."""
        return asdict(self)


def _exchange_of(instrument: str) -> str:
    """Extract lowercase exchange code from InstrumentId string (e.g. 'NSE:EQ:TCS' -> 'nse')."""
    parts = str(instrument).split(":", 1)
    return parts[0].lower() if parts and parts[0] else "default"


def _p95(values: list[float]) -> float:
    """Compute linear-interpolated 95th percentile on a non-empty list."""
    if not values:
        return 0.0
    s = sorted(values)
    idx = 0.95 * (len(s) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    frac = idx - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


class HealthGuards:
    """Evaluates health guards against TripPolicy, updating RiskState, journal, and notifier."""

    def __init__(
        self,
        params: ParamReader | Mapping[str, Any],
        risk_state: RiskState | None = None,
        clock: Clock | None = None,
        journal: JournalWriter | Any | None = None,
        notify: Any | None = None,
        calendar: Any | None = None,
    ) -> None:
        self.params = params
        self.risk_state = risk_state
        self.clock = clock or SystemClock()
        self.journal = journal
        self.notify = notify
        self.calendar = calendar

        self._last_recv_ts: dict[str, datetime] = {}
        self._last_exch_ts: dict[str, datetime] = {}
        self._delay_windows: dict[str, deque[tuple[datetime, float]]] = {}
        self._active: dict[tuple[str, str], GuardEvent] = {}
        self._history: list[GuardEvent] = []
        self._last_alert_ts: dict[tuple[str, str, str], datetime] = {}
        self._suspend_active: bool = False
        self._ticks_resumed_at: datetime | None = None

    def _get_param(self, key: str, default: Any = None) -> Any:
        if hasattr(self.params, "get"):
            try:
                pval: Any = self.params.get(key)
                if pval is not None:
                    return getattr(pval, "value", pval)
            except Exception:
                return default
        return default

    def _policy(
        self,
        name: str,
        scope: Scope,
        default_action: TripAction,
        default_reset: ResetRule,
        default_clear_seconds: float | None = None,
    ) -> tuple[bool, TripPolicy]:
        enabled = bool(self._get_param(f"risk.monitor.{name}.enabled", True))
        action_raw = str(self._get_param(f"risk.monitor.{name}.action", default_action.value))
        reset_raw = str(self._get_param(f"risk.monitor.{name}.reset", default_reset.value))
        clear_s = self._get_param(f"risk.monitor.{name}.clear_seconds", default_clear_seconds)
        return enabled, TripPolicy(
            scope=scope,
            action=TripAction(action_raw),
            reset=ResetRule(reset_raw),
            clear_seconds=float(clear_s) if clear_s is not None else None,
        )

    def _exchange_limit(self, guard_name: str, exchange: str, default: float) -> float:
        val = self._get_param(f"risk.monitor.{guard_name}.{exchange}_seconds", None)
        if val is None:
            val = self._get_param(f"risk.monitor.{guard_name}.default_seconds", default)
        return float(val) if val is not None else default

    def _journal_guard(self, kind: str, payload: dict[str, Any]) -> None:
        if self.journal is not None and hasattr(self.journal, "append"):
            try:
                self.journal.append(kind, payload, durable=True)
            except TypeError:
                self.journal.append(kind, payload)

    def _send_transition_alert(
        self, rule: str, target: str, phase: str, action: str, message: str, now_dt: datetime
    ) -> None:
        if self.notify is None:
            return
        key = (rule, target, phase)
        last = self._last_alert_ts.get(key)
        if last is not None and (now_dt - last).total_seconds() < 60.0:
            return
        self._last_alert_ts[key] = now_dt
        try:
            if hasattr(self.notify, "notify_risk_state"):
                self.notify.notify_risk_state(rule=rule, action=f"{action}:{phase}", reason=message)
            elif hasattr(self.notify, "notify_error"):
                self.notify.notify_error(message, source="risk.guard")
        except Exception:
            pass

    def _start_guard(
        self,
        *,
        policy: TripPolicy,
        rule: str,
        target: str,
        reason: str,
        values: dict[str, Any],
        now_dt: datetime,
        wall_clock: bool = False,
    ) -> None:
        key = (rule, target)
        if key in self._active:
            return
        now_utc = now_dt.astimezone(UTC)
        ev = GuardEvent(
            rule=rule,
            scope=policy.scope.value,
            target=target,
            action=policy.action.value,
            start_time=now_utc.isoformat(),
            values=dict(values),
            wall_clock=wall_clock,
        )
        self._active[key] = ev
        if self.risk_state is not None:
            self.risk_state.add_block(
                policy=policy,
                rule=rule,
                reason=reason,
                values=values,
                target=target,
                now=now_utc,
            )
        self._journal_guard(
            "guard.state",
            {
                "state": "active",
                "rule": rule,
                "scope": policy.scope.value,
                "target": target,
                "action": policy.action.value,
                "reason": reason,
                "values": {k: str(v) for k, v in values.items()},
                "wall_clock": wall_clock,
                "ts": now_utc.isoformat(),
            },
        )
        self._send_transition_alert(
            rule,
            target,
            "start",
            policy.action.value,
            f"Guard {rule} ({target or 'global'}) [{policy.action.value}]: {reason}",
            now_utc,
        )

    def _end_guard(
        self,
        *,
        rule: str,
        target: str,
        ended_by: str,
        now_dt: datetime,
    ) -> None:
        key = (rule, target)
        ev = self._active.pop(key, None)
        if ev is None:
            return
        now_utc = now_dt.astimezone(UTC)
        start_dt = datetime.fromisoformat(ev.start_time).astimezone(UTC)
        dur = max(0.0, (now_utc - start_dt).total_seconds())
        ev.end_time = now_utc.isoformat()
        ev.duration_s = round(dur, 3)
        ev.ended_by = ended_by
        self._history.append(ev)
        if self.risk_state is not None:
            self.risk_state.clear_target(
                rule=rule, target=target, reason=ended_by, by=ended_by, now=now_utc
            )
        self._journal_guard(
            "guard.state",
            {
                "state": "cleared",
                "rule": rule,
                "scope": ev.scope,
                "target": target,
                "action": ev.action,
                "ended_by": ended_by,
                "duration_s": ev.duration_s,
                "wall_clock": ev.wall_clock,
                "ts": now_utc.isoformat(),
            },
        )
        self._send_transition_alert(
            rule,
            target,
            "end",
            ev.action,
            f"Guard {rule} ({target or 'global'}) cleared ({ended_by}) after {ev.duration_s:.1f}s",
            now_utc,
        )

    def on_tick(
        self,
        instrument: str,
        exch_ts: datetime,
        recv_ts: datetime,
        now_dt: datetime | None = None,
    ) -> None:
        """Update tick timestamps, check feed_delay_p95, and clear recovery guards."""
        now = (now_dt or self.clock.now()).astimezone(UTC)
        inst_str = str(instrument)
        exch = _exchange_of(inst_str)
        self._last_recv_ts[inst_str] = recv_ts.astimezone(UTC)
        self._last_exch_ts[inst_str] = exch_ts.astimezone(UTC)

        # Clear stale_receive if fresh tick arrived
        if ("stale_receive", inst_str) in self._active:
            lim = self._exchange_limit("stale_receive", exch, 5.0 if exch != "mcx" else 90.0)
            if (now - self._last_recv_ts[inst_str]).total_seconds() <= lim:
                self._end_guard(
                    rule="stale_receive", target=inst_str, ended_by="recovered", now_dt=now
                )

        # Clear stale_exchange if fresh exchange timestamp arrived
        if ("stale_exchange", inst_str) in self._active:
            lim = self._exchange_limit("stale_exchange", exch, 4.0 if exch != "mcx" else 235.0)
            if (now - self._last_exch_ts[inst_str]).total_seconds() <= lim:
                self._end_guard(
                    rule="stale_exchange", target=inst_str, ended_by="recovered", now_dt=now
                )

        # Suspension recovery: clear once ticks resume for clear_seconds
        if self._suspend_active:
            if self._ticks_resumed_at is None:
                self._ticks_resumed_at = now
            else:
                _, susp_policy = self._policy(
                    "suspension", Scope.GLOBAL, TripAction.BLOCK_ENTRIES, ResetRule.AUTO, 30
                )
                clear_s = susp_policy.clear_seconds or 30.0
                if (now - self._ticks_resumed_at).total_seconds() >= clear_s:
                    self._suspend_active = False
                    self._ticks_resumed_at = None
                    self._end_guard(
                        rule="suspension", target="", ended_by="ticks_resumed", now_dt=now
                    )

        # Rolling feed_delay_p95 per exchange
        enabled_fd, fd_policy = self._policy(
            "feed_delay_p95", Scope.GLOBAL, TripAction.WARN, ResetRule.AUTO, 60
        )
        if enabled_fd:
            win_s = float(self._get_param("risk.monitor.feed_delay_p95.window_seconds", 300))
            delay_s = max(0.0, (recv_ts.astimezone(UTC) - exch_ts.astimezone(UTC)).total_seconds())
            dq = self._delay_windows.setdefault(exch, deque())
            dq.append((now, delay_s))
            cutoff = now - timedelta(seconds=win_s)
            while dq and dq[0][0] < cutoff:
                dq.popleft()
            p95_val = _p95([d for _, d in dq])
            fd_limit = self._exchange_limit("feed_delay_p95", exch, 4.0 if exch != "mcx" else 235.0)
            if p95_val > fd_limit:
                self._start_guard(
                    policy=fd_policy,
                    rule="feed_delay_p95",
                    target=exch,
                    reason=f"{exch.upper()} feed delay p95 {p95_val:.2f}s exceeds {fd_limit:.1f}s",
                    values={"exchange": exch, "p95_s": round(p95_val, 3), "limit_s": fd_limit},
                    now_dt=now,
                    wall_clock=True,
                )
            elif ("feed_delay_p95", exch) in self._active:
                self._end_guard(
                    rule="feed_delay_p95", target=exch, ended_by="recovered", now_dt=now
                )

    def check_staleness(self, now_dt: datetime | None = None) -> None:
        """Evaluate stale_receive and stale_exchange across tracked instruments."""
        now = (now_dt or self.clock.now()).astimezone(UTC)
        en_rx, rx_policy = self._policy(
            "stale_receive", Scope.INSTRUMENT, TripAction.BLOCK_ENTRIES, ResetRule.AUTO, 15
        )
        en_ex, ex_policy = self._policy(
            "stale_exchange", Scope.INSTRUMENT, TripAction.WARN, ResetRule.AUTO, 30
        )

        if en_rx:
            for inst_str, recv_ts in self._last_recv_ts.items():
                exch = _exchange_of(inst_str)
                lim = self._exchange_limit("stale_receive", exch, 5.0 if exch != "mcx" else 90.0)
                age_s = (now - recv_ts).total_seconds()
                if age_s > lim:
                    self._start_guard(
                        policy=rx_policy,
                        rule="stale_receive",
                        target=inst_str,
                        reason=f"Receive age {age_s:.2f}s exceeds {lim:.1f}s ({exch.upper()})",
                        values={
                            "instrument": inst_str,
                            "exchange": exch,
                            "age_s": round(age_s, 3),
                            "limit_s": lim,
                        },
                        now_dt=now,
                    )

        if en_ex:
            for inst_str, exch_ts in self._last_exch_ts.items():
                exch = _exchange_of(inst_str)
                lim = self._exchange_limit("stale_exchange", exch, 4.0 if exch != "mcx" else 235.0)
                lag_s = (now - exch_ts).total_seconds()
                if lag_s > lim:
                    self._start_guard(
                        policy=ex_policy,
                        rule="stale_exchange",
                        target=inst_str,
                        reason=f"Exchange lag {lag_s:.2f}s exceeds {lim:.1f}s ({exch.upper()})",
                        values={
                            "instrument": inst_str,
                            "exchange": exch,
                            "lag_s": round(lag_s, 3),
                            "limit_s": lim,
                        },
                        now_dt=now,
                    )

    def on_suspend(self, seconds: float, now_dt: datetime | None = None) -> None:
        """Trigger global suspension guard until ticks resume for clear_seconds."""
        now = (now_dt or self.clock.now()).astimezone(UTC)
        enabled, policy = self._policy(
            "suspension", Scope.GLOBAL, TripAction.BLOCK_ENTRIES, ResetRule.AUTO, 30
        )
        if not enabled:
            return
        self._suspend_active = True
        self._ticks_resumed_at = None
        # Keep block active until ticks resume for clear_seconds (not time-expired alone)
        hold_policy = TripPolicy(
            scope=Scope.GLOBAL,
            action=policy.action,
            reset=ResetRule.MANUAL,
        )
        self._start_guard(
            policy=hold_policy,
            rule="suspension",
            target="",
            reason=f"Process suspended for {seconds:.1f}s; waiting for ticks to resume",
            values={
                "suspended_seconds": round(seconds, 2),
                "clear_seconds": policy.clear_seconds or 30,
            },
            now_dt=now,
            wall_clock=True,
        )

    def on_strategy_halted(
        self, strategy_name: str, reason: str, now_dt: datetime | None = None
    ) -> None:
        """Record strategy_errors block on the halted strategy's scope (manual reset)."""
        now = (now_dt or self.clock.now()).astimezone(UTC)
        enabled, policy = self._policy(
            "strategy_errors", Scope.STRATEGY, TripAction.BLOCK_ENTRIES, ResetRule.MANUAL
        )
        if not enabled:
            return
        self._start_guard(
            policy=policy,
            rule="strategy_errors",
            target=strategy_name,
            reason=reason,
            values={"strategy": strategy_name},
            now_dt=now,
        )

    def on_clock_skew(self, offset_ms: float, now_dt: datetime | None = None) -> bool:
        """Block entries globally when clock offset exceeds ops.max_clock_offset_ms."""
        now = (now_dt or self.clock.now()).astimezone(UTC)
        max_ms = float(self._get_param("ops.max_clock_offset_ms", 500))
        if abs(float(offset_ms)) > max_ms:
            policy = TripPolicy(
                scope=Scope.GLOBAL,
                action=TripAction.BLOCK_ENTRIES,
                reset=ResetRule.NEXT_SESSION,
            )
            self._start_guard(
                policy=policy,
                rule="clock_skew",
                target="",
                reason=f"Clock offset {offset_ms:.1f} ms exceeds {max_ms:.0f} ms",
                values={"offset_ms": round(float(offset_ms), 1), "max_ms": max_ms},
                now_dt=now,
                wall_clock=True,
            )
            return True
        if ("clock_skew", "") in self._active:
            self._end_guard(rule="clock_skew", target="", ended_by="recovered", now_dt=now)
        return False

    def all_events(self) -> list[dict[str, Any]]:
        """Return all guard events (completed + still active) as dictionaries."""
        out = [ev.to_dict() for ev in self._history]
        for ev in self._active.values():
            out.append(ev.to_dict())
        return out


VALID_OUTAGE_POLICIES = frozenset({"hold_and_alert", "flatten_if_possible", "manual_only"})


def validate_outage_policy(policy: str, strategy_name: str = "") -> str:
    """Validate strategy outage_policy parameter at startup."""
    val = str(policy or "hold_and_alert")
    if val not in VALID_OUTAGE_POLICIES:
        raise ConfigError(
            what=f"Invalid outage_policy '{val}' for strategy '{strategy_name}'",
            where="validate_outage_policy",
            fix=f"Set outage_policy to one of: {', '.join(sorted(VALID_OUTAGE_POLICIES))}",
        )
    return val


class OutagePolicyManager:
    """Tracks feed outage duration and executes per-strategy outage_policy."""

    def __init__(self, policies: Mapping[str, str] | None = None) -> None:
        self.policies: dict[str, str] = {
            k: validate_outage_policy(v, k) for k, v in (policies or {}).items()
        }
        self.feed_halted_at: datetime | None = None
        self.triggered: bool = False
        self.pending_flatten_strategies: set[str] = set()

    def register_strategy(self, name: str, policy: str = "hold_and_alert") -> None:
        """Validate and register a strategy's outage policy."""
        self.policies[name] = validate_outage_policy(policy, name)

    def on_feed_disconnected(self, now_dt: datetime) -> None:
        """Record start of a feed halt if not already halted."""
        if self.feed_halted_at is None:
            self.feed_halted_at = now_dt.astimezone(UTC)
            self.triggered = False

    def on_feed_connected(self, now_dt: datetime) -> None:
        """Clear feed halt timer when feed reconnects or ticks resume."""
        self.feed_halted_at = None
        self.triggered = False

    def check_outage(
        self,
        now_dt: datetime,
        flatten_after_seconds: float,
        notify: Any | None = None,
    ) -> list[str]:
        """Trigger outage actions if feed halt exceeds flatten_after_seconds."""
        if self.feed_halted_at is None or self.triggered:
            return []
        elapsed = (now_dt.astimezone(UTC) - self.feed_halted_at).total_seconds()
        if elapsed < float(flatten_after_seconds):
            return []
        self.triggered = True
        actions_taken: list[str] = []
        for strat, policy in sorted(self.policies.items()):
            if policy == "hold_and_alert":
                msg = (
                    f"Feed outage {elapsed:.0f}s >= {flatten_after_seconds:.0f}s "
                    f"for {strat}: hold_and_alert (holding)"
                )
                actions_taken.append(f"{strat}:hold_and_alert")
            elif policy == "manual_only":
                msg = (
                    f"Feed outage {elapsed:.0f}s >= {flatten_after_seconds:.0f}s "
                    f"for {strat}: manual_only (no auto action)"
                )
                actions_taken.append(f"{strat}:manual_only")
            else:
                msg = (
                    f"Feed outage {elapsed:.0f}s >= {flatten_after_seconds:.0f}s "
                    f"for {strat}: flatten_if_possible (queued)"
                )
                self.pending_flatten_strategies.add(strat)
                actions_taken.append(f"{strat}:flatten_if_possible")
            if notify is not None and hasattr(notify, "notify_error"):
                try:
                    notify.notify_error(msg, source="outage")
                except Exception:
                    pass
        return actions_taken

    def build_flatten_intents(
        self,
        positions: Mapping[Any, Any],
        latest_quotes: Mapping[Any, Any],
        now_dt: datetime,
    ) -> list[PlaceOrder]:
        """Build reducing MARKET intents for open positions with available quotes."""
        if not self.pending_flatten_strategies:
            return []
        intents: list[PlaceOrder] = []
        ts_tag = int(now_dt.astimezone(UTC).timestamp())
        for pos in positions.values():
            qty = int(getattr(pos, "qty", 0))
            if qty == 0:
                continue
            inst = getattr(pos, "instrument", None)
            if inst is None or inst not in latest_quotes:
                continue
            side = Side.SELL if qty > 0 else Side.BUY
            prod = getattr(pos, "product", Product.MIS)
            if not isinstance(prod, Product):
                prod = Product(str(prod))
            intents.append(
                PlaceOrder(
                    intent_id=f"outage_flatten_{inst}_{ts_tag}",
                    spec=OrderSpec(
                        instrument=inst,
                        side=side,
                        qty=abs(qty),
                        type=OrderType.MARKET,
                        product=prod,
                        tag="outage_flatten",
                    ),
                )
            )
        return intents
