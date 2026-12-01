"""Property-based / table-driven tests for M5-1 CP3 (step 16)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algodesk.api.market import InstrumentId, Level, Quote
from algodesk.api.trading import (
    CancelOrder,
    OrderSpec,
    OrderType,
    PlaceOrder,
    Position,
    Product,
    Side,
)
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import (
    ResetRule,
    RiskState,
    Scope,
    TripAction,
    TripPolicy,
    action_rank,
)
from algodesk.risk.view import RiskViewContext


class _FakeClock:
    def __init__(self, ts: datetime) -> None:
        self._ts = ts

    def now(self) -> datetime:
        return self._ts

    def advance(self, seconds: float) -> datetime:
        self._ts = self._ts + timedelta(seconds=seconds)
        return self._ts


def _view(clock: _FakeClock, positions: dict[Any, Position] | None = None) -> RiskViewContext:
    inst = InstrumentId("NSE:EQ:RELIANCE")
    now = clock.now()
    q = Quote(
        instrument=inst,
        exch_ts=now,
        recv_ts=now,
        bids=(Level(price=Decimal("2500"), qty=10, orders=1),),
        asks=(Level(price=Decimal("2501"), qty=10, orders=1),),
        ltp=Decimal("2500.5"),
        volume=1000,
    )
    return RiskViewContext(
        portfolio=None,
        positions=positions or {},
        open_orders=[],
        daily_pnl=Decimal("0"),
        latest_quotes={inst: q},
        params={"risk.conservative.stale_data_seconds": 5.0},
        clock=clock,
        instruments={},
        profile="conservative",
    )


# 1. Property: a block never lifts before its reset rule (32 cases)
_RESET_CASES: list[tuple[ResetRule, str, str, bool]] = [
    # next_session: same day stays, any later day lifts
    (ResetRule.NEXT_SESSION, "2026-11-26", "2026-11-26", True),
    (ResetRule.NEXT_SESSION, "2026-11-26", "2026-11-25", True),
    (ResetRule.NEXT_SESSION, "2026-11-26", "2026-11-27", False),
    (ResetRule.NEXT_SESSION, "2026-11-27", "2026-11-27", True),
    (ResetRule.NEXT_SESSION, "2026-11-27", "2026-11-30", False),
    (ResetRule.NEXT_SESSION, "2026-11-30", "2026-12-01", False),
    (ResetRule.NEXT_SESSION, "2026-12-31", "2026-12-31", True),
    (ResetRule.NEXT_SESSION, "2026-12-31", "2027-01-01", False),
    # next_week: same ISO week stays, next ISO week lifts (including Monday holidays)
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-23", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-24", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-25", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-26", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-27", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-28", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-29", True),
    (ResetRule.NEXT_WEEK, "2026-11-23", "2026-11-30", False),
    (ResetRule.NEXT_WEEK, "2026-11-27", "2026-11-28", True),
    (ResetRule.NEXT_WEEK, "2026-11-27", "2026-12-01", False),  # Mon 30 Nov holiday -> Tue 1 Dec
    (ResetRule.NEXT_WEEK, "2026-12-28", "2026-12-31", True),  # 2026-W53
    (ResetRule.NEXT_WEEK, "2026-12-28", "2027-01-01", True),  # still 2026-W53!
    (ResetRule.NEXT_WEEK, "2026-12-28", "2027-01-04", False),  # 2027-W01
    # manual: never lifts on session advance
    (ResetRule.MANUAL, "2026-11-26", "2026-11-26", True),
    (ResetRule.MANUAL, "2026-11-26", "2026-11-27", True),
    (ResetRule.MANUAL, "2026-11-26", "2026-11-30", True),
    (ResetRule.MANUAL, "2026-11-26", "2027-01-04", True),
    (ResetRule.MANUAL, "2026-11-26", "2030-01-01", True),
    # auto: never lifts on session advance alone (only on time expiry)
    (ResetRule.AUTO, "2026-11-26", "2026-11-26", True),
    (ResetRule.AUTO, "2026-11-26", "2026-11-27", True),
    (ResetRule.AUTO, "2026-11-26", "2026-11-30", True),
]


@pytest.mark.parametrize(("reset_rule", "start_date", "advance_date", "still_active"), _RESET_CASES)
def test_prop_block_never_lifts_before_reset_rule(
    tmp_path: Path,
    reset_rule: ResetRule,
    start_date: str,
    advance_date: str,
    still_active: bool,
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL,
            action=TripAction.BLOCK_ENTRIES,
            reset=reset_rule,
            clear_seconds=60.0 if reset_rule == ResetRule.AUTO else None,
        ),
        rule="prop_rule",
        reason="prop",
        session_date=start_date,
    )
    rs.advance_session(advance_date)
    assert (len(rs.active_blocks()) > 0) is still_active


@pytest.mark.parametrize("elapsed_s", [0.0, 1.0, 30.0, 59.9, 60.0, 61.0, 120.0])
def test_prop_auto_block_never_lifts_before_clear_seconds(tmp_path: Path, elapsed_s: float) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(
            scope=Scope.GLOBAL,
            action=TripAction.BLOCK_ENTRIES,
            reset=ResetRule.AUTO,
            clear_seconds=60.0,
        ),
        rule="order_rate",
        reason="rate",
    )
    clock.advance(elapsed_s)
    expected_active = elapsed_s < 60.0
    assert (len(rs.active_blocks()) > 0) is expected_active


# 2. Property: reducing order never blocked by block_entries and always blocked by kill (30 cases)
_ORDER_CASES: list[tuple[TripAction, int, Side, int, bool, bool]] = []
for _act in (TripAction.WARN, TripAction.BLOCK_ENTRIES, TripAction.KILL):
    for _pos_qty, _side, _ord_qty, _is_red in (
        (0, Side.BUY, 1, False),
        (5, Side.BUY, 1, False),
        (5, Side.SELL, 1, True),
        (5, Side.SELL, 5, True),
        (5, Side.SELL, 6, False),
        (-5, Side.SELL, 1, False),
        (-5, Side.BUY, 1, True),
        (-5, Side.BUY, 5, True),
        (-5, Side.BUY, 6, False),
    ):
        if _act == TripAction.WARN:
            _exp = True
        elif _act == TripAction.BLOCK_ENTRIES:
            _exp = _is_red
        else:  # KILL
            _exp = False
        _ORDER_CASES.append((_act, _pos_qty, _side, _ord_qty, _is_red, _exp))


@pytest.mark.parametrize(
    ("action", "pos_qty", "side", "ord_qty", "is_red", "expected_allow"),
    _ORDER_CASES,
)
def test_prop_reducing_vs_entry_under_actions(
    tmp_path: Path,
    action: TripAction,
    pos_qty: int,
    side: Side,
    ord_qty: int,
    is_red: bool,
    expected_allow: bool,
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(scope=Scope.GLOBAL, action=action, reset=ResetRule.MANUAL),
        rule="prop_action",
        reason="test",
    )
    engine = RiskEngine(killswitch=ks, risk_state=rs)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    positions = {}
    if pos_qty != 0:
        positions[(inst, Product.MIS)] = Position(
            instrument=inst, product=Product.MIS, qty=pos_qty, avg_price=Decimal("2500")
        )
    intent = PlaceOrder(
        intent_id="p-1",
        spec=OrderSpec(
            instrument=inst, side=side, qty=ord_qty, type=OrderType.MARKET, product=Product.MIS
        ),
    )
    dec = engine.evaluate(intent, _view(clock, positions=positions))
    assert dec.allow is expected_allow


@pytest.mark.parametrize("action", [TripAction.WARN, TripAction.BLOCK_ENTRIES, TripAction.KILL])
def test_prop_cancel_order_vs_actions(tmp_path: Path, action: TripAction) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(scope=Scope.GLOBAL, action=action, reset=ResetRule.MANUAL),
        rule="prop_cancel",
        reason="test",
    )
    engine = RiskEngine(killswitch=ks, risk_state=rs)
    dec = engine.evaluate(CancelOrder(intent_id="c-1", client_ref="ref-1"), _view(clock))
    expected = action != TripAction.KILL
    assert dec.allow is expected


# 3. Property: a restart never gives a less restrictive state (18 cases)
_RESTART_CASES: list[tuple[list[tuple[Scope, TripAction, str]], TripAction]] = [
    ([(Scope.GLOBAL, TripAction.WARN, "")], TripAction.WARN),
    ([(Scope.GLOBAL, TripAction.BLOCK_ENTRIES, "")], TripAction.BLOCK_ENTRIES),
    ([(Scope.GLOBAL, TripAction.KILL, "")], TripAction.KILL),
    (
        [(Scope.GLOBAL, TripAction.WARN, ""), (Scope.STRATEGY, TripAction.BLOCK_ENTRIES, "s1")],
        TripAction.BLOCK_ENTRIES,
    ),
    (
        [
            (Scope.GLOBAL, TripAction.BLOCK_ENTRIES, ""),
            (Scope.INSTRUMENT, TripAction.KILL, "NSE:EQ:RELIANCE"),
        ],
        TripAction.KILL,
    ),
    (
        [
            (Scope.STRATEGY, TripAction.WARN, "s1"),
            (Scope.INSTRUMENT, TripAction.BLOCK_ENTRIES, "NSE:EQ:RELIANCE"),
        ],
        TripAction.BLOCK_ENTRIES,
    ),
    (
        [
            (Scope.GLOBAL, TripAction.KILL, ""),
            (Scope.STRATEGY, TripAction.WARN, "s1"),
            (Scope.INSTRUMENT, TripAction.WARN, "NSE:EQ:RELIANCE"),
        ],
        TripAction.KILL,
    ),
    (
        [
            (Scope.GLOBAL, TripAction.BLOCK_ENTRIES, ""),
            (Scope.GLOBAL, TripAction.WARN, ""),
        ],
        TripAction.BLOCK_ENTRIES,
    ),
]


@pytest.mark.parametrize(("blocks_spec", "expected_min_action"), _RESTART_CASES)
def test_prop_restart_never_less_restrictive(
    tmp_path: Path,
    blocks_spec: list[tuple[Scope, TripAction, str]],
    expected_min_action: TripAction,
) -> None:
    sf = tmp_path / "risk_state.json"
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    rs1 = RiskState(state_file=sf, clock=clock)
    for idx, (sc, act, tgt) in enumerate(blocks_spec):
        rs1.add_block(
            policy=TripPolicy(scope=sc, action=act, reset=ResetRule.NEXT_SESSION),
            rule=f"r-{idx}",
            reason="test",
            target=tgt,
        )
    before_act, _ = rs1.effective_action(strategy="s1", instrument="NSE:EQ:RELIANCE")
    assert before_act == expected_min_action

    # Same-day restart
    rs2 = RiskState(state_file=sf, clock=clock)
    after_act, _ = rs2.effective_action(strategy="s1", instrument="NSE:EQ:RELIANCE")
    assert after_act is not None
    assert action_rank(after_act) >= action_rank(before_act)  # type: ignore[arg-type]


# 4. Property: corrupt state always blocks (12 cases)
_CORRUPT_PAYLOADS: list[str] = [
    "",
    "   ",
    "{",
    "[]",
    "null",
    "123",
    '"string"',
    json.dumps({"blocks": "not-a-list"}),
    json.dumps({"version": 1}),
    json.dumps(
        {
            "blocks": [
                {
                    "scope": "invalid_scope",
                    "rule": "x",
                    "reason": "y",
                    "start_time": "t",
                    "session_date": "2026-11-26",
                    "reset_rule": "manual",
                }
            ]
        }
    ),
    json.dumps({"blocks": [{"scope": "global"}]}),
    "\x00\xff\xfe",
]


@pytest.mark.parametrize("raw_content", _CORRUPT_PAYLOADS)
def test_prop_corrupt_state_always_blocks(tmp_path: Path, raw_content: str) -> None:
    sf = tmp_path / "risk_state.json"
    sf.write_bytes(raw_content.encode("utf-8", errors="replace"))
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    rs = RiskState(state_file=sf, clock=clock)
    assert rs.is_corrupt is True
    act, blk = rs.effective_action()
    assert act == TripAction.BLOCK_ENTRIES
    assert blk is not None
    assert blk.scope == Scope.GLOBAL

    ks = KillSwitch(state_file=tmp_path / "ks.json", clock=clock, in_memory=True)
    engine = RiskEngine(killswitch=ks, risk_state=rs)
    dec = engine.evaluate(
        PlaceOrder(
            intent_id="b-1",
            spec=OrderSpec(
                instrument=InstrumentId("NSE:EQ:RELIANCE"),
                side=Side.BUY,
                qty=1,
                type=OrderType.MARKET,
                product=Product.MIS,
            ),
        ),
        _view(clock),
    )
    assert dec.allow is False
    assert dec.rule == "risk_state.corrupt"


@pytest.mark.parametrize(
    ("scope", "target", "query_strategy", "query_instrument", "should_match"),
    [
        (Scope.STRATEGY, "sma_cross", "sma_cross", "NSE:EQ:TCS", True),
        (Scope.STRATEGY, "sma_cross", "other_strat", "NSE:EQ:TCS", False),
        (Scope.INSTRUMENT, "NSE:EQ:RELIANCE", "sma_cross", "NSE:EQ:RELIANCE", True),
        (Scope.INSTRUMENT, "NSE:EQ:RELIANCE", "sma_cross", "NSE:EQ:TCS", False),
        (Scope.GLOBAL, "", "sma_cross", "NSE:EQ:TCS", True),
        (Scope.GLOBAL, "", None, None, True),
    ],
)
def test_prop_scope_isolation(
    tmp_path: Path,
    scope: Scope,
    target: str,
    query_strategy: str | None,
    query_instrument: str | None,
    should_match: bool,
) -> None:
    clock = _FakeClock(datetime(2026, 11, 26, 5, 0, tzinfo=UTC))
    rs = RiskState(state_file=tmp_path / "rs.json", clock=clock, in_memory=True)
    rs.add_block(
        policy=TripPolicy(
            scope=scope, action=TripAction.BLOCK_ENTRIES, reset=ResetRule.NEXT_SESSION
        ),
        rule="scoped_rule",
        reason="test",
        target=target,
    )
    act, _ = rs.effective_action(strategy=query_strategy, instrument=query_instrument)
    assert (act == TripAction.BLOCK_ENTRIES) is should_match
