"""Tests for M7-2b CP2: runner login zerodha fail-fast on send error and SIGINT/SIGTERM."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from algodesk.api import Command, Message
from algodesk.api.protocols import LoginRequest
from algodesk.api.scrub import Scrubber
from algodesk.ops.login_ceremony import (
    LoginCeremony,
    run_standalone_zerodha_login,
    run_standalone_zerodha_login_async,
)


class _FakeAuth:
    def token_storage_mode(self) -> str:
        return "day"

    def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
        return False, None

    def begin(self) -> LoginRequest:
        return LoginRequest(
            url="https://kite.zerodha.com/connect/login?v=3&api_key=k&state=s1",
            state="s1",
            instructions="open",
        )


def _make_ceremony(*, scrubber: Scrubber | None = None) -> LoginCeremony:
    return LoginCeremony(
        auth_flow=_FakeAuth(),
        parse_manual_fn=lambda raw, expected_state=None: "tok",
        scrubber=scrubber,
    )


def test_login_send_fails_exits_1_immediately_without_waiting() -> None:
    class _FailingNotifier:
        def __init__(self) -> None:
            self.commands_called = False

        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return False, "HTTP 400: Bad Request / secret_tok_999"

        async def commands(self) -> AsyncIterator[Command]:
            self.commands_called = True
            yield Command(update_id=1, chat_id="123", text="/login", ts=datetime.now(UTC))

    sc = Scrubber()
    sc.register("secret_tok_999")
    notifier = _FailingNotifier()
    lines: list[str] = []
    t0 = time.monotonic()
    rc = run_standalone_zerodha_login(
        _make_ceremony(scrubber=sc),
        notifier,
        allowed_chat_id="123",
        timeout_minutes=5.0,
        echo_fn=lines.append,
    )
    elapsed = time.monotonic() - t0
    assert rc == 1
    assert elapsed < 1.0
    assert notifier.commands_called is False
    joined = "\n".join(lines)
    assert "ERROR:" in joined
    assert "FIX:" in joined
    assert "secret_tok_999" not in joined
    assert "waiting" not in joined.lower()


def test_login_prints_waiting_only_after_delivery_success() -> None:
    events: list[str] = []

    class _SyncOkNotifier:
        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            events.append("send_sync")
            return True, None

        def stop_polling(self) -> None:
            pass

        async def commands(self) -> AsyncIterator[Command]:
            events.append("commands_start")
            if False:
                yield Command(update_id=1, chat_id="123", text="/login", ts=datetime.now(UTC))

    rc = run_standalone_zerodha_login(
        _make_ceremony(),
        _SyncOkNotifier(),
        allowed_chat_id="123",
        timeout_minutes=0.001,
        echo_fn=lambda s: events.append(f"echo:{s}"),
    )
    assert rc == 1
    assert events[0] == "send_sync"
    assert any(e.startswith("echo:") and "waiting" in e.lower() for e in events)
    echo_idx = next(i for i, e in enumerate(events) if e.startswith("echo:"))
    assert echo_idx > 0


def test_login_sigint_during_wait_confirms_offset_and_exits_130() -> None:
    confirmed: list[int] = []
    lines: list[str] = []

    class _SlowNotifier:
        def __init__(self) -> None:
            self.stopped = False

        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return True, None

        def stop_polling(self) -> None:
            self.stopped = True

        def confirm_offset(self, offset: int) -> None:
            confirmed.append(offset)

        async def commands(self) -> AsyncIterator[Command]:
            # Yield one unrelated update so last_update_id is recorded, then wait
            yield Command(update_id=41, chat_id="999", text="/ping", ts=datetime.now(UTC))
            while not self.stopped:
                await asyncio.sleep(0.05)

    async def _run() -> int:
        async def _send_sig() -> None:
            await asyncio.sleep(0.1)
            os.kill(os.getpid(), signal.SIGINT)

        sig_task = asyncio.create_task(_send_sig())
        try:
            return await run_standalone_zerodha_login_async(
                _make_ceremony(),
                _SlowNotifier(),
                allowed_chat_id="123",
                timeout_minutes=5.0,
                echo_fn=lines.append,
            )
        finally:
            await sig_task

    t0 = time.monotonic()
    rc = asyncio.run(_run())
    elapsed = time.monotonic() - t0
    assert rc == 130
    assert elapsed < 2.0
    assert confirmed == [42]
    assert "login cancelled" in lines


def test_login_sigterm_during_wait_confirms_offset_and_exits_0() -> None:
    confirmed: list[int] = []
    lines: list[str] = []

    class _SlowNotifier:
        def __init__(self) -> None:
            self.stopped = False

        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return True, None

        def stop_polling(self) -> None:
            self.stopped = True

        def confirm_offset(self, offset: int) -> None:
            confirmed.append(offset)

        async def commands(self) -> AsyncIterator[Command]:
            yield Command(update_id=99, chat_id="999", text="/ping", ts=datetime.now(UTC))
            while not self.stopped:
                await asyncio.sleep(0.05)

    async def _run() -> int:
        async def _send_sig() -> None:
            await asyncio.sleep(0.1)
            os.kill(os.getpid(), signal.SIGTERM)

        sig_task = asyncio.create_task(_send_sig())
        try:
            return await run_standalone_zerodha_login_async(
                _make_ceremony(),
                _SlowNotifier(),
                allowed_chat_id="123",
                timeout_minutes=5.0,
                echo_fn=lines.append,
            )
        finally:
            await sig_task

    t0 = time.monotonic()
    rc = asyncio.run(_run())
    elapsed = time.monotonic() - t0
    assert rc == 0
    assert elapsed < 2.0
    assert confirmed == [100]
    assert "login cancelled" in lines


def test_login_send_sync_with_real_telegram_plugin_400_exits_1_immediately() -> None:
    import httpx
    from plugins.notifiers.telegram.plugin import TelegramNotifierPlugin

    from algodesk.api import Mode, PluginManifest
    from algodesk.ops.context import build_context

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )

    class _MemSec:
        def get(self, name: str) -> str:
            return "12345:fake-tok" if "token" in name else "999"  # fake-secret

    manifest = PluginManifest(
        name="telegram",
        kind="notifier",  # type: ignore[arg-type]
        version="0.1.0",
        api_version=1,
        entry="plugin:TelegramNotifierPlugin",
        capabilities={"alerts": True, "reports": True, "commands": True},
    )
    ctx = build_context(Mode.RESEARCH, run_id="test_fail", secrets=_MemSec())
    plugin = TelegramNotifierPlugin(
        manifest, config={}, ctx=ctx, http_transport=httpx.MockTransport(handler)
    )
    lines: list[str] = []
    try:
        rc = run_standalone_zerodha_login(
            _make_ceremony(),
            plugin,
            allowed_chat_id="999",
            timeout_minutes=5.0,
            echo_fn=lines.append,
        )
        assert rc == 1
        assert any("ERROR:" in ln for ln in lines)
        assert any("FIX:" in ln for ln in lines)
        assert not any("waiting" in ln.lower() for ln in lines)
    finally:
        plugin.close()


def test_login_ceremony_already_valid_exits_0_after_delivery() -> None:
    class _ValidAuth(_FakeAuth):
        def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
            from algodesk.api.protocols import AuthSession

            return True, AuthSession(token="tok", expires_at=datetime.now(UTC), user_id="AB1234")

    class _SyncNotifier:
        def __init__(self) -> None:
            self.sent: list[Message] = []

        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            self.sent.append(msg)
            return True, None

    ceremony = LoginCeremony(
        auth_flow=_ValidAuth(), parse_manual_fn=lambda r, expected_state=None: "t"
    )
    n = _SyncNotifier()
    rc = run_standalone_zerodha_login(ceremony, n, allowed_chat_id="123")
    assert rc == 0
    assert len(n.sent) == 1
    assert "already valid" in n.sent[0].text


def test_login_ceremony_token_storage_none_exits_1() -> None:
    class _NoneStorageAuth(_FakeAuth):
        def token_storage_mode(self) -> str:
            return "none"

    class _SyncNotifier:
        def __init__(self) -> None:
            self.sent: list[Message] = []

        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            self.sent.append(msg)
            return True, None

    ceremony = LoginCeremony(
        auth_flow=_NoneStorageAuth(), parse_manual_fn=lambda r, expected_state=None: "t"
    )
    n = _SyncNotifier()
    rc = run_standalone_zerodha_login(ceremony, n, allowed_chat_id="123")
    assert rc == 1
    assert len(n.sent) == 1
    assert "token_storage is 'none'" in n.sent[0].text
