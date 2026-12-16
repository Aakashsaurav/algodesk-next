"""Shared fixtures and fake-feed/Telegram/venue-guard helpers for M5 failure-injection suite."""

from __future__ import annotations

import asyncio
import inspect
import json
import shutil
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from plugins.venues.sim.venue import SimVenue

from algodesk.api.market import InstrumentId, Level, MarketEvent, Quote, Tick
from algodesk.engine.clock import SimClock
from algodesk.engine.runner import SessionRunner
from algodesk.ops.runtime import open_runtime

IST = ZoneInfo("Asia/Kolkata")


class FakeSecrets:
    """In-memory SecretReader providing test Telegram credentials."""

    def __init__(self, data: dict[str, str] | None = None) -> None:
        self._data: dict[str, str] = data or {
            "telegram_bot_token": "123456:FAKE_BOT_TOKEN",
            "telegram_chat_id": "987654321",
        }

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def set(self, name: str, value: str) -> None:
        self._data[name] = value

    def names(self) -> list[str]:
        return list(self._data.keys())


@dataclass
class TelegramHarness:
    """Captures outbound Telegram messages and serves scripted inbound updates."""

    sent_messages: list[dict[str, Any]] = field(default_factory=list)
    poll_calls: int = 0
    _responses: list[httpx.Response | Exception] = field(default_factory=list)
    fail_sends: Exception | None = None

    def queue_update(
        self,
        *,
        update_id: int,
        text: str,
        chat_id: int | str = 987654321,
        date_unix: int | None = None,
    ) -> None:
        ts = date_unix if date_unix is not None else int(datetime.now(UTC).timestamp())
        self._responses.append(
            httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": update_id,
                            "message": {
                                "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                                "text": text,
                                "date": ts,
                            },
                        }
                    ],
                },
            )
        )

    def queue_raw_response(self, resp: httpx.Response | Exception) -> None:
        self._responses.append(resp)

    def all_texts(self) -> list[str]:
        return [str(m.get("text", "")) for m in self.sent_messages]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if "sendMessage" in request.url.path:
            if self.fail_sends is not None:
                raise self.fail_sends
            payload = json.loads(request.content.decode("utf-8"))
            self.sent_messages.append(payload)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if "getUpdates" in request.url.path:
            self.poll_calls += 1
            if self._responses:
                nxt = self._responses.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)


def patch_telegram_transport(
    monkeypatch: pytest.MonkeyPatch, harness: TelegramHarness
) -> TelegramHarness:
    """Route httpx.Client requests without an explicit transport to TelegramHarness."""
    orig_client = httpx.Client

    def _mock_client(*args: Any, **kwargs: Any) -> httpx.Client:
        if kwargs.get("transport") is None:
            kwargs["transport"] = httpx.MockTransport(harness.handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mock_client)
    return harness


_ACTIVE_VENUE_CALLS: list[tuple[str, str]] | None = None


def install_venue_order_path_guard(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Wrap venue place/cancel methods to prove only OrderManager calls them."""
    calls: list[tuple[str, str]] = []
    this_mod = sys.modules[__name__]
    monkeypatch.setattr(this_mod, "_ACTIVE_VENUE_CALLS", calls)
    orig_place = SimVenue.place
    orig_cancel = SimVenue.cancel

    def _assert_oms_caller(op: str, client_ref: str) -> None:
        stack_files = [frame.filename.replace("\\", "/") for frame in inspect.stack()]
        if not any(f.endswith("algodesk/oms/manager.py") for f in stack_files):
            raise AssertionError(
                f"Direct venue.{op}({client_ref}) outside OrderManager! Stack: {stack_files[:6]}"
            )
        calls.append((op, client_ref))

    async def _guarded_place(self: SimVenue, spec: Any, client_ref: str) -> Any:
        _assert_oms_caller("place", client_ref)
        return await orig_place(self, spec, client_ref)

    async def _guarded_cancel(self: SimVenue, client_ref: str) -> Any:
        _assert_oms_caller("cancel", client_ref)
        return await orig_cancel(self, client_ref)

    monkeypatch.setattr(SimVenue, "place", _guarded_place)
    monkeypatch.setattr(SimVenue, "cancel", _guarded_cancel)
    return calls


def seed_instrument_cache(proj: Path) -> None:
    """Copy upstox instrument master cache into isolated tmp_project."""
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


def configure_paper_run(
    proj: Path,
    *,
    allocated_capital: float = 100000.0,
    risk_profile: str = "conservative",
    symbols: list[str] | None = None,
    fast: int = 2,
    slow: int = 4,
    qty: int = 1,
    exit_time: str = "15:45",
    stop_pct: float | None = None,
    outage_policy: str = "hold_and_alert",
    product: str = "MIS",
    sim_latency_ms: int = 0,
    extra_calendars: list[str] | None = None,
) -> None:
    """Rewrite demo_paper_fast.toml and sim.toml inside tmp_project for fast deterministic runs."""
    syms = symbols or ["NSE:EQ:RELIANCE"]
    sym_lines = "\n".join(f'    "{s}",' for s in syms)
    cal_exchanges = extra_calendars or ["nse"]
    cal_blocks = "\n\n".join(
        f'[[calendars]]\nplugin = "exchange"\nexchange = "{ex}"' for ex in cal_exchanges
    )
    stop_part = f", stop_pct = {stop_pct}" if stop_pct is not None else ""
    cfg_text = f"""allocated_capital = {allocated_capital}

[run]
name = "demo_paper_fast"
mode = "paper"
stop_time = "15:35"

[data_source]
plugin = "upstox"
auth_priority = ["analytics", "oauth"]

[execution_venue]
plugin = "sim"
seed = 7

[fees]
schedule = "zerodha_nse"
fallback = "earliest"

{cal_blocks}

[secrets]
plugin = "keychain"

[universe]
symbols = [
{sym_lines}
]

[[strategies]]
plugin = "sma_cross"
risk_profile = "{risk_profile}"
machinery_test = true
params = {{ timeframe = "1m", fast = {fast}, slow = {slow}, qty = {qty}, \
exit_time = "{exit_time}", product = "{product}", outage_policy = "{outage_policy}"{stop_part} }}

[[notifiers]]
plugin = "telegram"
"""
    (proj / "config" / "runs" / "demo_paper_fast.toml").write_text(cfg_text, encoding="utf-8")

    sim_file = proj / "config" / "params" / "sim.toml"
    if sim_file.exists():
        sim_txt = sim_file.read_text(encoding="utf-8")
        if "default = 300" in sim_txt:
            sim_txt = sim_txt.replace("default = 300", f"default = {sim_latency_ms}", 1)
            sim_file.write_text(sim_txt, encoding="utf-8")


def build_crossover_events(
    inst: InstrumentId,
    t0: datetime,
    *,
    prices: list[float],
    include_quotes: bool = True,
    quote_spread: float = 0.5,
    quote_qty: int = 100,
    delay_ms: int = 10,
) -> list[Tick | Quote]:
    """Generate 1-minute ticks (and optional top-of-book quotes) driving SMA bars."""
    events: list[Tick | Quote] = []
    vol = 100
    for m_idx, price in enumerate(prices):
        t_base = t0 + timedelta(minutes=m_idx)
        for sec in (10, 30, 50):
            vol += 10
            t_exch = t_base + timedelta(seconds=sec)
            t_recv = t_exch + timedelta(milliseconds=delay_ms)
            events.append(
                Tick(
                    instrument=inst,
                    exch_ts=t_exch,
                    recv_ts=t_recv,
                    ltp=price,
                    ltq=1,
                    volume=vol,
                )
            )
            if include_quotes:
                events.append(
                    Quote(
                        instrument=inst,
                        exch_ts=t_exch,
                        recv_ts=t_recv + timedelta(milliseconds=5),
                        bids=(Level(price=price - quote_spread, qty=quote_qty, orders=1),),
                        asks=(Level(price=price + quote_spread, qty=quote_qty, orders=1),),
                        ltp=price,
                        volume=vol,
                    )
                )
    return events


def load_events(run_dir: Path) -> list[dict[str, Any]]:
    """Load events.jsonl from a run result directory, normalizing payload dicts."""
    evs: list[dict[str, Any]] = []
    path = run_dir / "events.jsonl"
    if not path.is_file():
        return evs
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            ev = json.loads(line)
            if "payload" not in ev and "payload_json" in ev:
                raw_p = ev["payload_json"]
                ev["payload"] = json.loads(raw_p) if isinstance(raw_p, str) else (raw_p or {})
            evs.append(ev)
    return evs


def assert_no_order_outside_oms(
    venue_calls: list[tuple[str, str]],
    events: list[dict[str, Any]],
) -> None:
    """Verify every venue.place call matches an order.created event from OrderManager."""
    placed_refs = [ref for op, ref in venue_calls if op == "place"]
    created_refs = {e["payload"]["client_ref"] for e in events if e.get("kind") == "order.created"}
    for ref in placed_refs:
        assert ref in created_refs, f"Venue placed {ref} without OrderManager order.created!"


def run_paper_with_stream(
    proj: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    t0: datetime,
    stream_fn: Callable[[dict[str, Any], SimClock], AsyncIterator[MarketEvent]],
    harness: TelegramHarness | None = None,
    secrets: FakeSecrets | None = None,
    run_id: str | None = None,
    param_overrides: dict[str, Any] | None = None,
    on_runner_ready: Callable[[SessionRunner], None] | None = None,
) -> tuple[Path, dict[str, Any], SessionRunner]:
    """Run a full paper session through SessionRunner with fake feed, clock, and Telegram."""
    seed_instrument_cache(proj)
    tg = harness or TelegramHarness()
    patch_telegram_transport(monkeypatch, tg)
    sec = secrets or FakeSecrets()
    captured: dict[str, Any] = {}

    with open_runtime(proj, run="demo_paper_fast", ensure=True) as rt:
        assert rt.params is not None
        rt.params.set(
            "telegram.rate_limit_messages_per_second",
            30.0,
            by="test",
            reason="fast failure test",
        )
        for k, v in (param_overrides or {}).items():
            rt.params.set(k, v, by="test", reason="failure test setup")

        clock = SimClock(t0)
        runner = SessionRunner(
            rt,
            mode="paper",
            clock=clock,
            secrets=sec,
            quiet=True,
            run_id=run_id,
        )
        if on_runner_ready is not None:
            on_runner_ready(runner)

        orig_build = runner._build_components

        def _wrapped_build(clk: Any, jrn: Any) -> dict[str, Any]:
            comps = orig_build(clk, jrn)
            captured["components"] = comps
            venue_plugin = comps.get("venue")
            if venue_plugin is not None and _ACTIVE_VENUE_CALLS is not None:
                calls_ref = _ACTIVE_VENUE_CALLS
                orig_v_place = venue_plugin.place
                orig_v_cancel = venue_plugin.cancel

                def _check_oms(op: str, client_ref: str) -> None:
                    stack_files = [frame.filename.replace("\\", "/") for frame in inspect.stack()]
                    if not any(f.endswith("algodesk/oms/manager.py") for f in stack_files):
                        raise AssertionError(
                            f"Direct venue.{op}({client_ref}) outside OrderManager! "
                            f"Stack: {stack_files[:6]}"
                        )
                    calls_ref.append((op, client_ref))

                async def _wrapped_v_place(spec: Any, client_ref: str) -> Any:
                    _check_oms("place", client_ref)
                    return await orig_v_place(spec, client_ref)

                async def _wrapped_v_cancel(client_ref: str) -> Any:
                    _check_oms("cancel", client_ref)
                    return await orig_v_cancel(client_ref)

                venue_plugin.place = _wrapped_v_place
                venue_plugin.cancel = _wrapped_v_cancel

            notify_bridge = comps.get("notify")
            for n_plug in getattr(notify_bridge, "_notifiers", ()):
                if hasattr(n_plug, "close"):
                    orig_close = n_plug.close

                    def _make_flushing_close(plug: Any, fn: Any) -> Any:
                        def _flushing_close() -> None:
                            client = getattr(plug, "_client", None)
                            q = getattr(client, "_queue", None)
                            if q is not None:
                                for _ in range(120):
                                    if getattr(q, "unfinished_tasks", 0) <= 0:
                                        break
                                    time.sleep(0.01)
                            fn()

                        return _flushing_close

                    n_plug.close = _make_flushing_close(n_plug, orig_close)
            return comps

        monkeypatch.setattr(runner, "_build_components", _wrapped_build)
        monkeypatch.setattr(runner, "_build_event_stream", stream_fn)
        res_dir = asyncio.run(runner.run())
        return res_dir, captured, runner


def assert_order_created_count(events: list[dict[str, Any]], expected: int) -> None:
    """Assert exact count of order.created events in journal."""
    actual = sum(1 for e in events if e.get("kind") == "order.created")
    assert actual == expected, f"Expected {expected} order.created events, got {actual}"
