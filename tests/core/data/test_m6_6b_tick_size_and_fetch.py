"""Tests for M6-6b: Upstox paise->rupee tick_size fix and zerodha-map --fetch/--check."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import sys
import types
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from plugins.brokers.upstox.instruments import UpstoxInstrumentManager, upstox_tick_to_rupees
from plugins.translators.zerodha.plugin import ZerodhaTranslator
from plugins.venues.sim.venue import SimVenue
from typer.testing import CliRunner

from algodesk.api import (
    Instrument,
    InstrumentId,
    Mode,
    OrderSpec,
    OrderType,
    Product,
    Side,
    TranslationError,
    Validity,
)
from algodesk.api.errors import DataError
from algodesk.api.plugin import PluginManifest
from algodesk.cli.app import app
from algodesk.data.instruments_store import InstrumentStore
from algodesk.data.zerodha_map import (
    build_zerodha_map_proposal,
    extract_tick_differences_from_proposed,
    load_zerodha_map,
    parse_zerodha_instruments_csv,
    render_proposed_zerodha_map,
)
from algodesk.ops.context import build_context
from algodesk.params.registry import ParamRegistry

# Real stored-row shapes from data/instruments/source=upstox/date=2026-11-04/master.json.gz
_UPSTOX_INFY_ROW: dict[str, Any] = {
    "instrument_key": "NSE_EQ|INE009A01021",
    "exchange_token": "1594",
    "trading_symbol": "INFY",
    "name": "INFOSYS LIMITED",
    "exchange": "NSE",
    "segment": "NSE_EQ",
    "instrument_type": "EQ",
    "tick_size": 10.0,
    "lot_size": 1,
}

_UPSTOX_HDFCBANK_ROW: dict[str, Any] = {
    "instrument_key": "NSE_EQ|INE040A01034",
    "exchange_token": "1333",
    "trading_symbol": "HDFCBANK",
    "name": "HDFC BANK LTD",
    "exchange": "NSE",
    "segment": "NSE_EQ",
    "instrument_type": "EQ",
    "tick_size": 5.0,
    "lot_size": 1,
}

_UPSTOX_RELIANCE_ROW: dict[str, Any] = {
    "instrument_key": "NSE_EQ|INE002A01018",
    "exchange_token": "2885",
    "trading_symbol": "RELIANCE",
    "name": "RELIANCE INDUSTRIES LTD",
    "exchange": "NSE",
    "segment": "NSE_EQ",
    "instrument_type": "EQ",
    "tick_size": 10.0,
    "lot_size": 1,
}

_UPSTOX_TCS_ROW: dict[str, Any] = {
    "instrument_key": "NSE_EQ|INE467B01029",
    "exchange_token": "11536",
    "trading_symbol": "TCS",
    "name": "TATA CONSULTANCY SERV LT",
    "exchange": "NSE",
    "segment": "NSE_EQ",
    "instrument_type": "EQ",
    "tick_size": 10.0,
    "lot_size": 1,
}

_UPSTOX_ICICIBANK_ROW: dict[str, Any] = {
    "instrument_key": "NSE_EQ|INE090A01021",
    "exchange_token": "4963",
    "trading_symbol": "ICICIBANK",
    "name": "ICICI BANK LTD.",
    "exchange": "NSE",
    "segment": "NSE_EQ",
    "instrument_type": "EQ",
    "tick_size": 10.0,
    "lot_size": 1,
}

_UPSTOX_MCX_GOLD_ROW: dict[str, Any] = {
    "instrument_key": "MCX_FO|495213",
    "exchange_token": "495213",
    "trading_symbol": "GOLD FUT 04 DEC 26",
    "underlying_symbol": "GOLD",
    "name": "GOLD",
    "exchange": "MCX",
    "segment": "MCX_FO",
    "instrument_type": "FUT",
    "expiry": "2026-12-04",
    "tick_size": 100.0,
    "lot_size": 1,
}

_DOC_CSV = """\
instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange
408065,1594,INFY,INFOSYS,0,,,0.05,1,EQ,NSE,NSE
341249,1333,HDFCBANK,HDFC BANK,0,,,0.05,1,EQ,NSE,NSE
5720322,22345,NIFTY26DECFUT,NIFTY,24500.0,2026-12-31,,0.05,75,FUT,NFO-FUT,NFO
5720399,22399,FINNIFTY26DECFUT,FINNIFTY,23000.0,2026-12-31,,0.05,25,FUT,NFO-FUT,NFO
645639,33456,GOLD26DECFUT,GOLD,78000.0,2026-12-04,,1.00,1,FUT,MCX,MCX
777001,44001,BANKNIFTY26DECFUT,BANKNIFTY,52000.0,2026-12-31,,0.05,15,FUT,NFO-FUT,NFO
777002,44002,BANKNIFTY26DEC2FUT,BANKNIFTY,52000.0,2026-12-31,,0.05,15,FUT,NFO-FUT,NFO
"""


# ---------------------------------------------------------------------------
# 1. Upstox paise -> rupee boundary conversion tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_paise", "expected"),
    [
        (0.25, Decimal("0.0025")),
        (1.0, Decimal("0.01")),
        (5.0, Decimal("0.05")),
        (10.0, Decimal("0.10")),
        (50.0, Decimal("0.50")),
        (100.0, Decimal("1")),
        (500.0, Decimal("5")),
        (1000.0, Decimal("10")),
        (None, Decimal("0.05")),
        (0.0, Decimal("0.05")),
        ("", Decimal("0.05")),
        ("bad", Decimal("0.05")),
    ],
)
def test_upstox_tick_to_rupees_conversion(raw_paise: Any, expected: Decimal) -> None:
    res = upstox_tick_to_rupees(raw_paise)
    assert res == expected
    assert "E" not in str(res)


def test_upstox_manager_maps_real_stored_rows_to_rupees(tmp_path: Path) -> None:
    rows = [
        _UPSTOX_INFY_ROW,
        _UPSTOX_HDFCBANK_ROW,
        _UPSTOX_RELIANCE_ROW,
        _UPSTOX_TCS_ROW,
        _UPSTOX_ICICIBANK_ROW,
        _UPSTOX_MCX_GOLD_ROW,
    ]
    ctx = build_context(Mode.RESEARCH)
    mgr = UpstoxInstrumentManager(ctx, cache_dir=tmp_path)
    insts = mgr.parse_and_index(json.dumps(rows))
    by_id = {str(i.id): i for i in insts}
    assert by_id["NSE:EQ:INFY"].tick_size == Decimal("0.10")
    assert by_id["NSE:EQ:HDFCBANK"].tick_size == Decimal("0.05")
    assert by_id["NSE:EQ:RELIANCE"].tick_size == Decimal("0.10")
    assert by_id["NSE:EQ:TCS"].tick_size == Decimal("0.10")
    assert by_id["NSE:EQ:ICICIBANK"].tick_size == Decimal("0.10")
    assert by_id["MCX:FUT:GOLD:2026-12-04"].tick_size == Decimal("1")


# ---------------------------------------------------------------------------
# 2. InstrumentStore schema versioning (v1 -> v2, never double-converted)
# ---------------------------------------------------------------------------


def _write_v1_master(data_dir: Path, dt: date, rows: list[dict[str, Any]]) -> None:
    pdir = data_dir / "instruments" / "source=upstox" / f"date={dt.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    gz = gzip.compress(json.dumps(rows).encode("utf-8"))
    (pdir / "master.json.gz").write_bytes(gz)
    sha = hashlib.sha256(gz).hexdigest()
    (pdir / "checksum.sha256").write_text(f"{sha}  master.json.gz\n", encoding="utf-8")


def test_instrument_store_converts_v1_upstox_master_on_load(tmp_path: Path) -> None:
    dt = date(2026, 11, 4)
    _write_v1_master(
        tmp_path,
        dt,
        [_UPSTOX_INFY_ROW, _UPSTOX_HDFCBANK_ROW, _UPSTOX_MCX_GOLD_ROW],
    )
    store = InstrumentStore(tmp_path)
    loaded = store.load_master("upstox", dt)
    by_id = {str(i.id): i for i in loaded}
    assert by_id["NSE:EQ:INFY"].tick_size == Decimal("0.10")
    assert by_id["NSE:EQ:HDFCBANK"].tick_size == Decimal("0.05")
    assert by_id["MCX:FUT:GOLD:2026-12-04"].tick_size == Decimal("1")


def test_instrument_store_v1_never_converted_twice(tmp_path: Path) -> None:
    dt = date(2026, 11, 4)
    _write_v1_master(tmp_path, dt, [_UPSTOX_INFY_ROW])
    store = InstrumentStore(tmp_path)
    first = store.load_master("upstox", dt)
    second = store.load_master("upstox", dt)
    fresh = InstrumentStore(tmp_path).load_master("upstox", dt)
    assert first[0].tick_size == Decimal("0.10")
    assert second[0].tick_size == Decimal("0.10")
    assert fresh[0].tick_size == Decimal("0.10")


def test_instrument_store_v2_saved_master_never_converted_twice(tmp_path: Path) -> None:
    dt = date(2026, 12, 9)
    store = InstrumentStore(tmp_path)
    store.save_master(
        "upstox",
        dt,
        json.dumps([_UPSTOX_INFY_ROW, _UPSTOX_MCX_GOLD_ROW]).encode("utf-8"),
    )
    meta_file = tmp_path / "instruments" / "source=upstox" / f"date={dt.isoformat()}" / "meta.json"
    assert meta_file.is_file()
    assert json.loads(meta_file.read_text(encoding="utf-8"))["schema_version"] == 2

    # Fresh store instance reads v2 without dividing again
    loaded = InstrumentStore(tmp_path).load_master("upstox", dt)
    by_id = {str(i.id): i for i in loaded}
    assert by_id["NSE:EQ:INFY"].tick_size == Decimal("0.10")
    assert by_id["MCX:FUT:GOLD:2026-12-04"].tick_size == Decimal("1")


def test_instrument_store_non_upstox_source_not_divided(tmp_path: Path) -> None:
    dt = date(2026, 12, 9)
    store = InstrumentStore(tmp_path)
    store.save_master(
        "zerodha",
        dt,
        json.dumps(
            [
                {
                    "exchange": "NSE",
                    "segment": "EQ",
                    "tradingsymbol": "INFY",
                    "lot_size": 1,
                    "tick_size": "0.05",
                }
            ]
        ).encode("utf-8"),
    )
    loaded = InstrumentStore(tmp_path).load_master("zerodha", dt)
    assert loaded[0].tick_size == Decimal("0.05")


def test_instrument_store_load_master_apply_map_false_skips_validation(tmp_project: Path) -> None:
    map_file = tmp_project / "config" / "instruments" / "zerodha_map.toml"
    map_file.parent.mkdir(parents=True, exist_ok=True)
    map_file.write_text(
        '["NSE:EQ:INFY"]\nexchange = "NSE"\ntradingsymbol = "INFY"\n'
        'lot_size = 5\ntick_size = "0.05"\n',
        encoding="utf-8",
    )
    dt = date(2026, 11, 4)
    store = InstrumentStore(tmp_project / "data")
    store.save_master("upstox", dt, json.dumps([_UPSTOX_INFY_ROW]).encode("utf-8"))

    with pytest.raises(DataError, match="lot_size mismatch"):
        store.load_master("upstox", dt, apply_map=True)

    loaded = store.load_master("upstox", dt, apply_map=False)
    assert loaded[0].tick_size == Decimal("0.10")
    assert "zerodha" not in loaded[0].broker_keys


# ---------------------------------------------------------------------------
# 3. Simulator and Translator tick-grid tests with converted instruments
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "valid_price", "invalid_price"),
    [
        (_UPSTOX_INFY_ROW, Decimal("1500.10"), Decimal("1500.15")),
        (_UPSTOX_HDFCBANK_ROW, Decimal("1600.05"), Decimal("1600.03")),
        (_UPSTOX_MCX_GOLD_ROW, Decimal("78001.00"), Decimal("78000.50")),
    ],
)
def test_sim_venue_tick_grid_with_converted_upstox_rows(
    tmp_path: Path, row: dict[str, Any], valid_price: Decimal, invalid_price: Decimal
) -> None:
    store = InstrumentStore(tmp_path)
    dt = date(2026, 11, 4)
    store.save_master("upstox", dt, json.dumps([row]).encode("utf-8"))
    inst = store.load_master("upstox", dt)[0]

    sim = SimVenue(
        PluginManifest(
            name="sim",
            kind="venue",
            version="0.1.0",
            api_version="1.0",
            capabilities={"sim": True},
            entry="plugins.venues.sim.venue:SimVenue",
        )
    )
    sim.configure([inst])

    async def _run() -> tuple[bool, bool, str]:
        ok_ack = await sim.place(
            OrderSpec(
                instrument=inst.id,
                side=Side.BUY,
                qty=inst.lot_size,
                type=OrderType.LIMIT,
                price=valid_price,
                product=Product.MIS,
                validity=Validity.DAY,
            ),
            "ref_ok",
        )
        bad_ack = await sim.place(
            OrderSpec(
                instrument=inst.id,
                side=Side.BUY,
                qty=inst.lot_size,
                type=OrderType.LIMIT,
                price=invalid_price,
                product=Product.MIS,
                validity=Validity.DAY,
            ),
            "ref_bad",
        )
        return ok_ack.accepted, bad_ack.accepted, bad_ack.reason

    ok_acc, bad_acc, bad_reason = asyncio.run(_run())
    assert ok_acc is True
    assert bad_acc is False
    assert "tick grid" in bad_reason


@pytest.mark.parametrize(
    ("row", "valid_price", "invalid_price", "z_sym"),
    [
        (_UPSTOX_INFY_ROW, Decimal("1500.10"), Decimal("1500.15"), None),
        (_UPSTOX_HDFCBANK_ROW, Decimal("1600.05"), Decimal("1600.03"), None),
        (_UPSTOX_MCX_GOLD_ROW, Decimal("78001.00"), Decimal("78000.50"), "GOLD26DECFUT"),
    ],
)
def test_zerodha_translator_tick_grid_with_converted_upstox_rows(
    tmp_path: Path,
    row: dict[str, Any],
    valid_price: Decimal,
    invalid_price: Decimal,
    z_sym: str | None,
) -> None:
    store = InstrumentStore(tmp_path / "data")
    dt = date(2026, 11, 4)
    store.save_master("upstox", dt, json.dumps([row]).encode("utf-8"))
    inst = store.load_master("upstox", dt)[0]
    if z_sym:
        inst = Instrument(
            exchange=inst.exchange,
            segment=inst.segment,
            symbol=inst.symbol,
            underlying=inst.underlying,
            expiry=inst.expiry,
            lot_size=inst.lot_size,
            tick_size=inst.tick_size,
            broker_keys={"zerodha": z_sym},
        )

    ctx = build_context(Mode.RESEARCH, run_id="m6_6b", params=ParamRegistry(tmp_path / "params.db"))
    tr = ZerodhaTranslator(
        PluginManifest(
            name="zerodha",
            kind="translator",
            version="0.1.0",
            api_version="1.0",
            capabilities={"translate": True},
            entry="plugins.translators.zerodha.plugin:ZerodhaTranslator",
        ),
        ctx=ctx,
    )

    ok_res = tr.build(
        OrderSpec(
            instrument=inst.id,
            side=Side.BUY,
            qty=inst.lot_size,
            type=OrderType.LIMIT,
            price=valid_price,
            product=Product.MIS,
            validity=Validity.DAY,
        ),
        "ref_ok",
        inst,
    )
    assert Decimal(ok_res.form["price"]) == valid_price

    with pytest.raises(TranslationError, match="not on tick grid"):
        tr.build(
            OrderSpec(
                instrument=inst.id,
                side=Side.BUY,
                qty=inst.lot_size,
                type=OrderType.LIMIT,
                price=invalid_price,
                product=Product.MIS,
                validity=Validity.DAY,
            ),
            "ref_bad",
            inst,
        )


# ---------------------------------------------------------------------------
# 4. --fetch and --check tests (collect all mismatches, never abort/overwrite)
# ---------------------------------------------------------------------------


def test_build_proposal_collects_all_conflicts_and_proposes_non_conflicting() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    stored = {
        "NSE:EQ:INFY": Instrument(
            id=InstrumentId("NSE:EQ:INFY"),
            exchange="NSE",
            segment="EQ",
            symbol="INFY",
            lot_size=1,
            tick_size=Decimal("0.10"),  # tick mismatch vs 0.05
        ),
        "NSE:EQ:HDFCBANK": Instrument(
            id=InstrumentId("NSE:EQ:HDFCBANK"),
            exchange="NSE",
            segment="EQ",
            symbol="HDFCBANK",
            lot_size=1,
            tick_size=Decimal("0.05"),
        ),
        "NFO:FUT:NIFTY:2026-12-31": Instrument(
            id=InstrumentId("NFO:FUT:NIFTY:2026-12-31"),
            exchange="NFO",
            segment="FUT",
            symbol="NIFTY",
            lot_size=75,
            tick_size=Decimal("0.10"),  # tick mismatch vs 0.05
        ),
        "NFO:FUT:FINNIFTY:2026-12-31": Instrument(
            id=InstrumentId("NFO:FUT:FINNIFTY:2026-12-31"),
            exchange="NFO",
            segment="FUT",
            symbol="FINNIFTY",
            lot_size=40,  # lot mismatch vs 25
            tick_size=Decimal("0.05"),
        ),
        "MCX:FUT:GOLD:2026-12-04": Instrument(
            id=InstrumentId("MCX:FUT:GOLD:2026-12-04"),
            exchange="MCX",
            segment="FUT",
            symbol="GOLD",
            lot_size=1,
            tick_size=Decimal("1"),
        ),
    }
    res = build_zerodha_map_proposal(
        universe_symbols=[
            "NSE:EQ:INFY",
            "NSE:EQ:HDFCBANK",
            "NSE:EQ:NOPE",
            "NFO:FUT:NIFTY:2026-12-31",
            "NFO:FUT:FINNIFTY:2026-12-31",
            "NFO:FUT:BANKNIFTY:2026-12-31",
            "MCX:FUT:GOLD:2026-12-04",
            "MCX:FUT:SILVER:2026-12-04",
        ],
        existing_map={},
        dump_rows=rows,
        stored_instruments=stored,
    )
    assert res.verified_equities == ["NSE:EQ:HDFCBANK", "NSE:EQ:INFY"]
    assert res.unverified_equities == ["NSE:EQ:NOPE"]
    assert list(res.proposed.keys()) == ["MCX:FUT:GOLD:2026-12-04"]
    assert len(res.tick_differences) == 2
    assert any("NSE:EQ:INFY" in m and "0.10" in m and "0.05" in m for m in res.tick_differences)
    assert any("NFO:FUT:NIFTY:2026-12-31" in m for m in res.tick_differences)
    assert len(res.lot_differences) == 1
    assert "NFO:FUT:FINNIFTY:2026-12-31" in res.lot_differences[0]
    assert len(res.ambiguous) == 1
    assert res.missing == ["MCX:FUT:SILVER:2026-12-04"]


def test_render_proposed_includes_conflict_comments_and_extracts_tick_diffs(
    tmp_path: Path,
) -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    res = build_zerodha_map_proposal(
        universe_symbols=["MCX:FUT:GOLD:2026-12-04"],
        existing_map={},
        dump_rows=rows,
        stored_instruments={},
    )
    toml_text = render_proposed_zerodha_map(
        res.proposed,
        tick_differences=[
            "NSE:EQ:INFY (NSE:INFY, row 2): tick_size mismatch (stored=0.10, dump=0.05)"
        ],
        lot_differences=["NFO:FUT:FINNIFTY:2026-12-31: lot_size mismatch (stored=40, dump=25)"],
        ambiguous=["NFO:FUT:BANKNIFTY:2026-12-31: ambiguous match"],
        missing=["MCX:FUT:SILVER:2026-12-04"],
    )
    out = tmp_path / "zerodha_map.proposed.toml"
    out.write_text(toml_text, encoding="utf-8")
    assert "# TICK_DIFF: NSE:EQ:INFY" in toml_text
    assert "# LOT_DIFF: NFO:FUT:FINNIFTY:2026-12-31" in toml_text
    assert "# AMBIGUOUS: NFO:FUT:BANKNIFTY:2026-12-31" in toml_text
    assert "# MISSING: MCX:FUT:SILVER:2026-12-04" in toml_text
    assert extract_tick_differences_from_proposed(out) == [
        "NSE:EQ:INFY (NSE:INFY, row 2): tick_size mismatch (stored=0.10, dump=0.05)"
    ]


def _setup_cli_fetch_project(
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    symbols: list[str],
    master_rows: list[dict[str, Any]],
) -> tuple[Path, Path]:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    map_path = tmp_project / "config" / "instruments" / "zerodha_map.toml"
    map_path.parent.mkdir(parents=True, exist_ok=True)
    orig_map_text = (
        '["NSE:EQ:INFY"]\n'
        'exchange = "NSE"\n'
        'tradingsymbol = "INFY"\n'
        "lot_size = 1\n"
        'tick_size = "0.05"\n'
    )
    map_path.write_text(orig_map_text, encoding="utf-8")

    run_path = tmp_project / "config" / "runs" / "demo_fetch.toml"
    run_path.write_text(
        f"""allocated_capital = 100000

[run]
name = "demo_fetch"
mode = "paper"

[data_source]
plugin = "upstox"

[execution_venue]
plugin = "sim"

[fees]
schedule = "zerodha_nse"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "keychain"

[universe]
symbols = {json.dumps(symbols)}

[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
params = {{ timeframe = "1m", fast = 5, slow = 10, qty = 1 }}
""",
        encoding="utf-8",
    )

    store = InstrumentStore(tmp_project / "data")
    store.save_master("upstox", date(2026, 12, 8), json.dumps(master_rows).encode("utf-8"))

    class _FakeAuthFlow:
        def token_storage_mode(self) -> str:
            return "none"

    class _FakeSession:
        token = "tok_test"

    class _FakeTransport:
        def request(self, method: str, path: str, **_kw: Any) -> Any:
            assert method == "GET"
            assert path == "/instruments"
            return _DOC_CSV

    monkeypatch.setattr(
        "algodesk.cli.login_feed.build_zerodha_auth_flow",
        lambda _rt, _ctx: (_FakeAuthFlow(), lambda *_a, **_k: "rt"),
    )
    monkeypatch.setattr(
        "algodesk.cli.zerodha._obtain_probe_session",
        lambda *_a, **_k: _FakeSession(),
    )
    fake_probe_mod = types.ModuleType("_algodesk_zerodha_auth_pkg.probe")

    class _FakeProbeTransport:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def get(self, path: str) -> Any:
            return self._inner.request("GET", path)

    fake_probe_mod.ProbeTransport = _FakeProbeTransport  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_algodesk_zerodha_auth_pkg.probe", fake_probe_mod)
    monkeypatch.setattr(
        "algodesk.cli.login_feed.build_zerodha_probe_client",
        lambda *_a, **_k: (_FakeTransport(), None),
    )
    return map_path, tmp_project / "config" / "instruments" / "zerodha_map.proposed.toml"


def test_cli_fetch_tick_only_diff_exits_zero_writes_proposal_and_check_reports(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    map_path, proposed_path = _setup_cli_fetch_project(
        tmp_project,
        monkeypatch,
        symbols=["NSE:EQ:INFY", "NSE:EQ:HDFCBANK", "MCX:FUT:GOLD:2026-12-04"],
        master_rows=[_UPSTOX_INFY_ROW, _UPSTOX_HDFCBANK_ROW, _UPSTOX_MCX_GOLD_ROW],
    )
    orig_map = map_path.read_text(encoding="utf-8")

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "instruments",
            "zerodha-map",
            "--fetch",
            "--run",
            "demo_fetch",
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert "2 equities verified, 1 proposed, 1 tick differences, 0 lot differences" in res.stdout
    assert "TICK DIFF: NSE:EQ:INFY" in res.stdout
    assert "WARNING: 1 tick-size difference(s) found; exiting 0" in res.stdout
    assert map_path.read_text(encoding="utf-8") == orig_map
    assert proposed_path.is_file()
    p_map = load_zerodha_map(proposed_path)
    assert "MCX:FUT:GOLD:2026-12-04" in p_map

    res_check = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "instruments",
            "zerodha-map",
            "--check",
            "--run",
            "demo_fetch",
        ],
    )
    assert res_check.exit_code == 0, res_check.stdout
    assert "Tick-size policy:" in res_check.stdout
    assert "Known tick differences from last fetch (1):" in res_check.stdout
    assert "NSE:EQ:INFY" in res_check.stdout


def test_cli_fetch_mixed_conflicts_never_aborts_and_never_writes_lot_mismatch(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finnifty_row = {
        "instrument_key": "NFO_FUT|99999",
        "trading_symbol": "FINNIFTY FUT 31 DEC 26",
        "underlying_symbol": "FINNIFTY",
        "exchange": "NFO",
        "segment": "NFO_FO",
        "instrument_type": "FUT",
        "expiry": "2026-12-31",
        "tick_size": 5.0,
        "lot_size": 40,  # dump has 25 -> lot mismatch
    }
    map_path, proposed_path = _setup_cli_fetch_project(
        tmp_project,
        monkeypatch,
        symbols=[
            "NSE:EQ:INFY",
            "MCX:FUT:GOLD:2026-12-04",
            "NFO:FUT:FINNIFTY:2026-12-31",
            "NFO:FUT:BANKNIFTY:2026-12-31",
            "MCX:FUT:SILVER:2026-12-04",
        ],
        master_rows=[_UPSTOX_INFY_ROW, _UPSTOX_MCX_GOLD_ROW, finnifty_row],
    )
    orig_map = map_path.read_text(encoding="utf-8")

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "instruments",
            "zerodha-map",
            "--fetch",
            "--run",
            "demo_fetch",
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert (
        "1 equities verified, 1 proposed, 1 tick differences, 1 lot differences, "
        "1 ambiguous, 1 missing" in res.stdout
    )
    assert "LOT DIFF (hard review): NFO:FUT:FINNIFTY:2026-12-31" in res.stdout
    assert map_path.read_text(encoding="utf-8") == orig_map
    p_map = load_zerodha_map(proposed_path)
    assert "MCX:FUT:GOLD:2026-12-04" in p_map
    assert "NFO:FUT:FINNIFTY:2026-12-31" not in p_map


def test_cli_fetch_and_check_json_outputs(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_cli_fetch_project(
        tmp_project,
        monkeypatch,
        symbols=["NSE:EQ:INFY", "MCX:FUT:GOLD:2026-12-04"],
        master_rows=[_UPSTOX_INFY_ROW, _UPSTOX_MCX_GOLD_ROW],
    )
    cli = CliRunner()
    res_fetch = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "instruments",
            "zerodha-map",
            "--fetch",
            "--run",
            "demo_fetch",
            "--json",
        ],
    )
    assert res_fetch.exit_code == 0, res_fetch.stdout
    payload = json.loads(res_fetch.stdout)
    assert payload["proposed"] == ["MCX:FUT:GOLD:2026-12-04"]
    assert len(payload["tick_differences"]) == 1
    assert payload["lot_differences"] == []

    res_check = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "instruments",
            "zerodha-map",
            "--check",
            "--run",
            "demo_fetch",
            "--json",
        ],
    )
    assert res_check.exit_code == 0, res_check.stdout
    chk = json.loads(res_check.stdout)
    assert "Upstox master stored in rupees" in chk["tick_size_policy"]
    assert len(chk["tick_differences"]) == 1


def test_cli_check_without_proposed_file(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    (tmp_project / "config" / "instruments" / "zerodha_map.proposed.toml").unlink(missing_ok=True)
    (tmp_project / "config" / "runs").mkdir(parents=True, exist_ok=True)
    (tmp_project / "config" / "runs" / "r1.toml").write_text(
        'allocated_capital = 100000\n[run]\nname = "r1"\nmode = "paper"\n'
        '[data_source]\nplugin = "upstox"\n[execution_venue]\nplugin = "sim"\n'
        '[fees]\nschedule = "zerodha_nse"\n[[calendars]]\nplugin = "exchange"\nexchange = "nse"\n'
        '[secrets]\nplugin = "keychain"\n[universe]\nsymbols = ["NSE:EQ:INFY"]\n'
        '[[strategies]]\nplugin = "sma_cross"\nrisk_profile = "conservative"\nparams = {}\n',
        encoding="utf-8",
    )
    cli = CliRunner()
    res = cli.invoke(app, ["--root", str(tmp_project), "instruments", "zerodha-map", "--check"])
    assert res.exit_code == 0, res.stdout
    assert "Tick-size policy:" in res.stdout
    assert "Known tick differences from last fetch: none" in res.stdout


def test_upstox_manager_maps_csv_paise_to_rupees(tmp_path: Path) -> None:
    csv_text = (
        "instrument_key,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
        "tick_size,lot_size,instrument_type,segment,exchange\n"
        "NSE_EQ|INE009A01021,1594,INFY,INFOSYS,1500.0,,,10.0,1,EQ,NSE_EQ,NSE\n"
        "NSE_EQ|INE040A01034,1333,HDFCBANK,HDFCBANK,1600.0,,,5.0,1,EQ,NSE_EQ,NSE\n"
    )
    ctx = build_context(Mode.RESEARCH)
    mgr = UpstoxInstrumentManager(ctx, cache_dir=tmp_path)
    insts = mgr.parse_and_index(csv_text)
    by_id = {str(i.id): i for i in insts}
    assert by_id["NSE:EQ:INFY"].tick_size == Decimal("0.10")
    assert by_id["NSE:EQ:HDFCBANK"].tick_size == Decimal("0.05")
