"""Reducing-only flatten planner and executor (INV-12, M6-3, ADR-110)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from algodesk.api.trading import (
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    Position,
    Product,
    Side,
    Validity,
)

_TERMINAL_STATES = frozenset({OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED})


@dataclass(frozen=True, slots=True)
class FlattenItem:
    """Single position-reducing order in a flatten plan."""

    instrument: str
    product: Product
    side: Side
    qty: int
    held_qty: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize for journaling and display."""
        return {
            "instrument": self.instrument,
            "product": self.product.value,
            "side": self.side.value,
            "qty": self.qty,
            "held_qty": self.held_qty,
        }


@dataclass(frozen=True, slots=True)
class FlattenOutcome:
    """Result of executing a flatten request."""

    plan: list[FlattenItem]
    cancelled_refs: list[str] = field(default_factory=list)
    submitted_refs: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)


def _pending_reducing_qty(
    orders: Mapping[str, Order],
    instrument: str,
    product: Product,
    side: Side,
) -> int:
    total = 0
    for order in orders.values():
        if order.state in _TERMINAL_STATES:
            continue
        if str(order.spec.instrument) != instrument:
            continue
        if order.spec.product != product or order.spec.side != side:
            continue
        total += max(0, int(order.spec.qty) - int(order.filled_qty))
    return total


def build_flatten_plan(
    positions: Mapping[Any, Position] | Sequence[Position],
    *,
    instrument: str | None = None,
    strategy: str | None = None,
    position_strategies: Mapping[str, str] | None = None,
) -> list[FlattenItem]:
    """Compute reducing-only MARKET flatten items for open positions."""
    pos_list = list(positions.values()) if isinstance(positions, Mapping) else list(positions)
    inst_filter = instrument.strip().upper() if instrument else None
    strat_filter = strategy.strip() if strategy else None

    items: list[FlattenItem] = []
    for pos in pos_list:
        if pos.qty == 0:
            continue
        inst_s = str(pos.instrument)
        if inst_filter and inst_s != inst_filter:
            continue
        if strat_filter and position_strategies is not None:
            if position_strategies.get(inst_s) != strat_filter:
                continue
        side = Side.SELL if pos.qty > 0 else Side.BUY
        items.append(
            FlattenItem(
                instrument=inst_s,
                product=pos.product,
                side=side,
                qty=abs(pos.qty),
                held_qty=pos.qty,
            )
        )
    return items


async def execute_flatten(
    *,
    positions: Mapping[Any, Position] | Sequence[Position],
    oms: Any,
    risk_engine: Any,
    risk_view_builder: Callable[[str], Any],
    journal: Any = None,
    venue: Any = None,
    who: str = "cli",
    reason: str = "manual flatten",
    instrument: str | None = None,
    strategy: str | None = None,
    position_strategies: Mapping[str, str] | None = None,
) -> FlattenOutcome:
    """Cancel open orders for affected instruments and submit reducing MARKET orders."""
    plan = build_flatten_plan(
        positions,
        instrument=instrument,
        strategy=strategy,
        position_strategies=position_strategies,
    )
    affected_insts = {item.instrument for item in plan}
    if instrument:
        affected_insts.add(instrument.strip().upper())

    if journal is not None and hasattr(journal, "append"):
        journal.append(
            "flatten.request",
            {
                "who": who,
                "why": reason,
                "instrument": instrument or "",
                "strategy": strategy or "",
                "plan": [item.to_dict() for item in plan],
            },
            durable=True,
        )

    # 1. Cancel open orders for affected instruments through OrderManager (INV-3)
    cancellable = frozenset({OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED})
    cancelled_refs: list[str] = []
    for client_ref, order in list(oms.orders.items()):
        if order.state not in cancellable:
            continue
        if str(order.spec.instrument) in affected_insts:
            await oms.cancel(client_ref)
            cancelled_refs.append(client_ref)

    # Drain any synchronous cancel events if supported by venue
    if venue is not None and hasattr(venue, "drain_events"):
        try:
            for ev in venue.drain_events():
                oms.apply_venue_event(ev)
        except Exception:
            pass

    # 2. Submit MARKET reducing orders through RiskEngine(flatten=True) -> OrderManager
    submitted_refs: list[str] = []
    rejected: list[tuple[str, str]] = []
    view = risk_view_builder("")

    for item in plan:
        pending = _pending_reducing_qty(oms.orders, item.instrument, item.product, item.side)
        send_qty = max(0, item.qty - pending)
        if send_qty <= 0:
            continue

        # Find original InstrumentId from positions
        pos_list = list(positions.values()) if isinstance(positions, Mapping) else list(positions)
        inst_id = next(
            (p.instrument for p in pos_list if str(p.instrument) == item.instrument),
            None,
        )
        if inst_id is None:
            continue

        intent = PlaceOrder(
            spec=OrderSpec(
                instrument=inst_id,
                side=item.side,
                qty=send_qty,
                type=OrderType.MARKET,
                product=item.product,
                validity=Validity.DAY,
                tag="flatten",
            )
        )
        dec = risk_engine.evaluate(intent, view, flatten=True)
        if not dec.allow:
            rejected.append((item.instrument, f"{dec.rule}: {dec.reason}"))
            continue
        order = await oms.submit(intent, dec)
        submitted_refs.append(order.client_ref)

    return FlattenOutcome(
        plan=plan,
        cancelled_refs=cancelled_refs,
        submitted_refs=submitted_refs,
        rejected=rejected,
    )
