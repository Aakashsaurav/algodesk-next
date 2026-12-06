"""Tests for runtime Notifier.commands() protocol and conformance checks (M5-3b CP2)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from algodesk.api import (
    API_VERSION,
    Command,
    Message,
    Notifier,
    NotSupported,
    PluginBase,
    PluginKind,
    PluginManifest,
    notifier_problems,
)


def _manifest(*, commands: bool = False) -> PluginManifest:
    return PluginManifest(
        name="dummy_notifier",
        kind=PluginKind.NOTIFIER,
        version="0.1.0",
        api_version=1,
        entry="plugin:DummyNotifier",
        capabilities={"alerts": True, "commands": commands},
    )


def test_api_version_remains_1() -> None:
    assert API_VERSION == 1


def test_notifier_protocol_enforces_commands_at_runtime() -> None:
    assert "commands" in getattr(Notifier, "__protocol_attrs__", set())

    class CompleteNotifier:
        def send(self, message: Message) -> None:
            pass

        def commands(self) -> AsyncIterator[Command]:
            raise NotSupported(what="unsupported", where="CompleteNotifier", fix="none")

    class MissingCommandsNotifier:
        def send(self, message: Message) -> None:
            pass

    assert isinstance(CompleteNotifier(), Notifier)
    assert not isinstance(MissingCommandsNotifier(), Notifier)


def test_notifier_protocol_default_commands_raises_not_supported() -> None:
    class InheritedNotifier(Notifier):
        def send(self, message: Message) -> None:
            pass

    n = InheritedNotifier()
    assert isinstance(n, Notifier)
    with pytest.raises(NotSupported):
        n.commands()


def test_conformance_commands_capability_true_requires_commands() -> None:
    class NoCommandsPlugin(PluginBase):
        def send(self, message: Message) -> None:
            pass

    plugin = NoCommandsPlugin(_manifest(commands=True), {}, None)  # type: ignore[arg-type]
    probs = notifier_problems(plugin)
    assert any("commands" in p for p in probs)


def test_conformance_commands_capability_true_rejects_not_supported() -> None:
    class StubCommandsPlugin(PluginBase):
        def send(self, message: Message) -> None:
            pass

        def commands(self) -> AsyncIterator[Command]:
            raise NotSupported(what="no commands", where="Stub", fix="none")

    plugin = StubCommandsPlugin(_manifest(commands=True), {}, None)  # type: ignore[arg-type]
    probs = notifier_problems(plugin)
    assert any("NotSupported" in p for p in probs)


def test_conformance_commands_capability_true_passes_when_implemented() -> None:
    class WorkingCommandsPlugin(PluginBase):
        def send(self, message: Message) -> None:
            pass

        async def commands(self) -> AsyncIterator[Command]:
            if False:
                yield Command(update_id=1, chat_id="1", text="/status", ts=datetime.now(UTC))

    plugin = WorkingCommandsPlugin(_manifest(commands=True), {}, None)  # type: ignore[arg-type]
    assert notifier_problems(plugin) == []


def test_conformance_commands_capability_false_allows_not_supported() -> None:
    class SendOnlyWithCommandsStub(PluginBase):
        def send(self, message: Message) -> None:
            pass

        def commands(self) -> AsyncIterator[Command]:
            raise NotSupported(what="disabled", where="SendOnly", fix="enable capability")

    plugin = SendOnlyWithCommandsStub(_manifest(commands=False), {}, None)  # type: ignore[arg-type]
    assert notifier_problems(plugin) == []


def test_conformance_commands_capability_false_rejects_active_commands() -> None:
    class UndeclaredCommandsPlugin(PluginBase):
        def send(self, message: Message) -> None:
            pass

        async def commands(self) -> AsyncIterator[Command]:
            if False:
                yield Command(update_id=1, chat_id="1", text="/status", ts=datetime.now(UTC))

    plugin = UndeclaredCommandsPlugin(_manifest(commands=False), {}, None)  # type: ignore[arg-type]
    probs = notifier_problems(plugin)
    assert any("NotSupported" in p for p in probs)
