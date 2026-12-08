"""Risk Engine evaluating pre-trade intents against data integrity, killswitch, and plugin rules.

Operates with strict fail-closed semantics and no short-circuiting across evaluated rules.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from algodesk.api.protocols import RiskRule
from algodesk.api.services import JournalWriter
from algodesk.api.trading import CancelOrder, Intent, PlaceOrder, Product, RiskDecision, Side
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import RiskState, TripAction
from algodesk.risk.view import RiskViewContext

ENTRY_ONLY_RULES = {
    "daily_loss_limit_pct",
    "daily_loss",
    "max_open_positions",
    "entry_window",
    "duplicate_entry_guard",
    "cash_available",
    "max_gross_exposure_pct",
    "max_order_value_pct",
}


def is_reducing_intent(intent: Intent, view: RiskViewContext) -> bool:
    """Determine if intent reduces or closes an existing open position."""
    if isinstance(intent, CancelOrder):
        return True

    if not isinstance(intent, PlaceOrder):
        return False

    spec = intent.spec
    inst_str = str(spec.instrument)
    prod_val = spec.product.value

    # Check matching position
    for pos in view.positions.values():
        p_inst = str(pos.instrument)
        p_prod = pos.product.value if isinstance(pos.product, Product) else str(pos.product)
        if p_inst == inst_str and p_prod == prod_val:
            if pos.qty > 0 and spec.side == Side.SELL and spec.qty <= pos.qty:
                return True
            if pos.qty < 0 and spec.side == Side.BUY and spec.qty <= abs(pos.qty):
                return True

    return False


class RiskEngine:
    """Pre-trade risk evaluator running data integrity, kill-switch, and all rule plugins."""

    def __init__(
        self,
        killswitch: KillSwitch,
        rules: Sequence[RiskRule] = (),
        journal: JournalWriter | Any | None = None,
        observe: bool = False,
        allow_reducing_on_killswitch: bool = False,
        risk_state: RiskState | None = None,
    ) -> None:
        self.killswitch = killswitch
        self.rules = list(rules)
        self.journal = journal
        self.observe = observe
        self.allow_reducing_on_killswitch = allow_reducing_on_killswitch
        self.risk_state = risk_state
        self.rejects_by_rule: dict[str, int] = {}

    def add_rule(self, rule: RiskRule) -> None:
        """Register an active risk rule."""
        self.rules.append(rule)

    def evaluate(
        self, intent: Intent, view: RiskViewContext, *, flatten: bool = False
    ) -> RiskDecision:
        """Evaluate an intent against safety controls and all loaded risk rules."""
        intent_id = getattr(intent, "intent_id", "")

        # Check reducing intent
        reducing = is_reducing_intent(intent, view)

        # INV-12: flatten path may ONLY reduce an existing position (or cancel)
        if flatten and not reducing:
            decision = RiskDecision(
                allow=False,
                rule="flatten.non_reducing",
                reason="Flatten intent must reduce an existing open position",
                values={"flatten": True, "reducing": False},
            )
            self._journal_decision(intent_id, decision)
            return decision

        # (a) Kill-switch check (bypassed only by flatten reducing path or backtest swing)
        if self.killswitch.is_active():
            if not (reducing and (flatten or self.allow_reducing_on_killswitch)):
                ks_status = self.killswitch.status()
                reason = ks_status.get("reason", "Kill-switch engaged")
                rule_name = ks_status.get("rule") or "killswitch"
                ks_vals = ks_status.get("values") or {}
                decision = RiskDecision(
                    allow=False,
                    rule="killswitch",
                    reason=f"Kill-switch active: {reason}",
                    values={
                        "active": True,
                        "reason": reason,
                        "tripped_rule": rule_name,
                        **ks_vals,
                    },
                )
                self._journal_decision(intent_id, decision)
                return decision

        # (a2) RiskState blocks check (most restrictive wins)
        if self.risk_state is not None:
            strat_name = getattr(intent, "strategy", None)
            inst_name = str(intent.spec.instrument) if isinstance(intent, PlaceOrder) else None
            eff_action, eff_block = self.risk_state.effective_action(
                strategy=strat_name,
                instrument=inst_name,
                now=view.clock.now(),
            )
            if eff_block is not None:
                if eff_action == TripAction.KILL and not (
                    reducing and (flatten or self.allow_reducing_on_killswitch)
                ):
                    decision = RiskDecision(
                        allow=False,
                        rule=eff_block.rule,
                        reason=eff_block.reason,
                        values={
                            **eff_block.values,
                            "action": eff_action.value,
                            "scope": eff_block.scope.value,
                        },
                    )
                    self._journal_decision(intent_id, decision)
                    return decision
                if eff_action == TripAction.BLOCK_ENTRIES and not reducing:
                    decision = RiskDecision(
                        allow=False,
                        rule=eff_block.rule,
                        reason=eff_block.reason,
                        values={
                            **eff_block.values,
                            "action": eff_action.value,
                            "scope": eff_block.scope.value,
                        },
                    )
                    self._journal_decision(intent_id, decision)
                    return decision

        # CancelOrder does not require market quote or trading session check
        if isinstance(intent, CancelOrder):
            decision = RiskDecision(
                allow=True, rule="cancel_order", reason="Cancel order approved", values={}
            )
            self._journal_decision(intent_id, decision)
            return decision

        if not isinstance(intent, PlaceOrder):
            decision = RiskDecision(
                allow=False,
                rule="invalid_intent",
                reason=f"Unsupported intent type {type(intent)}",
                values={},
            )
            self._journal_decision(intent_id, decision)
            return decision

        # (b) Data integrity checks
        spec = intent.spec
        inst_id = spec.instrument

        # 1. Instrument known
        if view.instruments and inst_id not in view.instruments:
            decision = RiskDecision(
                allow=False,
                rule="data_integrity.unknown_instrument",
                reason=f"Unknown instrument: {inst_id}",
                values={"instrument": str(inst_id)},
            )
            self._journal_decision(intent_id, decision)
            return decision

        # 2. Quote present
        quote = view.quote_for(inst_id)
        if quote is None:
            decision = RiskDecision(
                allow=False,
                rule="data_integrity.missing_quote",
                reason=f"Missing market quote for {inst_id}",
                values={"instrument": str(inst_id)},
            )
            self._journal_decision(intent_id, decision)
            return decision

        # 3. Quote staleness (prefer per-exchange stale_receive limit if configured)
        profile = view.profile
        stale_key = f"risk.{profile}.stale_data_seconds"
        stale_limit_s: float | None = None
        if hasattr(view.params, "get"):
            inst_str = str(inst_id)
            exch = getattr(inst_id, "exchange", None) or (
                inst_str.split(":", 1)[0] if ":" in inst_str else ""
            )
            exch = str(exch).lower()
            if exch:
                try:
                    ex_val: Any = view.params.get(f"risk.monitor.stale_receive.{exch}_seconds")
                    if ex_val is not None:
                        stale_limit_s = float(getattr(ex_val, "value", ex_val))
                except Exception:
                    stale_limit_s = None
            if stale_limit_s is None:
                try:
                    param_val: Any = view.params.get(stale_key)
                    if param_val is not None:
                        stale_limit_s = float(getattr(param_val, "value", param_val))
                except Exception:
                    stale_limit_s = None

        if stale_limit_s is None:
            # Fail closed on missing parameter
            decision = RiskDecision(
                allow=False,
                rule="fail_closed.missing_param",
                reason=f"Missing required parameter '{stale_key}'",
                values={"param": stale_key},
            )
            self._journal_decision(intent_id, decision)
            return decision

        now_ts = view.clock.now()
        age_s = (now_ts - quote.recv_ts).total_seconds()
        if age_s > stale_limit_s:
            decision = RiskDecision(
                allow=False,
                rule="data_integrity.stale_data",
                reason=f"Quote age {age_s:.2f}s exceeds stale limit {stale_limit_s}s",
                values={"age_s": age_s, "limit_s": stale_limit_s},
            )
            self._journal_decision(intent_id, decision)
            return decision

        # 4. Entry allowed by SessionManager
        reducing = is_reducing_intent(intent, view)
        if not reducing and view.session_manager is not None:
            if hasattr(view.session_manager, "trading_allowed"):
                if not view.session_manager.trading_allowed(inst_id, now_ts):
                    decision = RiskDecision(
                        allow=False,
                        rule="data_integrity.session_closed",
                        reason=f"Market session closed for {inst_id}",
                        values={"instrument": str(inst_id)},
                    )
                    self._journal_decision(intent_id, decision)
                    return decision

        # 5. Oversell guard for reducing / long-only positions
        oversell_decision = self._check_oversell_guard(
            intent, view, profile, force_for_flatten=flatten
        )
        if oversell_decision is not None:
            self._journal_decision(intent_id, oversell_decision)
            return oversell_decision

        # (c) Run ALL rules of all loaded risk-rule plugins (NO SHORT-CIRCUIT)
        all_decisions: list[RiskDecision] = []

        all_rules: list[Any] = []
        for r in self.rules:
            if hasattr(r, "rules") and isinstance(r.rules, (list, tuple)):
                all_rules.extend(r.rules)
            else:
                all_rules.append(r)

        for rule in all_rules:
            # Check rule name
            rule_name = getattr(rule, "name", str(type(rule).__name__))
            # (d) reducing intents skip entry-only rules
            if reducing and rule_name in ENTRY_ONLY_RULES:
                continue

            try:
                view_arg: Any = view
                dec = rule.check(intent, view_arg)
                all_decisions.append(dec)
            except Exception as exc:
                # Fail closed on exception during rule execution
                all_decisions.append(
                    RiskDecision(
                        allow=False,
                        rule=rule_name,
                        reason=f"Exception in rule {rule_name}: {exc}",
                        values={"error": str(exc)},
                    )
                )

        # Merge decisions: all compared numbers merged into one decision
        merged_values: dict[str, Any] = {}
        breached_rules: list[str] = []
        breached_reasons: list[str] = []

        for dec in all_decisions:
            merged_values.update(dec.values)
            if not dec.allow:
                breached_rules.append(dec.rule)
                breached_reasons.append(dec.reason)

        if breached_rules:
            merged_decision = RiskDecision(
                allow=False,
                rule=", ".join(breached_rules),
                reason="; ".join(breached_reasons),
                values=merged_values,
            )
        else:
            merged_decision = RiskDecision(
                allow=True,
                rule="all_rules_passed",
                reason="All risk rules approved",
                values=merged_values,
            )

        if self.observe and not reducing:
            merged_decision = RiskDecision(
                allow=False,
                rule="observe_mode",
                reason="observe mode",
                values=merged_values,
            )

        self._journal_decision(intent_id, merged_decision)
        return merged_decision

    def _check_oversell_guard(
        self,
        intent: PlaceOrder,
        view: RiskViewContext,
        profile: str,
        *,
        force_for_flatten: bool = False,
    ) -> RiskDecision | None:
        """Reject reducing order when qty > abs(held_qty) - pending_reducing_qty."""
        spec = intent.spec
        if not force_for_flatten and spec.side != Side.SELL:
            return None
        oversell_enabled = force_for_flatten
        if not oversell_enabled:
            oversell_key = f"risk.{profile}.oversell_guard"
            if hasattr(view.params, "get"):
                try:
                    pval: Any = view.params.get(oversell_key)
                    if pval is not None:
                        oversell_enabled = bool(getattr(pval, "value", pval))
                except Exception:
                    oversell_enabled = False
        if not oversell_enabled:
            return None

        inst_str = str(spec.instrument)
        prod_val = spec.product.value
        held_qty = 0
        for pos in view.positions.values():
            p_inst = str(pos.instrument)
            p_prod = pos.product.value if isinstance(pos.product, Product) else str(pos.product)
            if p_inst == inst_str and p_prod == prod_val:
                if spec.side == Side.SELL and pos.qty > 0:
                    held_qty += pos.qty
                elif force_for_flatten and spec.side == Side.BUY and pos.qty < 0:
                    held_qty += abs(pos.qty)
        if held_qty <= 0:
            return None

        strat_name = getattr(intent, "strategy", None) or getattr(view, "strategy", "")
        pending_reducing_qty = 0
        for order in view.open_orders:
            o_spec = getattr(order, "spec", None)
            if o_spec is None or o_spec.side != spec.side:
                continue
            if str(o_spec.instrument) != inst_str:
                continue
            o_prod = (
                o_spec.product.value if isinstance(o_spec.product, Product) else str(o_spec.product)
            )
            if o_prod != prod_val:
                continue
            o_strat = getattr(order, "strategy", None)
            if o_strat is not None and strat_name and o_strat != strat_name:
                continue
            rem = max(0, int(o_spec.qty) - int(getattr(order, "filled_qty", 0)))
            pending_reducing_qty += rem

        available_qty = held_qty - pending_reducing_qty
        if spec.qty > available_qty:
            return RiskDecision(
                allow=False,
                rule="oversell_guard",
                reason=(
                    f"{spec.side.value} qty {spec.qty} exceeds available held qty {available_qty} "
                    f"(held={held_qty}, pending={pending_reducing_qty}) for {inst_str}"
                ),
                values={
                    "instrument": inst_str,
                    "qty": spec.qty,
                    "held_qty": held_qty,
                    "pending_sell_qty": pending_reducing_qty,
                    "available_qty": available_qty,
                },
            )
        return None

    def _journal_decision(self, intent_id: str, decision: RiskDecision) -> None:
        """Record risk.decision in journal."""
        if not decision.allow:
            for r in [x.strip() for x in str(decision.rule).split(",") if x.strip()]:
                self.rejects_by_rule[r] = self.rejects_by_rule.get(r, 0) + 1
        if self.journal is not None and hasattr(self.journal, "append"):
            self.journal.append(
                "risk.decision",
                {
                    "intent_id": intent_id,
                    "allow": decision.allow,
                    "rule": decision.rule,
                    "reason": decision.reason,
                    "values": {k: str(v) for k, v in decision.values.items()},
                },
            )
