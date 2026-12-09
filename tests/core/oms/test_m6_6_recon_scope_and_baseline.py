"""Tests for reconciliation scope (universe vs account) and daily baseline (M6-6, CP1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.api import (
    Funds,
    InstrumentId,
    Mode,
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    Position,
    Product,
    Side,
)
from algodesk.api.protocols import SystemClock
from algodesk.cli.app import app
from algodesk.engine.runner import SessionRunner
from algodesk.journal.kinds import is_registered_kind
from algodesk.oms.reconciler import Reconciler, ReconState
from algodesk.ops.runtime import open_runtime

T0 = datetime(2026, 12, 8, 4, 0, 0, tzinfo=UTC)
INFY = InstrumentId("NSE:EQ:INFY")
TCS = InstrumentId("NSE:EQ:TCS")
RELIANCE = InstrumentId("NSE:EQ:RELIANCE")
SBIN = InstrumentId("NSE:EQ:SBIN")


class _FakeZerodhaAccount:
    """Fake Zerodha server with orders, positions, 22 holdings, and margins."""

    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []
        self.positions_net: list[dict[str, Any]] = []
        self.positions_day: list[dict[str, Any]] = []
        self.holdings: list[dict[str, Any]] = [
            {
                "tradingsymbol": f"HOLD{i:02d}",
                "exchange": "NSE",
                "product": "CNC",
                "quantity": 10 + i,
                "average_price": 100.0,
            }
            for i in range(22)
        ]
        self.margins_available = Decimal("100000.00")
        self.requests: list[tuple[str, str]] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append((req.method, req.url.path))
        path = req.url.path
        if path == "/orders" and req.method == "GET":
            return httpx.Response(200, json={"status": "success", "data": list(self.orders)})
        if path == "/portfolio/positions" and req.method == "GET":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"net": list(self.positions_net), "day": list(self.positions_day)},
                },
            )
        if path == "/portfolio/holdings" and req.method == "GET":
            return httpx.Response(200, json={"status": "success", "data": list(self.holdings)})
        if path == "/user/margins" and req.method == "GET":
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
        return httpx.Response(404, json={"status": "error", "message": "not found"})


class _TestSecrets:
    def __init__(self) -> None:
        self._data = {
            "zerodha_api_key": "test_key",
            "zerodha_api_secret": "test_secret",
            "zerodha_access_token": "test_token",
            "telegram_bot_token": "tg_tok",
            "telegram_chat_id": "12345",
        }

    def get(self, name: str) -> str:
        return self._data[name]

    def names(self) -> list[str]:
        return list(self._data.keys())


def _setup_live_runner(
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: _FakeZerodhaAccount,
    *,
    scope: str = "universe",
) -> tuple[SessionRunner, dict[str, Any], Any]:
    import dataclasses

    import algodesk.engine.runner as runner_mod
    from algodesk.registry import PluginRegistry

    monkeypatch.setenv("ALGODISK_TEST", "1")
    (tmp_project / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_project / "data" / "journal").mkdir(parents=True, exist_ok=True)

    run_toml = tmp_project / "config" / "runs" / "demo_live_recon.toml"
    run_toml.parent.mkdir(parents=True, exist_ok=True)
    run_toml.write_text(
        """allocated_capital = 100000

[run]
name = "demo_live_recon"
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

    orig_build_ctx = runner_mod.build_context
    transport = httpx.MockTransport(server.handler)

    def _patched_build_ctx(**kwargs: Any) -> Any:
        return dataclasses.replace(orig_build_ctx(**kwargs), http_transport=transport)

    monkeypatch.setattr(runner_mod, "build_context", _patched_build_ctx)
    monkeypatch.setattr(SessionRunner, "_resolve_secrets", lambda self: _TestSecrets())
    monkeypatch.setattr(PluginRegistry, "_check_mode_and_safety", lambda *a, **kw: None)

    rt = open_runtime(root=tmp_project, ensure=True, run="demo_live_recon", mode=Mode.LIVE)
    if rt.params is not None:
        rt.params.set("recon.scope", scope, by="test", reason="test recon scope")
    runner = SessionRunner(rt, run_name="demo_live_recon", mode=Mode.LIVE)
    clock = SystemClock()
    journal = runner._init_journal()
    journal.start_run("live", "0.1.0", "cfg", "reg")
    runner._active_journal = journal
    c = runner._build_components(clock, journal)
    return runner, c, journal


def _close_runner(runner: SessionRunner, journal: Any) -> None:
    try:
        journal.end_run("ok")
    finally:
        journal.close()
    if hasattr(runner, "_control_stop") and runner._control_stop is not None:
        runner._control_stop.set()


def test_recon_baseline_kind_registered() -> None:
    assert is_registered_kind("recon.baseline")


def test_recon_scope_param_default_and_choices(tmp_project: Path) -> None:
    rt = open_runtime(root=tmp_project, ensure=True, run="demo_paper", mode=Mode.PAPER)
    assert rt.params is not None
    val = rt.params.get("recon.scope")
    assert getattr(val, "value", val) == "universe"
    rt.params.set("recon.scope", "account", by="test", reason="test recon scope")
    val2 = rt.params.get("recon.scope")
    assert getattr(val2, "value", val2) == "account"


def test_reconciler_universe_scope_ignores_foreign_other_instruments() -> None:
    rec = Reconciler()
    res = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[
            {
                "order_id": "OTHER-1",
                "tag": "phone",
                "client_ref": None,
                "is_ours": False,
                "instrument": RELIANCE,
                "qty": 5,
                "filled_qty": 5,
                "state": OrderState.FILLED,
            },
            {
                "order_id": "OTHER-2",
                "tag": "",
                "client_ref": None,
                "is_ours": False,
                "instrument": SBIN,
                "qty": 10,
                "filled_qty": 0,
                "state": OrderState.ACKNOWLEDGED,
            },
        ],
        broker_positions=[
            Position(
                instrument=RELIANCE,
                product=Product.CNC,
                qty=5,
                avg_price=Decimal("2500"),
            )
        ],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY, TCS],
        baseline={},
        now=T0,
    )
    assert res.ok is True
    assert res.mismatches == []
    assert res.scope == "universe"
    assert res.foreign_other_orders_count == 2
    assert res.foreign_other_positions_count == 1
    assert res.broker_orders_count == 0
    assert res.broker_positions_count == 0


def test_reconciler_universe_scope_our_tag_prefix_is_compared() -> None:
    rec = Reconciler()
    local_order = Order(
        client_ref="r1-1",
        spec=OrderSpec(
            instrument=INFY,
            side=Side.BUY,
            qty=2,
            type=OrderType.MARKET,
            product=Product.CNC,
        ),
        state=OrderState.ACKNOWLEDGED,
        venue_ref="OID-1",
        created_ts=T0,
    )
    res = rec.reconcile(
        local_orders={"r1-1": local_order},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[
            {
                "order_id": "OID-1",
                "tag": "00000012340000000001",
                "client_ref": "r1-1",
                "is_ours": False,
                "instrument": INFY,
                "product": Product.CNC,
                "qty": 2,
                "filled_qty": 0,
                "state": OrderState.ACKNOWLEDGED,
            }
        ],
        broker_positions=[],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        our_tag_prefixes=["0000001234"],
        baseline={},
        now=T0,
    )
    assert res.ok is True
    assert res.mismatches == []


def test_reconciler_universe_scope_foreign_order_on_universe_blocks_until_ack() -> None:
    rec = Reconciler()
    bo = [
        {
            "order_id": "UNI-FOREIGN-1",
            "tag": "manual",
            "client_ref": None,
            "is_ours": False,
            "instrument": INFY,
            "qty": 1,
            "filled_qty": 0,
            "state": OrderState.ACKNOWLEDGED,
        }
    ]
    res1 = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=bo,
        broker_positions=[],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        baseline={},
        now=T0,
    )
    assert res1.ok is False
    assert [m.kind for m in res1.mismatches] == ["unknown_at_broker"]

    res2 = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=bo,
        broker_positions=[],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        acked_order_ids={"UNI-FOREIGN-1"},
        scope="universe",
        universe=[INFY],
        baseline={},
        now=T0,
    )
    assert res2.ok is True


def test_reconciler_baseline_expected_equals_baseline_plus_ledger() -> None:
    rec = Reconciler()
    baseline = {(str(INFY), "CNC"): 10}
    local_pos = [Position(instrument=INFY, product=Product.CNC, qty=5, avg_price=Decimal("1500"))]
    broker_pos = [Position(instrument=INFY, product=Product.CNC, qty=15, avg_price=Decimal("1500"))]

    res_ok = rec.reconcile(
        local_orders={},
        local_positions=local_pos,
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=broker_pos,
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        baseline=baseline,
        now=T0,
    )
    assert res_ok.ok is True

    # Unexpected broker delta triggers position_mismatch
    broker_pos_bad = [
        Position(instrument=INFY, product=Product.CNC, qty=17, avg_price=Decimal("1500"))
    ]
    res_bad = rec.reconcile(
        local_orders={},
        local_positions=local_pos,
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=broker_pos_bad,
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        baseline=baseline,
        now=T0,
    )
    assert res_bad.ok is False
    assert res_bad.mismatches[0].kind == "position_mismatch"
    assert "baseline=10" in res_bad.mismatches[0].detail


def test_reconciler_baseline_change_between_runs_reports_foreign_activity() -> None:
    rec = Reconciler()
    res = rec.reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=[
            Position(instrument=INFY, product=Product.CNC, qty=13, avg_price=Decimal("1500"))
        ],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        baseline={(str(INFY), "CNC"): 10},
        now=T0,
    )
    assert res.ok is False
    assert res.mismatches[0].kind == "position_mismatch"
    assert res.mismatches[0].instrument == str(INFY)
    assert "foreign activity" in res.mismatches[0].detail
    assert "+3" in res.mismatches[0].detail


def test_recon_state_persists_baseline_and_rolls_day(tmp_path: Path) -> None:
    sf = tmp_path / "recon_state.json"
    now = SystemClock().now()
    st = ReconState(sf)
    assert st.has_baseline(now) is False
    assert st.baseline(now) is None

    st.set_baseline({(str(INFY), "CNC"): 10}, now=now)
    assert st.has_baseline(now) is True
    assert st.baseline(now) == {(str(INFY), "CNC"): 10}

    st2 = ReconState(sf)
    assert st2.has_baseline(now) is True
    assert st2.baseline(now) == {(str(INFY), "CNC"): 10}
    assert st2.status(now)["baseline"] == {f"{INFY}|CNC": 10}

    next_day = now + timedelta(days=1)
    assert st2.has_baseline(next_day) is False
    assert st2.baseline(next_day) is None


def test_session_runner_unrelated_orders_positions_and_22_holdings_ok(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeZerodhaAccount()
    server.orders.append(
        {
            "order_id": "REL-1",
            "status": "COMPLETE",
            "exchange": "NSE",
            "tradingsymbol": "RELIANCE",
            "transaction_type": "BUY",
            "product": "CNC",
            "quantity": 1,
            "filled_quantity": 1,
            "pending_quantity": 0,
            "cancelled_quantity": 0,
            "average_price": 2500.0,
            "tag": "",
        }
    )
    server.positions_net.append(
        {
            "exchange": "NSE",
            "tradingsymbol": "SBIN",
            "product": "CNC",
            "quantity": 10,
            "average_price": 800.0,
            "realised": 0,
            "unrealised": 0,
        }
    )
    runner, c, journal = _setup_live_runner(tmp_project, monkeypatch, server, scope="universe")
    try:
        res = runner._run_reconciliation(c, SystemClock(), journal)
        assert res is not None
        assert res.ok is True
        assert res.scope == "universe"
        assert res.foreign_other_orders_count == 1
        assert res.foreign_other_positions_count == 1
        # Holdings are never fetched/compared as positions
        assert not any(p == "/portfolio/holdings" for _, p in server.requests)
        assert runner._risk_state is not None
        assert runner._risk_state.status()["blocks"] == []
    finally:
        _close_runner(runner, journal)


def test_session_runner_foreign_order_on_universe_blocks_until_ack(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeZerodhaAccount()
    server.orders.append(
        {
            "order_id": "INFY-PHONE-1",
            "status": "OPEN",
            "exchange": "NSE",
            "tradingsymbol": "INFY",
            "transaction_type": "BUY",
            "product": "CNC",
            "quantity": 2,
            "filled_quantity": 0,
            "pending_quantity": 2,
            "cancelled_quantity": 0,
            "average_price": 0,
            "tag": "phone",
        }
    )
    runner, c, journal = _setup_live_runner(tmp_project, monkeypatch, server, scope="universe")
    try:
        res1 = runner._run_reconciliation(c, SystemClock(), journal)
        assert res1 is not None and res1.ok is False
        assert any(m.kind == "unknown_at_broker" for m in res1.mismatches)
        assert runner._risk_state is not None
        assert len(runner._risk_state.status()["blocks"]) == 1

        # Ack via ReconState clears it on next pass
        c["recon_state"].ack_order("INFY-PHONE-1", reason="my own order", now=SystemClock().now())
        res2 = runner._run_reconciliation(c, SystemClock(), journal)
        assert res2 is not None and res2.ok is True
    finally:
        _close_runner(runner, journal)


def test_session_runner_mismatch_after_baseline_blocks(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeZerodhaAccount()
    server.positions_net.append(
        {
            "exchange": "NSE",
            "tradingsymbol": "INFY",
            "product": "CNC",
            "quantity": 4,
            "average_price": 1500.0,
        }
    )
    runner, c, journal = _setup_live_runner(tmp_project, monkeypatch, server, scope="universe")
    try:
        res1 = runner._run_reconciliation(c, SystemClock(), journal)
        assert res1 is not None and res1.ok is True

        # Broker position changes unexpectedly after baseline
        server.positions_net[0]["quantity"] = 7
        res2 = runner._run_reconciliation(c, SystemClock(), journal)
        assert res2 is not None and res2.ok is False
        assert res2.mismatches[0].kind == "position_mismatch"
        assert runner._risk_state is not None
        assert any(
            b["rule"] == "recon.position_mismatch" for b in runner._risk_state.status()["blocks"]
        )
    finally:
        _close_runner(runner, journal)


def test_session_runner_restart_same_day_keeps_baseline_and_reports_foreign_activity(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeZerodhaAccount()
    server.positions_net.append(
        {
            "exchange": "NSE",
            "tradingsymbol": "INFY",
            "product": "CNC",
            "quantity": 10,
            "average_price": 1500.0,
        }
    )
    runner1, c1, journal1 = _setup_live_runner(tmp_project, monkeypatch, server, scope="universe")
    try:
        res1 = runner1._run_reconciliation(c1, SystemClock(), journal1)
        assert res1 is not None and res1.ok is True
    finally:
        _close_runner(runner1, journal1)

    # Restart 1: same morning baseline -> ok=True
    runner2, c2, journal2 = _setup_live_runner(tmp_project, monkeypatch, server, scope="universe")
    try:
        res2 = runner2._run_reconciliation(c2, SystemClock(), journal2)
        assert res2 is not None and res2.ok is True
    finally:
        _close_runner(runner2, journal2)

    # Restart 2: foreign activity happened between runs (10 -> 13) -> reported, not hidden
    server.positions_net[0]["quantity"] = 13
    runner3, c3, journal3 = _setup_live_runner(tmp_project, monkeypatch, server, scope="universe")
    try:
        res3 = runner3._run_reconciliation(c3, SystemClock(), journal3)
        assert res3 is not None and res3.ok is False
        assert res3.mismatches[0].kind == "position_mismatch"
        assert str(INFY) in res3.mismatches[0].detail
        assert "foreign activity" in res3.mismatches[0].detail
    finally:
        _close_runner(runner3, journal3)


def test_session_runner_account_scope_behaves_as_before(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeZerodhaAccount()
    server.orders.append(
        {
            "order_id": "REL-1",
            "status": "OPEN",
            "exchange": "NSE",
            "tradingsymbol": "RELIANCE",
            "transaction_type": "BUY",
            "product": "CNC",
            "quantity": 1,
            "filled_quantity": 0,
            "pending_quantity": 1,
            "cancelled_quantity": 0,
            "average_price": 0,
            "tag": "",
        }
    )
    server.positions_net.append(
        {
            "exchange": "NSE",
            "tradingsymbol": "SBIN",
            "product": "CNC",
            "quantity": 10,
            "average_price": 800.0,
        }
    )
    runner, c, journal = _setup_live_runner(tmp_project, monkeypatch, server, scope="account")
    try:
        res = runner._run_reconciliation(c, SystemClock(), journal)
        assert res is not None and res.ok is False
        assert res.scope == "account"
        kinds = {m.kind for m in res.mismatches}
        assert "unknown_at_broker" in kinds
        assert "position_mismatch" in kinds
    finally:
        _close_runner(runner, journal)


def test_cli_recon_status_shows_scope_and_baseline(tmp_project: Path) -> None:
    rs = ReconState(tmp_project / "data" / "state" / "recon_state.json")
    rs.set_baseline({(str(INFY), "CNC"): 10})
    res = Reconciler().reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[
            {
                "order_id": "OTHER-1",
                "tag": "",
                "is_ours": False,
                "instrument": RELIANCE,
            }
        ],
        broker_positions=[
            Position(instrument=INFY, product=Product.CNC, qty=10, avg_price=Decimal("1500")),
            Position(instrument=SBIN, product=Product.CNC, qty=5, avg_price=Decimal("800")),
        ],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        baseline=rs.baseline(),
    )
    rs.record_result(res)

    cli = CliRunner()
    out = cli.invoke(app, ["--root", str(tmp_project), "recon", "status"])
    assert out.exit_code == 0
    assert "scope=universe" in out.stdout
    assert "ignored_other_orders=1" in out.stdout
    assert "ignored_other_pos=1" in out.stdout
    assert "Baseline today:" in out.stdout
    assert "NSE:EQ:INFY|CNC=10" in out.stdout

    out_json = cli.invoke(app, ["--root", str(tmp_project), "recon", "status", "--json"])
    assert out_json.exit_code == 0
    parsed = json.loads(out_json.stdout)
    assert parsed["baseline_set"] is True
    assert parsed["last_result"]["scope"] == "universe"


@pytest.mark.parametrize(
    ("base_qty", "local_qty", "broker_qty", "expect_ok"),
    [
        (0, 5, 5, True),
        (10, -4, 6, True),
        (-5, 5, 0, True),
        (-5, 0, -3, False),
        (10, 2, 11, False),
    ],
)
def test_reconciler_baseline_arithmetic_parametrized(
    base_qty: int, local_qty: int, broker_qty: int, expect_ok: bool
) -> None:
    rec = Reconciler()
    local_pos = (
        [Position(instrument=INFY, product=Product.CNC, qty=local_qty, avg_price=Decimal("1500"))]
        if local_qty != 0
        else []
    )
    broker_pos = (
        [Position(instrument=INFY, product=Product.CNC, qty=broker_qty, avg_price=Decimal("1500"))]
        if broker_qty != 0
        else []
    )
    res = rec.reconcile(
        local_orders={},
        local_positions=local_pos,
        local_reserved_funds=Decimal("0"),
        broker_orders=[],
        broker_positions=broker_pos,
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="universe",
        universe=[INFY],
        baseline={(str(INFY), "CNC"): base_qty} if base_qty != 0 else {},
        now=T0,
    )
    assert res.ok is expect_ok


def test_reconciler_account_scope_flags_non_universe_orders_and_positions() -> None:
    res = Reconciler().reconcile(
        local_orders={},
        local_positions={},
        local_reserved_funds=Decimal("0"),
        broker_orders=[
            {"order_id": "X1", "tag": "", "is_ours": False, "instrument": RELIANCE, "qty": 1}
        ],
        broker_positions=[
            Position(instrument=SBIN, product=Product.CNC, qty=2, avg_price=Decimal("800"))
        ],
        broker_funds=Funds(available=Decimal("100000"), used=Decimal("0")),
        scope="account",
        universe=[INFY],
        now=T0,
    )
    assert res.ok is False
    assert {m.kind for m in res.mismatches} == {"unknown_at_broker", "position_mismatch"}
