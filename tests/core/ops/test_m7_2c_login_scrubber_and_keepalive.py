"""Tests for M7-2c: narrow api_key exemption in login links, keepalive status, and SIGHUP."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sqlite3
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.api import Command, Message, Mode, ParamError
from algodesk.api.scrub import Scrubber
from algodesk.cli.app import app
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.logs.setup import ScrubbingFilter
from algodesk.ops.context import build_context
from algodesk.ops.login_ceremony import (
    LoginCeremony,
    _extract_api_key,
    _format_remaining,
    load_zerodha_auth_flow,
    run_standalone_zerodha_login,
    run_standalone_zerodha_login_async,
)
from algodesk.ops.runtime import open_runtime

cli_runner = CliRunner()

FAKE_KEY = "fake_z_api_key_998877"  # fake-secret
FAKE_KEY_32 = "fake_z_api_key_32chars_0123456789abcd"  # fake-secret
FAKE_SEC = "fake_z_api_sec_112233"  # fake-secret
FAKE_REQ_TOK = "fake_req_tok_445566"  # fake-secret
FAKE_ACC_TOK = "fake_acc_tok_778899"  # fake-secret
FAKE_BOT_TOK = "123456:fake_bot_token_abc"  # fake-secret
FAKE_CHAT_ID = "9988776655"


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now_dt = start

    def now(self) -> datetime:
        return self.now_dt

    def advance(self, **kwargs: Any) -> None:
        self.now_dt = self.now_dt + timedelta(**kwargs)


class _MemSecrets:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._data: dict[str, str] = dict(initial or {})

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def set(self, name: str, value: str) -> None:
        self._data[name] = value

    def names(self) -> list[str]:
        return list(self._data.keys())


def _make_telegram_notifier(
    rt: Any,
    p_ctx: Any,
    sent_payloads: list[dict[str, Any]],
    *,
    status_code: int = 200,
    error_body: dict[str, Any] | None = None,
) -> Any:
    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        if status_code != 200:
            return httpx.Response(status_code, json=error_body or {"description": "err"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    notifier = rt.plugins.create("notifier", "telegram", config={}, ctx=p_ctx)
    notifier._transport = httpx.MockTransport(_handler)
    notifier._init_client()
    return notifier


_JNL_SETTINGS = JournalSettings(
    flush_interval_ms=50, max_buffer_events=1000, backpressure_timeout_ms=5000
)


def _read_journal_rows(db_path: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(db_path) as conn:
        return list(conn.execute("SELECT kind, payload_json FROM events"))


# ---------------------------------------------------------------------------
# CP1: Scrubber narrow exemption & real Scrubber integration tests
# ---------------------------------------------------------------------------


def test_scrubber_allow_unmasked_exempts_only_scoped_value() -> None:
    sc = Scrubber()
    sc.register(FAKE_KEY)
    sc.register(FAKE_SEC)
    text = (
        f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}"
        f"&api_secret={FAKE_SEC}&redirect_params=state%3Ds1"
    )
    assert FAKE_KEY not in sc.scrub(text)
    assert FAKE_SEC not in sc.scrub(text)

    with sc.allow_unmasked(FAKE_KEY):
        scoped = sc.scrub(text)
        assert f"api_key={FAKE_KEY}" in scoped
        assert FAKE_SEC not in scoped

    # Restored immediately after exiting context
    after = sc.scrub(text)
    assert FAKE_KEY not in after
    assert FAKE_SEC not in after


def test_scrubber_allow_unmasked_handles_32_char_key_and_kv_pattern() -> None:
    sc = Scrubber()
    # Even unregistered 32+ char key would hit both _KEY_VALUE_PATTERN and _BASE64_HEX_32_PATTERN
    url = f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY_32}&redirect_params=x"
    assert FAKE_KEY_32 not in sc.scrub(url)

    with sc.allow_unmasked(FAKE_KEY_32):
        assert FAKE_KEY_32 in sc.scrub(url)

    assert FAKE_KEY_32 not in sc.scrub(url)


def test_scrubber_allow_unmasked_is_thread_local() -> None:
    import threading

    sc = Scrubber()
    sc.register(FAKE_KEY)
    other_thread_result: list[str] = []

    def _worker() -> None:
        other_thread_result.append(sc.scrub(f"api_key={FAKE_KEY}"))

    with sc.allow_unmasked(FAKE_KEY):
        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=2.0)

    assert other_thread_result == ["api_key=***"]


def test_extract_api_key_helper() -> None:
    url = (
        f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}&redirect_params=state%3Dabc"
    )
    assert _extract_api_key(url) == FAKE_KEY
    assert _extract_api_key("https://example.com/no_key") is None


def test_telegram_plugin_allows_unmasked_only_for_flagged_message(tmp_project: Path) -> None:
    sent: list[dict[str, Any]] = []
    with open_runtime(root=tmp_project, ensure=True) as rt:
        sc = Scrubber()
        sec = _MemSecrets(
            {
                "zerodha_api_key": FAKE_KEY,
                "zerodha_api_secret": FAKE_SEC,
                "telegram_bot_token": FAKE_BOT_TOK,
                "telegram_chat_id": FAKE_CHAT_ID,
            }
        )
        p_ctx = build_context(
            Mode.RESEARCH, run_id="t_tg", params=rt.params, secrets=sec, scrubber=sc
        )
        # Trigger registration via ScrubbingSecretReader
        assert p_ctx.secrets.get("zerodha_api_key") == FAKE_KEY
        assert p_ctx.secrets.get("zerodha_api_secret") == FAKE_SEC

        notifier = _make_telegram_notifier(rt, p_ctx, sent)
        try:
            ok1, err1 = notifier.send_sync(
                Message(
                    title="Zerodha Login",
                    text=f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}&s={FAKE_SEC}",
                    severity="INFO",
                    allow_unmasked=(FAKE_KEY,),
                )
            )
            assert ok1 is True and err1 is None
            assert FAKE_KEY in sent[0]["text"]
            assert FAKE_SEC not in sent[0]["text"]

            # Unrelated alert right after MUST mask FAKE_KEY
            ok2, err2 = notifier.send_sync(
                Message(title="Alert", text=f"debug api_key={FAKE_KEY}", severity="WARNING")
            )
            assert ok2 is True and err2 is None
            assert FAKE_KEY not in sent[1]["text"]
        finally:
            notifier.close()


def test_telegram_alert_failed_and_error_text_stay_masked(tmp_project: Path) -> None:
    sent: list[dict[str, Any]] = []
    with open_runtime(root=tmp_project, ensure=True) as rt:
        sc = Scrubber()
        sc.register(FAKE_KEY)
        sec = _MemSecrets(
            {
                "telegram_bot_token": FAKE_BOT_TOK,
                "telegram_chat_id": FAKE_CHAT_ID,
            }
        )
        j_db = tmp_project / "journal_err.db"
        journal = Journal(j_db, settings=_JNL_SETTINGS, scrubber=sc)
        journal.start_run("t_err", Mode.RESEARCH, "cfg_hash", "test_hash")
        try:
            p_ctx = build_context(
                Mode.RESEARCH,
                run_id="t_err",
                params=rt.params,
                secrets=sec,
                scrubber=sc,
                journal=journal,
            )
            notifier = _make_telegram_notifier(
                rt,
                p_ctx,
                sent,
                status_code=400,
                error_body={"description": f"Bad request for {FAKE_KEY}"},
            )
            try:
                ok, err = notifier.send_sync(
                    Message(
                        title="Zerodha Login",
                        text=f"api_key={FAKE_KEY}",
                        allow_unmasked=(FAKE_KEY,),
                    )
                )
                assert ok is False
                assert err is not None
                assert FAKE_KEY not in err
            finally:
                notifier.close()
            journal.flush()
        finally:
            journal.end_run("ok")
            journal.close()

        rows = _read_journal_rows(j_db)
        failed_rows = [r for r in rows if r[0] == "alert.failed"]
        assert failed_rows
        assert FAKE_KEY not in failed_rows[0][1]


def test_login_ceremony_real_scrubber_masks_logs_journal_and_all_secrets(
    tmp_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sent: list[dict[str, Any]] = []
    with open_runtime(root=tmp_project, ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2c")
        sc = Scrubber()
        sec = _MemSecrets(
            {
                "zerodha_api_key": FAKE_KEY,
                "zerodha_api_secret": FAKE_SEC,
                "telegram_bot_token": FAKE_BOT_TOK,
                "telegram_chat_id": FAKE_CHAT_ID,
            }
        )
        j_db = tmp_project / "journal_ceremony.db"
        journal = Journal(j_db, settings=_JNL_SETTINGS, scrubber=sc)
        journal.start_run("t_ceremony", Mode.RESEARCH, "cfg_hash", "test_hash")

        # Attach ScrubbingFilter to root / test logger
        test_logger = logging.getLogger("algodesk.test.m7_2c")
        test_logger.addFilter(ScrubbingFilter(sc))
        caplog.set_level(logging.INFO)

        try:
            p_ctx = build_context(
                Mode.RESEARCH,
                run_id="t_ceremony",
                params=rt.params,
                secrets=sec,
                scrubber=sc,
                journal=journal,
            )
            auth_flow, parse_fn, mask_fn = load_zerodha_auth_flow(rt, p_ctx)

            def _z_handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/session/token"):
                    return httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {"access_token": FAKE_ACC_TOK, "user_id": "AB1234"},
                        },
                    )
                return httpx.Response(404)

            auth_flow._transport = httpx.MockTransport(_z_handler)
            notifier = _make_telegram_notifier(rt, p_ctx, sent)

            ceremony = LoginCeremony(
                auth_flow=auth_flow,
                parse_manual_fn=parse_fn,
                params=rt.params,
                notifier=notifier,
                journal=journal,
                scrubber=sc,
                mask_client_id_fn=mask_fn,
            )

            async def _fake_commands() -> AsyncIterator[Command]:
                # Wait until start() has populated pending_state
                yield Command(
                    update_id=10,
                    chat_id=FAKE_CHAT_ID,
                    text=(
                        f"/login zerodha https://127.0.0.1:8765/callback"
                        f"?request_token={FAKE_REQ_TOK}&state={ceremony.pending_state}"
                    ),
                    ts=datetime.now(UTC),
                )

            notifier.commands = _fake_commands  # type: ignore[method-assign]
            try:
                rc = run_standalone_zerodha_login(
                    ceremony,
                    notifier,
                    allowed_chat_id=FAKE_CHAT_ID,
                    timeout_minutes=5.0,
                )
                assert rc == 0
                # Log something containing secrets after run to prove ScrubbingFilter masks them
                test_logger.info(
                    "after login key=%s sec=%s req=%s acc=%s",
                    FAKE_KEY,
                    FAKE_SEC,
                    FAKE_REQ_TOK,
                    FAKE_ACC_TOK,
                )
                # Send unrelated alert right after
                ok_alert, _ = notifier.send_sync(
                    Message(
                        title="Post",
                        text=f"k={FAKE_KEY} s={FAKE_SEC} r={FAKE_REQ_TOK} a={FAKE_ACC_TOK}",
                    )
                )
                assert ok_alert is True
            finally:
                notifier.close()
            journal.flush()
        finally:
            journal.end_run("ok")
            journal.close()

    # 1. Sent link message contains FAKE_KEY and state, but NO secret/token
    link_body = sent[0]["text"]
    assert f"api_key={FAKE_KEY}" in link_body
    assert "redirect_params=state%3D" in link_body
    for secret in (FAKE_SEC, FAKE_REQ_TOK, FAKE_ACC_TOK):
        assert secret not in link_body

    # 2. Unrelated alert masks FAKE_KEY and all secrets
    post_body = sent[-1]["text"]
    for secret in (FAKE_KEY, FAKE_SEC, FAKE_REQ_TOK, FAKE_ACC_TOK):
        assert secret not in post_body

    # 3. Captured logs mask FAKE_KEY and all secrets, and never contain link message body
    log_text = caplog.text
    assert "Open this link to log in to Zerodha" not in log_text
    for secret in (FAKE_KEY, FAKE_SEC, FAKE_REQ_TOK, FAKE_ACC_TOK):
        assert secret not in log_text

    # 4. Journal rows mask FAKE_KEY and all secrets, and never contain link message body
    j_rows = _read_journal_rows(j_db)
    j_text = json.dumps(j_rows)
    assert "Open this link to log in to Zerodha" not in j_text
    for secret in (FAKE_KEY, FAKE_SEC, FAKE_REQ_TOK, FAKE_ACC_TOK):
        assert secret not in j_text


def test_restart_login_command_keeps_real_api_key_in_new_link(tmp_project: Path) -> None:
    sent: list[dict[str, Any]] = []
    with open_runtime(root=tmp_project, ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2c")
        rt.params.set("runner.login_cooldown_seconds", 0, by="test", reason="m7-2c")
        sc = Scrubber()
        sec = _MemSecrets(
            {
                "zerodha_api_key": FAKE_KEY,
                "zerodha_api_secret": FAKE_SEC,
                "telegram_bot_token": FAKE_BOT_TOK,
                "telegram_chat_id": FAKE_CHAT_ID,
            }
        )
        p_ctx = build_context(
            Mode.RESEARCH, run_id="t_restart", params=rt.params, secrets=sec, scrubber=sc
        )
        auth_flow, parse_fn, mask_fn = load_zerodha_auth_flow(rt, p_ctx)
        notifier = _make_telegram_notifier(rt, p_ctx, sent)
        ceremony = LoginCeremony(
            auth_flow=auth_flow,
            parse_manual_fn=parse_fn,
            params=rt.params,
            notifier=notifier,
            scrubber=sc,
            mask_client_id_fn=mask_fn,
        )

        async def _cmds() -> AsyncIterator[Command]:
            yield Command(
                update_id=1, chat_id=FAKE_CHAT_ID, text="/login zerodha", ts=datetime.now(UTC)
            )
            yield Command(
                update_id=2, chat_id=FAKE_CHAT_ID, text="/login cancel", ts=datetime.now(UTC)
            )
            notifier.stop_polling()

        notifier.commands = _cmds  # type: ignore[method-assign]
        try:
            run_standalone_zerodha_login(
                ceremony, notifier, allowed_chat_id=FAKE_CHAT_ID, timeout_minutes=1.0
            )
        finally:
            notifier.close()

    assert len(sent) >= 2
    assert f"api_key={FAKE_KEY}" in sent[0]["text"]
    assert f"api_key={FAKE_KEY}" in sent[1]["text"]


def test_manual_cli_login_prints_real_api_key_while_logs_mask_it(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sc = Scrubber()
    sec = _MemSecrets(
        {
            "zerodha_api_key": FAKE_KEY,
            "zerodha_api_secret": FAKE_SEC,
        }
    )
    with open_runtime(root=tmp_project, ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2c")

    import algodesk.cli.login_feed as lf_mod
    from algodesk.api.protocols import AuthSession

    monkeypatch.setattr(lf_mod, "_resolve_secrets_provider", lambda *a, **kw: sec)
    orig_build = lf_mod.build_context

    def _patched_build(*args: Any, **kwargs: Any) -> Any:
        kwargs["scrubber"] = sc
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(lf_mod, "build_context", _patched_build)

    # Patch ZerodhaAuthFlow.complete to avoid real HTTP
    orig_load = lf_mod._load_zerodha_auth_flow

    def _patched_load(rt_arg: Any, p_ctx_arg: Any) -> tuple[Any, Any]:
        af, pm = orig_load(rt_arg, p_ctx_arg)
        af.complete = lambda tok, store=True: AuthSession(  # type: ignore[method-assign]
            token=FAKE_ACC_TOK,
            expires_at=datetime.now(UTC) + timedelta(hours=6),
            user_id="AB1234",
        )
        return af, pm

    monkeypatch.setattr(lf_mod, "_load_zerodha_auth_flow", _patched_load)

    test_logger = logging.getLogger("algodesk.test.manual_cli")
    test_logger.addFilter(ScrubbingFilter(sc))
    caplog.set_level(logging.INFO)

    res = cli_runner.invoke(
        app,
        ["--root", str(tmp_project), "login", "zerodha", "--manual"],
        input=f"{FAKE_REQ_TOK}\n",
    )
    assert res.exit_code == 0, res.output
    assert f"api_key={FAKE_KEY}" in res.output
    test_logger.info("manual login event key=%s", FAKE_KEY)
    assert FAKE_KEY not in caplog.text


# ---------------------------------------------------------------------------
# CP2: Keepalive status lines & SIGHUP handling
# ---------------------------------------------------------------------------


def test_runner_login_status_seconds_param_registered(tmp_project: Path) -> None:
    with open_runtime(root=tmp_project, ensure=True) as rt:
        assert int(rt.params.get("runner.login_status_seconds")) == 30
        with pytest.raises(ParamError):
            rt.params.set("runner.login_status_seconds", 4, by="test", reason="low")
        with pytest.raises(ParamError):
            rt.params.set("runner.login_status_seconds", 121, by="test", reason="high")
        rt.params.set("runner.login_status_seconds", 15, by="test", reason="valid")
        assert int(rt.params.get("runner.login_status_seconds")) == 15


def test_format_remaining_helper() -> None:
    assert _format_remaining(440) == "7m20s"
    assert _format_remaining(60) == "1m00s"
    assert _format_remaining(30) == "30s"
    assert _format_remaining(0) == "0s"


def test_keepalive_status_lines_appear_on_fake_clock() -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 3, 0, tzinfo=UTC))

    class _FakeAuth:
        def token_storage_mode(self) -> str:
            return "day"

        def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
            return False, None

        def begin(self) -> Any:
            from algodesk.api.protocols import LoginRequest

            return LoginRequest(
                url=f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}&redirect_params=state%3Ds1",
                state="s1",
            )

    class _SlowNotifier:
        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return True, None

        def stop_polling(self) -> None:
            pass

        async def commands(self) -> AsyncIterator[Command]:
            await asyncio.sleep(0.02)
            clock.advance(seconds=30)
            await asyncio.sleep(0.02)
            clock.advance(seconds=30)
            await asyncio.sleep(0.02)
            clock.advance(minutes=10)
            return
            yield  # pragma: no cover

    ceremony = LoginCeremony(
        auth_flow=_FakeAuth(),
        parse_manual_fn=lambda raw, expected_state=None: "tok",
        now_fn=clock.now,
    )
    lines: list[str] = []
    run_standalone_zerodha_login(
        ceremony,
        _SlowNotifier(),
        allowed_chat_id=FAKE_CHAT_ID,
        timeout_minutes=10.0,
        now_fn=clock.now,
        echo_fn=lines.append,
        status_interval_seconds=0.01,
    )
    status_lines = [ln for ln in lines if ln.startswith("login: waiting, ")]
    assert len(status_lines) >= 2
    assert any(ln.endswith(" left") for ln in status_lines)


def test_sighup_stops_within_2s_confirms_offset_prints_tty_and_exits_0() -> None:
    if not hasattr(signal, "SIGHUP"):
        pytest.skip("SIGHUP not available on this platform")

    class _FakeAuth:
        def token_storage_mode(self) -> str:
            return "day"

        def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
            return False, None

        def begin(self) -> Any:
            from algodesk.api.protocols import LoginRequest

            return LoginRequest(
                url=f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}&redirect_params=state%3Ds1",
                state="s1",
            )

    class _WaitNotifier:
        def __init__(self) -> None:
            self.confirmed_offset: int | None = None
            self.stopped = False

        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return True, None

        def stop_polling(self) -> None:
            self.stopped = True

        def confirm_offset(self, offset: int) -> None:
            self.confirmed_offset = offset

        async def commands(self) -> AsyncIterator[Command]:
            yield Command(update_id=42, chat_id=FAKE_CHAT_ID, text="ignore", ts=datetime.now(UTC))
            await asyncio.sleep(5.0)

    notifier = _WaitNotifier()
    ceremony = LoginCeremony(
        auth_flow=_FakeAuth(),
        parse_manual_fn=lambda raw, expected_state=None: "tok",
    )
    lines: list[str] = []

    async def _run() -> int:
        async def _send_sighup() -> None:
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGHUP)

        killer = asyncio.create_task(_send_sighup())
        try:
            return await run_standalone_zerodha_login_async(
                ceremony,
                notifier,
                allowed_chat_id=FAKE_CHAT_ID,
                timeout_minutes=5.0,
                echo_fn=lines.append,
                isatty_fn=lambda: True,
            )
        finally:
            await killer

    t0 = time.monotonic()
    rc = asyncio.run(_run())
    elapsed = time.monotonic() - t0
    assert rc == 0
    assert elapsed < 2.0
    assert notifier.confirmed_offset == 43
    assert "login cancelled (terminal closed)" in lines


def test_sighup_without_tty_does_not_print_terminal_closed_and_exits_0() -> None:
    if not hasattr(signal, "SIGHUP"):
        pytest.skip("SIGHUP not available on this platform")

    class _FakeAuth:
        def token_storage_mode(self) -> str:
            return "day"

        def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
            return False, None

        def begin(self) -> Any:
            from algodesk.api.protocols import LoginRequest

            return LoginRequest(
                url=f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}&redirect_params=state%3Ds1",
                state="s1",
            )

    class _WaitNotifier:
        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return True, None

        def stop_polling(self) -> None:
            pass

        async def commands(self) -> AsyncIterator[Command]:
            await asyncio.sleep(5.0)
            return
            yield  # pragma: no cover

    ceremony = LoginCeremony(
        auth_flow=_FakeAuth(),
        parse_manual_fn=lambda raw, expected_state=None: "tok",
    )
    lines: list[str] = []

    async def _run() -> int:
        async def _send_sighup() -> None:
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGHUP)

        killer = asyncio.create_task(_send_sighup())
        try:
            return await run_standalone_zerodha_login_async(
                ceremony,
                _WaitNotifier(),
                allowed_chat_id=FAKE_CHAT_ID,
                timeout_minutes=5.0,
                echo_fn=lines.append,
                isatty_fn=lambda: False,
            )
        finally:
            await killer

    rc = asyncio.run(_run())
    assert rc == 0
    assert not any("login cancelled" in ln for ln in lines)


def test_sigint_still_exits_130() -> None:
    class _FakeAuth:
        def token_storage_mode(self) -> str:
            return "day"

        def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
            return False, None

        def begin(self) -> Any:
            from algodesk.api.protocols import LoginRequest

            return LoginRequest(
                url=f"https://kite.zerodha.com/connect/login?v=3&api_key={FAKE_KEY}&redirect_params=state%3Ds1",
                state="s1",
            )

    class _WaitNotifier:
        def send_sync(self, msg: Message) -> tuple[bool, str | None]:
            return True, None

        def stop_polling(self) -> None:
            pass

        async def commands(self) -> AsyncIterator[Command]:
            await asyncio.sleep(5.0)
            return
            yield  # pragma: no cover

    ceremony = LoginCeremony(
        auth_flow=_FakeAuth(),
        parse_manual_fn=lambda raw, expected_state=None: "tok",
    )
    lines: list[str] = []

    async def _run() -> int:
        async def _send_sigint() -> None:
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGINT)

        killer = asyncio.create_task(_send_sigint())
        try:
            return await run_standalone_zerodha_login_async(
                ceremony,
                _WaitNotifier(),
                allowed_chat_id=FAKE_CHAT_ID,
                timeout_minutes=5.0,
                echo_fn=lines.append,
            )
        finally:
            await killer

    rc = asyncio.run(_run())
    assert rc == 130
    assert "login cancelled" in lines


def test_successful_login_stores_token_day_and_exits_0(tmp_project: Path) -> None:
    sent: list[dict[str, Any]] = []
    with open_runtime(root=tmp_project, ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2c")
        sc = Scrubber()
        sec = _MemSecrets(
            {
                "zerodha_api_key": FAKE_KEY,
                "zerodha_api_secret": FAKE_SEC,
                "telegram_bot_token": FAKE_BOT_TOK,
                "telegram_chat_id": FAKE_CHAT_ID,
            }
        )
        p_ctx = build_context(
            Mode.RESEARCH, run_id="t_store", params=rt.params, secrets=sec, scrubber=sc
        )
        auth_flow, parse_fn, mask_fn = load_zerodha_auth_flow(rt, p_ctx)
        auth_flow._transport = httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"access_token": FAKE_ACC_TOK, "user_id": "AB1234"},
                },
            )
        )
        notifier = _make_telegram_notifier(rt, p_ctx, sent)
        ceremony = LoginCeremony(
            auth_flow=auth_flow,
            parse_manual_fn=parse_fn,
            params=rt.params,
            notifier=notifier,
            scrubber=sc,
            mask_client_id_fn=mask_fn,
        )

        async def _cmds() -> AsyncIterator[Command]:
            yield Command(
                update_id=100,
                chat_id=FAKE_CHAT_ID,
                text=(
                    f"/login zerodha https://127.0.0.1:8765/callback"
                    f"?request_token={FAKE_REQ_TOK}&state={ceremony.pending_state}"
                ),
                ts=datetime.now(UTC),
            )

        notifier.commands = _cmds  # type: ignore[method-assign]
        try:
            rc = run_standalone_zerodha_login(
                ceremony, notifier, allowed_chat_id=FAKE_CHAT_ID, timeout_minutes=1.0
            )
        finally:
            notifier.close()

        assert rc == 0
        assert sec.get("zerodha_access_token") == FAKE_ACC_TOK
        assert sec.get("zerodha_access_token_expires")
