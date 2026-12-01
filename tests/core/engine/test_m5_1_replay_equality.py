"""Tests for M5-1 CP3 (step 17): Replay equality with an injected loss trip."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.api.market import InstrumentId, Tick
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs
from algodesk.risk.state import ResetRule, Scope, TripAction, TripPolicy

IST = ZoneInfo("Asia/Kolkata")


def _seed_instrument_cache(proj: Path) -> None:
    real_cache = (
        Path(__file__).resolve().parent.parent.parent.parent / ".local" / "cache" / "instruments"
    )
    today = datetime.now(IST).date()
    target_cache = proj / ".local" / "cache" / "instruments"
    target_cache.mkdir(parents=True, exist_ok=True)
    if real_cache.is_dir():
        for f in real_cache.glob("upstox_master_*.json.gz"):
            shutil.copyfile(f, target_cache / f"upstox_master_{today.isoformat()}.json.gz")
            break


def _make_ticks(
    instrument: str,
    start_time: datetime,
    num_ticks: int = 40,
    price_start: float = 1200.0,
) -> list[Tick]:
    inst_id = InstrumentId(instrument)
    ticks = []
    for i in range(num_ticks):
        t = start_time + timedelta(seconds=i * 2)
        price = price_start + (i * 0.5)
        ticks.append(
            Tick(
                instrument=inst_id,
                exch_ts=t,
                recv_ts=t + timedelta(milliseconds=15),
                ltp=price,
                ltq=1,
                volume=i + 1,
            )
        )
    return ticks


def _extract_sequences(events_path: Path) -> dict[str, list[Any]]:
    seqs: dict[str, list[Any]] = {
        "signals": [],
        "risk_decisions": [],
        "orders": [],
        "fills": [],
    }
    for line in events_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        k = ev.get("kind")
        p = ev.get("payload", {})
        if k == "signal":
            seqs["signals"].append(p)
        elif k == "risk.decision":
            seqs["risk_decisions"].append((p.get("allow"), p.get("rule")))
        elif k == "order.created":
            seqs["orders"].append(p.get("intent_id"))
        elif k == "fill":
            seqs["fills"].append((p.get("instrument"), p.get("side"), p.get("qty")))
    return seqs


def test_fake_feed_session_with_injected_loss_trip_replays_equally(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fake-feed session with an injected daily_loss trip replays with equal sequences."""
    _seed_instrument_cache(tmp_project)

    with open_runtime(tmp_project, run="demo_paper") as rt:
        t_start = datetime(2026, 11, 4, 3, 45, 0, tzinfo=UTC)
        ticks = _make_ticks("NSE:EQ:RELIANCE", t_start, num_ticks=30, price_start=1200.0)

        paper_runner = SessionRunner(
            rt,
            mode="paper",
            seed=42,
            run_id="demo_paper_fast_paper_20261104_091500_m5trip",
        )

        # Inject a daily_loss block_entries trip on tick 10
        orig_init_risk = paper_runner._init_risk
        injected = {"done": False}

        def _wrapped_init_risk(*args: Any, **kwargs: Any) -> Any:
            risk_engine, killswitch, monitor = orig_init_risk(*args, **kwargs)
            paper_runner._injected_risk_state = risk_engine.risk_state  # type: ignore[attr-defined]
            return risk_engine, killswitch, monitor

        monkeypatch.setattr(paper_runner, "_init_risk", _wrapped_init_risk)

        async def _stream(c, clk):
            for idx, tk in enumerate(ticks):
                if idx == 10 and not injected["done"]:
                    injected["done"] = True
                    rs = getattr(paper_runner, "_injected_risk_state", None)
                    if rs is not None:
                        rs.add_block(
                            policy=TripPolicy(
                                scope=Scope.GLOBAL,
                                action=TripAction.BLOCK_ENTRIES,
                                reset=ResetRule.NEXT_SESSION,
                            ),
                            rule="daily_loss_limit_pct",
                            reason="Injected daily loss trip",
                            values={"loss": 2000.0, "limit": 1500.0},
                            session_date="2026-11-04",
                            now=tk.exch_ts,
                        )
                yield tk

        monkeypatch.setattr(paper_runner, "_build_event_stream", _stream)
        paper_dir = asyncio.run(paper_runner.run())
        assert paper_dir.is_dir()

        replay_runner = SessionRunner(
            rt,
            mode="replay",
            replay_session=paper_dir.name,
            seed=42,
            run_id="demo_paper_fast_replay_m5trip",
        )
        replay_dir = asyncio.run(replay_runner.run())
        assert replay_dir.is_dir()

        eq, diff = compare_runs(rt.root, paper_dir.name, replay_dir.name)
        assert eq, f"Replay diverged after injected loss trip: {diff}"

        p_seq = _extract_sequences(paper_dir / "events.jsonl")
        r_seq = _extract_sequences(replay_dir / "events.jsonl")
        assert p_seq == r_seq
