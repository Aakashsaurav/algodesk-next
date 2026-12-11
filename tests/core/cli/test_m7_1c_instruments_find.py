"""Tests for `algodesk instruments find` CLI (M7-1c)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path

from typer.testing import CliRunner

from algodesk.api.market import parse_id
from algodesk.cli.app import app
from algodesk.data.instruments_store import InstrumentStore


def _seed_master(proj: Path, dt: date | None = None) -> None:
    snap_date = dt or date(2026, 12, 11)
    records = [
        {
            "exchange": "NSE",
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "tradingsymbol": "RELIANCE",
            "symbol": "RELIANCE",
            "underlying_symbol": "RELIANCE",
            "lot_size": 1,
            "tick_size": 5,
            "isin": "INE002A01018",
        },
        {
            "exchange": "NSE",
            "segment": "NSE_FO",
            "instrument_type": "FUT",
            "tradingsymbol": "NIFTY26DECFUT",
            "underlying_symbol": "NIFTY",
            "expiry": "2026-12-31",
            "lot_size": 75,
            "tick_size": 5,
        },
        {
            "exchange": "NSE",
            "segment": "NSE_FO",
            "instrument_type": "CE",
            "tradingsymbol": "NIFTY26DEC24000CE",
            "underlying_symbol": "NIFTY",
            "expiry": "2026-12-31",
            "strike_price": 24000,
            "lot_size": 75,
            "tick_size": 5,
        },
        {
            "exchange": "MCX",
            "segment": "MCX_FO",
            "instrument_type": "FUT",
            "tradingsymbol": "GOLD27FEBFUT",
            "underlying_symbol": "GOLD",
            "expiry": "2027-02-05",
            "lot_size": 1,
            "tick_size": 100,
        },
        {
            "exchange": "MCX",
            "segment": "MCX_FO",
            "instrument_type": "FUT",
            "tradingsymbol": "GOLDM27JANFUT",
            "underlying_symbol": "GOLDM",
            "expiry": "2027-01-05",
            "lot_size": 1,
            "tick_size": 100,
        },
        {
            "exchange": "MCX",
            "segment": "MCX_FO",
            "instrument_type": "FUT",
            "tradingsymbol": "GOLDBROKENFUT",
            "underlying_symbol": "GOLD",
            # Missing expiry -> cannot form canonical id
            "lot_size": 1,
            "tick_size": 100,
        },
    ]
    store = InstrumentStore(proj / "data")
    store.save_master("upstox", snap_date, json.dumps(records).encode("utf-8"))


def test_instruments_find_missing_master(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_missing")
    res = runner.invoke(app, ["--root", str(proj), "instruments", "find", "GOLD"])
    assert res.exit_code != 0
    assert "run `algodesk run <run> --prepare` to download it" in res.output


def test_instruments_find_equity_and_parse_id(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_eq")
    _seed_master(proj)
    res = runner.invoke(
        app, ["--root", str(proj), "instruments", "find", "reliance", "--kind", "eq", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["total_matches"] == 1
    assert data["matches"][0]["id"] == "NSE:EQ:RELIANCE"
    parsed = parse_id(data["matches"][0]["id"])
    assert parsed.exchange == "NSE"
    assert parsed.segment == "EQ"
    assert parsed.symbol == "RELIANCE"


def test_instruments_find_future_with_expiry(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_fut")
    _seed_master(proj)
    res = runner.invoke(
        app, ["--root", str(proj), "instruments", "find", "NIFTY", "--kind", "fut", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["total_matches"] == 1
    cid = data["matches"][0]["id"]
    assert cid == "NSE:FUT:NIFTY:2026-12-31"
    parsed = parse_id(cid)
    assert parsed.expiry == date(2026, 12, 31)


def test_instruments_find_option_with_strike_and_type(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_opt")
    _seed_master(proj)
    res = runner.invoke(
        app, ["--root", str(proj), "instruments", "find", "NIFTY", "--kind", "opt", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["total_matches"] == 1
    cid = data["matches"][0]["id"]
    assert cid == "NSE:OPT:NIFTY:2026-12-31:24000:CE"
    parsed = parse_id(cid)
    assert parsed.strike == 24000
    assert parsed.option_type == "CE"


def test_instruments_find_mcx_future_and_unusable(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_mcx")
    _seed_master(proj)
    res = runner.invoke(
        app,
        ["--root", str(proj), "instruments", "find", "GOLD", "--exchange", "MCX", "--kind", "fut"],
    )
    assert res.exit_code == 0, res.output
    assert "MCX:FUT:GOLD:2027-02-05" in res.output
    assert "MCX:FUT:GOLDM:2027-01-05" in res.output
    assert "not usable as ids:" in res.output
    assert "GOLDBROKENFUT" in res.output
    assert "missing expiry" in res.output


def test_instruments_find_no_match(runner: CliRunner, make_project: Callable[[str], Path]) -> None:
    proj = make_project("find_none")
    _seed_master(proj)
    res = runner.invoke(app, ["--root", str(proj), "instruments", "find", "DOESNOTEXIST"])
    assert res.exit_code == 0, res.output
    assert "No instruments matched 'DOESNOTEXIST'" in res.output


def test_instruments_find_truncation_message(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_trunc")
    records = [
        {
            "exchange": "NSE",
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "tradingsymbol": f"TESTSYM{i:02d}",
            "symbol": f"TESTSYM{i:02d}",
            "underlying_symbol": "TESTSYM",
            "lot_size": 1,
            "tick_size": 5,
        }
        for i in range(5)
    ]
    InstrumentStore(proj / "data").save_master(
        "upstox", date(2026, 12, 11), json.dumps(records).encode("utf-8")
    )
    res = runner.invoke(
        app, ["--root", str(proj), "instruments", "find", "TESTSYM", "--limit", "2"]
    )
    assert res.exit_code == 0, res.output
    assert "3 more not shown" in res.output


def test_instruments_find_json_schema_and_expiry_filters(
    runner: CliRunner, make_project: Callable[[str], Path]
) -> None:
    proj = make_project("find_json")
    _seed_master(proj)
    res = runner.invoke(
        app,
        [
            "--root",
            str(proj),
            "instruments",
            "find",
            "GOLD",
            "--underlying",
            "GOLD",
            "--expiry-from",
            "2027-02-01",
            "--expiry-to",
            "2027-02-28",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert set(data.keys()) >= {
        "source",
        "date",
        "query",
        "total_matches",
        "shown",
        "truncated",
        "matches",
        "not_usable_as_ids",
    }
    assert data["total_matches"] == 1
    m = data["matches"][0]
    assert set(m.keys()) >= {
        "id",
        "trading_symbol",
        "symbol",
        "underlying",
        "kind",
        "expiry",
        "lot_size",
        "tick_size",
        "exchange",
        "segment",
    }
    assert m["id"] == "MCX:FUT:GOLD:2027-02-05"
    assert m["tick_size"] == "1"
