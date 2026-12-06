"""Comprehensive tests for ControlService, Telegram poller, doctor state, and properties (M5-3b)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from plugins.notifiers.telegram.plugin import TelegramNotifierPlugin
from typer.testing import CliRunner

from algodesk.api import Command, Mode, NotSupported, PluginContext, PluginManifest
from algodesk.api.scrub import Scrubber
from algodesk.cli.app import app
from algodesk.engine.control import ControlService
from algodesk.ops.checks import resolve_control_state
from algodesk.params.registry import ParamRegistry
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import ResetRule, RiskState, Scope, TripAction, TripPolicy


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any], durable: bool = True) -> None:
        self.events.append((kind, payload))


class _FakeNotifier:
    def __init__(self, *, should_raise: bool = False) -> None:
        self.sent: list[str] = []
        self.should_raise = should_raise

    def send(self, msg: Any) -> None:
        if self.should_raise:
            raise RuntimeError("delivery down")
        self.sent.append(msg.text)


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 6, 9, 30, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


class _FakeSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def names(self) -> list[str]:
        return list(self._data.keys())


def _build_control(
    tmp_path: Path,
    *,
    mode: Mode = Mode.PAPER,
    clock: _FakeClock | None = None,
    status_text: str = "Mode: paper | State: RUNNING",
    positions_text: str = "NSE:EQ:RELIANCE: +10",
    report_text: str = "Run: demo | Net P&L: 100.00",
    scrubber: Scrubber | None = None,
    notifier_raises: bool = False,
) -> tuple[ControlService, _FakeJournal, RiskState, KillSwitch, _FakeNotifier, ParamRegistry]:
    clk = clock or _FakeClock()
    journal = _FakeJournal()
    rs = RiskState(tmp_path / "risk_state.json", in_memory=True, clock=clk, journal=journal)
    ks = KillSwitch(tmp_path / "ks.json", journal=journal, clock=clk, in_memory=True)
    notifier = _FakeNotifier(should_raise=notifier_raises)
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
        status_fn=lambda: status_text,
        positions_fn=lambda: positions_text,
        report_fn=lambda: report_text,
        now_fn=clk.now,
        seq_fn=lambda: 77,
        scrubber=scrubber,
    )
    return svc, journal, rs, ks, notifier, reg


def _tg_manifest(*, commands: bool = True) -> PluginManifest:
    return PluginManifest(
        api_version=1,
        name="telegram",
        version="0.1.0",
        kind="notifier",  # type: ignore[arg-type]
        entry="plugins.notifiers.telegram.plugin:TelegramNotifierPlugin",
        capabilities={"alerts": True, "reports": True, "commands": commands},
    )


def test_control_enabled_default_is_true(tmp_path: Path) -> None:
    reg = ParamRegistry(tmp_path / "params.db", mode=Mode.PAPER)
    reg.load_defaults(Path("config/params"))
    assert reg.get("control.enabled") is True


def test_resolve_control_state_matrix(tmp_path: Path) -> None:
    reg = ParamRegistry(tmp_path / "params.db", mode=Mode.PAPER)
    reg.load_defaults(Path("config/params"))
    both = _FakeSecrets({"telegram_bot_token": "123:abc", "telegram_chat_id": "999"})
    only_tok = _FakeSecrets({"telegram_bot_token": "123:abc"})
    only_chat = _FakeSecrets({"telegram_chat_id": "999"})

    ok, reason, _ = resolve_control_state(reg, both, Mode.PAPER)
    assert ok is True and reason == "enabled"

    ok_live, _, _ = resolve_control_state(reg, both, Mode.LIVE)
    assert ok_live is True

    ok_bt, r_bt, _ = resolve_control_state(reg, both, Mode.BACKTEST)
    assert ok_bt is False and "backtest" in r_bt

    ok_rep, r_rep, _ = resolve_control_state(reg, both, "replay")
    assert ok_rep is False and "replay" in r_rep

    ok_tok, r_tok, _ = resolve_control_state(reg, only_tok, Mode.PAPER)
    assert ok_tok is False and "telegram_chat_id" in r_tok

    ok_chat, r_chat, _ = resolve_control_state(reg, only_chat, Mode.PAPER)
    assert ok_chat is False and "telegram_bot_token" in r_chat

    reg.set("control.enabled", False, by="cli", reason="disable for test")
    ok_off, r_off, _ = resolve_control_state(reg, both, Mode.PAPER)
    assert ok_off is False and "control.enabled=false" in r_off


def test_doctor_control_telegram_json_no_network_no_secrets(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _SecretVault:
        def get(self, name: str) -> str:
            return "999:SUPER_SECRET_BOT_TOKEN" if "token" in name else "888777666"

        def names(self) -> list[str]:
            return ["telegram_bot_token", "telegram_chat_id"]

    monkeypatch.setattr("algodesk.ops.checks._resolve_doctor_secrets", lambda rt: _SecretVault())
    cli = CliRunner()
    res = cli.invoke(
        app, ["--root", str(tmp_project), "doctor", "--only", "control.telegram", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    msg = data["results"][0]["message"]
    assert "enabled" in msg.lower()
    assert "SUPER_SECRET_BOT_TOKEN" not in res.stdout
    assert "888777666" not in res.stdout


def test_doctor_control_telegram_disabled_reason(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("algodesk.ops.checks._resolve_doctor_secrets", lambda rt: _FakeSecrets({}))
    cli = CliRunner()
    res = cli.invoke(
        app, ["--root", str(tmp_project), "doctor", "--only", "control.telegram", "--json"]
    )
    assert res.exit_code == 1
    data = json.loads(res.stdout)
    msg = data["results"][0]["message"]
    assert "disabled" in msg.lower()
    assert "telegram_bot_token" in msg
    assert "telegram_chat_id" in msg


def test_foreign_chat_gets_no_reply_and_control_rejected(tmp_path: Path) -> None:
    svc, journal, rs, ks, notifier, _ = _build_control(tmp_path)
    ts = datetime(2026, 12, 6, 9, 30, tzinfo=UTC)
    for text in ("/status", "/pause", "/killswitch on"):
        assert svc.handle(Command(10, "777777", text, ts)) is None
    assert notifier.sent == []
    assert rs.effective_action()[0] is None
    assert not ks.is_active()
    rej = [p for k, p in journal.events if k == "control.rejected"]
    assert len(rej) == 3
    assert all(p["reason"] == "unauthorized_chat" for p in rej)


def test_live_mode_accepts_commands(tmp_path: Path) -> None:
    svc, journal, _, _, notifier, _ = _build_control(tmp_path, mode=Mode.LIVE)
    reply = svc.handle(Command(1, "12345", "/status", datetime(2026, 12, 6, 9, 30, tzinfo=UTC)))
    assert reply is not None and "RUNNING" in reply
    assert len(notifier.sent) == 1
    assert any(k == "control.command" for k, _ in journal.events)


def test_each_command_reply_max_6_lines_and_effects(tmp_path: Path) -> None:
    long_pos = "\n".join(f"NSE:EQ:SYM{i}: +10" for i in range(15))
    clk = _FakeClock()
    svc, journal, rs, ks, notifier, reg = _build_control(
        tmp_path, clock=clk, positions_text=long_pos
    )
    for text in ("/status", "/positions", "/report", "/param show risk.monitor."):
        reply = svc.handle(Command(1, "12345", text, clk.now()))
        assert reply is not None
        assert len(reply.splitlines()) <= 6

    # /pause global vs /pause strat
    r_p = svc.handle(Command(2, "12345", "/pause strat_a", clk.now())) or ""
    assert "strat_a" in r_p and len(r_p.splitlines()) <= 6
    assert rs.effective_action(strategy="strat_a")[0] == TripAction.BLOCK_ENTRIES
    assert rs.effective_action(strategy="strat_b")[0] is None

    # /resume strat_a without confirm keeps pause
    r_res = svc.handle(Command(3, "12345", "/resume strat_a", clk.now())) or ""
    assert "/confirm" in r_res
    assert rs.effective_action(strategy="strat_a")[0] == TripAction.BLOCK_ENTRIES

    # /confirm lifts only strat_a
    r_conf = svc.handle(Command(4, "12345", "/confirm", clk.now())) or ""
    assert "Resumed" in r_conf
    assert rs.effective_action(strategy="strat_a")[0] is None

    # Real KillSwitch trip via /killswitch on
    r_ks = svc.handle(Command(5, "12345", "/killswitch on", clk.now())) or ""
    assert "Kill-switch activated" in r_ks
    assert ks.is_active() is True
    assert ks.status()["reason"] == "telegram"
    assert ks.status()["rule"] == "telegram.killswitch"


def test_killswitch_cannot_be_cleared_from_telegram(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, _, _, ks, _, _ = _build_control(tmp_path, clock=clk)
    ks.trip(reason="manual_cli", by="cli", rule="manual")
    for text in (
        "/killswitch off",
        "/killswitch clear",
        "/killswitch reset",
        "/killswitch false",
        "/resume",
        "/confirm",
    ):
        reply = svc.handle(Command(1, "12345", text, clk.now())) or ""
        assert len(reply.splitlines()) <= 6
        assert ks.is_active() is True


def test_confirm_without_resume_and_expiry_boundary(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, _, rs, _, _, _ = _build_control(tmp_path, clock=clk)
    assert "Nothing pending" in (svc.handle(Command(1, "12345", "/confirm", clk.now())) or "")

    svc.handle(Command(2, "12345", "/pause", clk.now()))
    svc.handle(Command(3, "12345", "/resume", clk.now()))
    clk.advance(60.0)
    # Exactly at expires_at (now <= expires_at) succeeds; +61 expires
    assert "Resumed" in (svc.handle(Command(4, "12345", "/confirm", clk.now())) or "")

    svc.handle(Command(5, "12345", "/pause", clk.now()))
    svc.handle(Command(6, "12345", "/resume", clk.now()))
    clk.advance(60.1)
    assert "expired" in (svc.handle(Command(7, "12345", "/confirm", clk.now())) or "").lower()
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES


def test_resume_never_lifts_any_monitor_trip(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, _, rs, _, _, _ = _build_control(tmp_path, clock=clk)
    for rule, reset in (
        ("daily_loss", ResetRule.NEXT_SESSION),
        ("weekly_loss", ResetRule.NEXT_WEEK),
        ("stale_receive", ResetRule.AUTO),
        ("strategy_errors", ResetRule.MANUAL),
    ):
        rs.add_block(
            policy=TripPolicy(action=TripAction.BLOCK_ENTRIES, scope=Scope.GLOBAL, reset=reset),
            rule=rule,
            reason="monitor trip",
            now=clk.now(),
        )
    svc.handle(Command(1, "12345", "/resume", clk.now()))
    reply = svc.handle(Command(2, "12345", "/confirm", clk.now())) or ""
    assert "No manual pause active" in reply
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES
    assert len(rs.active_blocks(now=clk.now())) == 4


def test_param_set_tighten_only_and_refusals(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, journal, _, _, _, reg = _build_control(tmp_path, clock=clk)

    # Tighten down (default is 1.5)
    ok = (
        svc.handle(
            Command(10, "12345", "/param set risk.conservative.daily_loss_limit_pct 1.0", clk.now())
        )
        or ""
    )
    assert "1.0" in ok
    assert reg.get("risk.conservative.daily_loss_limit_pct") == 1.0

    # Loosen refused and names CLI
    ref = (
        svc.handle(
            Command(11, "12345", "/param set risk.conservative.daily_loss_limit_pct 4.0", clk.now())
        )
        or ""
    )
    assert "Refused" in ref and "algodesk param set" in ref
    assert reg.get("risk.conservative.daily_loss_limit_pct") == 1.0

    # Same value (neutral) refused
    same = (
        svc.handle(
            Command(12, "12345", "/param set risk.conservative.daily_loss_limit_pct 1.0", clk.now())
        )
        or ""
    )
    assert "Refused" in same and "algodesk param set" in same

    # tighten="none" param refused
    none_p = svc.handle(Command(13, "12345", "/param set control.enabled false", clk.now())) or ""
    assert "Refused" in none_p and "algodesk param set" in none_p
    assert reg.get("control.enabled") is True

    # Unknown param refused
    unk = svc.handle(Command(14, "12345", "/param set no.such.param 1", clk.now())) or ""
    assert "algodesk param set" in unk

    # Out of bounds refused
    oob = svc.handle(Command(15, "12345", "/param set control.confirm_seconds -5", clk.now())) or ""
    assert "algodesk param set" in oob

    # Unknown prefix in /param show
    show_miss = svc.handle(Command(16, "12345", "/param show nope.", clk.now())) or ""
    assert "No params matching" in show_miss

    # Verify history recorded who="telegram", reason="msg:10"
    hist = reg.history("risk.conservative.daily_loss_limit_pct")
    assert any(h.by == "telegram" and h.reason == "msg:10" for h in hist)


def test_malformed_commands_return_short_help_no_journal(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, journal, rs, ks, notifier, _ = _build_control(tmp_path, clock=clk)
    for bad in ("", "   ", "hello", "/nope", "/param", "/param set onlyone", "/killswitch"):
        reply = svc.handle(Command(1, "12345", bad, clk.now())) or ""
        assert "Commands:" in reply
        assert len(reply.splitlines()) <= 6
    assert [k for k, _ in journal.events if k == "control.command"] == []
    assert rs.effective_action()[0] is None
    assert not ks.is_active()


def test_rate_limit_blocks_excess_and_recovers(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, journal, rs, _, notifier, _ = _build_control(tmp_path, clock=clk)
    for i in range(1, 11):
        r = svc.handle(Command(i, "12345", "/status", clk.now())) or ""
        assert "RUNNING" in r
    # 11th & 12th should hit rate limit; /pause must NOT execute!
    r11 = svc.handle(Command(11, "12345", "/pause", clk.now())) or ""
    r12 = svc.handle(Command(12, "12345", "/pause", clk.now())) or ""
    assert "Rate limit" in r11 and "Rate limit" in r12
    assert rs.effective_action()[0] is None
    # Rate-limit notice reply sent only once in the 60s window
    assert sum(1 for m in notifier.sent if "Rate limit" in m) == 1

    # Advance 61 seconds -> recovers
    clk.advance(61.0)
    r13 = svc.handle(Command(13, "12345", "/pause", clk.now())) or ""
    assert "Paused entries" in r13
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES


def test_notifier_failure_during_reply_never_raises(tmp_path: Path) -> None:
    svc, journal, rs, _, _, _ = _build_control(tmp_path, notifier_raises=True)
    reply = svc.handle(Command(1, "12345", "/pause", datetime(2026, 12, 6, 9, 30, tzinfo=UTC)))
    assert reply is not None and "Paused entries" in reply
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES


def test_secrets_absent_from_logs_journal_and_replies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tok = "99887766:ABC_SECRET_BOT_TOKEN_XYZ"
    chat = "5544332211"
    scrubber = Scrubber()
    scrubber.register(tok)
    scrubber.register(chat)
    svc, journal, _, _, notifier, _ = _build_control(tmp_path, scrubber=scrubber)
    svc._allowed_chat_id = chat

    with caplog.at_level(logging.DEBUG):
        svc.handle(
            Command(
                1, chat, "/param set risk.conservative.daily_loss_limit_pct 1.0", _FakeClock().now()
            )
        )
        svc.handle(Command(2, chat, f"/param show {tok}", _FakeClock().now()))
        svc.handle(Command(3, "other_user", "/status", _FakeClock().now()))
        svc.handle(
            Command(
                4,
                chat,
                "/param set control.confirm_seconds secret:telegram_bot_token",
                _FakeClock().now(),
            )
        )

    for msg in notifier.sent:
        assert tok not in msg
        assert chat not in msg
    for _, payload in journal.events:
        dumped = json.dumps(payload)
        assert tok not in dumped
        assert chat not in dumped
    assert tok not in caplog.text
    assert chat not in caplog.text


def test_poller_401_one_error_one_alert_stops_no_storm(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tok = "112233:TOKEN_401_SECRET"
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if "getUpdates" in request.url.path:
            return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})
        return httpx.Response(200, json={"ok": True})

    journal = _FakeJournal()
    ctx = PluginContext(
        run_id="r401",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": tok, "telegram_chat_id": "12345"}),
        journal=journal,
        scrubber=Scrubber(),
    )
    plugin = TelegramNotifierPlugin(
        _tg_manifest(), ctx=ctx, http_transport=httpx.MockTransport(handler)
    )

    async def _run() -> list[Command]:
        return [c async for c in plugin.commands(max_polls=5)]

    with caplog.at_level(logging.WARNING):
        cmds = asyncio.run(_run())
    plugin.close()

    assert cmds == []
    assert sum(1 for p in calls if "getUpdates" in p) == 1
    errs = [p for k, p in journal.events if k == "control.poll_error"]
    assert len(errs) == 1 and "401" in errs[0]["detail"]
    assert tok not in json.dumps(journal.events)
    assert tok not in caplog.text


def test_poller_transient_timeouts_and_500_backoff_episode_alerts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tok = "445566:SECRET_TIMEOUT_TOKEN"
    now = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    fresh_ts = int(now.timestamp())
    poll_num = 0
    sent_alerts: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_num
        if "sendMessage" in request.url.path:
            body = json.loads(request.content.decode("utf-8"))
            sent_alerts.append(body.get("text", ""))
            return httpx.Response(200, json={"ok": True})
        poll_num += 1
        if poll_num in (1, 2):
            raise httpx.ReadTimeout(
                f"timeout for https://api.telegram.org/bot{tok}/getUpdates", request=request
            )
        if poll_num == 3:
            return httpx.Response(502, text="Bad Gateway")
        if poll_num == 4:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 50,
                            "message": {"chat": {"id": 12345}, "text": "/status", "date": fresh_ts},
                        }
                    ],
                },
            )
        # Second separate outage episode on poll 5 -> should emit a 2nd episode alert/journal
        return httpx.Response(500, text="Server Error")

    journal = _FakeJournal()
    ctx = PluginContext(
        run_id="r_ep",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": tok, "telegram_chat_id": "12345"}),
        journal=journal,
        scrubber=Scrubber(),
    )
    plugin = TelegramNotifierPlugin(
        _tg_manifest(), ctx=ctx, http_transport=httpx.MockTransport(handler)
    )

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def _run() -> list[Command]:
        out: list[Command] = []
        async for c in plugin.commands(now_fn=lambda: now, max_polls=6, sleep_fn=fake_sleep):
            out.append(c)
        return out

    with caplog.at_level(logging.WARNING):
        cmds = asyncio.run(_run())
    # Give outbound worker brief moment to deliver the two alerts over MockTransport
    import time as _t

    _t.sleep(0.05)
    plugin.close()

    assert len(cmds) == 1 and cmds[0].update_id == 50
    # 5 failed polls -> 5 backoff sleeps, strictly increasing base (capped)
    assert len(sleeps) == 5
    assert sleeps[1] > sleeps[0] - 0.5  # jittered exponential growth
    # Exactly 2 poll_error journal entries (outage #1 on polls 1-3, outage #2 on polls 5-6)
    errs = [p for k, p in journal.events if k == "control.poll_error"]
    assert len(errs) == 2
    assert tok not in json.dumps(journal.events)
    assert tok not in caplog.text
    for a in sent_alerts:
        assert tok not in a


def test_poller_offset_advances_and_skips_non_messages_and_duplicates() -> None:
    now = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    fresh = int(now.timestamp())
    seen_offsets: list[str | None] = []
    poll_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_idx
        seen_offsets.append(request.url.params.get("offset"))
        poll_idx += 1
        if poll_idx == 1:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"update_id": 10, "edited_message": {"text": "/pause"}},
                        {
                            "update_id": 11,
                            "message": {"chat": {"id": 12345}, "text": "/status", "date": fresh},
                        },
                        {
                            "update_id": 11,
                            "message": {"chat": {"id": 12345}, "text": "/status", "date": fresh},
                        },
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 11,
                        "message": {"chat": {"id": 12345}, "text": "/status", "date": fresh},
                    },
                    {
                        "update_id": 12,
                        "message": {"chat": {"id": 12345}, "text": "/positions", "date": fresh},
                    },
                ],
            },
        )

    ctx = PluginContext(
        run_id="r_off",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": "tok:1", "telegram_chat_id": "12345"}),
        journal=_FakeJournal(),
    )
    plugin = TelegramNotifierPlugin(
        _tg_manifest(), ctx=ctx, http_transport=httpx.MockTransport(handler)
    )

    async def _run() -> list[Command]:
        return [c async for c in plugin.commands(now_fn=lambda: now, max_polls=2)]

    cmds = asyncio.run(_run())
    plugin.close()
    assert [c.update_id for c in cmds] == [11, 12]
    assert seen_offsets == [None, "12"]


def test_poller_without_commands_capability_raises_not_supported() -> None:
    ctx = PluginContext(
        run_id="r_ns",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": "tok:1", "telegram_chat_id": "12345"}),
        journal=_FakeJournal(),
    )
    plugin = TelegramNotifierPlugin(_tg_manifest(commands=False), ctx=ctx)
    try:
        with pytest.raises(NotSupported):
            plugin.commands()
    finally:
        plugin.close()


@given(
    cmds=st.lists(
        st.sampled_from(
            [
                "/status",
                "/positions",
                "/report",
                "/pause",
                "/pause strat_a",
                "/resume",
                "/resume strat_a",
                "/confirm",
                "/killswitch on",
                "/killswitch off",
                "/param set risk.conservative.daily_loss_limit_pct 1.0",
                "/param set risk.conservative.daily_loss_limit_pct 5.0",
                "bad_cmd",
            ]
        ),
        min_size=1,
        max_size=20,
    ),
    foreign=st.booleans(),
    has_monitor_trip=st.booleans(),
)
@settings(max_examples=30, deadline=None)
def test_property_no_command_sequence_loosens_risk_except_confirmed_manual_resume(
    tmp_path_factory: pytest.TempPathFactory,
    cmds: list[str],
    foreign: bool,
    has_monitor_trip: bool,
) -> None:
    tmp_path = tmp_path_factory.mktemp("prop_ctrl")
    clk = _FakeClock()
    svc, _, rs, ks, _, reg = _build_control(tmp_path, clock=clk)
    if has_monitor_trip:
        rs.add_block(
            policy=TripPolicy(
                action=TripAction.BLOCK_ENTRIES, scope=Scope.GLOBAL, reset=ResetRule.NEXT_SESSION
            ),
            rule="daily_loss",
            reason="loss limit",
            now=clk.now(),
        )

    prev_global = rs.effective_action()[0]
    prev_strat = rs.effective_action(strategy="strat_a")[0]
    prev_ks = ks.is_active()
    prev_limit = float(reg.get("risk.conservative.daily_loss_limit_pct"))
    pending_resume_scope: str | None = None
    has_pending = False

    for i, text in enumerate(cmds, start=1):
        chat = "99999" if (foreign and i % 3 == 0) else "12345"
        svc.handle(Command(i, chat, text, clk.now()))
        if chat == "12345":
            if text == "/resume":
                has_pending = True
                pending_resume_scope = "global"
            elif text == "/resume strat_a":
                has_pending = True
                pending_resume_scope = "strat_a"
            elif text in ("/pause", "/pause strat_a"):
                has_pending = False
                pending_resume_scope = None
                was_pending = False
                was_scope = None
            elif text == "/confirm":
                was_pending = has_pending
                was_scope = pending_resume_scope
                has_pending = False
                pending_resume_scope = None
            else:
                was_pending = False
                was_scope = None
        else:
            was_pending = False
            was_scope = None

        now_global = rs.effective_action()[0]
        now_strat = rs.effective_action(strategy="strat_a")[0]
        now_ks = ks.is_active()
        now_limit = float(reg.get("risk.conservative.daily_loss_limit_pct"))

        # KillSwitch never clears
        if prev_ks:
            assert now_ks is True
        # Param never loosens
        assert now_limit <= prev_limit
        # Monitor trip never lifts
        if has_monitor_trip:
            assert now_global == TripAction.BLOCK_ENTRIES
        # Manual pause lifts ONLY via /confirm after /resume of matching scope
        if prev_global is not None and now_global is None:
            assert text == "/confirm" and was_pending and was_scope == "global"
        if prev_strat is not None and now_strat is None:
            assert text == "/confirm" and was_pending and (was_scope in ("strat_a", "global"))

        prev_global = now_global
        prev_strat = now_strat
        prev_ks = now_ks
        prev_limit = now_limit


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "   ",
        "hello",
        "/unknown",
        "/param",
        "/param show",
        "/param set",
        "/param set a",
        "/param set a b c",
        "/killswitch",
        "/killswitch off",
        "/killswitch clear",
    ],
)
def test_malformed_and_disallowed_commands_matrix(tmp_path: Path, bad_text: str) -> None:
    svc, journal, rs, ks, _, _ = _build_control(tmp_path)
    reply = svc.handle(Command(1, "12345", bad_text, _FakeClock().now())) or ""
    assert "Commands:" in reply
    assert len(reply.splitlines()) <= 6
    assert [k for k, _ in journal.events if k == "control.command"] == []
    assert rs.effective_action()[0] is None
    assert not ks.is_active()


@pytest.mark.parametrize(
    ("cmd_text", "expected_verb"),
    [
        ("/status", "/status"),
        ("/STATUS", "/status"),
        ("/positions", "/positions"),
        ("/report", "/report"),
        ("/pause", "/pause"),
        ("/pause s1", "/pause"),
        ("/resume", "/resume"),
        ("/resume s1", "/resume"),
        ("/confirm", "/confirm"),
        ("/killswitch on", "/killswitch"),
        ("/param show control.", "/param"),
    ],
)
def test_all_accepted_command_verbs_journaled_with_seq(
    tmp_path: Path, cmd_text: str, expected_verb: str
) -> None:
    svc, journal, _, _, _, _ = _build_control(tmp_path)
    reply = svc.handle(Command(9, "12345", cmd_text, _FakeClock().now()))
    assert reply is not None
    assert len(reply.splitlines()) <= 6
    cmds = [p for k, p in journal.events if k == "control.command"]
    assert len(cmds) == 1
    assert cmds[0]["command"] == expected_verb
    assert cmds[0]["seq"] == 77


@pytest.mark.parametrize("status_code", [429, 500, 502, 503])
def test_poller_http_transient_status_backs_off_with_single_episode_alert(
    status_code: int,
) -> None:
    sleeps: list[float] = []
    alerts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "sendMessage" in request.url.path:
            alerts.append(json.loads(request.content.decode("utf-8")).get("text", ""))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(status_code, text="err")

    journal = _FakeJournal()
    ctx = PluginContext(
        run_id="r_http",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": "tok:1", "telegram_chat_id": "12345"}),
        journal=journal,
    )
    plugin = TelegramNotifierPlugin(
        _tg_manifest(), ctx=ctx, http_transport=httpx.MockTransport(handler)
    )

    async def fake_sleep(d: float) -> None:
        sleeps.append(d)

    async def _run() -> list[Command]:
        return [c async for c in plugin.commands(max_polls=3, sleep_fn=fake_sleep)]

    cmds = asyncio.run(_run())
    import time as _t

    _t.sleep(0.03)
    plugin.close()
    assert cmds == []
    assert len(sleeps) == 3
    assert len([k for k, _ in journal.events if k == "control.poll_error"]) == 1
    assert len(alerts) == 1


@pytest.mark.parametrize(
    ("age_s", "expect_dropped"),
    [(0, False), (119, False), (120, False), (121, True), (500, True)],
)
def test_poller_stale_age_boundary(age_s: int, expect_dropped: bool) -> None:
    now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    msg_ts = int((now - timedelta(seconds=age_s)).timestamp())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 1,
                        "message": {"chat": {"id": 12345}, "text": "/resume", "date": msg_ts},
                    }
                ],
            },
        )

    journal = _FakeJournal()
    ctx = PluginContext(
        run_id="r_age",
        mode=Mode.PAPER,
        params={},
        secrets=_FakeSecrets({"telegram_bot_token": "tok:1", "telegram_chat_id": "12345"}),
        journal=journal,
    )
    plugin = TelegramNotifierPlugin(
        _tg_manifest(), ctx=ctx, http_transport=httpx.MockTransport(handler)
    )

    async def _run() -> list[Command]:
        return [c async for c in plugin.commands(now_fn=lambda: now, max_polls=1)]

    cmds = asyncio.run(_run())
    plugin.close()
    if expect_dropped:
        assert cmds == []
        assert any(k == "control.stale_dropped" for k, _ in journal.events)
    else:
        assert len(cmds) == 1


def test_pause_blocks_entry_but_allows_reducing_exit_via_risk_engine(tmp_path: Path) -> None:
    from decimal import Decimal

    from algodesk.api import (
        InstrumentId,
        Level,
        OrderSpec,
        OrderType,
        Position,
        Product,
        Quote,
        Side,
        Validity,
    )
    from algodesk.api.trading import PlaceOrder
    from algodesk.risk.engine import RiskEngine
    from algodesk.risk.view import RiskViewContext

    clk = _FakeClock()
    svc, _, rs, ks, _, reg = _build_control(tmp_path, clock=clk)
    svc.handle(Command(1, "12345", "/pause", clk.now()))

    engine = RiskEngine(killswitch=ks, rules=[], journal=_FakeJournal(), risk_state=rs)
    inst = InstrumentId("NSE:EQ:RELIANCE")
    q = Quote(
        instrument=inst,
        exch_ts=clk.now(),
        recv_ts=clk.now(),
        bids=(Level(price=2499.0, qty=10, orders=1),),
        asks=(Level(price=2501.0, qty=10, orders=1),),
        ltp=2500.0,
        volume=100,
    )
    view = RiskViewContext(
        portfolio=None,
        positions={
            str(inst): Position(
                instrument=inst, qty=10, avg_price=Decimal("2500"), product=Product.MIS
            )
        },
        open_orders=[],
        daily_pnl=Decimal("0"),
        latest_quotes={inst: q},
        params=reg,
        clock=clk,
    )
    entry_intent = PlaceOrder(
        spec=OrderSpec(
            instrument=inst,
            side=Side.BUY,
            qty=5,
            type=OrderType.MARKET,
            product=Product.MIS,
            validity=Validity.DAY,
        ),
    )
    exit_intent = PlaceOrder(
        spec=OrderSpec(
            instrument=inst,
            side=Side.SELL,
            qty=10,
            type=OrderType.MARKET,
            product=Product.MIS,
            validity=Validity.DAY,
        ),
    )
    assert engine.evaluate(entry_intent, view).allow is False
    assert engine.evaluate(exit_intent, view).allow is True


def test_apply_recorded_replays_pause_without_sending_notifications(tmp_path: Path) -> None:
    clk = _FakeClock()
    svc, journal, rs, _, notifier, _ = _build_control(tmp_path, clock=clk)
    res = svc.apply_recorded({"update_id": 88, "command": "/pause", "arguments": []}, clk.now())
    assert res is not None and "Paused entries" in res
    assert rs.effective_action()[0] == TripAction.BLOCK_ENTRIES
    assert notifier.sent == []
    assert any(k == "control.command" for k, _ in journal.events)


def test_results_compare_missing_single_run_fails_cleanly(tmp_project: Path) -> None:
    (tmp_project / "results" / "existing_run").mkdir(parents=True, exist_ok=True)
    cli = CliRunner()
    for a, b in [("existing_run", "missing_b"), ("missing_a", "existing_run")]:
        res = cli.invoke(app, ["--root", str(tmp_project), "results", "compare", a, b])
        assert res.exit_code != 0
        assert "hashes equal" not in res.stdout
        assert "Run directory not found" in res.stdout or "Run directory not found" in res.stderr
