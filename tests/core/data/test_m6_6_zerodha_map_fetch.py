"""Tests for Zerodha instrument dump parsing and zerodha-map --fetch/--check (M6-6, CP3)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.api import Instrument, InstrumentId
from algodesk.api.errors import DataError
from algodesk.cli.app import app
from algodesk.data.instruments_store import InstrumentStore
from algodesk.data.zerodha_map import (
    ZerodhaInstrumentEntry,
    build_zerodha_map_proposal,
    load_zerodha_map,
    match_canonical_in_dump,
    parse_zerodha_instruments_csv,
    render_proposed_zerodha_map,
)

_DOC_CSV = """\
instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange
408065,1594,INFY,INFOSYS,0,,,0.05,1,EQ,NSE,NSE
5720322,22345,NIFTY26DECFUT,,24500.0,2026-12-31,,0.05,75,FUT,NFO-FUT,NFO
645639,33456,GOLD26DECFUT,,78000.0,2026-12-04,,1.00,1,FUT,MCX,MCX
645640,33457,GOLDM26DECFUT,,78000.0,2026-12-04,,1.00,1,FUT,MCX,MCX
777001,44001,BANKNIFTY26DECFUT,BANKNIFTY,52000.0,2026-12-31,,0.05,15,FUT,NFO-FUT,NFO
777002,44002,BANKNIFTY26DEC2FUT,BANKNIFTY,52000.0,2026-12-31,,0.05,15,FUT,NFO-FUT,NFO
"""


def test_parse_csv_documented_format() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    assert len(rows) == 6
    assert rows[0].tradingsymbol == "INFY"
    assert rows[0].exchange == "NSE"
    assert rows[0].tick_size == Decimal("0.05")
    assert rows[0].lot_size == 1
    assert rows[2].tradingsymbol == "GOLD26DECFUT"
    assert rows[2].expiry == "2026-12-04"


def test_parse_csv_missing_required_columns_raises_data_error() -> None:
    bad_csv = "instrument_token,tradingsymbol\n1,INFY\n"
    with pytest.raises(DataError, match="missing required columns"):
        parse_zerodha_instruments_csv(bad_csv)


def test_match_equity_found_and_verified() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    row, err = match_canonical_in_dump("NSE:EQ:INFY", rows)
    assert err is None
    assert row is not None
    assert row.tradingsymbol == "INFY"
    assert row.exchange == "NSE"


def test_match_future_by_underlying_and_expiry() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    row, err = match_canonical_in_dump("NFO:FUT:NIFTY:2026-12-31", rows)
    assert err is None
    assert row is not None
    assert row.tradingsymbol == "NIFTY26DECFUT"
    assert row.lot_size == 75


def test_match_mcx_contract_distinguishes_gold_from_goldm() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    row, err = match_canonical_in_dump("MCX:FUT:GOLD:2026-12-04", rows)
    assert err is None
    assert row is not None
    assert row.tradingsymbol == "GOLD26DECFUT"
    assert row.exchange == "MCX"


def test_ambiguous_match_refused_with_candidates_listed() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    row, err = match_canonical_in_dump("NFO:FUT:BANKNIFTY:2026-12-31", rows)
    assert row is None
    assert err is not None
    assert "ambiguous match (2 candidates)" in err
    assert "BANKNIFTY26DECFUT" in err
    assert "BANKNIFTY26DEC2FUT" in err


def test_lot_size_and_tick_size_mismatch_reported_not_written() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    stored = {
        "MCX:FUT:GOLD:2026-12-04": Instrument(
            id=InstrumentId("MCX:FUT:GOLD:2026-12-04"),
            exchange="MCX",
            segment="FUT",
            symbol="GOLD",
            lot_size=10,  # stored=10 vs dump=1
            tick_size=Decimal("1.00"),
        ),
        "NFO:FUT:NIFTY:2026-12-31": Instrument(
            id=InstrumentId("NFO:FUT:NIFTY:2026-12-31"),
            exchange="NFO",
            segment="FUT",
            symbol="NIFTY",
            lot_size=75,
            tick_size=Decimal("0.10"),  # stored=0.10 vs dump=0.05
        ),
    }
    res = build_zerodha_map_proposal(
        universe_symbols=["NSE:EQ:INFY", "MCX:FUT:GOLD:2026-12-04", "NFO:FUT:NIFTY:2026-12-31"],
        existing_map={},
        dump_rows=rows,
        stored_instruments=stored,
    )
    assert res.verified_equities == ["NSE:EQ:INFY"]
    assert res.proposed == {}
    assert len(res.mismatches) == 2
    assert any("lot_size mismatch" in m and "MCX:FUT:GOLD:2026-12-04" in m for m in res.mismatches)
    assert any(
        "tick_size mismatch" in m and "NFO:FUT:NIFTY:2026-12-31" in m for m in res.mismatches
    )


def test_render_proposed_toml_includes_dump_row_comment() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    res = build_zerodha_map_proposal(
        universe_symbols=["NSE:EQ:INFY", "MCX:FUT:GOLD:2026-12-04"],
        existing_map={},
        dump_rows=rows,
        stored_instruments={},
    )
    toml_text = render_proposed_zerodha_map(res.proposed)
    assert "# From dump row 4: exchange=MCX tradingsymbol=GOLD26DECFUT" in toml_text
    assert '["MCX:FUT:GOLD:2026-12-04"]' in toml_text
    assert "NSE:EQ:INFY" not in toml_text  # equities are only verified, not written


def test_cli_zerodha_map_fetch_and_check_never_overwrites_existing_map(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    map_path = tmp_project / "config" / "instruments" / "zerodha_map.toml"
    map_path.parent.mkdir(parents=True, exist_ok=True)
    orig_map_text = (
        '["NSE:EQ:TCS"]\n'
        'exchange = "NSE"\n'
        'tradingsymbol = "TCS"\n'
        "lot_size = 1\n"
        'tick_size = "0.05"\n'
    )
    map_path.write_text(orig_map_text, encoding="utf-8")

    # Configure a run with derived equity + MCX gold + ambiguous + missing
    run_path = tmp_project / "config" / "runs" / "demo_fetch.toml"
    run_path.write_text(
        """allocated_capital = 100000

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
symbols = ["NSE:EQ:INFY", "NSE:EQ:TCS", "MCX:FUT:GOLD:2026-12-04", "NFO:FUT:BANKNIFTY:2026-12-31"]

[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
params = { timeframe = "1m", fast = 5, slow = 10, qty = 1 }
""",
        encoding="utf-8",
    )

    store = InstrumentStore(tmp_project / "data")
    raw_master = json.dumps(
        [
            {
                "segment": "MCX_FO",
                "exchange": "MCX",
                "instrument_type": "FUT",
                "trading_symbol": "GOLD26DECFUT",
                "underlying_symbol": "GOLD",
                "expiry": "2026-12-04",
                "lot_size": 1,
                "tick_size": 100.0,
            }
        ]
    ).encode("utf-8")
    store.save_master("upstox", date(2026, 12, 8), raw_master)

    class _FakeAuthFlow:
        def token_storage_mode(self) -> str:
            return "none"

    class _FakeSession:
        token = "tok_test"

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/instruments":
            return httpx.Response(200, text=_DOC_CSV)
        return httpx.Response(404)

    class _FakeTransport:
        def request(self, method: str, path: str, **_kw: Any) -> Any:
            assert method == "GET"
            assert path == "/instruments"
            return _DOC_CSV

    monkeypatch.setattr(
        "algodesk.cli.instruments.build_zerodha_auth_flow"
        if False
        else "algodesk.cli.login_feed.build_zerodha_auth_flow",
        lambda _rt, _ctx: (_FakeAuthFlow(), lambda *_a, **_k: "rt"),
    )
    monkeypatch.setattr(
        "algodesk.cli.zerodha._obtain_probe_session",
        lambda *_a, **_k: _FakeSession(),
    )
    import sys
    import types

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
        ],
    )
    assert res_fetch.exit_code == 0, res_fetch.stdout
    assert (
        "1 equities verified, 1 proposed, 0 tick differences, 0 lot differences, "
        "1 ambiguous, 0 missing" in res_fetch.stdout
    )
    assert "AMBIGUOUS:" in res_fetch.stdout

    # Existing map untouched!
    assert map_path.read_text(encoding="utf-8") == orig_map_text

    # Proposed file written and parseable
    proposed_path = tmp_project / "config" / "instruments" / "zerodha_map.proposed.toml"
    assert proposed_path.is_file()
    p_map = load_zerodha_map(proposed_path)
    assert p_map["MCX:FUT:GOLD:2026-12-04"] == ZerodhaInstrumentEntry(
        canonical_id="MCX:FUT:GOLD:2026-12-04",
        exchange="MCX",
        tradingsymbol="GOLD26DECFUT",
        lot_size=1,
        tick_size=Decimal("1.00"),
    )

    # --check reports derived, mapped, proposed, and missing counts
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
    assert "1 equities derived, 1 need mapping, 1 mapped (proposed: 1)" in res_check.stdout


def test_unverified_equity_and_missing_future_reported() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    res = build_zerodha_map_proposal(
        universe_symbols=["NSE:EQ:NOPE", "MCX:FUT:COPPER:2026-12-04"],
        existing_map={},
        dump_rows=rows,
        stored_instruments={},
    )
    assert res.unverified_equities == ["NSE:EQ:NOPE"]
    assert res.missing == ["MCX:FUT:COPPER:2026-12-04"]
    assert res.proposed == {}


def test_existing_mapped_symbol_skipped_in_proposal() -> None:
    rows = parse_zerodha_instruments_csv(_DOC_CSV)
    existing = {
        "MCX:FUT:GOLD:2026-12-04": ZerodhaInstrumentEntry(
            canonical_id="MCX:FUT:GOLD:2026-12-04",
            exchange="MCX",
            tradingsymbol="GOLD26DECFUT",
            lot_size=1,
            tick_size=Decimal("1.00"),
        )
    }
    res = build_zerodha_map_proposal(
        universe_symbols=["MCX:FUT:GOLD:2026-12-04"],
        existing_map=existing,
        dump_rows=rows,
        stored_instruments={},
    )
    assert res.proposed == {}
    assert res.missing == []


def test_match_option_contract_in_dump() -> None:
    opt_csv = (
        _DOC_CSV
        + "5720578,22346,NIFTY26DEC24500CE,NIFTY,23.0,2026-12-31,24500,0.05,75,CE,NFO-OPT,NFO\n"
    )
    rows = parse_zerodha_instruments_csv(opt_csv)
    row, err = match_canonical_in_dump("NFO:OPT:NIFTY:2026-12-31:24500:CE", rows)
    assert err is None
    assert row is not None
    assert row.tradingsymbol == "NIFTY26DEC24500CE"
