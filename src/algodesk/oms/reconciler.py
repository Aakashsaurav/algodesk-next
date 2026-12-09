"""Live broker reconciliation for orders, positions, and funds (M6-3, ADR-110).

Reconciler is a pure compare-and-classify engine. ReconState persists daily
foreign-order acknowledgements and the latest reconciliation summary atomically.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.protocols import SystemClock
from algodesk.api.trading import Funds, Order, OrderState, Position, Product
from algodesk.journal.kinds import register_event_kind

register_event_kind("recon.baseline")

_IST = ZoneInfo("Asia/Kolkata")


def _ist_date(now: datetime | None = None) -> str:
    dt = now or SystemClock().now()
    return dt.astimezone(_IST).date().isoformat()


@dataclass(frozen=True, slots=True)
class ReconMismatch:
    """Single reconciliation discrepancy or warning."""

    kind: str
    instrument: str
    order_id: str | None = None
    client_ref: str | None = None
    detail: str = ""
    severity: str = "block"  # "block" | "warn"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-safe dictionary."""
        return {
            "kind": self.kind,
            "instrument": self.instrument,
            "order_id": self.order_id,
            "client_ref": self.client_ref,
            "detail": self.detail,
            "severity": self.severity,
        }


@dataclass(frozen=True, slots=True)
class ReconResult:
    """Output of a single reconciliation pass."""

    ts: datetime
    ok: bool
    mismatches: list[ReconMismatch] = field(default_factory=list)
    warnings: list[ReconMismatch] = field(default_factory=list)
    local_orders_count: int = 0
    broker_orders_count: int = 0
    local_positions_count: int = 0
    broker_positions_count: int = 0
    funds_available: Decimal = Decimal("0")
    error: str | None = None
    scope: str = "universe"
    foreign_other_orders_count: int = 0
    foreign_other_positions_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-safe dictionary."""
        return {
            "ts": self.ts.isoformat(),
            "ok": self.ok,
            "mismatches": [m.to_dict() for m in self.mismatches],
            "warnings": [w.to_dict() for w in self.warnings],
            "local_orders_count": self.local_orders_count,
            "broker_orders_count": self.broker_orders_count,
            "local_positions_count": self.local_positions_count,
            "broker_positions_count": self.broker_positions_count,
            "funds_available": str(self.funds_available),
            "error": self.error,
            "scope": self.scope,
            "foreign_other_orders_count": self.foreign_other_orders_count,
            "foreign_other_positions_count": self.foreign_other_positions_count,
        }


def _norm_broker_order(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    return {
        "order_id": getattr(raw, "order_id", ""),
        "tag": getattr(raw, "tag", ""),
        "client_ref": getattr(raw, "client_ref", None),
        "is_ours": getattr(raw, "is_ours", False),
        "instrument": getattr(raw, "instrument", ""),
        "side": getattr(raw, "side", None),
        "product": getattr(raw, "product", None),
        "qty": int(getattr(raw, "qty", 0)),
        "filled_qty": int(getattr(raw, "filled_qty", 0)),
        "state": getattr(raw, "state", OrderState.UNKNOWN),
    }


def _prod_str(val: Any) -> str:
    if isinstance(val, Product):
        return val.value
    return str(val).upper() if val else ""


class Reconciler:
    """Pure compare-and-classify reconciler for orders, positions, and funds."""

    def reconcile(
        self,
        *,
        local_orders: Mapping[str, Order],
        local_positions: Mapping[tuple[Any, Any], Position] | Sequence[Position],
        local_reserved_funds: Decimal,
        broker_orders: Sequence[Mapping[str, Any] | Any],
        broker_positions: Sequence[Position],
        broker_funds: Funds,
        margin_buffer_amount: Decimal = Decimal("0"),
        acked_order_ids: Iterable[str] = (),
        scope: str = "universe",
        universe: Iterable[Any] | None = None,
        our_tag_prefixes: Iterable[str] = (),
        baseline: Mapping[tuple[str, str], int] | None = None,
        now: datetime | None = None,
    ) -> ReconResult:
        """Compare local state against broker state and classify mismatches."""
        ts = now or SystemClock().now()
        acked = set(acked_order_ids)
        scope_norm = str(scope or "universe").strip().lower()
        if scope_norm not in ("universe", "account"):
            scope_norm = "universe"
        universe_set: set[str] | None = {str(u) for u in universe} if universe is not None else None
        filter_universe = scope_norm == "universe" and universe_set is not None
        tag_prefixes = tuple(str(p) for p in our_tag_prefixes if p)

        mismatches: list[ReconMismatch] = []
        warnings: list[ReconMismatch] = []
        foreign_other_orders = 0
        foreign_other_positions = 0

        norm_bo = [_norm_broker_order(b) for b in broker_orders]
        bo_by_ref: dict[str, dict[str, Any]] = {}
        bo_by_oid: dict[str, dict[str, Any]] = {}
        in_scope_orders_count = 0
        for bo in norm_bo:
            oid = str(bo.get("order_id") or "")
            cref = bo.get("client_ref")
            tag_s = str(bo.get("tag") or "").strip()
            inst_s = str(bo.get("instrument") or "UNKNOWN")
            is_ours = bool(bo.get("is_ours", False)) or (
                bool(tag_prefixes) and any(tag_s.startswith(p) for p in tag_prefixes)
            )
            if filter_universe and not is_ours and inst_s not in universe_set:  # type: ignore[operator]
                foreign_other_orders += 1
                continue
            in_scope_orders_count += 1
            if cref:
                bo_by_ref[str(cref)] = bo
            if oid:
                bo_by_oid[oid] = bo
            if not is_ours and oid and oid not in acked:
                mismatches.append(
                    ReconMismatch(
                        kind="unknown_at_broker",
                        instrument=inst_s,
                        order_id=oid,
                        detail=f"Foreign order {oid} (tag={bo.get('tag')!r}) at broker",
                        severity="block",
                    )
                )

        # Compare local orders against broker orders
        for order in local_orders.values():
            if order.state in (OrderState.CREATED, OrderState.REJECTED):
                continue
            bo_match: dict[str, Any] | None = bo_by_ref.get(order.client_ref) or (
                bo_by_oid.get(order.venue_ref) if order.venue_ref else None
            )
            inst_s = str(order.spec.instrument)
            if bo_match is None:
                mismatches.append(
                    ReconMismatch(
                        kind="missing_at_broker",
                        instrument=inst_s,
                        client_ref=order.client_ref,
                        order_id=order.venue_ref,
                        detail=(
                            f"Local order {order.client_ref} ({order.state.value}) "
                            "missing at broker"
                        ),
                        severity="block",
                    )
                )
                continue

            oid = str(bo_match.get("order_id") or order.venue_ref or "")
            bo_prod = _prod_str(bo_match.get("product"))
            if bo_prod and bo_prod != order.spec.product.value:
                mismatches.append(
                    ReconMismatch(
                        kind="product_mismatch",
                        instrument=inst_s,
                        client_ref=order.client_ref,
                        order_id=oid,
                        detail=(
                            f"Order {order.client_ref} product "
                            f"local={order.spec.product.value} broker={bo_prod}"
                        ),
                        severity="block",
                    )
                )

            bo_qty = int(bo_match.get("qty") or 0)
            bo_filled = int(bo_match.get("filled_qty") or 0)
            bo_state = bo_match.get("state")
            if bo_qty != order.spec.qty or (
                (bo_state == OrderState.FILLED or order.state == OrderState.FILLED)
                and bo_filled != order.filled_qty
            ):
                mismatches.append(
                    ReconMismatch(
                        kind="quantity_mismatch",
                        instrument=inst_s,
                        client_ref=order.client_ref,
                        order_id=oid,
                        detail=(
                            f"Order {order.client_ref} qty/filled "
                            f"local=({order.spec.qty},{order.filled_qty}) "
                            f"broker=({bo_qty},{bo_filled})"
                        ),
                        severity="block",
                    )
                )

            if isinstance(bo_state, OrderState) and bo_state != order.state:
                mismatches.append(
                    ReconMismatch(
                        kind="state_mismatch",
                        instrument=inst_s,
                        client_ref=order.client_ref,
                        order_id=oid,
                        detail=(
                            f"Order {order.client_ref} state "
                            f"local={order.state.value} broker={bo_state.value}"
                        ),
                        severity="block",
                    )
                )

        # Compare positions
        l_pos_seq = (
            list(local_positions.values())
            if isinstance(local_positions, Mapping)
            else list(local_positions)
        )
        local_map: dict[tuple[str, str], Position] = {
            (str(p.instrument), p.product.value): p for p in l_pos_seq if p.qty != 0
        }
        broker_map: dict[tuple[str, str], Position] = {}
        for p in broker_positions:
            if p.qty == 0:
                continue
            inst_s = str(p.instrument)
            if filter_universe and inst_s not in universe_set:  # type: ignore[operator]
                foreign_other_positions += 1
                continue
            broker_map[(inst_s, p.product.value)] = p

        baseline_map: dict[tuple[str, str], int] = (
            {(str(k[0]), str(k[1])): int(v) for k, v in baseline.items() if int(v) != 0}
            if baseline is not None and scope_norm == "universe"
            else {}
        )
        local_by_inst: dict[str, set[str]] = {}
        broker_by_inst: dict[str, set[str]] = {}
        for inst_s, prod_s in local_map:
            local_by_inst.setdefault(inst_s, set()).add(prod_s)
        for inst_s, prod_s in broker_map:
            broker_by_inst.setdefault(inst_s, set()).add(prod_s)

        prod_mismatch_insts: set[str] = set()
        all_pos_keys = sorted(
            set(local_map.keys()) | set(broker_map.keys()) | set(baseline_map.keys())
        )
        for key in all_pos_keys:
            inst_s, prod_s = key
            lp = local_map.get(key)
            bp = broker_map.get(key)
            l_q = lp.qty if lp is not None else 0
            b_q = bp.qty if bp is not None else 0
            base_q = baseline_map.get(key, 0)
            expected_q = base_q + l_q

            if expected_q == b_q:
                continue

            l_prods = local_by_inst.get(inst_s, set())
            b_prods = broker_by_inst.get(inst_s, set())
            if (
                base_q == 0
                and (lp is None or bp is None)
                and l_prods
                and b_prods
                and l_prods != b_prods
            ):
                if inst_s not in prod_mismatch_insts:
                    prod_mismatch_insts.add(inst_s)
                    mismatches.append(
                        ReconMismatch(
                            kind="product_mismatch",
                            instrument=inst_s,
                            detail=(
                                f"Position {inst_s} product local={sorted(l_prods)} "
                                f"broker={sorted(b_prods)}"
                            ),
                            severity="block",
                        )
                    )
            else:
                if baseline is not None and scope_norm == "universe":
                    delta = b_q - expected_q
                    if l_q == 0 and delta != 0 and base_q != b_q:
                        sign = "+" if delta > 0 else ""
                        detail = (
                            f"Position {inst_s} ({prod_s}) expected={expected_q} "
                            f"(baseline={base_q} + local={l_q}) broker={b_q} "
                            f"(foreign activity / baseline changed by {sign}{delta})"
                        )
                    else:
                        detail = (
                            f"Position {inst_s} ({prod_s}) expected={expected_q} "
                            f"(baseline={base_q} + local={l_q}) broker={b_q}"
                        )
                else:
                    detail = f"Position {inst_s} ({prod_s}) local={l_q} broker={b_q}"
                mismatches.append(
                    ReconMismatch(
                        kind="position_mismatch",
                        instrument=inst_s,
                        detail=detail,
                        severity="block",
                    )
                )

        # Check funds (warn only)
        required_funds = max(margin_buffer_amount, local_reserved_funds)
        if broker_funds.available < required_funds:
            warnings.append(
                ReconMismatch(
                    kind="funds_low",
                    instrument="ACCOUNT",
                    detail=(
                        f"Available funds {broker_funds.available} below required buffer "
                        f"{required_funds} (reserved={local_reserved_funds}, "
                        f"buffer={margin_buffer_amount})"
                    ),
                    severity="warn",
                )
            )

        return ReconResult(
            ts=ts,
            ok=len(mismatches) == 0,
            mismatches=mismatches,
            warnings=warnings,
            local_orders_count=len(local_orders),
            broker_orders_count=in_scope_orders_count,
            local_positions_count=len(local_map),
            broker_positions_count=len(broker_map),
            funds_available=broker_funds.available,
            scope=scope_norm,
            foreign_other_orders_count=foreign_other_orders,
            foreign_other_positions_count=foreign_other_positions,
        )


class ReconState:
    """Persisted daily reconciliation state (foreign order acks, baseline & last run summary)."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = Path(state_file)
        self._date: str = _ist_date()
        self._acked_orders: dict[str, dict[str, str]] = {}
        self._baseline: dict[tuple[str, str], int] = {}
        self._baseline_set: bool = False
        self._last_result: dict[str, Any] | None = None
        self._consecutive_failures: int = 0
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                today = _ist_date()
                if data.get("date") == today:
                    acks = data.get("acked_orders", {})
                    if isinstance(acks, dict):
                        self._acked_orders = {str(k): dict(v) for k, v in acks.items()}
                    raw_base = data.get("baseline", {})
                    if isinstance(raw_base, dict):
                        parsed_base: dict[tuple[str, str], int] = {}
                        for k, v in raw_base.items():
                            if "|" in str(k):
                                inst_s, prod_s = str(k).rsplit("|", 1)
                                parsed_base[(inst_s, prod_s)] = int(v)
                        self._baseline = parsed_base
                    self._baseline_set = bool(data.get("baseline_set", False))
                self._date = today
                lr = data.get("last_result")
                if isinstance(lr, dict):
                    self._last_result = lr
                self._consecutive_failures = int(data.get("consecutive_failures") or 0)
        except Exception:
            pass

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        payload = {
            "date": self._date,
            "acked_orders": self._acked_orders,
            "baseline": {f"{k[0]}|{k[1]}": v for k, v in sorted(self._baseline.items())},
            "baseline_set": self._baseline_set,
            "last_result": self._last_result,
            "consecutive_failures": self._consecutive_failures,
        }
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _roll_day(self, now: datetime | None = None) -> None:
        today = _ist_date(now)
        if today != self._date:
            self._date = today
            self._acked_orders.clear()
            self._baseline.clear()
            self._baseline_set = False

    def has_baseline(self, now: datetime | None = None) -> bool:
        """Return True when a position baseline has been recorded for today's IST date."""
        self._roll_day(now)
        return self._baseline_set

    def baseline(self, now: datetime | None = None) -> dict[tuple[str, str], int] | None:
        """Return today's position baseline map if recorded, else None."""
        self._roll_day(now)
        return dict(self._baseline) if self._baseline_set else None

    def set_baseline(
        self,
        baseline: Mapping[tuple[str, str], int],
        *,
        now: datetime | None = None,
    ) -> None:
        """Persist today's position baseline map atomically."""
        self._roll_day(now)
        self._baseline = {
            (str(k[0]), str(k[1])): int(v) for k, v in baseline.items() if int(v) != 0
        }
        self._baseline_set = True
        self._save()

    def acked_order_ids(self, now: datetime | None = None) -> set[str]:
        """Return set of foreign order IDs acknowledged for today's IST date."""
        self._roll_day(now)
        return set(self._acked_orders.keys())

    def ack_order(
        self, order_id: str, *, reason: str, by: str = "cli", now: datetime | None = None
    ) -> None:
        """Acknowledge a foreign broker order for today's IST date."""
        self._roll_day(now)
        ts = (now or SystemClock().now()).isoformat()
        self._acked_orders[str(order_id)] = {
            "reason": reason,
            "by": by,
            "ts": ts,
        }
        self._save()

    def record_result(self, result: ReconResult, *, consecutive_failures: int = 0) -> None:
        """Persist the latest reconciliation result."""
        self._roll_day(result.ts)
        self._last_result = result.to_dict()
        self._consecutive_failures = consecutive_failures
        self._save()

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        """Return read-only status summary."""
        self._roll_day(now)
        return {
            "date": self._date,
            "acked_orders": dict(self._acked_orders),
            "baseline": {f"{k[0]}|{k[1]}": v for k, v in sorted(self._baseline.items())},
            "baseline_set": self._baseline_set,
            "last_result": self._last_result,
            "consecutive_failures": self._consecutive_failures,
        }
