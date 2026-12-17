"""Summary: Tests for M8-2 CP3 — corporate-action hold-block on held instruments and ack CLI."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from algodesk.api import ActionRecord, InstrumentId, Tick
from algodesk.cli.app import app
from algodesk.config.models import CampaignConfig
from algodesk.data.actions_store import ActionsStore
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.journal.kinds import is_registered_kind
from algodesk.journal.store import JournalReader
from algodesk.ops.runtime import open_runtime
from algodesk.results.campaign_state import CampaignStateStore, check_held_corp_actions
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy

IST = ZoneInfo("Asia/Kolkata")


def _seed_cache(proj: Path) -> None:
    real_cache = (
        Path(__file__).resolve().parent.parent.parent.parent / ".local" / "cache" / "instruments"
    )
    today = datetime.now(IST).date()
    target = proj / ".local" / "cache" / "instruments"
    target.mkdir(parents=True, exist_ok=True)
    if real_cache.is_dir():
        for f in real_cache.glob("upstox_master_*.json.gz"):
            shutil.copyfile(f, target / f"upstox_master_{today.isoformat()}.json.gz")
            break


class _StreamFromList:
    def __init__(self, items: list[Any]) -> None:
        self._items = items
        self._idx = 0

    def __aiter__(self) -> _StreamFromList:
        return self

    async def __anext__(self) -> Any:
        if self._idx < len(self._items):
            item = self._items[self._idx]
            self._idx += 1
            return item
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._idx = len(self._items)


@pytest.mark.parametrize(
    "kind",
    ["state.snapshot", "state.restore", "state.mismatch", "corp_action.hold_block"],
)
def test_m8_2_journal_kinds_registered(kind: str) -> None:
    """All four M8-2 journal event kinds are registered."""
    assert is_registered_kind(kind) is True


@pytest.mark.parametrize(
    ("status", "ex_date", "should_hit"),
    [
        ("confirmed", date(2026, 12, 16), True),
        ("confirmed (implied)", date(2026, 12, 16), True),
        ("unverified", date(2026, 12, 16), True),
        ("conflict", date(2026, 12, 16), True),
        ("manual_required", date(2026, 12, 16), True),
        ("manual-required", date(2026, 12, 16), True),
        ("ignored", date(2026, 12, 16), False),
        ("confirmed", date(2026, 12, 17), False),
    ],
)
def test_check_held_corp_actions_by_status_and_date(
    tmp_project: Path, status: str, ex_date: date, should_hit: bool
) -> None:
    """check_held_corp_actions hits confirmed/unverified/conflict/manual_required on ex_date."""

    store = ActionsStore(tmp_project / "data")
    store.write(
        "NSE",
        "RELIANCE",
        [
            ActionRecord(
                ex_date=ex_date,
                type="split",
                ratio=2.0,
                ratio_old=1.0,
                ratio_new=2.0,
                amount=None,
                record_date=None,
                text="1:2 split",
                source="nse",
                source_ref="ref1",
                fetched_at="2026-12-15T10:00:00Z",
                symbol="RELIANCE",
                exchange="NSE",
                status=status,
                id="act_1",
                reason="test",
            )
        ],
        source="nse",
    )

    class _Pos:
        def __init__(self, inst: str, qty: int) -> None:
            self.instrument = InstrumentId(inst)
            self.qty = qty

    class _FakeLedger:
        positions = {("NSE:EQ:RELIANCE", "CNC"): _Pos("NSE:EQ:RELIANCE", 10)}

    hits = check_held_corp_actions(tmp_project / "data", _FakeLedger(), date(2026, 12, 16))
    assert (len(hits) > 0) is should_hit
    if should_hit:
        assert hits[0]["instrument"] == "NSE:EQ:RELIANCE"
        assert hits[0]["status"] == status


def test_session_runner_corp_action_hold_blocks_and_flags_day(tmp_project: Path) -> None:
    """SessionRunner blocks entries, journals corp_action.hold_block, and flags metrics on hit."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)  # 09:30 IST on 2026-12-16

    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst_str = str(runner.run_config.universe.symbols[0])
        sym = inst_str.split(":")[-1]
        exch = inst_str.split(":")[0]

        # Seed previous day snapshot holding inst_str
        cstore = CampaignStateStore(tmp_project, "ca_camp")
        cstore.write_snapshot(
            ist_date="2026-12-15",
            run_id="r_prev",
            previous_snapshot_hash=None,
            plan_hash=None,
            code_version="0.1.0",
            session_result_hash="rh_prev",
            ledger_state={
                "starting_cash": "100000.00",
                "cash": "90000.00",
                "total_realized": "0.00",
                "total_charges": "0.00",
                "positions": [
                    {
                        "instrument": inst_str,
                        "product": "CNC",
                        "qty": 5,
                        "avg_price": "2000.00",
                        "realized": "0.00",
                        "unrealized": "0.00",
                    }
                ],
            },
            strategy_state={},
            control_state={"risk_state": {"version": 1, "blocks": []}, "risk_monitor": {}},
        )

        # Seed corporate action on 2026-12-16
        ActionsStore(tmp_project / "data").write(
            exch,
            sym,
            [
                ActionRecord(
                    ex_date=date(2026, 12, 16),
                    type="bonus",
                    ratio=1.0,
                    ratio_old=1.0,
                    ratio_new=2.0,
                    amount=None,
                    record_date=None,
                    text="1:1 bonus",
                    source="nse",
                    source_ref="b1",
                    fetched_at="2026-12-15T10:00:00Z",
                    symbol=sym,
                    exchange=exch,
                    status="confirmed",
                    id="act_bonus_1",
                    reason="confirmed bonus",
                )
            ],
            source="nse",
        )

        runner.run_config = runner.run_config.model_copy(
            update={"campaign": CampaignConfig(name="ca_camp")}
        )
        ticks = [
            Tick(
                instrument=InstrumentId(inst_str),
                exch_ts=t0 + timedelta(seconds=i * 10),
                recv_ts=t0 + timedelta(seconds=i * 10),
                ltp=2000.0 + i,
                ltq=10,
                volume=1000 + i * 10,
            )
            for i in range(3)
        ]
        runner._build_event_stream = lambda c, clk: _StreamFromList(ticks)  # type: ignore[method-assign]
        res_path = asyncio.run(runner.run())

    metrics = json.loads((res_path / "metrics.json").read_text(encoding="utf-8"))
    assert metrics.get("corp_action_hold_flagged") is True
    assert len(metrics.get("corp_action_holds", [])) == 1

    events = [
        json.loads(line)
        for line in (res_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(e.get("kind") == "corp_action.hold_block" for e in events)


def test_session_runner_no_corp_action_hit_no_block(tmp_project: Path) -> None:
    """When held instruments have no matching ex_date action, no hold-block is created."""
    _seed_cache(tmp_project)
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
    with open_runtime(tmp_project, run="demo_paper_fast") as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, dry_run=False)
        inst_str = str(runner.run_config.universe.symbols[0])
        ticks = [
            Tick(
                instrument=InstrumentId(inst_str),
                exch_ts=t0,
                recv_ts=t0,
                ltp=2000.0,
                ltq=10,
                volume=1000,
            )
        ]
        runner._build_event_stream = lambda c, clk: _StreamFromList(ticks)  # type: ignore[method-assign]
        res_path = asyncio.run(runner.run())

    metrics = json.loads((res_path / "metrics.json").read_text(encoding="utf-8"))
    assert "corp_action_hold_flagged" not in metrics


def test_campaign_ack_action_cli_clears_and_journals(tmp_project: Path) -> None:
    """campaign ack-action clears corp_action.hold_block and journals the acknowledgement."""
    rs = RiskState(state_file=tmp_project / "data" / "state" / "risk_state.json")
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.INSTRUMENT, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.MANUAL
        ),
        rule="corp_action.hold_block",
        reason="split on ex-date",
        target="NSE:EQ:RELIANCE",
    )
    assert len(rs.active_blocks()) == 1

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "campaign",
            "ack-action",
            "NSE:EQ:RELIANCE",
            "--reason",
            "verified 1:2 split",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "Cleared 1" in res.output

    rs2 = RiskState(state_file=tmp_project / "data" / "state" / "risk_state.json")
    assert rs2.active_blocks() == []

    # Verify journaled
    j_evs = JournalReader(tmp_project / "data" / "state" / "journal.db").events()
    assert any(
        e["kind"] in ("risk.cleared", "risk.state")
        and "verified 1:2 split" in str(e["payload_json"])
        for e in j_evs
    )

    # Empty reason fails
    res_bad = cli.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "ack-action", "NSE:EQ:RELIANCE", "--reason", "  "],
    )
    assert res_bad.exit_code != 0


@pytest.mark.parametrize("act_type", ["split", "bonus", "dividend", "rights"])
def test_check_held_corp_actions_all_action_types(tmp_project: Path, act_type: str) -> None:
    """All corporate action types (split, bonus, dividend, rights) trigger hold-block."""
    ActionsStore(tmp_project / "data").write(
        "NSE",
        "INFY",
        [
            ActionRecord(
                ex_date=date(2026, 12, 16),
                type=act_type,
                ratio=None,
                ratio_old=None,
                ratio_new=None,
                amount=Decimal("10.00") if act_type == "dividend" else None,
                record_date=None,
                text=f"{act_type} event",
                source="nse",
                source_ref="r1",
                fetched_at="2026-12-15T10:00:00Z",
                symbol="INFY",
                exchange="NSE",
                status="confirmed",
                id=f"act_{act_type}",
                reason="test",
            )
        ],
        source="nse",
    )

    class _Pos:
        def __init__(self, inst: str, qty: int) -> None:
            self.instrument = InstrumentId(inst)
            self.qty = qty

    class _FakeLedger:
        positions = {("NSE:EQ:INFY", "CNC"): _Pos("NSE:EQ:INFY", 5)}

    hits = check_held_corp_actions(tmp_project / "data", _FakeLedger(), date(2026, 12, 16))
    assert len(hits) == 1
    assert hits[0]["type"] == act_type


def test_check_held_corp_actions_ignores_zero_qty_positions(tmp_project: Path) -> None:
    """Closed positions (qty == 0) are not held and do not trigger a hold-block."""
    ActionsStore(tmp_project / "data").write(
        "NSE",
        "TCS",
        [
            ActionRecord(
                ex_date=date(2026, 12, 16),
                type="split",
                ratio=2.0,
                ratio_old=1.0,
                ratio_new=2.0,
                amount=None,
                record_date=None,
                text="split",
                source="nse",
                source_ref="r1",
                fetched_at="2026-12-15T10:00:00Z",
                symbol="TCS",
                exchange="NSE",
                status="confirmed",
                id="act_tcs",
                reason="test",
            )
        ],
        source="nse",
    )

    class _Pos:
        def __init__(self, inst: str, qty: int) -> None:
            self.instrument = InstrumentId(inst)
            self.qty = qty

    class _FakeLedger:
        positions = {("NSE:EQ:TCS", "CNC"): _Pos("NSE:EQ:TCS", 0)}

    hits = check_held_corp_actions(tmp_project / "data", _FakeLedger(), date(2026, 12, 16))
    assert hits == []


def test_campaign_ack_action_cli_json_no_block(tmp_project: Path) -> None:
    """campaign ack-action --json reports cleared=0 when no block exists."""
    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "--json",
            "campaign",
            "ack-action",
            "NSE:EQ:INFY",
            "--reason",
            "checked",
        ],
    )
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["instrument"] == "NSE:EQ:INFY"
    assert data["cleared"] == 0
