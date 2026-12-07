"""Integration tests for SessionRunner ControlService wiring, replay, and feed delay (M5-3b)."""

from __future__ import annotations

import asyncio
import gc
import json
import shutil
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.api import (
    FeedAuthError,
    InstrumentId,
    Level,
    Mode,
    Quote,
    Tick,
)
from algodesk.cli.app import app
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime
from algodesk.results.compare import compare_runs
from algodesk.results.writer import ResultsWriter

IST = ZoneInfo("Asia/Kolkata")


class _FakeSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def names(self) -> list[str]:
        return list(self._data.keys())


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


def _configure_demo_fast(proj: Path, *, exit_time: str = "15:45") -> None:
    cfg_file = proj / "config" / "runs" / "demo_paper_fast.toml"
    cfg_text = cfg_file.read_text(encoding="utf-8")
    old_params = (
        'params = { timeframe = "1m", fast = 3, slow = 8, qty = 1, '
        'exit_time = "15:15", product = "MIS" }'
    )
    new_params = (
        f'params = {{ timeframe = "1m", fast = 2, slow = 4, qty = 1, '
        f'exit_time = "{exit_time}", product = "MIS" }}'
    )
    cfg_text = cfg_text.replace(old_params, new_params)
    cfg_file.write_text(cfg_text, encoding="utf-8")


def _patch_telegram_transport(
    monkeypatch: pytest.MonkeyPatch, transport: httpx.BaseTransport
) -> None:
    orig_client = httpx.Client

    def _mock_client(*args: Any, **kwargs: Any) -> httpx.Client:
        if kwargs.get("transport") is None:
            kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mock_client)


def _golden_cross_events(
    inst: InstrumentId, t0: datetime
) -> tuple[list[Tick | Quote], list[Tick | Quote]]:
    """Return (warmup_and_dip_events, rally_and_trigger_events)."""
    early: list[Tick | Quote] = []
    late: list[Tick | Quote] = []
    prices_early = [2500.0, 2500.0, 2500.0, 2500.0, 2500.0, 2490.0]
    vol = 100
    for m_idx, price in enumerate(prices_early):
        t_base = t0 + timedelta(minutes=m_idx)
        for s in (10, 30, 50):
            vol += 10
            t_ev = t_base + timedelta(seconds=s)
            early.append(
                Tick(
                    instrument=inst,
                    exch_ts=t_ev,
                    recv_ts=t_ev + timedelta(milliseconds=10),
                    ltp=price,
                    ltq=1,
                    volume=vol,
                )
            )
    prices_late = [2480.0, 2520.0, 2520.0, 2520.0]
    for offset, price in enumerate(prices_late, start=len(prices_early)):
        t_base = t0 + timedelta(minutes=offset)
        for s in (10, 30, 50):
            vol += 10
            t_ev = t_base + timedelta(seconds=s)
            late.append(
                Tick(
                    instrument=inst,
                    exch_ts=t_ev,
                    recv_ts=t_ev + timedelta(milliseconds=10),
                    ltp=price,
                    ltq=1,
                    volume=vol,
                )
            )
            if offset >= 8:
                late.append(
                    Quote(
                        instrument=inst,
                        exch_ts=t_ev + timedelta(milliseconds=5),
                        recv_ts=t_ev + timedelta(milliseconds=15),
                        bids=(Level(price=price - 1.0, qty=50, orders=1),),
                        asks=(Level(price=price + 1.0, qty=50, orders=1),),
                        ltp=price,
                        volume=vol,
                    )
                )
    return early, late


def _load_events(run_dir: Path) -> list[dict[str, Any]]:
    evs: list[dict[str, Any]] = []
    for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            evs.append(json.loads(line))
    return evs


def test_paper_runner_starts_poller_handles_commands_and_stops_cleanly(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    _configure_demo_fast(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    early, late = _golden_cross_events(inst, t0)

    sent_replies: list[str] = []
    cmd_served = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal cmd_served
        if "sendMessage" in request.url.path:
            payload = json.loads(request.content.decode("utf-8"))
            sent_replies.append(payload.get("text", ""))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if "getUpdates" in request.url.path:
            if not cmd_served:
                cmd_served = True
                now_unix = int(datetime.now(UTC).timestamp())
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 101,
                                "message": {
                                    "chat": {"id": 12345},
                                    "text": "/status",
                                    "date": now_unix,
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast mock delivery"
        )
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, secrets=secrets, quiet=True)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            for ev in early + late:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            # Wait briefly so poll task delivers /status and event loop handles it
            await asyncio.sleep(0.15)
            clk.set_time(t0 + timedelta(minutes=25, seconds=5))
            c["scheduler"].advance_to(clk.now())
            c["scheduler"].fire_due()

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            res_dir = asyncio.run(runner.run())
            gc.collect()

    assert not [w for w in caught if "pending" in str(w.message).lower()]
    evs = _load_events(res_dir)
    cmd_evs = [e for e in evs if e.get("kind") == "control.command"]
    assert len(cmd_evs) == 1
    assert any("Mode: paper" in r for r in sent_replies)
    assert runner._active_poll_tasks == []


def test_observe_mode_runs_poller_and_executes_commands(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    _configure_demo_fast(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    early, _ = _golden_cross_events(inst, t0)
    sent_replies: list[str] = []
    polled = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polled
        if "sendMessage" in request.url.path:
            sent_replies.append(json.loads(request.content.decode("utf-8")).get("text", ""))
            return httpx.Response(200, json={"ok": True})
        if "getUpdates" in request.url.path:
            if not polled:
                polled = True
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 201,
                                "message": {
                                    "chat": {"id": 12345},
                                    "text": "/status",
                                    "date": int(datetime.now(UTC).timestamp()),
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(200, json={"ok": True, "result": {}})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast mock delivery"
        )
        clock = SimClock(t0)
        runner = SessionRunner(
            rt, mode="paper", observe=True, clock=clock, secrets=secrets, quiet=True
        )

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            for ev in early:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            await asyncio.sleep(0.15)
            clk.set_time(t0 + timedelta(minutes=25, seconds=5))
            c["scheduler"].advance_to(clk.now())
            c["scheduler"].fire_due()

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        res_dir = asyncio.run(runner.run())

    assert any("observe" in r.lower() for r in sent_replies)
    assert any(e.get("kind") == "control.command" for e in _load_events(res_dir))


def test_live_mode_wires_control_service(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    _configure_demo_fast(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    early, _ = _golden_cross_events(inst, t0)
    polled = False
    replies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polled
        if "sendMessage" in request.url.path:
            replies.append(json.loads(request.content.decode("utf-8")).get("text", ""))
            return httpx.Response(200, json={"ok": True})
        if "getUpdates" in request.url.path:
            if not polled:
                polled = True
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 301,
                                "message": {
                                    "chat": {"id": 12345},
                                    "text": "/status",
                                    "date": int(datetime.now(UTC).timestamp()),
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(200, json={"ok": True, "result": {}})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast mock delivery"
        )
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode=Mode.LIVE, clock=clock, secrets=secrets, quiet=True)
        monkeypatch.setattr(runner, "run_prestart_doctor", lambda: None)
        monkeypatch.setattr(rt.plugins, "_check_mode_and_safety", lambda *a, **kw: None)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            for ev in early[:3]:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            await asyncio.sleep(0.15)
            runner.stop(reason="end of session")

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        res_dir = asyncio.run(runner.run())

    assert runner._control_service is not None
    assert any(e.get("kind") == "control.command" for e in _load_events(res_dir))
    assert any("Mode: live" in r for r in replies)


def test_control_disabled_param_never_polls(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        if "getUpdates" in request.url.path:
            poll_calls += 1
        return httpx.Response(200, json={"ok": True, "result": []})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set("control.enabled", False, by="test", reason="disable control")
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, secrets=secrets, quiet=True)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            yield Tick(
                instrument=InstrumentId("NSE:EQ:RELIANCE"),
                exch_ts=t0,
                recv_ts=t0,
                ltp=2500.0,
                ltq=1,
                volume=10,
            )
            await asyncio.sleep(0.05)
            runner.stop(reason="end of session")

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        asyncio.run(runner.run())

    assert runner._control_service is None
    assert poll_calls == 0


def test_backtest_mode_never_polls_control(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        if "getUpdates" in request.url.path:
            poll_calls += 1
        return httpx.Response(200, json={"ok": True, "result": []})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode=Mode.BACKTEST, clock=clock, secrets=secrets, quiet=True)
        monkeypatch.setattr(runner, "run_prestart_doctor", lambda: None)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            if False:
                yield

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        asyncio.run(runner.run())

    assert runner._control_service is None
    assert poll_calls == 0


def test_shutdown_cleanliness_on_interrupt_and_feed_error(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    stopped_flags: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": []})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)

    # 1. Interrupt stop
    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        runner = SessionRunner(rt, mode="paper", clock=SimClock(t0), secrets=secrets, quiet=True)

        async def _stream_int(c: dict[str, Any], clk: SimClock) -> Any:
            yield Tick(
                instrument=InstrumentId("NSE:EQ:RELIANCE"),
                exch_ts=t0,
                recv_ts=t0,
                ltp=2500.0,
                ltq=1,
                volume=10,
            )
            await asyncio.sleep(0.02)
            runner.stop(reason="interrupt")

        monkeypatch.setattr(runner, "_build_event_stream", _stream_int)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            asyncio.run(runner.run())
        assert not [w for w in caught if "pending" in str(w.message).lower()]
        stopped_flags.extend(getattr(n, "_polling_stopped", True) for n in runner._notifiers)

    assert all(stopped_flags)

    # 2. FeedAuthError stop
    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        runner2 = SessionRunner(rt, mode="paper", clock=SimClock(t0), secrets=secrets, quiet=True)

        async def _stream_err(c: dict[str, Any], clk: SimClock) -> Any:
            if False:
                yield
            raise FeedAuthError(what="bad token", where="test", fix="reauth")

        monkeypatch.setattr(runner2, "_build_event_stream", _stream_err)
        with pytest.raises(FeedAuthError):
            asyncio.run(runner2.run())
        assert runner2._active_poll_tasks == []
        assert all(getattr(n, "_polling_stopped", True) for n in runner2._notifiers)


def test_poll_error_during_paper_session_does_not_affect_trading(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    _configure_demo_fast(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    early, late = _golden_cross_events(inst, t0)

    def handler(request: httpx.Request) -> httpx.Response:
        if "getUpdates" in request.url.path:
            return httpx.Response(409, json={"ok": False, "description": "Conflict"})
        return httpx.Response(200, json={"ok": True})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        runner = SessionRunner(rt, mode="paper", clock=SimClock(t0), secrets=secrets, quiet=True)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            for ev in early + late:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            clk.set_time(t0 + timedelta(minutes=25, seconds=5))
            c["scheduler"].advance_to(clk.now())
            c["scheduler"].fire_due()

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        res_dir = asyncio.run(runner.run())

    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["trades"] >= 1
    assert metrics["stop_reason"] == "end of session"
    evs = _load_events(res_dir)
    assert any(e.get("kind") == "control.poll_error" for e in evs)


def test_replay_equality_with_injected_pause_mid_session(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    _configure_demo_fast(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    early, late = _golden_cross_events(inst, t0)

    pause_ready = False
    pause_sent = False
    poll_count_in_replay = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pause_sent, poll_count_in_replay
        if "sendMessage" in request.url.path:
            return httpx.Response(200, json={"ok": True})
        if "getUpdates" in request.url.path:
            if pause_ready and not pause_sent:
                pause_sent = True
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 500,
                                "message": {
                                    "chat": {"id": 12345},
                                    "text": "/pause",
                                    "date": int(datetime.now(UTC).timestamp()),
                                },
                            }
                        ],
                    },
                )
            if not pause_ready:
                return httpx.Response(200, json={"ok": True, "result": []})
            poll_count_in_replay += 1
        return httpx.Response(200, json={"ok": True, "result": []})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast mock delivery"
        )
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, secrets=secrets, quiet=True)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            nonlocal pause_ready
            for ev in early:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            # Inject /pause mid-session before golden-cross BUY triggers in late
            pause_ready = True
            for _ in range(30):
                if any(
                    b.rule == "manual.pause"
                    for b in (
                        runner._risk_state.active_blocks(now=clk.now())
                        if runner._risk_state
                        else []
                    )
                ):
                    break
                await asyncio.sleep(0.02)
            for ev in late:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            clk.set_time(t0 + timedelta(minutes=25, seconds=5))
            c["scheduler"].advance_to(clk.now())
            c["scheduler"].fire_due()

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        paper_dir = asyncio.run(runner.run())

    p_metrics = json.loads((paper_dir / "metrics.json").read_text(encoding="utf-8"))
    # /pause blocked the BUY entry!
    assert p_metrics["signals"] >= 1
    assert p_metrics["orders"] == 0
    assert p_metrics["trades"] == 0

    # Reset poll counter and verify replay NEVER polls Telegram
    poll_count_in_replay = 0
    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "replay",
            "--session",
            paper_dir.name,
            "--run",
            "demo_paper_fast",
        ],
    )
    assert res.exit_code == 0, res.output
    assert poll_count_in_replay == 0

    replay_dir = sorted((tmp_project / "results").glob("demo_paper_fast_replay_*"))[-1]
    is_equal, diff = compare_runs(tmp_project, paper_dir.name, replay_dir.name)
    assert is_equal is True, f"Replay not equal after /pause: {diff}"
    r_evs = _load_events(replay_dir)
    assert any(e.get("kind") == "control.command" for e in r_evs)


def test_replay_equality_with_injected_killswitch_on_mid_session(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    _configure_demo_fast(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    early, late = _golden_cross_events(inst, t0)

    ks_ready = False
    ks_sent = False
    replay_polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ks_sent, replay_polls
        if "sendMessage" in request.url.path:
            return httpx.Response(200, json={"ok": True})
        if "getUpdates" in request.url.path:
            if ks_ready and not ks_sent:
                ks_sent = True
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 600,
                                "message": {
                                    "chat": {"id": 12345},
                                    "text": "/killswitch on",
                                    "date": int(datetime.now(UTC).timestamp()),
                                },
                            }
                        ],
                    },
                )
            if ks_sent:
                replay_polls += 1
        return httpx.Response(200, json={"ok": True, "result": []})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second", 30.0, by="test", reason="fast mock delivery"
        )
        clock = SimClock(t0)
        runner = SessionRunner(rt, mode="paper", clock=clock, secrets=secrets, quiet=True)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            nonlocal ks_ready
            for ev in early:
                clk.set_time(ev.exch_ts)
                yield ev
                await asyncio.sleep(0.001)
            ks_ready = True
            for _ in range(40):
                if c["killswitch"].is_active():
                    break
                await asyncio.sleep(0.02)
            # Yield remaining only if not killed (should be killed cleanly!)
            for ev in late:
                if c["killswitch"].is_active():
                    break
                clk.set_time(ev.exch_ts)
                yield ev

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        paper_dir = asyncio.run(runner.run())

    p_metrics = json.loads((paper_dir / "metrics.json").read_text(encoding="utf-8"))
    assert p_metrics["stop_reason"] == "kill switch (operator)"
    assert p_metrics["kill_switch_rule"] == "telegram.killswitch"

    replay_polls = 0
    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "replay",
            "--session",
            paper_dir.name,
            "--run",
            "demo_paper_fast",
        ],
    )
    assert res.exit_code == 0, res.output
    assert replay_polls == 0

    replay_dir = sorted((tmp_project / "results").glob("demo_paper_fast_replay_*"))[-1]
    r_metrics = json.loads((replay_dir / "metrics.json").read_text(encoding="utf-8"))
    assert r_metrics["stop_reason"] == "kill switch"
    is_equal, diff = compare_runs(tmp_project, paper_dir.name, replay_dir.name)
    assert is_equal is True, f"Replay not equal after /killswitch on: {diff}"


def test_hot_reload_param_set_takes_effect_immediately(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    sent = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        if "sendMessage" in request.url.path:
            return httpx.Response(200, json={"ok": True})
        if "getUpdates" in request.url.path:
            if not sent:
                sent = True
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 700,
                                "message": {
                                    "chat": {"id": 12345},
                                    "text": (
                                        "/param set risk.conservative.daily_loss_limit_pct 1.25"
                                    ),
                                    "date": int(datetime.now(UTC).timestamp()),
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(200, json={"ok": True, "result": {}})

    _patch_telegram_transport(monkeypatch, httpx.MockTransport(handler))
    secrets = _FakeSecrets({"telegram_bot_token": "123:TEST_TOK", "telegram_chat_id": "12345"})

    observed_during_run: list[float] = []
    with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
        runner = SessionRunner(rt, mode="paper", clock=SimClock(t0), secrets=secrets, quiet=True)

        async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
            yield Tick(
                instrument=InstrumentId("NSE:EQ:RELIANCE"),
                exch_ts=t0,
                recv_ts=t0,
                ltp=2500.0,
                ltq=1,
                volume=10,
            )
            for _ in range(30):
                if float(rt.params.get("risk.conservative.daily_loss_limit_pct")) == 1.25:
                    break
                await asyncio.sleep(0.02)
            observed_during_run.append(
                float(rt.params.get("risk.conservative.daily_loss_limit_pct"))
            )
            runner.stop(reason="end of session")

        monkeypatch.setattr(runner, "_build_event_stream", _stream)
        asyncio.run(runner.run())

    assert observed_during_run == [1.25]


def test_feed_delay_p95_per_exchange_in_metrics_summary_report_and_excluded_from_hash(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cache(tmp_project)
    t0 = datetime(2026, 11, 4, 9, 40, 0, tzinfo=UTC)
    nse_inst = InstrumentId("NSE:EQ:RELIANCE")
    mcx_inst = InstrumentId("MCX:FUT:GOLD:2026-12-04")

    def _run_with_delays(nse_ms: int, mcx_ms: int) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        with open_runtime(tmp_project, run="demo_paper_fast", ensure=True) as rt:
            runner = SessionRunner(
                rt,
                mode="paper",
                clock=SimClock(t0),
                journal_db=tmp_project / f"j_{nse_ms}_{mcx_ms}.db",
                quiet=True,
            )
            assert runner.run_config is not None
            runner.run_config = runner.run_config.model_copy(update={"recording": False})
            monkeypatch.setattr(runner, "run_prestart_doctor", lambda: None)

            async def _stream(c: dict[str, Any], clk: SimClock) -> Any:
                for i in range(10):
                    ts = t0 + timedelta(seconds=i * 2)
                    # Keep boundary recv_ts fixed so first/last_tick_recv_utc match across runs
                    cur_nse_ms = 10 if i in (0, 9) else nse_ms
                    cur_mcx_ms = 100 if i in (0, 9) else mcx_ms
                    yield Quote(
                        instrument=nse_inst,
                        exch_ts=ts,
                        recv_ts=ts + timedelta(milliseconds=cur_nse_ms),
                        bids=(Level(price=2500.0, qty=10, orders=1),),
                        asks=(Level(price=2501.0, qty=10, orders=1),),
                        ltp=2500.5,
                        volume=100 + i,
                    )
                    yield Quote(
                        instrument=mcx_inst,
                        exch_ts=ts,
                        recv_ts=ts + timedelta(milliseconds=cur_mcx_ms),
                        bids=(Level(price=75000.0, qty=1, orders=1),),
                        asks=(Level(price=75010.0, qty=1, orders=1),),
                        ltp=75005.0,
                        volume=10 + i,
                    )
                await asyncio.sleep(0.02)
                runner.stop(reason="end of session")

            monkeypatch.setattr(runner, "_build_event_stream", _stream)
            res_dir = asyncio.run(runner.run())
        m = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
        man = json.loads((res_dir / "manifest.json").read_text(encoding="utf-8"))
        return res_dir, m, man

    dir1, m1, man1 = _run_with_delays(15, 32000)
    dir2, m2, man2 = _run_with_delays(150, 95000)

    # 1. metrics.json contains per-exchange p95 for both NSE and MCX
    assert m1["feed_delay_p95_by_exchange"] == {"MCX": 32000.0, "NSE": 15.0}
    assert m2["feed_delay_p95_by_exchange"] == {"MCX": 95000.0, "NSE": 150.0}

    # 2. SUMMARY.md contains NSE and MCX lines and respects <= 150 word cap
    summary_text = (dir1 / "SUMMARY.md").read_text(encoding="utf-8")
    assert "Feed Delay MCX (p95): 32000.00 ms" in summary_text
    assert "Feed Delay NSE (p95): 15.00 ms" in summary_text
    summary_body = summary_text.split("## Summary\n", 1)[1]
    assert len(summary_body.split()) <= 150

    # 3. session report prints both lines
    cli = CliRunner()
    rep = cli.invoke(app, ["--root", str(tmp_project), "session", "report", dir1.name])
    assert rep.exit_code == 0, rep.output
    assert "Feed Delay MCX (p95): 32000.00 ms" in rep.stdout
    assert "Feed Delay NSE (p95): 15.00 ms" in rep.stdout

    # 4. Result hash excludes wall-clock feed_delay_p95_by_exchange
    assert man1["result_hash"] == man2["result_hash"]


def test_results_writer_summary_renders_exchange_feed_delay_under_150_words(tmp_path: Path) -> None:
    writer = ResultsWriter("test_fd_summary", results_dir=tmp_path)
    out = writer.write(
        summary_info={
            "run_name": "demo_paper_fast",
            "mode": "paper",
            "date": "2026-12-06",
            "verdict": "PASS",
        },
        metrics={
            "net_pnl": 100.0,
            "gross_pnl": 120.0,
            "charges": 20.0,
            "trades": 2,
            "win_rate": 100.0,
            "max_drawdown": 0.5,
            "closed_round_trips": 1,
            "feed_delay_p95_by_exchange": {"MCX": 45123.45, "NSE": 12.34},
        },
        trades=[],
        equity_points=[],
        effective_config_text="",
        registry_snapshot={},
        manifest_info={},
    )
    txt = (out / "SUMMARY.md").read_text(encoding="utf-8")
    assert "Feed Delay MCX (p95): 45123.45 ms" in txt
    assert "Feed Delay NSE (p95): 12.34 ms" in txt
    body = txt.split("## Summary\n", 1)[1]
    assert len(body.split()) <= 150
