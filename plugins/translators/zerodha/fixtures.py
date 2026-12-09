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
    "status_message": (
        "Insufficient funds. Required margin is 95417.84 but available margin is 74251.80."
    ),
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

SAMPLE_ICEBERG_ORDER: dict[str, Any] = {
    "order_id": "220524001859672",
    "exchange_order_id": None,
    "parent_order_id": None,
    "status": "REJECTED",
    "status_message": "Insufficient funds.",
    "order_timestamp": "2022-05-24 12:26:52",
    "exchange_timestamp": None,
    "variety": "iceberg",
    "modified": False,
    "exchange": "NSE",
    "tradingsymbol": "SBIN",
    "instrument_token": 779521,
    "order_type": "LIMIT",
    "transaction_type": "BUY",
    "validity": "TTL",
    "validity_ttl": 2,
    "product": "CNC",
    "quantity": 200,
    "price": 463,
    "trigger_price": 0,
    "average_price": 0,
    "filled_quantity": 0,
    "pending_quantity": 0,
    "cancelled_quantity": 0,
    "market_protection": 0,
    "meta": {
        "iceberg": {
            "leg": 1,
            "legs": 5,
            "leg_quantity": 200,
            "total_quantity": 1000,
            "remaining_quantity": 800,
        }
    },
    "tag": "icebergord",
}

SAMPLE_AUCTION_ORDER: dict[str, Any] = {
    "order_id": "98000000000000000",
    "exchange_order_id": "67000000000000000",
    "parent_order_id": None,
    "status": "CANCELLED",
    "status_message": None,
    "order_timestamp": "2023-06-12 14:00:58",
    "exchange_timestamp": "2023-06-12 14:00:58",
    "variety": "auction",
    "modified": False,
    "exchange": "NSE",
    "tradingsymbol": "BHEL",
    "instrument_token": 112129,
    "order_type": "LIMIT",
    "transaction_type": "SELL",
    "validity": "DAY",
    "validity_ttl": 0,
    "product": "CNC",
    "quantity": 60,
    "price": 85,
    "trigger_price": 0,
    "auction_number": "22",
    "average_price": 0,
    "filled_quantity": 0,
    "pending_quantity": 60,
    "cancelled_quantity": 0,
    "market_protection": 0,
    "meta": {},
    "tag": None,
}

SAMPLE_AUTOSLICE_PARTIAL_RESPONSE: dict[str, Any] = {
    "order_id": "1914227164488687616",
    "children": [
        {"order_id": "1914227164534824960"},
        {"order_id": "1914227164580962304"},
        {
            "error": {
                "code": 400,
                "error_type": "MarginException",
                "message": "Insufficient funds.",
                "data": None,
            }
        },
        {"order_id": "1914227164681625600"},
    ],
}

SAMPLE_GTT_SINGLE: dict[str, Any] = {
    "id": 112127,
    "user_id": "XX0000",
    "parent_trigger": None,
    "type": "single",
    "created_at": "2019-09-12 13:25:16",
    "updated_at": "2019-09-12 13:25:16",
    "expires_at": "2020-09-12 13:25:16",
    "status": "active",
    "condition": {
        "exchange": "NSE",
        "last_price": 798,
        "tradingsymbol": "INFY",
        "trigger_values": [702],
        "instrument_token": 408065,
    },
    "orders": [
        {
            "exchange": "NSE",
            "tradingsymbol": "INFY",
            "product": "CNC",
            "order_type": "LIMIT",
            "transaction_type": "BUY",
            "quantity": 1,
            "price": 702.5,
            "result": None,
        }
    ],
    "meta": {},
}

SAMPLE_GTT_TWO_LEG_TRIGGERED: dict[str, Any] = {
    "id": 105099,
    "user_id": "XX0000",
    "parent_trigger": None,
    "type": "two-leg",
    "created_at": "2019-09-09 15:13:22",
    "updated_at": "2019-09-09 15:15:08",
    "expires_at": "2020-01-01 12:00:00",
    "status": "triggered",
    "condition": {
        "exchange": "NSE",
        "last_price": 102.6,
        "tradingsymbol": "RAIN",
        "trigger_values": [102.0, 103.7],
        "instrument_token": 3926273,
    },
    "orders": [
        {
            "exchange": "NSE",
            "tradingsymbol": "RAIN",
            "product": "CNC",
            "order_type": "LIMIT",
            "transaction_type": "SELL",
            "quantity": 1,
            "price": 1,
            "result": None,
        },
        {
            "exchange": "NSE",
            "tradingsymbol": "RAIN",
            "product": "CNC",
            "order_type": "LIMIT",
            "transaction_type": "SELL",
            "quantity": 1,
            "price": 1,
            "result": {
                "account_id": "XX0000",
                "exchange": "NSE",
                "tradingsymbol": "RAIN",
                "validity": "DAY",
                "product": "CNC",
                "order_type": "LIMIT",
                "transaction_type": "SELL",
                "quantity": 1,
                "price": 1,
                "meta": '{"app_id":12617,"gtt":105099}',
                "timestamp": "2019-09-09 15:15:08",
                "triggered_at": 103.7,
                "order_result": {
                    "status": "failed",
                    "order_id": "",
                    "rejection_reason": (
                        "Your order price is lower than the current lower circuit limit of 70.65."
                    ),
                },
            },
        },
    ],
    "meta": None,
}
