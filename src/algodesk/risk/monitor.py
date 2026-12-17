"""Post-fill and pre-submit risk monitors: daily loss, weekly loss, drawdown halt, order rate."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.protocols import Clock, SystemClock
from algodesk.api.services import ParamReader
from algodesk.api.trading import FillEvent
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy

_IST = ZoneInfo("Asia/Kolkata")


def _ist_date(dt: datetime) -> date:
    return dt.astimezone(_IST).date()


class RiskMonitor:
    """Monitors daily loss, weekly loss, drawdown, and order rate against TripPolicy."""

    def __init__(
        self,
        killswitch: KillSwitch,
        portfolio: Any,
        params: ParamReader | Mapping[str, Any],
        profile: str = "conservative",
        allocated_capital: Decimal | None = None,
        risk_state: RiskState | None = None,
        clock: Clock | None = None,
        calendar: Any | None = None,
        notify: Any | None = None,
    ) -> None:
        self.killswitch = killswitch
        self.portfolio = portfolio
        self.params = params
        self.profile = profile
        self.allocated_capital = allocated_capital
        self.risk_state = risk_state
        self.clock = clock or SystemClock()
        self.calendar = calendar
        self.notify = notify

        raw_cap = self.allocated_capital or getattr(self.portfolio, "starting_cash", None)
        init_eq = Decimal(str(raw_cap)) if raw_cap is not None else Decimal("100000.00")
        self._peak_equity: Decimal = init_eq
        self._week_start_equity: Decimal | None = None
        self._week_key: tuple[int, int] | None = None
        self._order_timestamps: deque[datetime] = deque()
        self._last_alert_ts: dict[str, datetime] = {}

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
        default_action: TripAction,
        default_reset: ResetRule,
        default_clear_seconds: float | None = None,
    ) -> tuple[bool, TripPolicy]:
        enabled_raw = self._get_param(f"risk.monitor.{name}.enabled", True)
        enabled = bool(enabled_raw)
        action_raw = str(self._get_param(f"risk.monitor.{name}.action", default_action.value))
        reset_raw = str(self._get_param(f"risk.monitor.{name}.reset", default_reset.value))
        clear_s = self._get_param(f"risk.monitor.{name}.clear_seconds", default_clear_seconds)
        policy = TripPolicy(
            scope=Scope.GLOBAL,
            action=TripAction(action_raw),
            reset=ResetRule(reset_raw),
            clear_seconds=float(clear_s) if clear_s is not None else None,
        )
        return enabled, policy

    def _session_date_ist(self, now_dt: datetime) -> str:
        if self.calendar is not None and hasattr(self.calendar, "session_for"):
            try:
                sess = self.calendar.session_for(now_dt)
                if sess is not None:
                    return str(getattr(sess, "session_date", sess))
            except Exception:
                pass
        return _ist_date(now_dt).isoformat()

    def _capital(self) -> Decimal:
        raw_cap = self.allocated_capital or getattr(self.portfolio, "starting_cash", None)
        return Decimal(str(raw_cap)) if raw_cap is not None else Decimal("100000.00")

    def _notify_transition(self, rule: str, action: TripAction, reason: str) -> None:
        if self.notify is None:
            return
        now_dt = self.clock.now().astimezone(UTC)
        last = self._last_alert_ts.get(rule)
        if last is not None and (now_dt - last).total_seconds() < 60.0:
            return
        self._last_alert_ts[rule] = now_dt
        try:
            if hasattr(self.notify, "notify_risk_state"):
                self.notify.notify_risk_state(rule=rule, action=action.value, reason=reason)
            elif hasattr(self.notify, "notify_error"):
                self.notify.notify_error(f"[{action.value}] {rule}: {reason}", source="risk")
        except Exception:
            pass

    def _trigger(
        self,
        *,
        policy: TripPolicy,
        rule: str,
        reason: str,
        values: dict[str, Any],
        now_dt: datetime,
    ) -> None:
        sess_date = self._session_date_ist(now_dt)
        if policy.action == TripAction.KILL:
            self.killswitch.trip(reason=reason, by="risk_monitor", rule=rule, values=values)
            if self.risk_state is not None:
                self.risk_state.add_block(
                    policy=policy,
                    rule=rule,
                    reason=reason,
                    values=values,
                    session_date=sess_date,
                    now=now_dt,
                )
        elif self.risk_state is not None:
            self.risk_state.add_block(
                policy=policy,
                rule=rule,
                reason=reason,
                values=values,
                session_date=sess_date,
                now=now_dt,
            )
        self._notify_transition(rule, policy.action, reason)

    def on_session_start(
        self, session_date_ist: str | None = None, now: datetime | None = None
    ) -> list[Any]:
        """Advance risk state for a new trading session and reset weekly baseline if new week."""
        now_dt = (now or self.clock.now()).astimezone(UTC)
        sess_str = session_date_ist or self._session_date_ist(now_dt)
        cleared: list[Any] = []
        if self.risk_state is not None:
            cleared = self.risk_state.advance_session(sess_str, now=now_dt)
            if cleared and self.notify is not None and hasattr(self.notify, "notify_risk_cleared"):
                try:
                    self.notify.notify_risk_cleared(
                        rules=[b.rule for b in cleared], session_date=sess_str
                    )
                except Exception:
                    pass

        iso_wk = date.fromisoformat(sess_str).isocalendar()[:2]
        if self._week_key != iso_wk:
            self._week_key = iso_wk
            eq = getattr(self.portfolio, "equity", None)
            self._week_start_equity = Decimal(str(eq)) if eq is not None else self._capital()
        return cleared

    def check_daily_loss(self) -> bool:
        """Inspect daily P&L and apply TripPolicy if daily loss limit is reached or breached."""
        enabled, policy = self._policy(
            "daily_loss", TripAction.BLOCK_ENTRIES, ResetRule.NEXT_SESSION
        )
        if not enabled:
            return False

        day_pnl: Decimal = getattr(self.portfolio, "day_pnl", Decimal("0.00"))
        if day_pnl >= Decimal("0.00"):
            return False

        raw_limit = self._get_param(f"risk.{self.profile}.daily_loss_limit_pct")
        if raw_limit is None:
            return False
        limit_pct = float(raw_limit)

        loss = abs(day_pnl)
        capital = self._capital()
        max_loss = (Decimal(str(limit_pct)) / Decimal("100")) * capital

        if loss >= max_loss:
            compared_vals = {
                "loss": float(loss),
                "limit": float(max_loss),
                "limit_pct": limit_pct,
            }
            self._trigger(
                policy=policy,
                rule="daily_loss_limit_pct",
                reason=f"Daily loss ₹{loss} reached or breached limit ₹{max_loss} ({limit_pct}%)",
                values=compared_vals,
                now_dt=self.clock.now().astimezone(UTC),
            )
            return True
        return False

    def check_weekly_loss(self) -> bool:
        """Inspect weekly P&L and apply TripPolicy if weekly loss limit is reached or breached."""
        enabled, policy = self._policy("weekly_loss", TripAction.BLOCK_ENTRIES, ResetRule.NEXT_WEEK)
        if not enabled:
            return False

        now_dt = self.clock.now().astimezone(UTC)
        sess_str = self._session_date_ist(now_dt)
        iso_wk = date.fromisoformat(sess_str).isocalendar()[:2]
        if self._week_key is None or self._week_key != iso_wk:
            self._week_key = iso_wk
            if self._week_start_equity is None:
                self._week_start_equity = self._capital()

        eq = Decimal(str(getattr(self.portfolio, "equity", self._capital())))
        baseline = (
            self._week_start_equity if self._week_start_equity is not None else self._capital()
        )
        week_pnl = eq - baseline
        if week_pnl >= Decimal("0.00"):
            return False

        raw_limit = self._get_param(f"risk.{self.profile}.weekly_loss_limit_pct")
        if raw_limit is None:
            return False
        limit_pct = float(raw_limit)

        loss = abs(week_pnl)
        capital = self._capital()
        max_loss = (Decimal(str(limit_pct)) / Decimal("100")) * capital

        if loss >= max_loss:
            compared_vals = {
                "weekly_loss": float(loss),
                "limit": float(max_loss),
                "limit_pct": limit_pct,
                "iso_week": f"{iso_wk[0]}-W{iso_wk[1]:02d}",
            }
            self._trigger(
                policy=policy,
                rule="weekly_loss_limit_pct",
                reason=f"Weekly loss ₹{loss} reached or breached limit ₹{max_loss} ({limit_pct}%)",
                values=compared_vals,
                now_dt=now_dt,
            )
            return True
        return False

    def check_drawdown(self) -> bool:
        """Inspect peak-to-trough drawdown and trip kill-switch if drawdown_halt_pct breached."""
        enabled, policy = self._policy("drawdown_halt", TripAction.KILL, ResetRule.MANUAL)
        if not enabled:
            return False

        raw_limit = self._get_param(f"risk.{self.profile}.drawdown_halt_pct")
        if raw_limit is None:
            return False
        limit_pct = float(raw_limit)

        eq = Decimal(str(getattr(self.portfolio, "equity", self._capital())))
        if eq > self._peak_equity:
            self._peak_equity = eq
            return False
        if self._peak_equity <= Decimal("0.00"):
            return False

        dd_pct = ((self._peak_equity - eq) / self._peak_equity) * Decimal("100")
        if dd_pct >= Decimal(str(limit_pct)):
            compared_vals = {
                "drawdown_pct": float(dd_pct),
                "limit_pct": limit_pct,
                "peak_equity": float(self._peak_equity),
                "equity": float(eq),
            }
            self._trigger(
                policy=policy,
                rule="drawdown_halt_pct",
                reason=f"Drawdown {dd_pct:.2f}% reached or breached halt limit {limit_pct}%",
                values=compared_vals,
                now_dt=self.clock.now().astimezone(UTC),
            )
            return True
        return False

    def record_order_submission(self, now: datetime | None = None) -> bool:
        """Record order submission and block entries if rate exceeds max_orders_per_minute."""
        enabled, policy = self._policy(
            "order_rate", TripAction.BLOCK_ENTRIES, ResetRule.AUTO, default_clear_seconds=60.0
        )
        if not enabled:
            return False

        raw_max = self._get_param(f"risk.{self.profile}.max_orders_per_minute")
        if raw_max is None:
            return False
        max_orders = int(raw_max)
        window_s = float(self._get_param("risk.monitor.order_rate.window_seconds", 60))

        now_dt = (now or self.clock.now()).astimezone(UTC)
        cutoff = now_dt - timedelta(seconds=window_s)
        while self._order_timestamps and self._order_timestamps[0] <= cutoff:
            self._order_timestamps.popleft()
        self._order_timestamps.append(now_dt)

        if len(self._order_timestamps) > max_orders:
            compared_vals = {
                "orders_in_window": len(self._order_timestamps),
                "max_orders_per_minute": max_orders,
                "window_seconds": window_s,
            }
            self._trigger(
                policy=policy,
                rule="order_rate",
                reason=(
                    f"Order rate {len(self._order_timestamps)}/{int(window_s)}s "
                    f"exceeded limit {max_orders}"
                ),
                values=compared_vals,
                now_dt=now_dt,
            )
            return True
        return False

    def export_state(self) -> dict[str, Any]:
        """Serialize drawdown peak and weekly/daily loss baselines."""
        return {
            "peak_equity": str(self._peak_equity),
            "week_start_equity": (
                str(self._week_start_equity) if self._week_start_equity is not None else None
            ),
            "week_key": list(self._week_key) if self._week_key is not None else None,
            "daily_baseline": str(getattr(self.portfolio, "_start_of_day_equity", self._capital())),
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Restore drawdown peak and weekly loss baseline from snapshot."""
        if "peak_equity" in state and state["peak_equity"] is not None:
            restored_peak = Decimal(str(state["peak_equity"]))
            if restored_peak > self._peak_equity:
                self._peak_equity = restored_peak
        if "week_start_equity" in state and state["week_start_equity"] is not None:
            self._week_start_equity = Decimal(str(state["week_start_equity"]))
        if (
            "week_key" in state
            and isinstance(state["week_key"], (list, tuple))
            and len(state["week_key"]) == 2
        ):
            self._week_key = (int(state["week_key"][0]), int(state["week_key"][1]))

    def on_fill(self, fill_event: FillEvent) -> bool:
        """Event handler called after every trade fill."""
        d_tripped = self.check_daily_loss()
        w_tripped = self.check_weekly_loss()
        dd_tripped = self.check_drawdown()
        return d_tripped or w_tripped or dd_tripped
