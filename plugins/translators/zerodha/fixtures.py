"""Official Kite Connect v3 sample payloads for conformance and testing."""

from __future__ import annotations

from typing import Any

SAMPLE_COMPLETE_ORDER: dict[str, Any] = {
    "order_id": "151220000000000",
    "exchange_order_id": "1300000001887410",
    "parent_order_id": None,
    "status": "COMPLETE",
    "status_message": None,
    "order_timestamp": "2021-05-31 15:20:28",
    "exchange_timestamp": "2021-05-31 15:20:28",
    "variety": "regular",
    "exchange": "NSE",
    "tradingsymbol": "SBIN",
    "instrument_token": 779521,
    "order_type": "MARKET",
    "transaction_type": "BUY",
    "validity": "DAY",
    "product": "CNC",
    "quantity": 1,
    "price": 0,
    "trigger_price": 0,
    "average_price": 420.65,
    "filled_quantity": 1,
    "pending_quantity": 0,
    "cancelled_quantity": 0,
    "market_protection": 0,
    "tag": None,
}

SAMPLE_REJECTED_ORDER: dict[str, Any] = {
    "order_id": "151220000000001",
    "exchange_order_id": None,
    "parent_order_id": None,
    "status": "REJECTED",
    "status_message": "Insufficient funds. Required margin is 95417.84 but available margin is 74251.80.",
    "order_timestamp": "2021-05-31 15:20:28",
    "exchange_timestamp": None,
    "variety": "regular",
    "exchange": "NSE",
    "tradingsymbol": "SBIN",
    "instrument_token": 779521,
    "order_type": "MARKET",
    "transaction_type": "BUY",
    "validity": "DAY",
    "product": "CNC",
    "quantity": 1,
    "price": 0,
    "trigger_price": 0,
    "average_price": 0,
    "filled_quantity": 0,
    "pending_quantity": 0,
    "cancelled_quantity": 0,
    "market_protection": 0,
    "tag": None,
}

SAMPLE_TRADE: dict[str, Any] = {
    "trade_id": "10000000",
    "order_id": "200000000000000",
    "exchange": "NSE",
    "tradingsymbol": "SBIN",
    "product": "CNC",
    "average_price": 420.65,
    "quantity": 1,
    "transaction_type": "BUY",
    "fill_timestamp": "2021-05-31 09:16:39",
}

SAMPLE_ERRORS: list[tuple[int, dict[str, Any]]] = [
    (400, {"status": "error", "message": "Insufficient margin", "error_type": "MarginException"}),
    (403, {"status": "error", "message": "Invalid token", "error_type": "TokenException"}),
    (428, {"status": "error", "message": "Authorisation required", "error_type": "OrderException"}),
    (429, {"status": "error", "message": "Too many requests", "error_type": "GeneralException"}),
    (503, {"status": "error", "message": "OMS unreachable", "error_type": "NetworkException"}),
]
