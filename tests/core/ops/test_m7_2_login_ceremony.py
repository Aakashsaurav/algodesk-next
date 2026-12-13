"""Tests for M7-2 CP3: Zerodha LoginCeremony, ControlService /login routing, and redaction."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.api import Command, Message, Mode, SafetyViolation
from algodesk.api.scrub import Scrubber
from algodesk.cli.app import app
from algodesk.engine.control import ControlService
from algodesk.ops.context import build_context
from algodesk.ops.login_ceremony import (
    LoginCeremony,
    LoginCeremonyState,
    load_zerodha_auth_flow,
    run_standalone_zerodha_login,
)
from algodesk.ops.runner_morning import run_morning
from algodesk.ops.runtime import open_runtime

cli_runner = CliRunner()

FAKE_KEY = "fake_z_api_key_998877"  # fake-secret
FAKE_SEC = "fake_z_api_sec_112233"  # fake-secret
FAKE_REQ_TOK = "fake_req_tok_445566"  # fake-secret
FAKE_ACC_TOK = "fake_acc_tok_778899"  # fake-secret


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now_dt = start

    def now(self) -> datetime:
        return self.now_dt

    def advance(self, **kwargs: Any) -> None:
        self.now_dt = self.now_dt + timedelta(**kwargs)


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, dict(payload)))


class _FakeNotifier:
    def __init__(self, incoming: list[Command] | None = None) -> None:
        self.sent: list[Message] = []
        self._incoming = list(incoming or [])
        self.stopped = False
        self.confirmed_offset: int | None = None

    def send(self, msg: Message) -> None:
        self.sent.append(msg)

    def stop_polling(self) -> None:
        self.stopped = True

    def confirm_offset(self, offset: int) -> None:
        self.confirmed_offset = offset

    async def commands(self) -> AsyncIterator[Command]:
        for cmd in self._incoming:
            if self.stopped:
                break
            yield cmd


def _setup_live_secrets(rt: Any, main_path: Path, live_path: Path) -> Any:
    ctx = build_context(Mode.RESEARCH, run_id="setup", params=rt.params)
    prov = rt.plugins.create(
        "secrets",
        "file",
        config={
            "path": str(main_path),
            "live_path": str(live_path),
            "allow_live_secrets": True,
        },
        ctx=ctx,
    )
    prov.set("zerodha_api_key", FAKE_KEY)
    prov.set("zerodha_api_secret", FAKE_SEC)
    return prov


def _make_ceremony(
    rt: Any,
    *,
    live_secrets: Any,
    clock: _FakeClock,
    transport: httpx.BaseTransport,
    journal: _FakeJournal | None = None,
    notifier: Any = None,
    scrubber: Scrubber | None = None,
) -> LoginCeremony:
    sc = scrubber or Scrubber()
    p_ctx = build_context(
        Mode.RESEARCH,
        run_id="ceremony",
        params=rt.params,
        secrets=live_secrets,
        scrubber=sc,
    )
    auth_flow, parse_fn, mask_fn = load_zerodha_auth_flow(rt, p_ctx)
    auth_flow._transport = transport
    auth_flow._now_fn = clock.now
    return LoginCeremony(
        auth_flow=auth_flow,
        parse_manual_fn=parse_fn,
        params=rt.params,
        notifier=notifier,
        journal=journal,
        scrubber=sc,
        now_fn=clock.now,
        mask_client_id_fn=mask_fn,
    )


def _ok_transport() -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session/token"):
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"access_token": FAKE_ACC_TOK, "user_id": "AB1234"},
                },
            )
        return httpx.Response(404, json={"status": "error"})

    return httpx.MockTransport(_handler)


def _fail_transport() -> httpx.MockTransport:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"status": "error", "message": "Invalid checksum"})

    return httpx.MockTransport(_handler)


def test_ceremony_full_success_and_redaction(
    tmp_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))  # 09:00 IST
    journal = _FakeJournal()
    scrubber = Scrubber()
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"

    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(
            rt,
            live_secrets=sec,
            clock=clock,
            transport=_ok_transport(),
            journal=journal,
            scrubber=scrubber,
        )
        assert ceremony.state == LoginCeremonyState.IDLE
        assert "not logged in" in ceremony.status()

        ctrl = ControlService(
            allowed_chat_id="1001",
            mode=Mode.LIVE,
            journal=journal,
            params=rt.params,
            now_fn=clock.now,
            scrubber=scrubber,
        )
        ctrl.register_handler("/login", ceremony.handle_command)

        start_reply = ctrl.handle(
            Command(update_id=1, chat_id="1001", text="/login zerodha", ts=clock.now())
        )
        assert start_reply is not None and "https://kite.zerodha.com/connect/login" in start_reply
        assert ceremony.state == LoginCeremonyState.LINK_SENT
        state = ceremony.pending_state
        assert state is not None

        pasted_url = (
            f"http://127.0.0.1:5010/?status=success&request_token={FAKE_REQ_TOK}&state={state}"
        )
        done_reply = ctrl.handle(
            Command(
                update_id=2,
                chat_id="1001",
                text=f"/login zerodha {pasted_url}",
                ts=clock.now(),
            )
        )
        assert done_reply is not None
        assert "AB****" in done_reply
        assert "06:00 IST" in done_reply
        assert ceremony.state == LoginCeremonyState.DONE
        assert sec.get("zerodha_access_token") == FAKE_ACC_TOK

        # Status never leaks token or full client id
        st_reply = ctrl.handle(
            Command(update_id=3, chat_id="1001", text="/login status", ts=clock.now())
        )
        assert st_reply is not None and "valid until 06:00 IST" in st_reply

        # Redaction scan across all journal events, replies, and logs
        all_text = json.dumps(journal.events) + start_reply + done_reply + st_reply + caplog.text
        for secret_val in (FAKE_KEY, FAKE_SEC, FAKE_REQ_TOK, FAKE_ACC_TOK, pasted_url, "AB1234"):
            assert secret_val not in all_text

        ctrl_cmds = [
            p for k, p in journal.events if k == "control.command" and p["command"] == "/login"
        ]
        assert len(ctrl_cmds) == 3
        assert all(c["text"] == "/login zerodha <redacted>" for c in ctrl_cmds)

        attempts = [p for k, p in journal.events if k == "login.attempt"]
        assert len(attempts) == 1
        assert attempts[0]["outcome"] == "success"
        assert attempts[0]["client_id"] == "AB****"


def test_ceremony_wrong_address_then_restart_then_success(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"

    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())

        ceremony.start()
        first_state = ceremony.pending_state
        bad_reply = ceremony.submit("http://127.0.0.1:5010/?status=success")
        assert "No request_token" in bad_reply
        assert "/login zerodha" in bad_reply
        assert ceremony.state == LoginCeremonyState.FAILED
        assert ceremony.pending_state is None

        # Cooldown blocks immediate restart; advance past cooldown
        assert "Please wait" in ceremony.start()
        clock.advance(seconds=11)
        ceremony.start()
        second_state = ceremony.pending_state
        assert second_state is not None and second_state != first_state

        ok_reply = ceremony.submit(
            f"http://127.0.0.1:5010/?status=success&request_token={FAKE_REQ_TOK}&state={second_state}"
        )
        assert "Zerodha login OK" in ok_reply
        assert ceremony.state == LoginCeremonyState.DONE


def test_ceremony_stale_state_expired_cancel_broker_refused_and_storage_none(
    tmp_project: Path,
) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"

    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())

        # token_storage = none refusal
        ref_msg = ceremony.start()
        assert "zerodha.token_storage" in ref_msg
        assert 'algodesk param set zerodha.token_storage day --reason "<why>"' in ref_msg
        assert ceremony.state == LoginCeremonyState.FAILED

        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")

        # Stale state
        ceremony.start()
        stale_reply = ceremony.submit(
            f"http://127.0.0.1:5010/?status=success&request_token={FAKE_REQ_TOK}&state=wrong_state"
        )
        assert "State does not match" in stale_reply
        assert "/login zerodha" in stale_reply
        assert ceremony.pending_state is None

        # Expired link
        clock.advance(seconds=15)
        ceremony.start()
        st = ceremony.pending_state
        clock.advance(minutes=11)
        exp_reply = ceremony.submit(
            f"http://127.0.0.1:5010/?status=success&request_token={FAKE_REQ_TOK}&state={st}"
        )
        assert "expired" in exp_reply.lower()
        assert ceremony.state == LoginCeremonyState.FAILED
        assert ceremony.pending_state is None

        # Cancel
        clock.advance(seconds=15)
        ceremony.start()
        assert ceremony.state == LoginCeremonyState.LINK_SENT
        cancel_reply = ceremony.cancel()
        assert "cancelled" in cancel_reply.lower()
        assert ceremony.state == LoginCeremonyState.IDLE
        assert ceremony.pending_state is None

        # Broker refused
        clock.advance(seconds=15)
        ceremony_fail = _make_ceremony(
            rt, live_secrets=sec, clock=clock, transport=_fail_transport()
        )
        ceremony_fail.start()
        st2 = ceremony_fail.pending_state
        refused_reply = ceremony_fail.submit(
            f"http://127.0.0.1:5010/?status=success&request_token={FAKE_REQ_TOK}&state={st2}"
        )
        assert "rejected" in refused_reply.lower()
        assert "/login zerodha" in refused_reply
        assert ceremony_fail.state == LoginCeremonyState.FAILED
        assert FAKE_SEC not in refused_reply


def test_control_replay_ignores_login_and_foreign_chat_ignored(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        ctrl = ControlService(
            allowed_chat_id="1001", mode=Mode.LIVE, params=rt.params, now_fn=clock.now
        )
        called = False

        def _handler(_args: list[str], _now: datetime) -> str:
            nonlocal called
            called = True
            return "should not run"

        ctrl.register_handler("/login", _handler)
        assert (
            ctrl.apply_recorded(
                {"command": "/login", "text": "/login zerodha <redacted>"}, clock.now()
            )
            is None
        )
        assert called is False
        assert (
            ctrl.handle(Command(update_id=9, chat_id="9999", text="/login zerodha", ts=clock.now()))
            is None
        )
        assert called is False


def test_standalone_loop_hands_offset_and_timeouts(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"

    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())

        # Pre-generate link so we know state, or send bare request_token after start
        notif = _FakeNotifier(
            incoming=[
                Command(
                    update_id=50,
                    chat_id="9999",
                    text=f"/login zerodha {FAKE_REQ_TOK}",
                    ts=clock.now(),
                ),
                Command(
                    update_id=51,
                    chat_id="1001",
                    text=f"/login zerodha {FAKE_REQ_TOK}",
                    ts=clock.now(),
                ),
            ]
        )
        rc = run_standalone_zerodha_login(
            ceremony, notif, allowed_chat_id="1001", timeout_minutes=1.0, now_fn=clock.now
        )
        assert rc == 0
        assert notif.confirmed_offset == 52
        assert sec.get("zerodha_access_token") == FAKE_ACC_TOK

        # Timeout case (no commands)
        clock.advance(seconds=15)
        ceremony_t = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())
        notif_empty = _FakeNotifier(incoming=[])
        rc_to = run_standalone_zerodha_login(
            ceremony_t,
            notif_empty,
            allowed_chat_id="1001",
            timeout_minutes=0.001,
            force=True,
            now_fn=clock.now,
        )
        assert rc_to == 1


def test_ceremony_cannot_read_store_in_paper_mode_without_flag(tmp_project: Path) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _setup_live_secrets(rt, main_path, live_path)
        ctx_paper = build_context(Mode.PAPER, run_id="p", params=rt.params)
        paper_sec = rt.plugins.create(
            "secrets",
            "file",
            config={"path": str(main_path), "live_path": str(live_path)},
            ctx=ctx_paper,
        )
        with pytest.raises(SafetyViolation):
            paper_sec.get("zerodha_api_key")

        ctx_cer = build_context(Mode.PAPER, run_id="c", params=rt.params)
        cer_sec = rt.plugins.create(
            "secrets",
            "file",
            config={
                "path": str(main_path),
                "live_path": str(live_path),
                "allow_live_secrets": True,
            },
            ctx=ctx_cer,
        )
        assert cer_sec.get("zerodha_api_key") == FAKE_KEY


def test_morning_waits_for_zerodha_in_live_mode_and_never_in_paper(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Paper/shadow never asks for Zerodha token
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        asked = False

        def _z_login(_rem: float) -> int:
            nonlocal asked
            asked = True
            return 0

        res_paper = run_morning(
            rt,
            run_name="demo_shadow",
            now_fn=lambda: datetime(2026, 12, 12, 3, 45, tzinfo=UTC),
            calendar_fn=lambda _d: [
                {
                    "exchange": "NSE",
                    "segment": "eq",
                    "name": "main",
                    "start_ist": "09:15",
                    "end_ist": "15:30",
                }
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            zerodha_login_fn=_z_login,
            echo_fn=lambda _s: None,
        )
        assert res_paper.status == "started"
        assert asked is False

        # Live mode invokes zerodha_login_fn when zerodha access token missing
        live_toml = tmp_project / "config" / "runs" / "demo_live_test.toml"
        live_toml.write_text(
            """allocated_capital = 100000.0

[run]
name = "demo_live_test"
mode = "live"

[data_source]
plugin = "upstox"

[execution_venue]
plugin = "zerodha"

[fees]
schedule = "zerodha_nse"
fallback = "earliest"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "file"

[universe]
symbols = ["NSE:EQ:RELIANCE"]

[[strategies]]
plugin = "sma_cross"
risk_profile = "conservative"
params = { timeframe = "1m", fast = 3, slow = 7, qty = 1, product = "MIS" }
""",
            encoding="utf-8",
        )
        calls = 0

        def _readiness_live() -> tuple[bool, str]:
            nonlocal calls
            calls += 1
            return (False, "zerodha access token missing") if calls == 1 else (True, "ready")

        res_live = run_morning(
            rt,
            run_name="demo_live_test",
            now_fn=lambda: datetime(2026, 12, 12, 3, 45, tzinfo=UTC),
            calendar_fn=lambda _d: [
                {
                    "exchange": "NSE",
                    "segment": "eq",
                    "name": "main",
                    "start_ist": "09:15",
                    "end_ist": "15:30",
                }
            ],
            readiness_fn=_readiness_live,
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            zerodha_login_fn=_z_login,
            echo_fn=lambda _s: None,
        )
        assert res_live.status == "started"
        assert asked is True


def test_runner_login_zerodha_cli_help() -> None:
    res = cli_runner.invoke(app, ["runner", "login", "zerodha", "--help"])
    assert res.exit_code == 0
    assert "--timeout-minutes" in res.output


def test_ceremony_bare_request_token_and_force_relogin(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())
        assert "Open this link" in ceremony.handle_command(["zerodha"])
        ok_reply = ceremony.handle_command(["zerodha", FAKE_REQ_TOK])
        assert "Zerodha login OK" in ok_reply
        assert ceremony.state == LoginCeremonyState.DONE

        # Calling /login zerodha without force when already valid
        already = ceremony.handle_command(["zerodha"])
        assert "already valid until" in already

        # Calling /login zerodha force starts a fresh link
        clock.advance(seconds=15)
        forced = ceremony.handle_command(["zerodha", "force"])
        assert "Open this link" in forced
        assert ceremony.state == LoginCeremonyState.LINK_SENT


@pytest.mark.parametrize(
    "args,expected",
    [
        ([], "Usage: /login"),
        (["unknown"], "Usage: /login"),
        (["cancel"], "No login attempt in progress"),
        (["status"], "not logged in"),
    ],
)
def test_ceremony_idle_command_variants(tmp_project: Path, args: list[str], expected: str) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())
        assert expected in ceremony.handle_command(args)


def test_ceremony_submit_without_active_attempt_and_empty_text(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())
        assert "No request_token" in ceremony.submit("   ")
        assert "No active login attempt" in ceremony.submit(FAKE_REQ_TOK)


def test_ceremony_status_while_link_sent_shows_pending_expiry(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())
        ceremony.start()
        st = ceremony.status()
        assert "login link pending" in st
        assert FAKE_KEY not in st


@pytest.mark.parametrize(
    "payload",
    [
        {"command": "/login", "text": "/login zerodha secret_tok_123"},
        {"command": "/login", "arguments": ["zerodha", "secret_tok_123"]},
        {"text": "  /LOGIN status"},
    ],
)
def test_control_replay_ignores_all_login_payload_shapes(
    tmp_project: Path, payload: dict[str, Any]
) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        ctrl = ControlService(
            allowed_chat_id="1001", mode=Mode.LIVE, params=rt.params, now_fn=clock.now
        )
        called = False

        def _h(_a: list[str], _n: datetime) -> str:
            nonlocal called
            called = True
            return "nope"

        ctrl.register_handler("/login", _h)
        assert ctrl.apply_recorded(payload, clock.now()) is None
        assert called is False


@pytest.mark.parametrize(
    "cmd_text",
    [
        "/login status",
        "/login cancel",
        "/login zerodha",
        "/login zerodha force",
        f"/login zerodha {FAKE_REQ_TOK}",
    ],
)
def test_control_journal_always_redacts_login_command(tmp_project: Path, cmd_text: str) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    journal = _FakeJournal()
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        ctrl = ControlService(
            allowed_chat_id="1001",
            mode=Mode.LIVE,
            journal=journal,
            params=rt.params,
            now_fn=clock.now,
        )
        ctrl.register_handler("/login", lambda _a, _n: "ok")
        ctrl.handle(Command(update_id=1, chat_id="1001", text=cmd_text, ts=clock.now()))
        ev = [p for k, p in journal.events if k == "control.command"][0]
        assert ev["text"] == "/login zerodha <redacted>"
        assert FAKE_REQ_TOK not in json.dumps(ev)


def test_ceremony_callback_status_error_fails_cleanly(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 12, 3, 30, tzinfo=UTC))
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        rt.params.set("zerodha.token_storage", "day", by="test", reason="m7-2 test")
        sec = _setup_live_secrets(rt, main_path, live_path)
        ceremony = _make_ceremony(rt, live_secrets=sec, clock=clock, transport=_ok_transport())
        ceremony.start()
        st = ceremony.pending_state
        rep = ceremony.submit(f"http://127.0.0.1:5010/?status=error&state={st}")
        assert "/login zerodha" in rep
        assert ceremony.state == LoginCeremonyState.FAILED
        assert ceremony.pending_state is None


def test_resolve_ops_secrets_live_vs_paper_isolation(tmp_project: Path) -> None:
    from algodesk.ops.runner_morning import resolve_ops_secrets

    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _setup_live_secrets(rt, main_path, live_path)
        # Paper run config cannot read live secrets
        from algodesk.config.snapshot import build_effective

        eff_paper = build_effective(tmp_project, run_name="demo_shadow", profile="runner")
        paper_sec = resolve_ops_secrets(rt, eff_paper.run)
        assert paper_sec is not None
        with pytest.raises(SafetyViolation):
            paper_sec.get("zerodha_api_key")
