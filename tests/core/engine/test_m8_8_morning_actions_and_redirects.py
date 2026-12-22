"""Tests for M8-8: non-blocking morning actions refresh failures and hold-block behaviour."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tests.core.engine.test_m8_3_screen_rotation_paper import (
    _SYM_LIST,
    _build_campaign_project,
    _make_quote,
    _run_paper_session,
    _seed_daily_cache,
    _write_fresh_actions,
)

from algodesk.api.errors import DataError
from algodesk.journal.store import JournalReader
from algodesk.ops.runner_morning import inspect_prior_runs_today, run_morning
from algodesk.ops.runtime import open_runtime
from algodesk.results.campaign_state import CampaignStateStore

IST = ZoneInfo("Asia/Kolkata")


class _FakeRefPlugin:
    """Fake nse_actions reference plugin that fails selectively per symbol."""

    def __init__(self, fail_map: dict[str, Exception]) -> None:
        self.fail_map = fail_map
        self.calls: list[str] = []

    def corporate_actions(
        self, symbol_or_isin: str, start: date | None = None, end: date | None = None
    ) -> list[Any]:
        sym = symbol_or_isin.split(":")[-1].strip().upper()
        self.calls.append(sym)
        if sym in self.fail_map:
            raise self.fail_map[sym]
        return []


def _seed_held_snapshot(root: Path, instruments: list[tuple[str, int]]) -> None:
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={
            "starting_cash": "1000000",
            "cash": "900000",
            "start_of_day_equity": "1000000",
            "total_realized": "0",
            "total_charges": "0",
            "positions": [
                {
                    "instrument": inst,
                    "product": "CNC",
                    "qty": qty,
                    "avg_price": "100",
                    "realized": "0",
                    "unrealized": "0",
                }
                for inst, qty in instruments
            ],
        },
        strategy_state={"screen_rotation": {"sessions_seen": 1}},
        control_state={},
    )


def _cal_open(_d: date) -> list[dict[str, str]]:
    return [{"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}]


def _patch_fake_ref(rt: Any, fake: _FakeRefPlugin) -> None:
    orig_create = rt.plugins.create

    def _create(kind: Any, name: str, **kwargs: Any) -> Any:
        if name == "nse_actions":
            return fake
        return orig_create(kind, name, **kwargs)

    rt.plugins.create = _create


def test_morning_actions_refresh_fails_per_instrument_continues_and_alerts_once(
    tmp_path: Path,
) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    _seed_held_snapshot(root, [("NSE:EQ:LT", 5), ("NSE:EQ:RELIANCE", 3)])
    fake = _FakeRefPlugin(
        {
            "LT": DataError(
                what=(
                    "NSE API returned HTTP 301 for LT redirecting to disallowed target evil.test/a"
                ),
                where="NSEActionsReferencePlugin.corporate_actions",
                fix="sync from mac",
            )
        }
    )
    alerts: list[tuple[str, str, str]] = []
    jdb = root / "data" / "state" / "journal.db"

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        _patch_fake_ref(rt, fake)
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=_cal_open,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    # RELIANCE was still attempted even though LT failed first
    assert fake.calls == ["LT", "RELIANCE"]
    assert len(alerts) == 1
    assert "NSE:EQ:LT" in alerts[0][1]
    assert "HTTP 301" in alerts[0][1]
    assert "RELIANCE" not in alerts[0][1]
    assert alerts[0][2] == "WARNING"

    with JournalReader(jdb) as reader:
        evs = [e for e in reader.events() if e.get("kind") == "data.actions"]
    assert len(evs) == 1
    payload = evs[0]["payload_json"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["phase"] == "runner_morning"
    assert payload["status"] == "refresh_failed"
    assert payload["failed_count"] == 1
    assert payload["failures"][0]["instrument"] == "NSE:EQ:LT"


def test_morning_actions_refresh_multiple_failures_single_alert(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    _seed_held_snapshot(root, [("NSE:EQ:LT", 5), ("NSE:EQ:SBIN", 4)])
    fake = _FakeRefPlugin(
        {
            "LT": RuntimeError("timeout"),
            "SBIN": RuntimeError("HTTP 301"),
        }
    )
    alerts: list[tuple[str, str, str]] = []
    jdb = root / "data" / "state" / "journal.db"

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        _patch_fake_ref(rt, fake)
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=_cal_open,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    assert fake.calls == ["LT", "SBIN"]
    assert len(alerts) == 1
    assert "NSE:EQ:LT" in alerts[0][1]
    assert "NSE:EQ:SBIN" in alerts[0][1]


def test_morning_actions_refresh_alert_exception_never_blocks(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    _seed_held_snapshot(root, [("NSE:EQ:LT", 5)])
    jdb = root / "data" / "state" / "journal.db"

    def _boom(_t: str, _m: str, _s: str) -> None:
        raise RuntimeError("telegram unreachable")

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=_cal_open,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: True,
            actions_refresh_fn=lambda _h: (_ for _ in ()).throw(RuntimeError("network down")),
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            notify_fn=_boom,
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    assert res.alerts_sent == 1
    with JournalReader(jdb) as reader:
        evs = [e for e in reader.events() if e.get("kind") == "data.actions"]
    assert len(evs) == 1


def test_morning_actions_refresh_fn_returning_false_alerts_and_journals(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    _seed_held_snapshot(root, [("NSE:EQ:LT", 5)])
    alerts: list[tuple[str, str, str]] = []
    jdb = root / "data" / "state" / "journal.db"

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=_cal_open,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: True,
            actions_refresh_fn=lambda _h: False,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    assert len(alerts) == 1
    assert "refresh returned false" in alerts[0][1]
    with JournalReader(jdb) as reader:
        evs = [e for e in reader.events() if e.get("kind") == "data.actions"]
    assert len(evs) == 1


def test_morning_actions_failure_does_not_confuse_prior_run_inspection(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    _seed_held_snapshot(root, [("NSE:EQ:LT", 5)])
    jdb = root / "data" / "state" / "journal.db"

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=_cal_open,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: True,
            actions_refresh_fn=lambda _h: False,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            notify_fn=lambda _t, _m, _s: None,
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert res.status == "started"
    state, summary = inspect_prior_runs_today(
        jdb,
        date(2026, 12, 17),
        _cal_open(date(2026, 12, 17)),
        root / "results",
    )
    assert state == "none"
    assert summary is None


def test_morning_failure_and_session_runner_hold_block_exit_allowed_non_held_unaffected(
    tmp_path: Path,
) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=1)
    d1 = date(2026, 12, 16)
    # Held RELIANCE has stale actions (48h old); LT and SBIN are fresh and non-held.
    _write_fresh_actions(root / "data", ["RELIANCE"], datetime(2026, 12, 15, 4, 0, tzinfo=UTC))
    _write_fresh_actions(
        root / "data",
        [s for s in _SYM_LIST if s != "RELIANCE"],
        datetime(2026, 12, 17, 3, 0, tzinfo=UTC),
    )
    fake_ds = _seed_daily_cache({s: {d1: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _seed_held_snapshot(root, [("NSE:EQ:RELIANCE", 10)])
    alerts: list[tuple[str, str, str]] = []
    jdb = root / "data" / "state" / "journal.db"

    session_holder: dict[str, Any] = {}

    def _run_session(_r: str) -> int:
        t_open = datetime(2026, 12, 17, 9, 16, tzinfo=IST)
        quotes = [
            _make_quote("RELIANCE", t_open, 105.0),
            _make_quote("LT", t_open, 160.0),
            _make_quote("SBIN", t_open, 150.0),
            _make_quote("RELIANCE", t_open + timedelta(seconds=1), 105.0),
            _make_quote("LT", t_open + timedelta(seconds=2), 160.0),
            _make_quote("SBIN", t_open + timedelta(seconds=2), 150.0),
            _make_quote("LT", t_open + timedelta(seconds=35), 160.0),
            _make_quote("SBIN", t_open + timedelta(seconds=35), 150.0),
            _make_quote("LT", t_open + timedelta(seconds=65), 160.0),
            _make_quote("SBIN", t_open + timedelta(seconds=65), 150.0),
        ]
        res, res_dir = _run_paper_session(
            root, "m8_8_sess", datetime(2026, 12, 17, 9, 15, tzinfo=IST), quotes, fake_ds
        )
        session_holder["res"] = res
        session_holder["res_dir"] = res_dir
        return 0

    fake_ref = _FakeRefPlugin({"RELIANCE": RuntimeError("HTTP 301 redirect")})
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        _patch_fake_ref(rt, fake_ref)
        m_res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=_cal_open,
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=_run_session,
            accumulate_fn=lambda _g: True,
            notify_fn=lambda t, m, s: alerts.append((t, m, s)),
            journal_db=jdb,
            echo_fn=lambda _m: None,
        )

    assert m_res.status == "started"
    assert len(alerts) == 1
    assert "NSE:EQ:RELIANCE" in alerts[0][1]

    metrics = json.loads((session_holder["res_dir"] / "metrics.json").read_text(encoding="utf-8"))
    assert metrics.get("corp_action_hold_flagged") is True
    holds = metrics.get("corp_action_holds", [])
    assert any(
        h.get("instrument") == "NSE:EQ:RELIANCE" and h.get("reason") == "actions unknown"
        for h in holds
    )
    # Non-held instruments are not hold-blocked
    assert not any(h.get("instrument") in ("NSE:EQ:LT", "NSE:EQ:SBIN") for h in holds)

    trades = (session_holder["res_dir"] / "trades.csv").read_text(encoding="utf-8")
    # Exit SELL for held RELIANCE allowed
    assert "RELIANCE" in trades and "SELL" in trades
    # Entries for non-held LT/SBIN unaffected
    assert "BUY" in trades and ("LT" in trades or "SBIN" in trades)
