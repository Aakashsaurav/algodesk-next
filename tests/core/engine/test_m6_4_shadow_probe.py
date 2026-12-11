"""Tests for M6-4: shadow mode, shadow/venue reports, Zerodha instrument map, probe, and masking."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.api import (
    Instrument,
    InstrumentId,
    Mode,
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    PlaceOrder,
    PluginKind,
    Product,
    RiskDecision,
    Side,
    Validity,
    VenueAck,
)
from algodesk.api.errors import ConfigError, DataError, SafetyViolation
from algodesk.cli.app import app
from algodesk.cli.login_feed import _mask_client_id
from algodesk.config.loader import load_run
from algodesk.config.models import RunConfig, ShadowConfig
from algodesk.data.instruments_store import InstrumentStore
from algodesk.data.zerodha_map import (
    ZerodhaInstrumentEntry,
    apply_zerodha_map_to_instrument,
    load_zerodha_map,
)
from algodesk.engine.bus import EventBus
from algodesk.engine.replay_config import parse_recorded_config
from algodesk.engine.runner import SessionRunner
from algodesk.engine.shadow import ShadowRecorder
from algodesk.fees.engine import FeeEngine
from algodesk.journal.kinds import is_registered_kind
from algodesk.oms.manager import OrderManager
from algodesk.oms.reconciler import Reconciler
from algodesk.ops.context import build_context
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs
from algodesk.results.shadow import (
    format_shadow_block,
    format_venue_block,
    summarize_shadow_events,
    summarize_venue_events,
)


class _MemJournal:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def append(self, kind: str, payload: dict[str, Any], durable: bool = False) -> None:
        _ = durable
        self.events.append({"kind": kind, "payload_json": dict(payload)})


class _FakeClock:
    def __init__(self, ts: datetime | None = None) -> None:
        self._ts = ts or datetime(2026, 12, 8, 4, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._ts


class _AcceptVenue:
    def __init__(self, *, accept: bool = True, reason: str = "sim reject") -> None:
        self.accept = accept
        self.reason = reason
        self.cancelled: list[str] = []

    def place(self, spec: OrderSpec, client_ref: str) -> VenueAck:
        _ = spec
        return VenueAck(
            client_ref=client_ref,
            venue_ref="v1",
            ts=datetime(2026, 12, 8, 4, 0, tzinfo=UTC),
            accepted=self.accept,
            reason="" if self.accept else self.reason,
        )

    def cancel(self, client_ref: str) -> None:
        self.cancelled.append(client_ref)


def _make_translator(tmp_project: Path) -> Any:
    with open_runtime(tmp_project, ensure=True) as rt:
        ctx = build_context(Mode.PAPER, run_id="test", params=rt.params)
        return rt.plugins.create(PluginKind.TRANSLATOR, "zerodha", config={}, ctx=ctx)


def _make_oms(
    tmp_project: Path,
    *,
    accept: bool = True,
    instruments: dict[InstrumentId, Instrument] | None = None,
) -> tuple[OrderManager, _MemJournal, Any]:
    journal = _MemJournal()
    clock = _FakeClock()
    translator = _make_translator(tmp_project)
    inst_map = instruments or {
        InstrumentId("NSE:EQ:RELIANCE"): Instrument(
            id=InstrumentId("NSE:EQ:RELIANCE"),
            exchange="NSE",
            segment="EQ",
            symbol="RELIANCE",
            lot_size=1,
            tick_size=Decimal("0.05"),
        )
    }
    shadow = ShadowRecorder(
        translator=translator,
        journal=journal,
        clock=clock,
        instruments=inst_map,
    )
    oms = OrderManager(
        bus=EventBus(),
        journal=journal,
        clock=clock,
        venue=_AcceptVenue(accept=accept),  # type: ignore[arg-type]
        fee_engine=FeeEngine(),
        schedule=None,
        params={"oms.submit_timeout_ms": 5000},
        run_id="1001",
        on_order_created=shadow.on_order_created,
        on_order_cancel=shadow.on_order_cancel,
    )
    return oms, journal, shadow


# ---------------------------------------------------------------------------
# 1. Config, refusals, journal kinds, and replay_config
# ---------------------------------------------------------------------------


def test_shadow_journal_kinds_registered() -> None:
    assert is_registered_kind("shadow.request")
    assert is_registered_kind("shadow.cancel")
    assert is_registered_kind("shadow.invalid")


def test_demo_shadow_config_loads() -> None:
    root = Path(__file__).resolve().parents[3]
    cfg = load_run(root, "demo_shadow")
    assert cfg.run.mode == Mode.PAPER
    assert cfg.execution_venue.plugin == "sim"
    assert cfg.shadow is not None
    assert cfg.shadow.translator == "zerodha"


@pytest.mark.parametrize("bad_mode", ["live", "backtest", "research"])
def test_run_config_refuses_shadow_in_non_paper_modes(bad_mode: str) -> None:
    base: dict[str, Any] = {
        "allocated_capital": Decimal("100000"),
        "run": {"name": "t", "mode": bad_mode},
        "data_source": {"plugin": "upstox"},
        "execution_venue": {"plugin": "sim"},
        "calendars": [{"plugin": "exchange", "exchange": "nse"}],
        "secrets": {"plugin": "keychain"},
        "fees": {"schedule": "zerodha_nse"},
        "universe": {"symbols": ["NSE:EQ:RELIANCE"]},
        "strategies": [{"plugin": "sma_cross", "risk_profile": "conservative", "params": {}}],
        "shadow": {"translator": "zerodha"},
    }
    if bad_mode == "backtest":
        base["backtest"] = {"start": "2026-01-01", "end": "2026-01-10"}
    with pytest.raises(ValueError, match="only valid when run.mode = 'paper'"):
        RunConfig.model_validate(base)


def test_run_config_refuses_shadow_with_non_sim_venue() -> None:
    base = {
        "allocated_capital": Decimal("100000"),
        "run": {"name": "t", "mode": "paper"},
        "data_source": {"plugin": "upstox"},
        "execution_venue": {"plugin": "zerodha"},
        "calendars": [{"plugin": "exchange", "exchange": "nse"}],
        "secrets": {"plugin": "keychain"},
        "fees": {"schedule": "zerodha_nse"},
        "universe": {"symbols": ["NSE:EQ:RELIANCE"]},
        "strategies": [{"plugin": "sma_cross", "risk_profile": "conservative", "params": {}}],
        "shadow": {"translator": "zerodha"},
    }
    with pytest.raises(ValueError, match="execution_venue.plugin = 'sim'"):
        RunConfig.model_validate(base)


def test_run_config_refuses_empty_shadow_translator() -> None:
    with pytest.raises(ValueError, match="non-empty translator"):
        ShadowConfig(translator="   ")


def test_run_config_repr_and_replay_config_roundtrip() -> None:
    root = Path(__file__).resolve().parents[3]
    cfg_plain = load_run(root, "demo_paper_fast")
    assert "shadow=" not in str(cfg_plain)
    parsed_plain = parse_recorded_config(str(cfg_plain))
    assert parsed_plain.shadow is None

    cfg_shadow = load_run(root, "demo_shadow")
    assert "shadow=ShadowConfig" in str(cfg_shadow)
    parsed_shadow = parse_recorded_config(str(cfg_shadow))
    assert parsed_shadow.shadow is not None
    assert parsed_shadow.shadow.translator == "zerodha"


def test_session_runner_init_shadow_refuses_live_mode(tmp_project: Path) -> None:
    with open_runtime(tmp_project, ensure=True) as rt:
        cfg = load_run(Path(__file__).resolve().parents[3], "demo_shadow")
        runner = SessionRunner(rt, run_config=cfg, mode=Mode.LIVE, quiet=True)
        ctx = build_context(Mode.LIVE, run_id="r1", params=rt.params)
        with pytest.raises(ConfigError, match="only valid in paper mode"):
            runner._init_shadow(ctx, {}, _MemJournal(), _FakeClock())  # type: ignore[arg-type]


def test_session_runner_init_shadow_loads_only_translator(tmp_project: Path) -> None:
    before = {k for k in sys.modules if "venues.zerodha" in k}
    with open_runtime(tmp_project, ensure=True) as rt:
        cfg = load_run(Path(__file__).resolve().parents[3], "demo_shadow")
        runner = SessionRunner(rt, run_config=cfg, mode=Mode.PAPER, quiet=True)
        ctx = build_context(Mode.PAPER, run_id="r1", params=rt.params)
        rec = runner._init_shadow(ctx, {}, _MemJournal(), _FakeClock())  # type: ignore[arg-type]
        assert rec is not None
        after = {k for k in sys.modules if "venues.zerodha" in k}
        assert after - before == set()


# ---------------------------------------------------------------------------
# 2. ShadowRecorder & OrderManager hooks (valid, cancel, invalid cases)
# ---------------------------------------------------------------------------


def test_shadow_emits_request_on_approved_order_and_cancel(tmp_project: Path) -> None:
    async def _run() -> None:
        oms, journal, _ = _make_oms(tmp_project, accept=True)
        spec = OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=2,
            type=OrderType.LIMIT,
            price=Decimal("2500.05"),
            product=Product.MIS,
            validity=Validity.DAY,
        )
        order = await oms.submit(
            PlaceOrder(intent_id="i1", spec=spec),
            RiskDecision(allow=True, rule="ok"),
        )
        reqs = [e for e in journal.events if e["kind"] == "shadow.request"]
        assert len(reqs) == 1
        p = reqs[0]["payload_json"]
        assert p["method"] == "POST"
        assert p["path"] == "/orders/regular"
        assert p["form"]["tradingsymbol"] == "RELIANCE"
        assert p["form"]["exchange"] == "NSE"
        assert p["form"]["price"] == "2500.05"
        assert p["tag"] == p["form"]["tag"]
        assert len(p["tag"]) <= 20
        assert p["sim_accepted"] is True

        from algodesk.api import VenueEvent

        oms.apply_venue_event(
            VenueEvent(
                kind="ack", client_ref=order.client_ref, ts=datetime(2026, 12, 8, 4, 0, tzinfo=UTC)
            )
        )
        await oms.cancel(order.client_ref)
        cancels = [e for e in journal.events if e["kind"] == "shadow.cancel"]
        assert len(cancels) == 1
        assert cancels[0]["payload_json"]["method"] == "DELETE"
        assert cancels[0]["payload_json"]["tag"] == p["tag"]

    asyncio.run(_run())


def test_shadow_emits_nothing_when_risk_rejects(tmp_project: Path) -> None:
    async def _run() -> None:
        oms, journal, _ = _make_oms(tmp_project)
        spec = OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        )
        with pytest.raises(SafetyViolation):
            await oms.submit(
                PlaceOrder(intent_id="i_rej", spec=spec),
                RiskDecision(allow=False, rule="max_position", reason="max_position"),
            )
        assert [e for e in journal.events if e["kind"].startswith("shadow.")] == []

    asyncio.run(_run())


def test_shadow_records_sim_accepted_false_when_sim_rejects(tmp_project: Path) -> None:
    async def _run() -> None:
        oms, journal, _ = _make_oms(tmp_project, accept=False)
        spec = OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        )
        order = await oms.submit(
            PlaceOrder(intent_id="i_sim_rej", spec=spec),
            RiskDecision(allow=True, rule="ok"),
        )
        assert order.state == OrderState.REJECTED
        reqs = [e for e in journal.events if e["kind"] == "shadow.request"]
        assert len(reqs) == 1
        assert reqs[0]["payload_json"]["sim_accepted"] is False

    asyncio.run(_run())


def test_shadow_invalid_price_off_tick_grid(tmp_project: Path) -> None:
    async def _run() -> None:
        oms, journal, _ = _make_oms(tmp_project)
        spec = OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=1,
            type=OrderType.LIMIT,
            price=Decimal("2500.03"),
            product=Product.MIS,
        )
        await oms.submit(
            PlaceOrder(intent_id="i_tick", spec=spec),
            RiskDecision(allow=True, rule="ok"),
        )
        invs = [e for e in journal.events if e["kind"] == "shadow.invalid"]
        assert len(invs) == 1
        assert any("tick grid" in prob for prob in invs[0]["payload_json"]["problems"])

    asyncio.run(_run())


def test_shadow_invalid_qty_not_lot_multiple(tmp_project: Path) -> None:
    async def _run() -> None:
        nfo_id = InstrumentId("NFO:FUT:NIFTY:2026-12-31")
        inst = Instrument(
            id=nfo_id,
            exchange="NFO",
            segment="FUT",
            symbol="NIFTY",
            lot_size=25,
            tick_size=Decimal("0.05"),
            broker_keys={"zerodha": "NIFTY26DECFUT"},
        )
        oms, journal, _ = _make_oms(tmp_project, instruments={nfo_id: inst})
        spec = OrderSpec(
            instrument=nfo_id,
            side=Side.BUY,
            qty=10,
            type=OrderType.MARKET,
            product=Product.NRML,
        )
        await oms.submit(
            PlaceOrder(intent_id="i_lot", spec=spec),
            RiskDecision(allow=True, rule="ok"),
        )
        invs = [e for e in journal.events if e["kind"] == "shadow.invalid"]
        assert len(invs) == 1
        assert any("lot_size" in prob for prob in invs[0]["payload_json"]["problems"])

    asyncio.run(_run())


def test_shadow_invalid_missing_zerodha_mapping(tmp_project: Path) -> None:
    async def _run() -> None:
        mcx_id = InstrumentId("MCX:FUT:GOLD:2026-12-04")
        inst = Instrument(
            id=mcx_id,
            exchange="MCX",
            segment="FUT",
            symbol="GOLD",
            lot_size=1,
            tick_size=Decimal("1.00"),
            broker_keys={},
        )
        oms, journal, _ = _make_oms(tmp_project, instruments={mcx_id: inst})
        spec = OrderSpec(
            instrument=mcx_id,
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.NRML,
        )
        await oms.submit(
            PlaceOrder(intent_id="i_map", spec=spec),
            RiskDecision(allow=True, rule="ok"),
        )
        invs = [e for e in journal.events if e["kind"] == "shadow.invalid"]
        assert len(invs) == 1
        assert any("broker_keys['zerodha']" in prob for prob in invs[0]["payload_json"]["problems"])

    asyncio.run(_run())


def test_shadow_invalid_ioc_on_mcx(tmp_project: Path) -> None:
    async def _run() -> None:
        mcx_id = InstrumentId("MCX:FUT:GOLD:2026-12-04")
        inst = Instrument(
            id=mcx_id,
            exchange="MCX",
            segment="FUT",
            symbol="GOLD",
            lot_size=1,
            tick_size=Decimal("1.00"),
            broker_keys={"zerodha": "GOLD26DECFUT"},
        )
        oms, journal, _ = _make_oms(tmp_project, instruments={mcx_id: inst})
        spec = OrderSpec(
            instrument=mcx_id,
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.NRML,
            validity=Validity.IOC,
        )
        await oms.submit(
            PlaceOrder(intent_id="i_ioc", spec=spec),
            RiskDecision(allow=True, rule="ok"),
        )
        invs = [e for e in journal.events if e["kind"] == "shadow.invalid"]
        assert len(invs) == 1
        assert any("IOC validity on MCX" in prob for prob in invs[0]["payload_json"]["problems"])

    asyncio.run(_run())


def test_shadow_invalid_unsupported_product_and_tag_length(tmp_project: Path) -> None:
    journal = _MemJournal()
    clock = _FakeClock()

    class _BadProductTranslator:
        def build(self, spec: Any, client_ref: str, inst: Any, tag_map: Any = None) -> Any:
            _ = spec, client_ref, inst, tag_map
            from algodesk.api.errors import NotSupported

            raise NotSupported(what="Product 'MTF' is not supported", where="test", fix="Use CNC")

    shadow = ShadowRecorder(
        translator=_BadProductTranslator(),  # type: ignore[arg-type]
        journal=journal,
        clock=clock,
        instruments={
            InstrumentId("NSE:EQ:RELIANCE"): Instrument(
                id=InstrumentId("NSE:EQ:RELIANCE"),
                exchange="NSE",
                segment="EQ",
                symbol="RELIANCE",
            )
        },
    )
    order = Order(
        client_ref="r1-1",
        spec=OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        ),
        state=OrderState.SUBMITTED,
        created_ts=clock.now(),
    )
    shadow.on_order_created(order)
    invs = [e for e in journal.events if e["kind"] == "shadow.invalid"]
    assert len(invs) == 1
    assert "not supported" in invs[0]["payload_json"]["problems"][0]

    # Empty client_ref -> derive_tag raises ValueError -> TranslationError -> shadow.invalid
    real_tr = _make_translator(tmp_project)
    shadow2 = ShadowRecorder(
        translator=real_tr,
        journal=journal,
        clock=clock,
        instruments={
            InstrumentId("NSE:EQ:RELIANCE"): Instrument(
                id=InstrumentId("NSE:EQ:RELIANCE"),
                exchange="NSE",
                segment="EQ",
                symbol="RELIANCE",
            )
        },
    )
    bad_order = Order(
        client_ref="123-" + ("9" * 20),
        spec=OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        ),
        state=OrderState.SUBMITTED,
        created_ts=clock.now(),
    )
    shadow2.on_order_created(bad_order)
    assert len([e for e in journal.events if e["kind"] == "shadow.invalid"]) == 2


# ---------------------------------------------------------------------------
# 3. SessionRunner end-to-end shadow vs non-shadow & socket guard
# ---------------------------------------------------------------------------


def test_session_runner_shadow_vs_plain_identical_and_no_socket(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_connect(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Outbound network socket opened during shadow run: {args} {kwargs}")

    monkeypatch.setattr(socket.socket, "connect", _no_connect)
    monkeypatch.setattr(socket, "create_connection", _no_connect)

    from algodesk.api import Tick

    inst_id = InstrumentId("NSE:EQ:RELIANCE")
    t0 = datetime(2026, 12, 8, 3, 46, tzinfo=UTC)
    prices = [100, 99, 98, 97, 98, 100, 103, 106, 109, 112, 108, 104, 100, 96]

    class _FakeFeed:
        async def connect(self) -> None:
            return None

        async def subscribe(self, instruments: Any, depth: bool = False) -> None:
            _ = instruments, depth

        def iter_with_seq(self) -> Any:
            for idx, px in enumerate(prices):
                ts = t0 + timedelta(minutes=idx)
                yield (
                    Tick(
                        instrument=inst_id,
                        exch_ts=ts,
                        recv_ts=ts,
                        ltp=Decimal(str(px)),
                        ltq=10,
                        volume=100 * (idx + 1),
                    ),
                    idx + 1,
                )

        async def close(self) -> None:
            return None

    base_cfg_dict: dict[str, Any] = {
        "allocated_capital": Decimal("100000"),
        "run": {"name": "shadow_e2e", "mode": "paper", "stop_time": "15:35"},
        "data_source": {"plugin": "upstox"},
        "execution_venue": {"plugin": "sim", "seed": 7},
        "calendars": [{"plugin": "exchange", "exchange": "nse"}],
        "secrets": {"plugin": "keychain"},
        "fees": {"schedule": "zerodha_nse"},
        "universe": {"symbols": ["NSE:EQ:RELIANCE"]},
        "strategies": [
            {
                "plugin": "sma_cross",
                "risk_profile": "conservative",
                "params": {"timeframe": "1m", "fast": 2, "slow": 4, "qty": 1, "product": "MIS"},
            }
        ],
    }

    monkeypatch.setattr(SessionRunner, "run_prestart_doctor", lambda self: None)

    async def _run_both() -> tuple[Path, Path]:
        with open_runtime(tmp_project, ensure=True) as rt_off:
            cfg_off = RunConfig.model_validate(base_cfg_dict)
            r_off = SessionRunner(
                rt_off,
                run_config=cfg_off,
                mode=Mode.PAPER,
                feed=_FakeFeed(),
                quiet=True,
                run_id="off1",
            )
            dir_off = await r_off.run()

        with open_runtime(tmp_project, ensure=True) as rt_on:
            cfg_on = RunConfig.model_validate(
                {**base_cfg_dict, "shadow": {"translator": "zerodha"}}
            )
            r_on = SessionRunner(
                rt_on,
                run_config=cfg_on,
                mode=Mode.PAPER,
                feed=_FakeFeed(),
                quiet=True,
                run_id="on1",
            )
            dir_on = await r_on.run()
        return dir_off, dir_on

    before_mods = {k for k in sys.modules if "venues.zerodha" in k}
    dir_off, dir_on = asyncio.run(_run_both())

    after_mods = {k for k in sys.modules if "venues.zerodha" in k}
    assert after_mods - before_mods == set()
    assert (dir_off / "trades.csv").read_text() == (dir_on / "trades.csv").read_text()
    equal, diff = compare_runs(tmp_project, dir_off.name, dir_on.name)
    assert equal, f"Expected shadow on/off to be equal, got diff: {diff}"

    events_on = [
        json.loads(line)
        for line in (dir_on / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    orders_created = [e for e in events_on if e["kind"] == "order.created"]
    shadow_reqs = [e for e in events_on if e["kind"] == "shadow.request"]
    assert len(shadow_reqs) == len(orders_created)


# ---------------------------------------------------------------------------
# 4. Shadow report & session report blocks
# ---------------------------------------------------------------------------


def test_summarize_shadow_events_and_line_cap() -> None:
    t0 = datetime(2026, 12, 8, 4, 0, tzinfo=UTC)
    events: list[dict[str, Any]] = [
        {
            "kind": "shadow.request",
            "payload_json": {
                "order_type": "MARKET",
                "product": "MIS",
                "tag": "A00000000011",
                "ts": (t0 + timedelta(seconds=i * 5)).isoformat(),
            },
        }
        for i in range(4)
    ]
    events.append(
        {
            "kind": "shadow.cancel",
            "payload_json": {
                "tag": "A0000000001122",
                "ts": (t0 + timedelta(seconds=25)).isoformat(),
            },
        }
    )
    for j in range(6):
        events.append(
            {
                "kind": "shadow.invalid",
                "payload_json": {
                    "instrument": f"MCX:FUT:GOLD{j}",
                    "sim_accepted": j % 2 == 0,
                    "problems": [
                        f"reason_{j}",
                        "Missing instrument.broker_keys['zerodha'] for derivative",
                    ],
                    "ts": t0.isoformat(),
                },
            }
        )

    s = summarize_shadow_events(events, internal_per_min=300, internal_per_day=4000)
    assert s["has_shadow"] is True
    assert s["requests_total"] == 4
    assert s["cancels_total"] == 1
    assert s["invalid_total"] == 6
    assert s["by_type_product"] == {"MARKET/MIS": 4}
    assert s["sim_accepted_zerodha_rejected"] == 3
    assert s["peak_orders_per_min"] == 5
    assert s["orders_per_day_max"] == 5
    assert s["max_tag_len"] == 14
    assert len(s["unmapped_instruments"]) == 6

    block = format_shadow_block(s)
    assert len(block) <= 12
    assert block[0] == "Shadow:"


def test_summarize_venue_events_and_omitted_when_empty() -> None:
    assert format_venue_block(summarize_venue_events([])) == []
    events = [
        {"kind": "venue.request", "payload_json": {"method": "POST", "path": "/orders/regular"}},
        {
            "kind": "venue.response",
            "payload_json": {"http_status": 429, "error_type": "RateLimited"},
        },
        {"kind": "venue.resolve", "payload_json": {"client_ref": "r-1"}},
        {"kind": "order.event", "payload_json": {"kind": "reject", "reason": "margin"}},
    ]
    vs = summarize_venue_events(events)
    assert vs["has_venue"] is True
    assert vs["venue_requests"] == 1
    assert vs["rate_limits_429"] == 1
    assert vs["resolve_attempts"] == 1
    assert vs["rejects_by_reason"]["margin"] == 1
    block = format_venue_block(vs)
    assert block[0] == "Venue:"


def test_shadow_report_and_session_report_cli(tmp_project: Path) -> None:
    res_dir = tmp_project / "results" / "run_shadow_cli"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "metrics.json").write_text(json.dumps({"mode": "paper", "trades": 0}))
    events = [
        {
            "kind": "shadow.request",
            "payload_json": {
                "order_type": "LIMIT",
                "product": "CNC",
                "tag": "A0001",
                "ts": "2026-12-08T04:00:00+00:00",
            },
        },
        {
            "kind": "venue.request",
            "payload_json": {"method": "POST", "path": "/orders/regular"},
        },
    ]
    (res_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")

    cli = CliRunner()
    r1 = cli.invoke(app, ["--root", str(tmp_project), "shadow", "report", "run_shadow_cli"])
    assert r1.exit_code == 0
    assert "Shadow Report: run_shadow_cli" in r1.output
    assert "LIMIT/CNC=1" in r1.output

    r2 = cli.invoke(app, ["--root", str(tmp_project), "session", "report", "run_shadow_cli"])
    assert r2.exit_code == 0
    assert "Shadow:" in r2.output
    assert "Venue:" in r2.output


# ---------------------------------------------------------------------------
# 5. Zerodha instrument map & CLI
# ---------------------------------------------------------------------------


def test_zerodha_map_file_loads_demo_universe() -> None:
    root = Path(__file__).resolve().parents[3]
    z_map = load_zerodha_map(root / "config" / "instruments" / "zerodha_map.toml")
    for sym in ("RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK"):
        cid = f"NSE:EQ:{sym}"
        assert cid in z_map
        assert z_map[cid].tradingsymbol == sym
        assert z_map[cid].lot_size == 1
        assert z_map[cid].tick_size == Decimal("0.05")


def test_zerodha_map_validation_lot_and_tick_mismatch() -> None:
    inst = Instrument(
        id=InstrumentId("NSE:EQ:RELIANCE"),
        exchange="NSE",
        segment="EQ",
        symbol="RELIANCE",
        lot_size=1,
        tick_size=Decimal("0.05"),
    )
    bad_lot = {
        "NSE:EQ:RELIANCE": ZerodhaInstrumentEntry(
            canonical_id="NSE:EQ:RELIANCE",
            exchange="NSE",
            tradingsymbol="RELIANCE",
            lot_size=5,
            tick_size=Decimal("0.05"),
        )
    }
    with pytest.raises(DataError, match="1.*5"):
        apply_zerodha_map_to_instrument(inst, bad_lot)

    diff_tick = {
        "NSE:EQ:RELIANCE": ZerodhaInstrumentEntry(
            canonical_id="NSE:EQ:RELIANCE",
            exchange="NSE",
            tradingsymbol="RELIANCE",
            lot_size=1,
            tick_size=Decimal("0.10"),
        )
    }
    res = apply_zerodha_map_to_instrument(inst, diff_tick)
    assert res.tick_size == Decimal("0.05")
    assert res.broker_keys["zerodha"] == "RELIANCE"
    assert res.broker_keys["zerodha_tick_size"] == "0.10"


def test_instrument_store_applies_zerodha_map_at_load(tmp_project: Path) -> None:
    map_file = tmp_project / "config" / "instruments" / "zerodha_map.toml"
    map_file.parent.mkdir(parents=True, exist_ok=True)
    map_file.write_text(
        '["NSE:EQ:RELIANCE"]\nexchange = "NSE"\ntradingsymbol = "RELIANCE"\n'
        'lot_size = 1\ntick_size = "0.05"\n',
        encoding="utf-8",
    )
    store = InstrumentStore(tmp_project / "data")
    raw = json.dumps(
        [
            {
                "exchange": "NSE",
                "segment": "EQ",
                "tradingsymbol": "RELIANCE",
                "lot_size": 1,
                "tick_size": 5.0,
            }
        ]
    ).encode("utf-8")
    from datetime import date

    store.save_master("upstox", date(2026, 12, 8), raw)
    loaded = store.load_master("upstox", date(2026, 12, 8))
    assert loaded[0].broker_keys["zerodha"] == "RELIANCE"


def test_instruments_zerodha_map_check_cli(tmp_project: Path) -> None:
    (tmp_project / "config" / "runs").mkdir(parents=True, exist_ok=True)
    (tmp_project / "config" / "runs" / "r1.toml").write_text(
        'allocated_capital = 100000\n[run]\nname = "r1"\nmode = "paper"\n'
        '[data_source]\nplugin = "upstox"\n[execution_venue]\nplugin = "sim"\n'
        '[fees]\nschedule = "zerodha_nse"\n[[calendars]]\nplugin = "exchange"\nexchange = "nse"\n'
        '[secrets]\nplugin = "keychain"\n[universe]\n'
        'symbols = ["NSE:EQ:RELIANCE", "MCX:FUT:GOLD:2026-12-04"]\n'
        '[[strategies]]\nplugin = "sma_cross"\nrisk_profile = "conservative"\nparams = {}\n',
        encoding="utf-8",
    )
    (tmp_project / "config" / "instruments").mkdir(parents=True, exist_ok=True)
    (tmp_project / "config" / "instruments" / "zerodha_map.toml").write_text(
        '["NSE:EQ:RELIANCE"]\nexchange = "NSE"\ntradingsymbol = "RELIANCE"\n'
        'lot_size = 1\ntick_size = "0.05"\n',
        encoding="utf-8",
    )
    cli = CliRunner()
    res = cli.invoke(app, ["--root", str(tmp_project), "instruments", "zerodha-map", "--check"])
    assert res.exit_code == 0
    assert "MCX:FUT:GOLD:2026-12-04" in res.output
    assert "NSE:EQ:RELIANCE" not in res.output


# ---------------------------------------------------------------------------
# 6. Probe, allow-list, sanitization, and client-id masking
# ---------------------------------------------------------------------------


def test_mask_client_id() -> None:
    assert _mask_client_id("AB1234") == "AB****"
    assert _mask_client_id("XY") == "X*"
    assert _mask_client_id("") == "**"


def test_probe_transport_enforces_get_and_allowlist() -> None:
    from plugins.venues.zerodha.probe import PROBE_GET_ALLOWLIST, ProbeTransport

    called: list[tuple[str, str]] = []

    class _Inner:
        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            _ = kwargs
            called.append((method, path))
            return {}

    pt = ProbeTransport(_Inner())
    for p in sorted(PROBE_GET_ALLOWLIST):
        pt.get(p)
    assert len(called) == len(PROBE_GET_ALLOWLIST)

    for bad_method in ("POST", "PUT", "DELETE", "PATCH"):
        with pytest.raises(SafetyViolation, match="non-GET"):
            pt.request(bad_method, "/orders")


@pytest.mark.parametrize(
    ("bad_path", "expected_msg"),
    [
        ("/orders/regular", "allow-list"),
        ("/orders/123", "allow-list"),
        ("/gtt/orders", "allow-list"),
        ("/instruments/NSE", "allow-list"),
        ("/session/token", "allow-list"),
    ],
)
def test_probe_transport_rejects_disallowed_paths_individually(
    bad_path: str, expected_msg: str
) -> None:
    from plugins.venues.zerodha.probe import ProbeTransport

    pt = ProbeTransport(object())
    with pytest.raises(SafetyViolation, match=expected_msg):
        pt.get(bad_path)


def test_probe_against_fake_server_populated_empty_and_malformed(tmp_project: Path) -> None:
    from plugins.venues.zerodha.probe import run_zerodha_probe
    from plugins.venues.zerodha.transport import KiteTransport

    translator = _make_translator(tmp_project)

    def _run_with_routes(routes: dict[str, tuple[int, Any]]) -> dict[str, Any]:
        def _handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            status, body = routes[request.url.path]
            if isinstance(body, str):
                return httpx.Response(status, text=body)
            return httpx.Response(status, json=body)

        tp = KiteTransport(
            base_url="https://api.kite.trade",
            api_key="SECRET_KEY_123",
            access_token="SECRET_TOK_456",
            translator=translator,
            http_transport=httpx.MockTransport(_handler),
            state_dir=tmp_project / "data" / "state",
        )
        report, recon_in = run_zerodha_probe(tp, translator)
        recon = Reconciler().reconcile(
            local_orders={},
            local_positions={},
            local_reserved_funds=Decimal("0"),
            broker_orders=recon_in["broker_orders"],
            broker_positions=recon_in["broker_positions"],
            broker_funds=recon_in["broker_funds"],
        )
        report["reconciler"] = {"ok": recon.ok, "mismatches_count": len(recon.mismatches)}
        return report

    # 1. Populated realistic account
    populated = _run_with_routes(
        {
            "/user/profile": (
                200,
                {"status": "success", "data": {"user_id": "ZZ9999", "user_name": "Test"}},
            ),
            "/user/margins": (
                200,
                {
                    "status": "success",
                    "data": {
                        "equity": {
                            "available": {"live_balance": 50000.0},
                            "utilised": {"debits": 0.0},
                        }
                    },
                },
            ),
            "/orders": (
                200,
                {
                    "status": "success",
                    "data": [
                        {
                            "order_id": "OID_SECRET_1",
                            "status": "COMPLETE",
                            "exchange": "NSE",
                            "tradingsymbol": "RELIANCE",
                            "transaction_type": "BUY",
                            "product": "MIS",
                            "quantity": 1,
                            "filled_quantity": 1,
                            "pending_quantity": 0,
                            "cancelled_quantity": 0,
                            "average_price": 2500.0,
                            "tag": "",
                        }
                    ],
                },
            ),
            "/trades": (
                200,
                {
                    "status": "success",
                    "data": [
                        {
                            "trade_id": "TID_SECRET_1",
                            "order_id": "OID_SECRET_1",
                            "quantity": 1,
                            "average_price": 2500.0,
                            "transaction_type": "BUY",
                            "product": "MIS",
                        }
                    ],
                },
            ),
            "/portfolio/positions": (
                200,
                {
                    "status": "success",
                    "data": {
                        "net": [
                            {
                                "exchange": "NSE",
                                "tradingsymbol": "RELIANCE",
                                "product": "MIS",
                                "quantity": 1,
                                "average_price": 2500.0,
                            }
                        ],
                        "day": [],
                    },
                },
            ),
            "/portfolio/holdings": (200, {"status": "success", "data": []}),
            "/instruments": (
                403,
                {
                    "status": "error",
                    "error_type": "PermissionException",
                    "message": "Forbidden",
                },
            ),
        }
    )
    raw_json = json.dumps(populated)
    assert "ZZ9999" not in raw_json
    assert "OID_SECRET_1" not in raw_json
    assert "TID_SECRET_1" not in raw_json
    assert "RELIANCE" not in raw_json
    assert populated["counts"] == {"orders": 1, "trades": 1, "positions": 1, "holdings": 0}
    assert populated["instruments_dump"]["reachable"] is False
    assert populated["parse_problems"] == []
    assert populated["shapes"]["/user/profile"] == {"user_id": "str", "user_name": "str"}

    # 2. Empty account
    empty = _run_with_routes(
        {
            "/user/profile": (200, {"status": "success", "data": {}}),
            "/user/margins": (200, {"status": "success", "data": {}}),
            "/orders": (200, {"status": "success", "data": []}),
            "/trades": (200, {"status": "success", "data": []}),
            "/portfolio/positions": (200, {"status": "success", "data": {"net": [], "day": []}}),
            "/portfolio/holdings": (200, {"status": "success", "data": []}),
            "/instruments": (200, "instrument_token,tradingsymbol\n"),
        }
    )
    assert empty["counts"] == {"orders": 0, "trades": 0, "positions": 0, "holdings": 0}
    assert empty["instruments_dump"]["reachable"] is True
    assert empty["reconciler"]["ok"] is True

    # 3. Malformed payloads
    malformed = _run_with_routes(
        {
            "/user/profile": (200, {"status": "success", "data": {}}),
            "/user/margins": (200, {"status": "success", "data": "bad"}),
            "/orders": (200, {"status": "success", "data": ["not_a_dict"]}),
            "/trades": (200, {"status": "success", "data": [{"order_id": "1"}]}),
            "/portfolio/positions": (200, {"status": "success", "data": {"net": "bad"}}),
            "/portfolio/holdings": (200, {"status": "success", "data": "bad"}),
            "/instruments": (403, {"status": "error", "message": "Forbidden"}),
        }
    )
    assert len(malformed["parse_problems"]) >= 4
