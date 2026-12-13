"""Tests for M7-2b CP1: Telegram HTML escaping, strict entity transport, and 400 fallback."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from plugins.notifiers.telegram.client import TelegramClient
from plugins.notifiers.telegram.plugin import TelegramNotifierPlugin, html_bold

from algodesk.api import (
    Command,
    FeedStatus,
    Fill,
    InstrumentId,
    Message,
    Mode,
    PluginManifest,
    Side,
)
from algodesk.api.protocols import LoginRequest, SystemClock
from algodesk.api.scrub import Scrubber
from algodesk.engine.control import ControlService
from algodesk.engine.events import Signal
from algodesk.engine.notify import NotifyBridge
from algodesk.ops.context import build_context
from algodesk.ops.login_ceremony import LoginCeremony

_ALLOWED_TAGS = {"b", "i", "u", "s", "code", "pre", "a", "strong", "em"}
_ENTITY_RE = re.compile(r"^&(lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);")


def _validate_telegram_html(text: str) -> str | None:
    """Mimic Telegram Bot API HTML entity parser; return error description or None if valid."""
    stack: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "&":
            if not _ENTITY_RE.match(text[i:]):
                return f"Bad Request: can't parse entities: Invalid entity at byte offset {i}"
            i += 1
            continue
        if ch == "<":
            close_idx = text.find(">", i + 1)
            if close_idx == -1:
                return f"Bad Request: can't parse entities: Unclosed '<' at byte offset {i}"
            tag_body = text[i + 1 : close_idx].strip()
            if not tag_body:
                return f"Bad Request: can't parse entities: Empty tag at byte offset {i}"
            is_close = tag_body.startswith("/")
            raw_name = tag_body[1:].strip() if is_close else tag_body
            tag_name = raw_name.split()[0].lower()
            if tag_name not in _ALLOWED_TAGS:
                return (
                    f'Bad Request: can\'t parse entities: Unsupported start tag "{tag_body}" '
                    f"at byte offset {i}"
                )
            if is_close:
                if not stack or stack[-1] != tag_name:
                    return (
                        f"Bad Request: can't parse entities: Unexpected end tag </{tag_name}> "
                        f"at byte offset {i}"
                    )
                stack.pop()
            else:
                stack.append(tag_name)
            i = close_idx + 1
            continue
        i += 1
    if stack:
        return f"Bad Request: can't parse entities: Unclosed start tag <{stack[-1]}>"
    return None


class _StrictTelegramTransport(httpx.BaseTransport):
    """Fake Telegram transport enforcing strict HTML entity validation."""

    def __init__(self, *, force_400_plain: bool = False) -> None:
        self.requests: list[dict[str, Any]] = []
        self.force_400_plain = force_400_plain

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8")) if request.content else {}
        self.requests.append(payload)
        parse_mode = payload.get("parse_mode")
        text = str(payload.get("text", ""))
        if parse_mode == "HTML":
            err = _validate_telegram_html(text)
            if err is not None:
                return httpx.Response(
                    400,
                    json={"ok": False, "error_code": 400, "description": err},
                )
        elif self.force_400_plain:
            return httpx.Response(
                400,
                json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"},
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.requests)}})


class _MemorySecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, name: str) -> str:
        return self._data[name]


class _ListJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def append(self, kind: str, payload: dict[str, object], *, durable: bool = False) -> int:
        self.events.append((kind, dict(payload)))
        return len(self.events)


def _make_plugin(
    transport: httpx.BaseTransport,
    *,
    journal: _ListJournal | None = None,
    scrubber: Scrubber | None = None,
    token: str = "123456:fake-bot-token",  # fake-secret
    chat_id: str = "999888777",
) -> TelegramNotifierPlugin:
    manifest = PluginManifest(
        name="telegram",
        kind="notifier",  # type: ignore[arg-type]
        version="0.1.0",
        api_version=1,
        entry="plugin:TelegramNotifierPlugin",
        capabilities={"alerts": True, "reports": True, "commands": True},
    )
    sec = _MemorySecrets({"telegram_bot_token": token, "telegram_chat_id": chat_id})
    ctx = build_context(
        Mode.RESEARCH,
        run_id="test_tg",
        secrets=sec,
        journal=journal,
        scrubber=scrubber,
    )
    return TelegramNotifierPlugin(
        manifest,
        config={"bot_token": "secret:telegram_bot_token", "chat_id": "secret:telegram_chat_id"},
        ctx=ctx,
        http_transport=transport,
    )


def test_html_bold_escapes_dynamic_content() -> None:
    out = html_bold("Risk <high> & </b>")
    assert out == "<b>Risk &lt;high&gt; &amp; &lt;/b&gt;</b>"
    assert _validate_telegram_html(out) is None


def test_strict_transport_rejects_unescaped_html_and_accepts_escaped() -> None:
    tp = _StrictTelegramTransport()
    assert _validate_telegram_html("send <redirect_url_or_request_token>") is not None
    assert _validate_telegram_html("<b>OK</b> &lt;tag&gt; &amp;") is None
    assert tp.requests == []


def test_all_platform_message_templates_deliver_with_hostile_values() -> None:
    tp = _StrictTelegramTransport()
    plugin = _make_plugin(tp)
    hostile = "<redirect_url_or_request_token> & </b> <script>alert(1)</script> ₹1,234.56 🚀 " + (
        "x" * 200
    )
    try:
        # 1. LoginCeremony link & help & broker rejection
        class _FakeAuth:
            def token_storage_mode(self) -> str:
                return "day"

            def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
                return False, None

            def begin(self) -> LoginRequest:
                return LoginRequest(
                    url="https://kite.zerodha.com/connect/login?v=3&api_key=abc&state=s1",
                    state="s1",
                    instructions="open",
                )

            def complete(self, req_token: str, *, store: bool = True) -> Any:
                raise RuntimeError(f"rejected <bad> & {hostile}")

        ceremony = LoginCeremony(
            auth_flow=_FakeAuth(),
            parse_manual_fn=lambda raw, expected_state=None: "tok123",
        )
        ok_link, err_link = plugin.send_sync(
            Message(title="Zerodha Login", text=ceremony.start(), severity="INFO")
        )
        assert ok_link, err_link
        ok_help, err_help = plugin.send_sync(
            Message(text=ceremony.handle_command([]), severity="INFO")
        )
        assert ok_help, err_help
        ok_rej, err_rej = plugin.send_sync(Message(text=ceremony.submit("tok123"), severity="INFO"))
        assert ok_rej, err_rej

        # 2. ControlService replies (help, param set ->, flatten, status)
        class _FakeParams:
            def names(self) -> list[str]:
                return ["risk.max_loss"]

            def get(self, name: str) -> Any:
                return 100

            def classify_change(self, name: str, val: Any) -> str:
                return "tighten"

            def set(self, name: str, val: Any, **kw: Any) -> Any:
                return type("R", (), {"new_value": val})()

        ctrl = ControlService(
            allowed_chat_id="999888777",
            mode=Mode.PAPER,
            params=_FakeParams(),
            status_fn=lambda: f"Status {hostile}",
            now_fn=lambda: datetime.now(UTC),
        )
        for cmd_text in ["/help", "/status", "/param set risk.max_loss 50", "/login"]:
            reply = ctrl.handle(
                Command(update_id=1, chat_id="999888777", text=cmd_text, ts=datetime.now(UTC))
            )
            assert reply is not None
            ok_c, err_c = plugin.send_sync(Message(text=reply, severity="INFO"))
            assert ok_c, err_c

        # 3. NotifyBridge high-level alert methods
        class _SyncPlugin:
            def __init__(self, p: TelegramNotifierPlugin) -> None:
                self._p = p

            def send(self, message: Message) -> None:
                ok, err = self._p.send_sync(message)
                assert ok, f"Failed for {message.title}: {err}"

        n = NotifyBridge(notifiers=[_SyncPlugin(plugin)], clock=SystemClock())
        n.notify_session_start(hostile, "paper", 3, warnings=[hostile])
        n.notify_feed_status(
            FeedStatus(state="disconnected", ts=datetime.now(UTC), details=hostile)
        )
        n.notify_signal(
            Signal(
                strategy_id=hostile,
                instrument=InstrumentId("NSE:EQ:RELIANCE<1>"),
                signal_type="BUY",
                ts=datetime.now(UTC),
            )
        )
        n.notify_fill(
            Fill(
                fill_id="f1",
                client_ref="o1",
                instrument=InstrumentId("NSE:EQ:RELIANCE&CO"),
                side=Side.BUY,
                qty=10,
                price=Decimal("100.5"),
                ts=datetime.now(UTC),
            )
        )
        n.record_risk_rejection(hostile, hostile)
        n.notify_risk_summary()
        n.notify_killswitch_change(True, hostile)
        n.notify_risk_state(
            rule=hostile, action="warn", reason=f"loss > limit & {hostile}", target=hostile
        )
        n.notify_risk_digest(f"Digest: {hostile}")
        n.notify_risk_cleared(rules=[hostile], session_date="2026-12-13")
        n.notify_unfilled_order(client_ref=hostile, instrument="NSE:EQ:TCS<T>", age_s=12.0)
        n.notify_error(hostile, source=hostile)
        n.notify_heartbeat(hostile)
        n.notify_daily_summary(f"PnL: {hostile}")

        # 4. Strategy error & poll error templates
        ok_s, err_s = plugin.send_sync(
            Message(
                title=f"Strategy Error: {hostile}",
                text=f"Hook on_bar: {hostile}",
                severity="warning",
            )
        )
        assert ok_s, err_s
        ok_p, err_p = plugin.send_sync(
            Message(title="Telegram Poll Error", text=f"Error: {hostile}", severity="WARNING")
        )
        assert ok_p, err_p

        # Every request succeeded on the FIRST attempt in HTML mode (no 400 fallback needed!)
        assert all(r.get("parse_mode") == "HTML" for r in tp.requests)
    finally:
        plugin.close()


def test_400_cant_parse_entities_resends_once_as_plain_text() -> None:
    tp = _StrictTelegramTransport()
    client = TelegramClient(
        bot_token="123456:fake-bot-token",  # fake-secret
        chat_id="999",
        parse_mode="HTML",
        http_transport=tp,
    )
    try:
        # Bypass _format_message to trigger raw 400 can't parse entities
        ok, err = client.send_direct_with_reason("raw <bad_tag> text")
        assert ok is True
        assert err is None
        assert len(tp.requests) == 2
        assert tp.requests[0].get("parse_mode") == "HTML"
        assert "parse_mode" not in tp.requests[1]
        assert tp.requests[1]["text"] == "raw <bad_tag> text"
    finally:
        client.close()


def test_400_fallback_both_fail_journals_alert_failed_without_token_or_body() -> None:
    tp = _StrictTelegramTransport(force_400_plain=True)
    journal = _ListJournal()
    plugin = _make_plugin(tp, journal=journal)
    try:
        assert plugin._client is not None
        ok, err = plugin._client.send_direct_with_reason(
            "secret body <bad_tag> 123456:fake-bot-token"
        )
        assert ok is False
        assert err is not None
        failed_events = [e for e in journal.events if e[0] == "alert.failed"]
        assert len(failed_events) == 1
        payload = failed_events[0][1]
        assert "reason" in payload
        assert "secret body" not in str(payload)
        assert "123456:fake-bot-token" not in str(payload)
    finally:
        plugin.close()


def test_non_entity_400_does_not_resend_and_journals_alert_failed() -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )

    journal = _ListJournal()
    plugin = _make_plugin(httpx.MockTransport(handler), journal=journal)
    try:
        ok, err = plugin.send_sync(Message(title="T", text="hello"))
        assert ok is False
        assert err is not None
        assert len(calls) == 1
        assert any(k == "alert.failed" for k, _ in journal.events)
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("title", "text"),
    [
        (
            "Zerodha Login",
            "Open link:\nhttps://kite.zerodha.com/connect/login?v=3&a=1\n"
            "Then send: /login zerodha <redirect_url_or_request_token>",
        ),
        ("", "Usage: /login zerodha [force|<url_or_token>] | /login status | /login cancel"),
        ("", "Zerodha rejected the login (<err> & </b>). Start again with /login zerodha"),
        (
            "",
            "Commands: /status /positions /report /pause [s] /resume [s] "
            "/flatten [inst] /confirm /killswitch on /param show|set /login",
        ),
        ("", "Updated risk.max_loss: 100 -> 50 & <ok>"),
        ("", "Flatten plan [NSE:EQ:TCS<1>:BUY:10(MIS)]. Send /confirm within 60s to execute."),
        ("Trade Fill", "Filled BUY 10 NSE:EQ:RELIANCE&CO @ ₹100.50"),
        ("Risk WARN: max_loss", "loss > limit & <tag>"),
        ("System Error", "[oms<1>] Timeout > 5s & retry </b>"),
        (
            "Strategy Error: s<1>",
            "Strategy s<1> encountered error in on_bar: x < y & z > 0. Hook isolated.",
        ),
    ],
    ids=[
        "login_link",
        "login_help",
        "login_reject",
        "control_help",
        "control_param_set",
        "control_flatten",
        "notify_fill",
        "notify_risk_state",
        "notify_error",
        "strategy_error",
    ],
)
def test_hostile_platform_template_delivers_in_html_mode(title: str, text: str) -> None:
    tp = _StrictTelegramTransport()
    plugin = _make_plugin(tp)
    try:
        ok, err = plugin.send_sync(Message(title=title, text=text, severity="WARNING"))
        assert ok is True, err
        assert len(tp.requests) == 1
        assert tp.requests[0].get("parse_mode") == "HTML"
    finally:
        plugin.close()


def test_html_escape_handles_ampersand_before_angle_brackets() -> None:
    tp = _StrictTelegramTransport()
    plugin = _make_plugin(tp)
    try:
        ok, err = plugin.send_sync(Message(title="A&B", text="x & <y> &amp;"))
        assert ok is True, err
        sent = tp.requests[0]["text"]
        assert "<b>A&amp;B</b>" in sent
        assert "x &amp; &lt;y&gt; &amp;amp;" in sent
    finally:
        plugin.close()


def test_plain_text_parse_mode_does_not_escape_or_wrap_bold() -> None:
    tp = _StrictTelegramTransport()
    manifest = PluginManifest(
        name="telegram",
        kind="notifier",  # type: ignore[arg-type]
        version="0.1.0",
        api_version=1,
        entry="plugin:TelegramNotifierPlugin",
        capabilities={"alerts": True, "reports": True, "commands": True},
    )
    sec = _MemorySecrets(
        {"telegram_bot_token": "123:fake", "telegram_chat_id": "999"}  # fake-secret
    )
    ctx = build_context(Mode.RESEARCH, run_id="test_plain", secrets=sec)
    plugin = TelegramNotifierPlugin(
        manifest,
        config={
            "bot_token": "secret:telegram_bot_token",
            "chat_id": "secret:telegram_chat_id",
            "parse_mode": "",
        },
        ctx=ctx,
        http_transport=tp,
    )
    try:
        ok, err = plugin.send_sync(Message(title="T", text="<raw> & text"))
        assert ok is True, err
        assert "parse_mode" not in tp.requests[0]
        assert "<b>" not in tp.requests[0]["text"]
        assert "<raw> & text" in tp.requests[0]["text"]
    finally:
        plugin.close()


def test_secret_and_token_never_appear_in_sent_text_or_journal() -> None:
    tp = _StrictTelegramTransport(force_400_plain=True)
    journal = _ListJournal()
    scrubber = Scrubber()
    api_secret = "super_secret_zerodha_key_xyz"  # fake-secret
    bot_token = "987654:fake-bot-token"  # fake-secret
    scrubber.register(api_secret)
    plugin = _make_plugin(tp, journal=journal, scrubber=scrubber, token=bot_token)
    try:
        # 1. Sent text scrubs both bot_token and registered api_secret
        plugin.send_sync(
            Message(
                title=f"Err {api_secret}",
                text=f"Failed with {api_secret} and {bot_token} <bad>",
                severity="CRITICAL",
            )
        )
        for req in tp.requests:
            assert api_secret not in req["text"]
            assert bot_token not in req["text"]

        # 2. Failure journal scrubs both bot_token and api_secret
        assert plugin._client is not None
        plugin._client._notify_failure(f"HTTP 400 /bot{bot_token}/sendMessage secret={api_secret}")
        for _, payload in journal.events:
            assert api_secret not in str(payload)
            assert bot_token not in str(payload)
    finally:
        plugin.close()
