"""Tests for M7-1b: ADR-115 tick-difference policy across runner, shadow, sim, and doctor."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.core.engine.test_m4_1b_backtest_termination import _create_synthetic_backtest_project
from typer.testing import CliRunner

from algodesk.api.checks import Severity
from algodesk.api.errors import DataError
from algodesk.api.kinds import Mode
from algodesk.api.market import Instrument, InstrumentId
from algodesk.api.trading import Order, OrderSpec, OrderState, OrderType, Product, Side, Validity
from algodesk.cli.app import app
from algodesk.data.instruments_store import InstrumentStore
from algodesk.data.zerodha_map import ZerodhaInstrumentEntry, apply_zerodha_map_to_instrument
from algodesk.engine.backtest import BacktestRunner
from algodesk.engine.runner import SessionRunner
from algodesk.engine.shadow import ShadowRecorder
from algodesk.journal.kinds import REGISTERED_EVENT_KINDS
from algodesk.ops.checks import build_core_checks
from algodesk.ops.context import build_context
from algodesk.ops.runtime import open_runtime


class _FakeClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 11, 9, 30, tzinfo=UTC)


class _MemJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, dict(payload)))


def _make_sbin_project(
    tmp_path: Path, *, mode: str = "paper", tick_str: str = "0.1", lot: int = 1
) -> Path:
    proj, _, _, _ = _create_synthetic_backtest_project(tmp_path, num_symbols=1, num_sessions=5)
    # _create_synthetic_backtest_project uses HDFCBANK for num_symbols=1; write a run for SBIN
    (proj / "config" / "instruments" / "zerodha_map.toml").write_text(
        f'["NSE:EQ:SBIN"]\nexchange = "NSE"\ntradingsymbol = "SBIN"\n'
        f'lot_size = {lot}\ntick_size = "{tick_str}"\n',
        encoding="utf-8",
    )
    strat = (
        '[[strategies]]\nplugin = "sma_cross"\n'
        'risk_profile = "conservative"\nparams = { fast = 2, slow = 4 }\n'
    )
    venue = "zerodha" if mode == "live" else "sim"
    run_mode = "paper" if mode == "shadow" else mode
    shadow_block = '[shadow]\ntranslator = "zerodha"\n' if mode == "shadow" else ""
    bt_block = (
        '[backtest]\nstart = "2026-11-01"\nend = "2026-11-10"\n' if mode == "backtest" else ""
    )
    (proj / "config" / "runs" / "sbin_test.toml").write_text(
        f'allocated_capital = 100000\n[run]\nname = "sbin_test"\nmode = "{run_mode}"\n'
        '[data_source]\nplugin = "sim"\n'
        f'[execution_venue]\nplugin = "{venue}"\n'
        '[fees]\nschedule = "zerodha_nse"\n'
        '[[calendars]]\nplugin = "exchange"\nexchange = "nse"\n'
        '[secrets]\nplugin = "env"\n'
        '[universe]\nsymbols = ["NSE:EQ:SBIN"]\n' + shadow_block + bt_block + strat,
        encoding="utf-8",
    )
    return proj


def test_instruments_tick_diff_kind_is_registered() -> None:
    assert "instruments.tick_diff" in REGISTERED_EVENT_KINDS


def test_apply_zerodha_map_tick_diff_keeps_upstox_tick_and_attaches_map_tick() -> None:
    inst = Instrument(
        id=InstrumentId("NSE:EQ:SBIN"),
        exchange="NSE",
        segment="EQ",
        symbol="SBIN",
        lot_size=1,
        tick_size=Decimal("0.05"),
    )
    z_map = {
        "NSE:EQ:SBIN": ZerodhaInstrumentEntry(
            canonical_id="NSE:EQ:SBIN",
            exchange="NSE",
            tradingsymbol="SBIN",
            lot_size=1,
            tick_size=Decimal("0.1"),
        )
    }
    res = apply_zerodha_map_to_instrument(inst, z_map)
    assert res.tick_size == Decimal("0.05")
    assert res.broker_keys["zerodha"] == "SBIN"
    assert res.broker_keys["zerodha_tick_size"] == "0.1"


def test_apply_zerodha_map_lot_mismatch_still_raises_data_error() -> None:
    inst = Instrument(
        id=InstrumentId("NSE:EQ:SBIN"),
        exchange="NSE",
        segment="EQ",
        symbol="SBIN",
        lot_size=1,
        tick_size=Decimal("0.05"),
    )
    z_map = {
        "NSE:EQ:SBIN": ZerodhaInstrumentEntry(
            canonical_id="NSE:EQ:SBIN",
            exchange="NSE",
            tradingsymbol="SBIN",
            lot_size=50,
            tick_size=Decimal("0.05"),
        )
    }
    with pytest.raises(DataError) as exc_info:
        apply_zerodha_map_to_instrument(inst, z_map)
    assert "lot_size mismatch" in exc_info.value.what
    assert "Update config/instruments/zerodha_map.toml" in exc_info.value.fix


def test_paper_universe_with_sbin_tick_diff_starts_runs_and_journals_tick_diff(
    tmp_path: Path,
) -> None:
    proj = _make_sbin_project(tmp_path, mode="paper", tick_str="0.1")
    with open_runtime(proj, run="sbin_test", ensure=True) as rt:
        j_mem = _MemJournal()
        sr = SessionRunner(rt, run_config=rt.effective.run, dry_run=True, quiet=True)
        sr.journal = j_mem  # type: ignore[assignment]
        univ = sr._resolve_universe()

    sbin = univ[InstrumentId("NSE:EQ:SBIN")]
    assert sbin.tick_size == Decimal("0.05")
    assert sbin.broker_keys["zerodha_tick_size"] == "0.1"
    tick_events = [p for k, p in j_mem.events if k == "instruments.tick_diff"]
    assert tick_events == [{"instrument": "NSE:EQ:SBIN", "stored": "0.05", "map": "0.1"}]


def test_shadow_universe_with_sbin_tick_diff_starts_and_runs(tmp_path: Path) -> None:
    proj = _make_sbin_project(tmp_path, mode="shadow", tick_str="0.1")
    with open_runtime(proj, run="sbin_test", ensure=True) as rt:
        sr = SessionRunner(rt, run_config=rt.effective.run, dry_run=True, quiet=True)
        univ = sr._resolve_universe()
        assert univ[InstrumentId("NSE:EQ:SBIN")].tick_size == Decimal("0.05")
        assert univ[InstrumentId("NSE:EQ:SBIN")].broker_keys["zerodha_tick_size"] == "0.1"


def test_backtest_universe_with_sbin_tick_diff_starts_and_runs(tmp_path: Path) -> None:
    proj = _make_sbin_project(tmp_path, mode="backtest", tick_str="0.1")
    # Ensure SBIN bars exist in DataService for backtest run
    with open_runtime(proj, run="sbin_test", ensure=True) as rt:
        bt = BacktestRunner(rt, run_config=rt.effective.run, quiet=True)
        univ = bt.session_runner._resolve_universe()
        assert univ[InstrumentId("NSE:EQ:SBIN")].tick_size == Decimal("0.05")
        assert univ[InstrumentId("NSE:EQ:SBIN")].broker_keys["zerodha_tick_size"] == "0.1"


def test_shadow_limit_order_validated_on_map_tick_not_upstox_tick(tmp_path: Path) -> None:
    proj = _make_sbin_project(tmp_path, mode="shadow", tick_str="0.1")
    with open_runtime(proj, run="sbin_test", ensure=True) as rt:
        translator = rt.plugins.create(
            "translator",
            "zerodha",
            config={},
            ctx=build_context(Mode.RESEARCH, params=rt.params),
        )
        inst = apply_zerodha_map_to_instrument(
            Instrument(
                id=InstrumentId("NSE:EQ:SBIN"),
                exchange="NSE",
                segment="EQ",
                symbol="SBIN",
                lot_size=1,
                tick_size=Decimal("0.05"),
            ),
            {
                "NSE:EQ:SBIN": ZerodhaInstrumentEntry(
                    canonical_id="NSE:EQ:SBIN",
                    exchange="NSE",
                    tradingsymbol="SBIN",
                    lot_size=1,
                    tick_size=Decimal("0.1"),
                )
            },
        )
        journal = _MemJournal()
        rec = ShadowRecorder(
            translator=translator,
            journal=journal,
            clock=_FakeClock(),
            instruments={InstrumentId("NSE:EQ:SBIN"): inst},
        )

        # 800.05 is valid on Upstox 0.05 grid, INVALID on Zerodha map 0.1 grid -> shadow.invalid
        bad_order = Order(
            client_ref="ref-bad",
            spec=OrderSpec(
                instrument=InstrumentId("NSE:EQ:SBIN"),
                side=Side.BUY,
                qty=1,
                type=OrderType.LIMIT,
                price=Decimal("800.05"),
                product=Product.CNC,
                validity=Validity.DAY,
            ),
            state=OrderState.SUBMITTED,
            created_ts=_FakeClock().now(),
        )
        rec.on_order_created(bad_order)
        assert journal.events[-1][0] == "shadow.invalid"
        assert any("0.1" in p for p in journal.events[-1][1]["problems"])

        # 800.10 is valid on Zerodha map 0.1 grid -> shadow.request
        good_order = Order(
            client_ref="ref-good",
            spec=OrderSpec(
                instrument=InstrumentId("NSE:EQ:SBIN"),
                side=Side.BUY,
                qty=1,
                type=OrderType.LIMIT,
                price=Decimal("800.10"),
                product=Product.CNC,
                validity=Validity.DAY,
            ),
            state=OrderState.SUBMITTED,
            created_ts=_FakeClock().now(),
        )
        rec.on_order_created(good_order)
        assert journal.events[-1][0] == "shadow.request"


def test_sim_venue_uses_upstox_tick_not_map_tick(tmp_path: Path) -> None:
    proj = _make_sbin_project(tmp_path, mode="paper", tick_str="0.1")
    with open_runtime(proj, run="sbin_test", ensure=True) as rt:
        venue = rt.plugins.create(
            "venue",
            "sim",
            config={},
            ctx=build_context(Mode.PAPER, params=rt.params),
        )
        inst = apply_zerodha_map_to_instrument(
            Instrument(
                id=InstrumentId("NSE:EQ:SBIN"),
                exchange="NSE",
                segment="EQ",
                symbol="SBIN",
                lot_size=1,
                tick_size=Decimal("0.05"),
            ),
            {
                "NSE:EQ:SBIN": ZerodhaInstrumentEntry(
                    canonical_id="NSE:EQ:SBIN",
                    exchange="NSE",
                    tradingsymbol="SBIN",
                    lot_size=1,
                    tick_size=Decimal("0.1"),
                )
            },
        )
        venue.configure({InstrumentId("NSE:EQ:SBIN"): inst})
        ack = asyncio.run(
            venue.place(
                OrderSpec(
                    instrument=InstrumentId("NSE:EQ:SBIN"),
                    side=Side.BUY,
                    qty=1,
                    type=OrderType.LIMIT,
                    price=Decimal("800.05"),
                    product=Product.CNC,
                    validity=Validity.DAY,
                ),
                client_ref="sim-tick-check",
            )
        )
        assert ack.accepted is True


def test_doctor_reports_tick_diff_warning_with_count(tmp_path: Path) -> None:
    proj = _make_sbin_project(tmp_path, mode="paper", tick_str="0.1")
    store = InstrumentStore(proj / "data")
    store.save_master(
        "upstox",
        date(2026, 12, 11),
        json.dumps(
            [
                {
                    "exchange": "NSE",
                    "segment": "EQ",
                    "tradingsymbol": "SBIN",
                    "lot_size": 1,
                    "tick_size": 5.0,
                }
            ]
        ).encode("utf-8"),
    )
    with open_runtime(proj, run="sbin_test", ensure=True) as rt:
        checks = {c.id: c for c in build_core_checks(rt)}
        chk = checks["instruments.tick_diff"]
        assert chk.severity == Severity.WARNING
        res = chk.run()
        assert not res.ok
        assert "1 instrument(s)" in res.message


def test_zerodha_map_check_with_tick_diff_passes(tmp_path: Path) -> None:
    proj = _make_sbin_project(tmp_path, mode="paper", tick_str="0.1")
    res = CliRunner().invoke(
        app, ["--root", str(proj), "instruments", "zerodha-map", "--check", "--run", "sbin_test"]
    )
    assert res.exit_code == 0, res.output
