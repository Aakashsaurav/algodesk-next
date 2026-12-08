"""Shadow mode recorder: translates orders without transport or credentials.

Hooks OrderManager after risk approval and journals shadow.request, shadow.cancel,
and shadow.invalid events without ever altering paper order flow.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, cast

from algodesk.api.errors import NotSupported
from algodesk.api.market import Instrument, InstrumentId, parse_id
from algodesk.api.protocols import Clock
from algodesk.api.trading import Order, OrderState
from algodesk.api.translator import OrderTranslator, TranslationError


class ShadowRecorder:
    """Translates approved orders via a pure OrderTranslator and journals the wire requests."""

    def __init__(
        self,
        *,
        translator: OrderTranslator | Any,
        journal: Any,
        clock: Clock,
        instruments: Mapping[InstrumentId, Instrument],
    ) -> None:
        self._translator: Any = cast(Any, translator)
        self._journal = journal
        self._clock = clock
        self._instruments = instruments
        self._tag_to_ref: dict[str, str] = {}
        self._ref_to_tag: dict[str, str] = {}

    def _append(self, kind: str, payload: dict[str, Any]) -> None:
        if hasattr(self._journal, "append"):
            self._journal.append(kind, payload)

    def _resolve_instrument(self, instrument_id: InstrumentId) -> Instrument:
        inst = self._instruments.get(instrument_id)
        if inst is not None:
            return inst
        p = parse_id(instrument_id)
        return Instrument(
            id=instrument_id,
            exchange=p.exchange,
            segment=p.segment,
            symbol=p.symbol,
            lot_size=1,
            tick_size=Decimal("0.05"),
        )

    def on_order_created(self, order: Order) -> None:
        """Build translated wire request for an approved order and journal the result."""
        sim_accepted = order.state != OrderState.REJECTED
        ts_iso = self._clock.now().isoformat()
        inst = self._resolve_instrument(order.spec.instrument)
        try:
            wire = self._translator.build(
                order.spec,
                order.client_ref,
                inst,
                tag_map=self._tag_to_ref,
            )
        except TranslationError as exc:
            self._append(
                "shadow.invalid",
                {
                    "client_ref": order.client_ref,
                    "instrument": str(order.spec.instrument),
                    "order_type": order.spec.type.value,
                    "product": order.spec.product.value,
                    "validity": order.spec.validity.value,
                    "sim_accepted": sim_accepted,
                    "problems": list(exc.problems),
                    "ts": ts_iso,
                },
            )
            return
        except NotSupported as exc:
            self._append(
                "shadow.invalid",
                {
                    "client_ref": order.client_ref,
                    "instrument": str(order.spec.instrument),
                    "order_type": order.spec.type.value,
                    "product": order.spec.product.value,
                    "validity": order.spec.validity.value,
                    "sim_accepted": sim_accepted,
                    "problems": [exc.what],
                    "ts": ts_iso,
                },
            )
            return
        except Exception as exc:
            self._append(
                "shadow.invalid",
                {
                    "client_ref": order.client_ref,
                    "instrument": str(order.spec.instrument),
                    "order_type": order.spec.type.value,
                    "product": order.spec.product.value,
                    "validity": order.spec.validity.value,
                    "sim_accepted": sim_accepted,
                    "problems": [f"{type(exc).__name__}: {exc}"],
                    "ts": ts_iso,
                },
            )
            return

        tag = wire.form.get("tag")
        if tag:
            self._ref_to_tag[order.client_ref] = tag
        self._append(
            "shadow.request",
            {
                "client_ref": order.client_ref,
                "instrument": str(order.spec.instrument),
                "method": wire.method,
                "path": wire.path,
                "form": dict(wire.form),
                "tag": tag,
                "order_type": order.spec.type.value,
                "product": order.spec.product.value,
                "validity": order.spec.validity.value,
                "sim_accepted": sim_accepted,
                "ts": ts_iso,
            },
        )

    def on_order_cancel(self, order: Order) -> None:
        """Journal the cancel request that would be sent for this order."""
        try:
            ts_iso = self._clock.now().isoformat()
            ref_part = order.venue_ref or order.client_ref
            self._append(
                "shadow.cancel",
                {
                    "client_ref": order.client_ref,
                    "instrument": str(order.spec.instrument),
                    "method": "DELETE",
                    "path": f"/orders/regular/{ref_part}",
                    "tag": self._ref_to_tag.get(order.client_ref),
                    "ts": ts_iso,
                },
            )
        except Exception:
            pass
