"""Order translator protocol, wire request, and typed venue errors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from algodesk.api.errors import AlgoDeskError
from algodesk.api.market import Instrument
from algodesk.api.trading import Fill, OrderSpec, OrderType, Product, Side, Validity, VenueEvent


@dataclass(frozen=True, slots=True)
class WireRequest:
    """Immutable HTTP request description produced by an OrderTranslator.

    Contains no headers and no secrets.
    """

    method: str
    path: str
    form: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.method or not isinstance(self.method, str):
            raise ValueError("WireRequest method must be a non-empty string")
        if not self.path or not isinstance(self.path, str):
            raise ValueError("WireRequest path must be a non-empty string")
        clean_form: dict[str, str] = {}
        for k, v in self.form.items():
            if not isinstance(k, str) or not isinstance(v, str):
                k_type = type(k).__name__
                v_type = type(v).__name__
                raise ValueError(f"WireRequest form must map str -> str, got {k_type} -> {v_type}")
            clean_form[k] = v
        object.__setattr__(self, "form", MappingProxyType(clean_form))


class TranslationError(AlgoDeskError):
    """Raised when an OrderSpec cannot be translated to a broker WireRequest.

    Carries all collected validation/translation problems rather than failing on the first.
    """

    def __init__(
        self,
        problems: Sequence[str],
        where: str,
        fix: str = "Fix all reported order specification or instrument issues",
    ) -> None:
        probs = tuple(str(p) for p in problems if str(p).strip())
        if not probs:
            probs = ("Order translation failed",)
        self.problems: tuple[str, ...] = probs
        super().__init__(what="; ".join(probs), where=where, fix=fix)


class VenueError(AlgoDeskError):
    """Base typed error mapped from a broker HTTP / API error response."""

    retryable: bool = False

    def __init__(
        self,
        what: str,
        where: str,
        fix: str,
        *,
        retryable: bool | None = None,
        http_status: int | None = None,
        error_type: str = "",
    ) -> None:
        if retryable is not None:
            self.retryable = retryable
        self.http_status = http_status
        self.error_type = error_type
        super().__init__(what=what, where=where, fix=fix)


class TokenError(VenueError):
    """Authentication or session token error (e.g. HTTP 403 / TokenException)."""

    retryable: bool = False


class MarginError(VenueError):
    """Insufficient margin or funds error (e.g. MarginException)."""

    retryable: bool = False


class HoldingError(VenueError):
    """Insufficient or blocked holdings error (e.g. HoldingException)."""

    retryable: bool = False


class InputError(VenueError):
    """Invalid input parameter error (e.g. InputException)."""

    retryable: bool = False


class OrderError(VenueError):
    """Order placement or modification rejected by broker OMS (e.g. OrderException)."""

    retryable: bool = False


class NetworkError(VenueError):
    """Broker OMS or gateway unreachable (e.g. NetworkException, HTTP 502/503/504).

    Retryable only on idempotent read calls (never blindly on order placement).
    """

    retryable: bool = False


class RateLimited(VenueError):
    """Rate limit exceeded (HTTP 429)."""

    retryable: bool = True


class AuthorisationRequired(VenueError):
    """Depository / CDSL sell authorisation required (HTTP 428)."""

    retryable: bool = False


class GeneralError(VenueError):
    """Unclassified or general broker error (e.g. GeneralException)."""

    retryable: bool = False


@dataclass(frozen=True, slots=True)
class AutosliceSlice:
    """Single slice entry from a Kite Connect autoslice placement response."""

    ok: bool
    order_id: str | None = None
    error_code: int | None = None
    error_type: str = ""
    error_message: str = ""


@dataclass(frozen=True, slots=True)
class AutosliceResult:
    """Typed result of parsing a Kite Connect autoslice placement response."""

    parent_order_id: str
    slices: tuple[AutosliceSlice, ...]
    events: tuple[VenueEvent, ...]
    succeeded_ids: tuple[str, ...]
    failed_count: int

    @property
    def partial_failure(self) -> bool:
        """Return True if at least one slice failed and at least one succeeded."""
        return self.failed_count > 0 and len(self.succeeded_ids) > 0

    @property
    def all_failed(self) -> bool:
        """Return True if every slice failed."""
        return self.failed_count > 0 and len(self.succeeded_ids) == 0


@dataclass(frozen=True, slots=True)
class GttLegSpec:
    """Single order leg inside a GTT trigger specification."""

    exchange: str
    tradingsymbol: str
    side: Side | str
    qty: int
    order_type: OrderType | str
    product: Product | str
    price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class GttSpec:
    """Neutral GTT trigger specification for pure translator build_gtt()."""

    gtt_type: str
    exchange: str
    tradingsymbol: str
    trigger_values: tuple[Decimal, ...]
    last_price: Decimal | None
    orders: tuple[GttLegSpec, ...]
    trigger_id: int | None = None


@dataclass(frozen=True, slots=True)
class GttOrderResult:
    """Execution result attached to a triggered GTT order leg."""

    status: str
    order_id: str = ""
    rejection_reason: str = ""


@dataclass(frozen=True, slots=True)
class GttParsedOrder:
    """Parsed order leg from a Kite Connect GTT retrieve response."""

    exchange: str
    tradingsymbol: str
    product: str
    order_type: str
    transaction_type: str
    quantity: int
    price: Decimal
    triggered_at: Decimal | None = None
    order_result: GttOrderResult | None = None


@dataclass(frozen=True, slots=True)
class GttEvent:
    """Parsed GTT trigger state from a Kite Connect GTT retrieve response."""

    trigger_id: int
    gtt_type: str
    status: str
    exchange: str
    tradingsymbol: str
    trigger_values: tuple[Decimal, ...]
    last_price: Decimal
    orders: tuple[GttParsedOrder, ...]
    created_at: datetime | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None


@runtime_checkable
class OrderTranslator(Protocol):
    """Pure protocol translating between neutral AlgoDesk types and broker wire formats."""

    def build(
        self,
        spec: OrderSpec,
        client_ref: str,
        instrument: Instrument,
    ) -> WireRequest:
        """Translate a neutral OrderSpec into a broker WireRequest."""
        ...

    def parse_order(self, payload: Mapping[str, Any]) -> VenueEvent:
        """Translate a broker order payload into a neutral VenueEvent."""
        ...

    def parse_trade(self, payload: Mapping[str, Any]) -> Fill:
        """Translate a broker trade/fill payload into a neutral Fill."""
        ...

    def map_error(
        self,
        http_status: int,
        body: Mapping[str, Any] | str | None,
    ) -> VenueError:
        """Map an HTTP status and error body into a typed VenueError."""
        ...

    def supports(
        self,
        order_type: OrderType | str,
        validity: Validity | str | None = None,
        product: Product | str | None = None,
    ) -> bool:
        """Return True if the translator supports the given order combination."""
        ...
