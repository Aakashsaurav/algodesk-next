"""Tests for FileSecretsPlugin (fail-closed owner-only TOML secrets store)."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from algodesk.api import (
    ConfigError,
    Mode,
    PluginContext,
    PluginManifest,
    Scrubber,
    secrets_problems,
)

from ..plugin import FileSecretsPlugin


class _NullJournal:
    def append(self, kind: str, payload: Any, *, durable: bool = False) -> int:
        return 1


class _EmptyParams:
    def get(self, key: str) -> Any:
        return None


class _DenySecrets:
    def get(self, name: str) -> str:
        raise ConfigError(what=f"no secrets: {name}", where=name, fix="none")


@pytest.fixture
def manifest() -> PluginManifest:
    return PluginManifest(
        name="file",
        kind="secrets",  # type: ignore[arg-type]
        version="0.1.0",
        api_version=1,
        entry="plugin:FileSecretsPlugin",
        config_schema="config_schema:FileSecretsConfig",
        capabilities={
            "file": True,
            "read": True,
            "write": True,
            "delete": True,
            "get": True,
            "set": True,
            "names": True,
        },
    )


def _ctx(scrubber: Scrubber | None = None) -> PluginContext:
    return PluginContext(
        mode=Mode.RESEARCH,
        run_id="test_file_secrets",
        params=_EmptyParams(),
        journal=_NullJournal(),
        secrets=_DenySecrets(),
        scrubber=scrubber,
    )


def test_file_secrets_missing_file_is_empty_store(manifest: PluginManifest, tmp_path: Path) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    assert plugin.names() == []
    with pytest.raises(ConfigError) as exc_info:
        plugin.get("missing_key")
    assert "missing_key" in exc_info.value.what


def test_file_secrets_set_get_names_delete_and_modes(
    manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    scrubber = Scrubber()
    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx(scrubber=scrubber))

    secret_val = 'fake-secret-val-"quotes"\\slash\nline2'  # fake-secret
    plugin.set("telegram_bot_token", secret_val)
    plugin.set("upstox_analytics_token", "tok-123")  # fake-secret

    assert stat.S_IMODE(store.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    assert list(plugin.names()) == ["telegram_bot_token", "upstox_analytics_token"]
    assert plugin.get("telegram_bot_token") == secret_val
    assert scrubber.scrub(f"leaked {secret_val} here") != f"leaked {secret_val} here"
    assert secret_val not in repr(plugin)

    plugin.delete("telegram_bot_token")
    assert list(plugin.names()) == ["upstox_analytics_token"]
    with pytest.raises(ConfigError):
        plugin.get("telegram_bot_token")


def test_file_secrets_fail_closed_loose_file_permissions(
    manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    plugin.set("api_key", "super-secret-value")  # fake-secret
    os.chmod(store, 0o644)

    with pytest.raises(ConfigError) as exc_info:
        plugin.get("api_key")
    assert str(store) in exc_info.value.what
    assert "chmod 600" in exc_info.value.fix
    assert "super-secret-value" not in str(exc_info.value)


def test_file_secrets_fail_closed_loose_dir_permissions(
    manifest: PluginManifest, tmp_path: Path
) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    plugin.set("api_key", "super-secret-value")  # fake-secret
    os.chmod(sec_dir, 0o755)

    with pytest.raises(ConfigError) as exc_info:
        plugin.names()
    assert str(sec_dir) in exc_info.value.what
    assert "chmod 700" in exc_info.value.fix


def test_file_secrets_fail_closed_symlink(manifest: PluginManifest, tmp_path: Path) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    target = tmp_path / "other.toml"
    target.write_text('api_key = "fake"\n', encoding="utf-8")
    os.chmod(target, 0o600)
    store = sec_dir / "secrets.toml"
    store.symlink_to(target)

    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    with pytest.raises(ConfigError) as exc_info:
        plugin.get("api_key")
    assert "symlink" in exc_info.value.what.lower()
    assert str(store) in exc_info.value.what


def test_file_secrets_fail_closed_wrong_owner(
    manifest: PluginManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    store.write_text('api_key = "fake"\n', encoding="utf-8")
    os.chmod(store, 0o600)

    real_lstat = os.lstat

    def _fake_lstat(p: Any) -> Any:
        st = real_lstat(p)
        if Path(p) == store:
            return SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 999)
        return st

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    with pytest.raises(ConfigError) as exc_info:
        plugin.get("api_key")
    assert "owned by uid" in exc_info.value.what
    assert str(store) in exc_info.value.what


def test_file_secrets_fail_closed_corrupt_toml(manifest: PluginManifest, tmp_path: Path) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    store.write_text("not = valid = toml [\n", encoding="utf-8")
    os.chmod(store, 0o600)

    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    with pytest.raises(ConfigError) as exc_info:
        plugin.names()
    assert str(store) in exc_info.value.what
    assert "Corrupt" in exc_info.value.what


def test_file_secrets_conformance(manifest: PluginManifest, tmp_path: Path) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    plugin = FileSecretsPlugin(manifest, {"path": str(store)}, ctx=_ctx())
    assert secrets_problems(plugin) == []
