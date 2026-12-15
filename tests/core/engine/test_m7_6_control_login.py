"""Tests for M7-6 ControlService /login replies outside live mode."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from algodesk.api import Command, Mode
from algodesk.engine.control import ControlService


class _StubJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any], durable: bool = False) -> None:
        self.events.append((kind, payload))


def _make_cmd(text: str, chat_id: str = "12345", update_id: int = 1) -> Command:
    return Command(
        update_id=update_id,
        chat_id=chat_id,
        text=text,
        ts=datetime(2026, 12, 14, 5, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("mode", "expected_mode"),
    [
        (Mode.PAPER, "paper"),
        (Mode.RESEARCH, "research"),
    ],
)
@pytest.mark.parametrize(
    "cmd_text",
    [
        "/login",
        "/login status",
        "/login zerodha request_token=abc123",
        "/login cancel",
    ],
)
def test_login_outside_live_mode_replies_clearly(
    mode: Mode, expected_mode: str, cmd_text: str
) -> None:
    journal = _StubJournal()
    svc = ControlService(
        allowed_chat_id="12345",
        mode=mode,
        journal=journal,
        now_fn=lambda: datetime(2026, 12, 14, 5, 0, tzinfo=UTC),
    )
    reply = svc.handle(_make_cmd(cmd_text))
    assert reply == f"login: not applicable in {expected_mode} mode (live only)"
    assert journal.events
    _, payload = journal.events[-1]
    assert payload["command"] == "/login"
    assert "abc123" not in payload["text"]


def test_login_in_live_mode_delegates_to_handler() -> None:
    calls: list[list[str]] = []

    def _login_handler(args: list[str], now: datetime) -> str:
        calls.append(args)
        return "login: ceremony ready"

    svc = ControlService(
        allowed_chat_id="12345",
        mode=Mode.LIVE,
        now_fn=lambda: datetime(2026, 12, 14, 5, 0, tzinfo=UTC),
        handlers={"/login": _login_handler},
    )
    reply = svc.handle(_make_cmd("/login status"))
    assert reply == "login: ceremony ready"
    assert calls == [["status"]]


def test_unknown_command_still_returns_generic_command_list() -> None:
    svc = ControlService(
        allowed_chat_id="12345",
        mode=Mode.PAPER,
        now_fn=lambda: datetime(2026, 12, 14, 5, 0, tzinfo=UTC),
    )
    reply = svc.handle(_make_cmd("/nonexistent"))
    assert reply is not None
    assert reply.startswith("Commands: /status /positions")
