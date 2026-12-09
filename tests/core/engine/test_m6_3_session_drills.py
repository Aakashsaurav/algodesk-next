"""SessionRunner end-to-end failure drills and integration tests for M6-3."""

from __future__ import annotations

import asyncio
import urllib.parse
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from algodesk.api import (
    InstrumentId,
    Mode,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    Position,
    Product,
    RiskDecision,
    Side,
)
from algodesk.api.market import Quote
from algodesk.api.protocols import SystemClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime

T0 = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
INFY = InstrumentId("NSE:EQ:INFY")
TCS = InstrumentId("NSE:EQ:TCS")


class FakeZerodhaServer:
    """Deterministic fake Kite Connect v3 HTTP server for SessionRunner drills."""

    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []
        self.positions_net: list[dict[str, Any]] = []
        self.positions_day: list[dict[str, Any]] = []
        self.margins_available: Decimal = Decimal("50000.00")
        self.place_status: int = 200
        self.place_error: tuple[str, str] = ("OrderException", "rejected")
        self.recon_status: int = 200
        self.recon_error: tuple[str, str] = ("NetworkException", "broker down")
        self.requests: list[tuple[str, str]] = []
        self._next_oid = 9000

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append((req.method, req.url.path))
        path = req.url.path

        if path == "/orders" and req.method == "GET":
            if self.recon_status != 200:
                et, msg = self.recon_error
                return httpx.Response(
                    self.recon_status,
                    json={"status": "error", "error_type": et, "message": msg},
                )
            return httpx.Response(200, json={"status": "success", "data": list(self.orders)})

        if path == "/portfolio/positions" and req.method == "GET":
            if self.recon_status != 200:
                et, msg = self.recon_error
                return httpx.Response(
                    self.recon_status,
                    json={"status": "error", "error_type": et, "message": msg},
                )
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"net": list(self.positions_net), "day": list(self.positions_day)},
                },
            )

        if path == "/user/margins" and req.method == "GET":
            if self.recon_status != 200:
                et, msg = self.recon_error
                return httpx.Response(
                    self.recon_status,
                    json={"status": "error", "error_type": et, "message": msg},
                )
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "equity": {
                            "available": {
                                "cash": float(self.margins_available),
                                "live_balance": float(self.margins_available),
                            },
                            "utilised": {"debits": 0.0},
                        }
                    },
                },
            )

        if path.startswith("/orders/") and req.method == "POST":
            if self.place_status != 200:
                et, msg = self.place_error
                return httpx.Response(
                    self.place_status,
                    json={"status": "error", "error_type": et, "message": msg},
                )
            self._next_oid += 1
            oid = str(self._next_oid)
            body = urllib.parse.parse_qs(req.content.decode("utf-8"))
            self.orders.append(
                {
                    "order_id": oid,
                    "status": "OPEN",
                    "exchange": body.get("exchange", ["NSE"])[0],
                    "tradingsymbol": body.get("tradingsymbol", ["INFY"])[0],
                    "transaction_type": body.get("transaction_type", ["SELL"])[0],
                    "product": body.get("product", ["CNC"])[0],
                    "quantity": int(body.get("quantity", ["1"])[0]),
                    "filled_quantity": 0,
                    "pending_quantity": int(body.get("quantity", ["1"])[0]),
                    "cancelled_quantity": 0,
                    "average_price": 0,
                    "tag": body.get("tag", [""])[0],
                }
            )
            return httpx.Response(200, json={"status": "success", "data": {"order_id": oid}})

        if path.startswith("/orders/") and req.method == "DELETE":
            oid = path.rsplit("/", 1)[-1]
            for o in self.orders:
                if o["order_id"] == oid:
                    o["status"] = "CANCELLED"
            return httpx.Response(200, json={"status": "success", "data": {"order_id": oid}})

        return httpx.Response(404, json={"status": "error", "message": "not found"})


class _CapturingSecrets:
    def __init__(self) -> None:
        self._data = {
            "zerodha_api_key": "k_test",
            "zerodha_api_secret": "s_test",
            "zerodha_access_token": "tok_test",
            "telegram_bot_token": "tg_tok",
            "telegram_chat_id": "12345",
        }

    def get(self, name: str) -> str:
        return self._data[name]

    def names(self) -> list[str]:
        return list(self._data.keys())


class _CapturingNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send(self, msg: Any) -> None:
        self.messages.append(getattr(msg, "text", str(msg)))


def _setup_live_runner(
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: FakeZerodhaServer,
) -> tuple[SessionRunner, dict[str, Any], _CapturingNotifier, Any]:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    (tmp_project / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_project / "data" / "journal").mkdir(parents=True, exist_ok=True)
    (tmp_project / "config" / "runs" / "live_drill.toml").write_text(
        """allocated_capital = 100000

[run]
name = "live_drill"
mode = "live"

[data_source]
plugin = "upstox"

[execution_venue]
plugin = "zerodha"

[fees]
schedule = "zerodha_nse"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "keychain"

[universe]
symbols = ["NSE:EQ:INFY", "NSE:EQ:TCS"]

[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
params = { timeframe = "1m", fast = 5, slow = 10, qty = 1 }
""",
        encoding="utf-8",
    )

    import algodesk.engine.runner as runner_mod

    orig_build_ctx = runner_mod.build_context
    transport = httpx.MockTransport(server.handler)

    import dataclasses

    def _patched_build_ctx(**kwargs: Any) -> Any:
        return dataclasses.replace(orig_build_ctx(**kwargs), http_transport=transport)

    from algodesk.registry import PluginRegistry

    monkeypatch.setattr(runner_mod, "build_context", _patched_build_ctx)
    monkeypatch.setattr(SessionRunner, "_resolve_secrets", lambda self: _CapturingSecrets())
    monkeypatch.setattr(PluginRegistry, "_check_mode_and_safety", lambda *a, **kw: None)

    rt = open_runtime(root=tmp_project, ensure=True, run="live_drill", mode=Mode.LIVE)
    runner = SessionRunner(rt, run_name="live_drill", mode=Mode.LIVE)
    clock = SystemClock()
    journal = runner._init_journal()
    journal.start_run("live", "0.1.0", "cfg", "reg")
    runner._active_journal = journal
    c = runner._build_components(clock, journal)
    cap_notif = _CapturingNotifier()
    c["notify"]._notifiers.append(cap_notif)
    return runner, c, cap_notif, journal


def _close_runner(runner: SessionRunner, journal: Any) -> None:
    try:
        if getattr(journal, "_current_run_id", None) is not None:
            journal.end_run("ok")
    finally:
        journal.close()
        runner.runtime.close()


# ---------------------------------------------------------------------------
# CP1 & CP3 Drills through SessionRunner
# ---------------------------------------------------------------------------


def test_session_runner_sim_venue_is_not_reconciled(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    rt = open_runtime(root=tmp_project, ensure=True, run="demo_paper", mode=Mode.PAPER)
    runner = SessionRunner(rt, run_name="demo_paper", mode=Mode.PAPER)
    clock = SystemClock()
    journal = runner._init_journal()
    journal.start_run("paper", "0.1.0", "cfg", "reg")
    try:
        c = runner._build_components(clock, journal)
        assert c["venue_reconcilable"] is False
        assert runner._run_reconciliation(c, clock, journal) is None
    finally:
        _close_runner(runner, journal)


def test_session_runner_recon_clean_startup_allows_entries(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        res = runner._run_reconciliation(c, SystemClock(), journal)
        assert res is not None and res.ok is True
        assert runner._risk_state is not None
        assert runner._risk_state.status()["blocks"] == []
        # Reconciliation is strictly read-only
        assert all(m == "GET" for m, _ in server.requests)
    finally:
        _close_runner(runner, journal)


@pytest.mark.parametrize(
    "mismatch_case",
    [
        "missing_at_broker",
        "unknown_at_broker",
        "quantity_mismatch",
        "state_mismatch",
        "product_mismatch",
        "position_mismatch",
    ],
)
def test_session_runner_recon_each_mismatch_class_blocks_and_alerts(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch, mismatch_case: str
) -> None:
    server = FakeZerodhaServer()
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        oms = c["oms"]
        ledger = c["ledger"]

        if mismatch_case == "missing_at_broker":
            asyncio.run(
                oms.submit(
                    PlaceOrder(
                        spec=OrderSpec(
                            instrument=INFY,
                            side=Side.BUY,
                            qty=5,
                            type=OrderType.MARKET,
                            product=Product.CNC,
                        )
                    ),
                    RiskDecision(allow=True, rule="ok", reason="ok", values={}),
                )
            )
            server.orders.clear()
        elif mismatch_case == "unknown_at_broker":
            server.orders.append(
                {
                    "order_id": "PHONE-777",
                    "status": "OPEN",
                    "exchange": "NSE",
                    "tradingsymbol": "TCS",
                    "transaction_type": "BUY",
                    "product": "CNC",
                    "quantity": 3,
                    "filled_quantity": 0,
                    "pending_quantity": 3,
                    "cancelled_quantity": 0,
                    "average_price": 0,
                    "tag": "",
                }
            )
        elif mismatch_case in ("quantity_mismatch", "state_mismatch", "product_mismatch"):
            order = asyncio.run(
                oms.submit(
                    PlaceOrder(
                        spec=OrderSpec(
                            instrument=INFY,
                            side=Side.BUY,
                            qty=5,
                            type=OrderType.MARKET,
                            product=Product.CNC,
                        )
                    ),
                    RiskDecision(allow=True, rule="ok", reason="ok", values={}),
                )
            )
            if mismatch_case == "quantity_mismatch":
                server.orders[0]["quantity"] = 10
            elif mismatch_case == "state_mismatch":
                server.orders[0]["status"] = "CANCELLED"
            elif mismatch_case == "product_mismatch":
                server.orders[0]["product"] = "MIS"
            assert order.client_ref
        elif mismatch_case == "position_mismatch":
            # Establish empty morning baseline first, then inject unexpected broker position
            runner._run_reconciliation(c, SystemClock(), journal)
            server.positions_net.append(
                {
                    "exchange": "NSE",
                    "tradingsymbol": "INFY",
                    "product": "CNC",
                    "quantity": 10,
                    "average_price": 1500.0,
                }
            )
            assert len(ledger.positions) == 0

        res = runner._run_reconciliation(c, SystemClock(), journal)
        assert res is not None and res.ok is False
        assert mismatch_case in [m.kind for m in res.mismatches]

        # Global manual block raised in RiskState
        assert runner._risk_state is not None
        blocks = runner._risk_state.status()["blocks"]
        assert any(
            b["rule"] == f"recon.{mismatch_case}" and b["reset_rule"] == "manual" for b in blocks
        )

        # Telegram alert sent naming class & instrument
        assert any(mismatch_case in m for m in cap_notif.messages)

        # Entry intent is blocked
        rv = runner._risk_view_builder("")
        entry = PlaceOrder(
            spec=OrderSpec(
                instrument=INFY, side=Side.BUY, qty=1, type=OrderType.MARKET, product=Product.CNC
            )
        )
        assert c["risk_engine"].evaluate(entry, rv).allow is False
    finally:
        _close_runner(runner, journal)


def test_session_runner_foreign_order_ack_and_restart_keeps_block(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    server.orders.append(
        {
            "order_id": "PHONE-888",
            "status": "COMPLETE",
            "exchange": "NSE",
            "tradingsymbol": "TCS",
            "transaction_type": "BUY",
            "product": "CNC",
            "quantity": 2,
            "filled_quantity": 2,
            "pending_quantity": 0,
            "cancelled_quantity": 0,
            "average_price": 3500.0,
            "tag": None,
        }
    )
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        res1 = runner._run_reconciliation(c, SystemClock(), journal)
        assert res1 is not None and res1.ok is False
        assert res1.mismatches[0].kind == "unknown_at_broker"
    finally:
        _close_runner(runner, journal)

    # Restart SessionRunner: block persists in risk_state.json
    runner2, c2, _, journal2 = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        assert runner2._risk_state is not None
        assert len(runner2._risk_state.status()["blocks"]) >= 1

        # Acknowledge foreign order and clear block
        c2["recon_state"].ack_order("PHONE-888", reason="phone order", by="cli")
        runner2._risk_state.clear(rule="recon.unknown_at_broker", reason="acked", by="cli")

        res2 = runner2._run_reconciliation(c2, SystemClock(), journal2)
        assert res2 is not None and res2.ok is True
    finally:
        _close_runner(runner2, journal2)


def test_session_runner_funds_low_warns_only(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    server.margins_available = Decimal("1000.00")  # Below 25% of 100,000 = 25,000
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        res = runner._run_reconciliation(c, SystemClock(), journal)
        assert res is not None and res.ok is True
        assert [w.kind for w in res.warnings] == ["funds_low"]
        assert runner._risk_state is not None
        assert runner._risk_state.status()["blocks"] == []
    finally:
        _close_runner(runner, journal)


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (403, "TokenException"),
        (429, "GeneralException"),
        (502, "NetworkException"),
        (503, "NetworkException"),
        (504, "NetworkException"),
    ],
)
def test_session_runner_recon_read_failures_403_429_5xx_block_after_max_failures(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch, status: int, error_type: str
) -> None:
    server = FakeZerodhaServer()
    server.recon_status = status
    server.recon_error = (error_type, f"http {status}")
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        # First 2 failures do not block yet (max_failures=3)
        runner._run_reconciliation(c, SystemClock(), journal)
        runner._run_reconciliation(c, SystemClock(), journal)
        assert runner._risk_state is not None
        assert runner._risk_state.status()["blocks"] == []

        # 3rd consecutive failure blocks entries & alerts
        runner._run_reconciliation(c, SystemClock(), journal)
        blocks = runner._risk_state.status()["blocks"]
        assert any(b["rule"] == "recon.read_failure" for b in blocks)
        assert len(cap_notif.messages) >= 1
    finally:
        _close_runner(runner, journal)


def test_session_runner_flatten_under_manual_kill_two_products_and_pending_sell(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        ledger = c["ledger"]
        oms = c["oms"]
        now = datetime.now(UTC)
        # Seed two positions: INFY CNC +10, TCS MIS -5
        pos_infy = Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("1500"))
        pos_tcs = Position(instrument=TCS, product=Product.MIS, qty=-5, avg_price=Decimal("3500"))
        ledger._positions[(INFY, Product.CNC)] = pos_infy
        ledger._positions[(TCS, Product.MIS)] = pos_tcs
        ledger._snapshot_positions_cache = None
        runner._latest_quotes[INFY] = Quote(
            instrument=INFY, exch_ts=now, recv_ts=now, bids=(), asks=(), ltp=1500.0, volume=100
        )
        runner._latest_quotes[TCS] = Quote(
            instrument=TCS, exch_ts=now, recv_ts=now, bids=(), asks=(), ltp=3500.0, volume=100
        )

        # Place an open pending SELL of 4 on INFY CNC before kill-switch
        pending_order = asyncio.run(
            oms.submit(
                PlaceOrder(
                    spec=OrderSpec(
                        instrument=INFY,
                        side=Side.SELL,
                        qty=4,
                        type=OrderType.LIMIT,
                        price=Decimal("1510"),
                        product=Product.CNC,
                    )
                ),
                RiskDecision(allow=True, rule="ok", reason="ok", values={}),
            )
        )
        from algodesk.api.trading import VenueEvent

        oms.apply_venue_event(
            VenueEvent(
                kind="ack",
                client_ref=pending_order.client_ref,
                ts=now,
                venue_ref=pending_order.venue_ref,
            )
        )
        assert pending_order.state == OrderState.ACKNOWLEDGED

        # Engage manual kill-switch
        c["killswitch"].trip(reason="manual drill", by="cli")
        assert c["killswitch"].is_active() is True

        # Flatten under kill-switch: cancels pending sell (if venue acks cancel, sends full 10;
        # if pending sell remains open because no cancel event arrived yet, sends 10 - 4 = 6!)
        outcome = asyncio.run(runner.flatten_now(c, who="cli", reason="drill"))
        assert len(outcome.cancelled_refs) == 1
        assert len(outcome.submitted_refs) == 2

        # Verify orders placed: INFY SELL CNC (qty 10 after pending sell cancelled)
        # and TCS BUY MIS (qty 5), both MARKET
        submitted_specs = [oms.get_order(ref).spec for ref in outcome.submitted_refs]
        by_inst = {str(s.instrument): s for s in submitted_specs}
        assert by_inst[str(INFY)].side == Side.SELL
        assert by_inst[str(INFY)].qty == 10
        assert by_inst[str(INFY)].product == Product.CNC
        assert by_inst[str(INFY)].type == OrderType.MARKET

        assert by_inst[str(TCS)].side == Side.BUY
        assert by_inst[str(TCS)].qty == 5
        assert by_inst[str(TCS)].product == Product.MIS
        assert by_inst[str(TCS)].type == OrderType.MARKET
    finally:
        _close_runner(runner, journal)


def test_session_runner_http_428_on_delivery_sell_maps_reject_alerts_no_retry(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    server.place_status = 428
    server.place_error = ("OrderException", "CDSL TPIN authorisation required")
    runner, c, cap_notif, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        oms = c["oms"]
        order = asyncio.run(
            oms.submit(
                PlaceOrder(
                    spec=OrderSpec(
                        instrument=INFY,
                        side=Side.SELL,
                        qty=5,
                        type=OrderType.MARKET,
                        product=Product.CNC,
                    )
                ),
                RiskDecision(allow=True, rule="ok", reason="ok", values={}),
            )
        )
        assert order.state == OrderState.REJECTED
        assert oms.rejects_by_reason.get("venue_reject:authorisation") == 1

        # Exactly one POST (no retry)
        post_reqs = [r for r in server.requests if r[0] == "POST"]
        assert len(post_reqs) == 1

        # One Telegram alert with instruction
        assert len(cap_notif.messages) == 1
        assert "428" in cap_notif.messages[0]
        assert "authorisation" in cap_notif.messages[0].lower()
    finally:
        _close_runner(runner, journal)


def test_session_runner_flatten_with_pending_sell_sends_remainder(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    runner, c, _, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        ledger = c["ledger"]
        oms = c["oms"]
        now = datetime.now(UTC)
        ledger._positions[(INFY, Product.CNC)] = Position(
            instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("1500")
        )
        ledger._snapshot_positions_cache = None
        runner._latest_quotes[INFY] = Quote(
            instrument=INFY, exch_ts=now, recv_ts=now, bids=(), asks=(), ltp=1500.0, volume=100
        )

        # Pending SELL of 4 still SUBMITTED (not yet cancellable)
        asyncio.run(
            oms.submit(
                PlaceOrder(
                    spec=OrderSpec(
                        instrument=INFY,
                        side=Side.SELL,
                        qty=4,
                        type=OrderType.LIMIT,
                        price=Decimal("1510"),
                        product=Product.CNC,
                    )
                ),
                RiskDecision(allow=True, rule="ok", reason="ok", values={}),
            )
        )
        c["killswitch"].trip(reason="manual", by="cli")
        outcome = asyncio.run(runner.flatten_now(c, who="cli", reason="pending sell drill"))
        assert len(outcome.submitted_refs) == 1
        spec = oms.get_order(outcome.submitted_refs[0]).spec
        assert spec.qty == 6
        assert spec.side == Side.SELL
        assert spec.product == Product.CNC
    finally:
        _close_runner(runner, journal)


def test_session_runner_schedules_periodic_reconciliation(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeZerodhaServer()
    runner, c, _, journal = _setup_live_runner(tmp_project, monkeypatch, server)
    try:
        runner._setup_timers(c, SystemClock(), journal)
        tasks = getattr(c["scheduler"], "_timers", {})
        assert "reconciliation" in tasks
    finally:
        _close_runner(runner, journal)
