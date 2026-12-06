"""Tests for M5-3 Telegram remote control, poller, risk pause/resume, and small fixes."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from plugins.notifiers.telegram.plugin import TelegramNotifierPlugin
from typer.testing import CliRunner

from algodesk.api import Command, Mode, PluginContext, PluginManifest
from algodesk.cli.app import app
from algodesk.engine.control import ControlService
from algodesk.params.registry import ParamRegistry
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any], durable: bool = True) -> None:
        self.events.append((kind, payload))


class _FakeKillSwitch:
    def __init__(self) -> None:
        self.activated = False
        self.reason = ""

    def activate(self, reason: str = "") -> None:
        self.activated = True
        self.reason = reason


class _FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, msg: Any) -> None:
        self.sent.append(msg.text)


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


class _FakeSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, name: str) -> str:
        return self._data[name]

    def names(self) -> list[str]:
        return list(self._data.keys())


def _make_service(
    tmp_path: Path,
    *,
    mode: Mode = Mode.PAPER,
    clock: _FakeClock | None = None,
) -> tuple[ControlService, _FakeJournal, RiskState, _FakeKillSwitch, _FakeNotifier, ParamRegistry]:
    clk = clock or _FakeClock()
    journal = _FakeJournal()
    rs = RiskState(
        tmp_path / "risk_state.json",
        in_memory=True,
        clock=clk,
        journal=journal,
    )
    ks = _FakeKillSwitch()
    notifier = _FakeNotifier()
    reg = ParamRegistry(tmp_path / "params.db", mode=mode, clock=clk.now)
    reg.load_defaults(Path("config/params"))
    svc = ControlService(
        allowed_chat_id="12345",
        mode=mode,
        journal=journal,
        risk_state=rs,
        kill_switch=ks,
        params=reg,
        notifier=notifier,
        status_fn=lambda: "Mode: PAPER | State: RUNNING",
        positions_fn=lambda: "RELIANCE: +10",
        report_fn=lambda: "PnL: +1200.00",
        now_fn=clk.now,
        seq_fn=lambda: 42,
        confirm_seconds=60,
        max_commands_per_minute=10,
    )
    return svc, journal, rs, ks, notifier, reg


def test_authorised_and_foreign_chat(tmp_path: Path) -> None:
    svc, journal, _, _, notifier, _ = _make_service(tmp_path)
    ts = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    assert svc.handle(Command(1, "99999", "/status", ts)) is None
    assert notifier.sent == []
    assert any(k == "control.rejected" for k, _ in journal.events)

    reply = svc.handle(Command(2, "12345", "/status", ts))
    assert reply == "Mode: PAPER | State: RUNNING"
    assert len(notifier.sent) == 1
    assert any(k == "control.command" and p["seq"] == 42 for k, p in journal.events)


def test_backtest_ignores_commands(tmp_path: Path) -> None:
    svc, journal, _, _, notifier, _ = _make_service(tmp_path, mode=Mode.BACKTEST)
    ts = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    assert svc.handle(Command(1, "12345", "/status", ts)) is None
    assert notifier.sent == []
    assert journal.events == []


def test_all_commands_and_confirm_expiry(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, _, rs, ks, _, _ = _make_service(tmp_path, clock=clk)
    ts = clk.now()

    assert "RELIANCE: +10" in (svc.handle(Command(1, "12345", "/positions", ts)) or "")
    assert "PnL: +1200.00" in (svc.handle(Command(2, "12345", "/report", ts)) or "")

    # Pause & resume with expired confirm
    assert "Paused entries" in (svc.handle(Command(3, "12345", "/pause", ts)) or "")
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES
    assert "Send /confirm" in (svc.handle(Command(4, "12345", "/resume", ts)) or "")
    clk.advance(61)
    assert "expired" in (svc.handle(Command(5, "12345", "/confirm", clk.now())) or "").lower()
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES

    # Resume + timely confirm
    svc.handle(Command(6, "12345", "/resume", clk.now()))
    clk.advance(10)
    assert "Resumed manual pause" in (svc.handle(Command(7, "12345", "/confirm", clk.now())) or "")
    assert rs.effective_action()[0] is None

    # Killswitch on only; off does not exist
    assert "Kill-switch activated" in (
        svc.handle(Command(8, "12345", "/killswitch on", clk.now())) or ""
    )
    assert ks.activated and ks.reason == "telegram"
    assert "Commands:" in (svc.handle(Command(9, "12345", "/killswitch off", clk.now())) or "")


def test_resume_never_lifts_monitor_trip(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, _, rs, _, _, _ = _make_service(tmp_path, clock=clk)
    rs.add_block(
        policy=TripPolicy(
            action=TripAction.BLOCK_ENTRIES, scope=Scope.GLOBAL, reset=ResetRule.MANUAL
        ),
        rule="risk.daily_loss",
        reason="limit hit",
        now=clk.now(),
    )
    svc.handle(Command(1, "12345", "/resume", clk.now()))
    reply = svc.handle(Command(2, "12345", "/confirm", clk.now())) or ""
    assert "No manual pause active" in reply
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES


def test_param_show_and_tighten_only(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, _, _, _, _, reg = _make_service(tmp_path, clock=clk)
    show_reply = svc.handle(Command(1, "12345", "/param show control.", clk.now())) or ""
    assert "control.confirm_seconds=" in show_reply

    # Tighten down: 60 -> 30 (allowed)
    set_reply = (
        svc.handle(Command(2, "12345", "/param set control.confirm_seconds 30", clk.now())) or ""
    )
    assert "Updated control.confirm_seconds: 60 -> 30" in set_reply
    assert reg.get("control.confirm_seconds") == 30

    # Loosen: 30 -> 90 (refused, names CLI)
    refuse_reply = (
        svc.handle(Command(3, "12345", "/param set control.confirm_seconds 90", clk.now())) or ""
    )
    assert "Refused" in refuse_reply
    assert "algodesk param set" in refuse_reply
    assert reg.get("control.confirm_seconds") == 30


def test_poller_duplicate_stale_and_409_no_storm(tmp_path: Path) -> None:
    now = datetime(2026, 12, 5, 10, 5, 0, tzinfo=UTC)
    fresh_unix = int((now - timedelta(seconds=10)).timestamp())
    stale_unix = int((now - timedelta(seconds=200)).timestamp())

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 100,
                            "message": {
                                "chat": {"id": 12345},
                                "text": "/status",
                                "date": fresh_unix,
                            },
                        },
                        {
                            "update_id": 100,
                            "message": {
                                "chat": {"id": 12345},
                                "text": "/status",
                                "date": fresh_unix,
                            },
                        },
                        {
                            "update_id": 101,
                            "message": {
                                "chat": {"id": 12345},
                                "text": "/resume",
                                "date": stale_unix,
                            },
                        },
                    ],
                },
            )
        return httpx.Response(409, json={"ok": False, "description": "Conflict"})

    journal = _FakeJournal()
    ctx = PluginContext(
        run_id="test_run",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": "tok_secret_123", "telegram_chat_id": "12345"}),
        journal=journal,
    )
    manifest = PluginManifest(
        api_version=1,
        name="telegram",
        version="0.1.0",
        kind="notifier",
        entry="plugins.notifiers.telegram.plugin:TelegramNotifierPlugin",
        capabilities={"alerts": True, "reports": True, "commands": True},
    )
    plugin = TelegramNotifierPlugin(
        manifest=manifest,
        ctx=ctx,
        http_transport=httpx.MockTransport(handler),
    )

    async def _collect() -> list[Command]:
        out: list[Command] = []
        async for c in plugin.commands(now_fn=lambda: now, max_polls=3):
            out.append(c)
        return out

    cmds = asyncio.run(_collect())
    plugin.stop_polling()

    assert len(cmds) == 1
    assert cmds[0].update_id == 100
    assert calls == 3  # 2 getUpdates (stopped on 409) + 1 sendMessage alert
    assert any(k == "control.stale_dropped" for k, _ in journal.events)
    assert any(k == "control.poll_error" for k, _ in journal.events)
    for _, payload in journal.events:
        assert "tok_secret_123" not in json.dumps(payload)


@given(
    cmds=st.lists(
        st.sampled_from(["/pause", "/resume", "/confirm", "/status"]),
        min_size=1,
        max_size=15,
    )
)
@settings(max_examples=25, deadline=None)
def test_property_risk_never_less_restrictive_without_confirm(
    tmp_path_factory: pytest.TempPathFactory,
    cmds: list[str],
) -> None:
    tmp_path = tmp_path_factory.mktemp("prop")
    clk = _FakeClock()
    svc, _, rs, _, _, _ = _make_service(tmp_path, clock=clk)
    prev_blocked = rs.effective_action()[0] is not None
    pending_resume = False
    for i, text in enumerate(cmds, start=1):
        svc.handle(Command(i, "12345", text, clk.now()))
        was_pending = pending_resume
        if text == "/resume":
            pending_resume = True
        elif text in ("/pause", "/confirm"):
            pending_resume = False
        now_blocked = rs.effective_action()[0] is not None
        if prev_blocked and not now_blocked:
            assert text == "/confirm" and was_pending
        prev_blocked = now_blocked


def test_results_compare_missing_run_no_table(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(
        app, ["--root", str(tmp_path), "results", "compare", "nosuchrun1", "nosuchrun2"]
    )
    assert res.exit_code != 0
    assert "hashes equal" not in res.stdout
    assert "Run directory not found" in res.stdout or "Run directory not found" in res.stderr
