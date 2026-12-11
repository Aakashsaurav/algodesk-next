"""Tests for FileSecretsPlugin and CLI secrets wiring with runner profile."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from plugins.secrets.file.config_schema import FileSecretsConfig
from plugins.secrets.file.plugin import FileSecretsPlugin
from typer.testing import CliRunner

from algodesk.api import ConfigError, PluginManifest, Scrubber, secrets_problems
from algodesk.api.kinds import Mode
from algodesk.cli.app import app
from algodesk.ops.context import build_context


@pytest.fixture
def file_manifest() -> PluginManifest:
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
        modes_allowed=["research", "backtest", "paper", "live"],
    )


def _make_ctx(scrubber: Scrubber | None = None, params: Any = None) -> Any:
    return build_context(Mode.RESEARCH, run_id="test_file_sec", params=params, scrubber=scrubber)


def test_file_provider_missing_file_is_empty_store(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    assert prov.names() == []
    with pytest.raises(ConfigError) as exc_info:
        prov.get("nonexistent_key")
    assert "nonexistent_key" in exc_info.value.what


def test_file_provider_set_creates_700_dir_and_600_file(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    prov.set("bot_token", "abc123")  # fake-secret
    assert stat.S_IMODE(store.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    assert not list(store.parent.glob("*.tmp"))


def test_file_provider_get_set_delete_names_roundtrip(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    prov.set("zebra", "val-z")  # fake-secret
    prov.set("alpha", "val-a")  # fake-secret
    prov.set("alpha", "val-a2")  # fake-secret
    assert list(prov.names()) == ["alpha", "zebra"]
    assert prov.get("alpha") == "val-a2"
    assert prov.get("zebra") == "val-z"
    prov.delete("alpha")
    assert list(prov.names()) == ["zebra"]
    prov.delete("nonexistent")
    assert list(prov.names()) == ["zebra"]


def test_file_provider_special_characters_roundtrip(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    special = 'q="x"\t\\slash\nline2\r\nend'  # fake-secret
    prov.set("dotted.key", special)
    assert prov.get("dotted.key") == special


def test_file_provider_registers_with_scrubber_and_hides_in_repr(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    scrubber = Scrubber()
    prov = FileSecretsPlugin(
        file_manifest, FileSecretsConfig(path=str(store)), _make_ctx(scrubber=scrubber)
    )
    secret_val = "super-sensitive-fake-secret-999"  # fake-secret
    prov.set("my_secret", secret_val)
    assert prov.get("my_secret") == secret_val
    assert secret_val not in repr(prov)
    scrubbed = scrubber.scrub(f"token={secret_val}")
    assert secret_val not in scrubbed


@pytest.mark.parametrize("bad_mode", [0o644, 0o640, 0o604, 0o660])
def test_file_provider_rejects_loose_file_permissions(
    file_manifest: PluginManifest, tmp_path: Path, bad_mode: int
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    secret_val = "never-leak-this-value"  # fake-secret
    prov.set("tok", secret_val)
    os.chmod(store, bad_mode)

    with pytest.raises(ConfigError) as exc_info:
        prov.get("tok")
    assert str(store) in exc_info.value.what
    assert "chmod 600" in exc_info.value.fix
    assert secret_val not in str(exc_info.value)


@pytest.mark.parametrize("bad_dir_mode", [0o755, 0o750, 0o705])
def test_file_provider_rejects_loose_dir_permissions(
    file_manifest: PluginManifest, tmp_path: Path, bad_dir_mode: int
) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    prov.set("tok", "fake-val")  # fake-secret
    os.chmod(sec_dir, bad_dir_mode)

    with pytest.raises(ConfigError) as exc_info:
        prov.names()
    assert str(sec_dir) in exc_info.value.what
    assert "chmod 700" in exc_info.value.fix


def test_file_provider_rejects_symlink_file(file_manifest: PluginManifest, tmp_path: Path) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    target = tmp_path / "real.toml"
    target.write_text('tok = "fake"\n', encoding="utf-8")
    os.chmod(target, 0o600)
    store = sec_dir / "secrets.toml"
    store.symlink_to(target)

    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError) as exc_info:
        prov.get("tok")
    assert "symlink" in exc_info.value.what.lower()
    assert str(store) in exc_info.value.what


def test_file_provider_rejects_symlink_parent_dir(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / ".algodesk"
    link_dir.symlink_to(real_dir)
    store = link_dir / "secrets.toml"

    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError) as exc_info:
        prov.names()
    assert "symlink" in exc_info.value.what.lower()


def test_file_provider_rejects_wrong_file_owner(
    file_manifest: PluginManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    store.write_text('tok = "fake"\n', encoding="utf-8")
    os.chmod(store, 0o600)

    real_lstat = os.lstat

    def _fake_lstat(p: Any) -> Any:
        st = real_lstat(p)
        if Path(p) == store:
            return SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 42)
        return st

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError) as exc_info:
        prov.get("tok")
    assert "owned by uid" in exc_info.value.what
    assert str(store) in exc_info.value.what


def test_file_provider_rejects_wrong_dir_owner(
    file_manifest: PluginManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"

    real_lstat = os.lstat

    def _fake_lstat(p: Any) -> Any:
        st = real_lstat(p)
        if Path(p) == sec_dir:
            return SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 42)
        return st

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError) as exc_info:
        prov.names()
    assert "owned by uid" in exc_info.value.what


def test_file_provider_rejects_corrupt_toml(file_manifest: PluginManifest, tmp_path: Path) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    store.write_text("bad = [unclosed\n", encoding="utf-8")
    os.chmod(store, 0o600)

    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError) as exc_info:
        prov.names()
    assert str(store) in exc_info.value.what
    assert "Corrupt" in exc_info.value.what


def test_file_provider_rejects_non_string_value_in_toml(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    sec_dir = tmp_path / ".algodesk"
    sec_dir.mkdir(mode=0o700)
    store = sec_dir / "secrets.toml"
    store.write_text("tok = 12345\n", encoding="utf-8")
    os.chmod(store, 0o600)

    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError) as exc_info:
        prov.get("tok")
    assert "expected string" in exc_info.value.what


def test_file_provider_rejects_path_traversal(file_manifest: PluginManifest) -> None:
    with pytest.raises(ConfigError) as exc_info:
        FileSecretsPlugin(file_manifest, FileSecretsConfig(path="../escape.toml"), _make_ctx())
    assert ".." in exc_info.value.what


def test_file_provider_reads_runner_secrets_path_from_params(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    custom = tmp_path / "custom_sec" / "store.toml"

    class _FakeParams:
        def get(self, key: str) -> Any:
            return str(custom) if key == "runner.secrets_path" else None

    prov = FileSecretsPlugin(file_manifest, {}, _make_ctx(params=_FakeParams()))
    prov.set("k1", "v1")  # fake-secret
    assert custom.is_file()
    assert prov.get("k1") == "v1"


def test_file_provider_conformance(file_manifest: PluginManifest, tmp_path: Path) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    assert secrets_problems(prov) == []


def _setup_cli_runner_project(tmp_path: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "algodesk"\nversion = "0.0.0"\n')
    (proj / "config" / "profiles").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "params").mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_root / "config" / "platform.toml", proj / "config" / "platform.toml")
    shutil.copy(
        repo_root / "config" / "profiles" / "runner.toml",
        proj / "config" / "profiles" / "runner.toml",
    )
    shutil.copy(
        repo_root / "config" / "params" / "runner.toml",
        proj / "config" / "params" / "runner.toml",
    )
    shutil.copytree(
        repo_root / "plugins" / "secrets" / "file",
        proj / "plugins" / "secrets" / "file",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return proj


def test_cli_secrets_set_getpass_cancelled_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _setup_cli_runner_project(tmp_path)
    monkeypatch.chdir(proj)
    monkeypatch.setattr("getpass.getpass", lambda _p: "")

    res = CliRunner().invoke(
        app, ["--root", str(proj), "--profile", "runner", "secrets", "set", "tok"]
    )
    assert res.exit_code != 0


def test_cli_secrets_set_list_delete_with_runner_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _setup_cli_runner_project(tmp_path)
    monkeypatch.chdir(proj)
    monkeypatch.setattr("getpass.getpass", lambda _p: "fake-cli-secret-val")  # fake-secret

    runner = CliRunner()
    res_set = runner.invoke(
        app, ["--root", str(proj), "--profile", "runner", "secrets", "set", "telegram_bot_token"]
    )
    assert res_set.exit_code == 0, res_set.output
    assert (proj / ".algodesk" / "secrets.toml").is_file()

    res_list = runner.invoke(app, ["--root", str(proj), "--profile", "runner", "secrets", "list"])
    assert res_list.exit_code == 0
    assert "telegram_bot_token" in res_list.output
    assert "fake-cli-secret-val" not in res_list.output

    res_del = runner.invoke(
        app, ["--root", str(proj), "--profile", "runner", "secrets", "delete", "telegram_bot_token"]
    )
    assert res_del.exit_code == 0
    res_list2 = runner.invoke(app, ["--root", str(proj), "--profile", "runner", "secrets", "list"])
    assert "telegram_bot_token" not in res_list2.output


def test_file_provider_empty_name_raises_config_error(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    with pytest.raises(ConfigError):
        prov.set("", "val")


def test_file_provider_preserves_other_keys_on_delete(
    file_manifest: PluginManifest, tmp_path: Path
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    prov.set("k1", "v1")  # fake-secret
    prov.set("k2", "v2")  # fake-secret
    prov.set("k3", "v3")  # fake-secret
    prov.delete("k2")
    assert list(prov.names()) == ["k1", "k3"]
    assert prov.get("k1") == "v1"
    assert prov.get("k3") == "v3"


def test_file_provider_atomic_write_cleans_tmp_on_fsync_error(
    file_manifest: PluginManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / ".algodesk" / "secrets.toml"
    prov = FileSecretsPlugin(file_manifest, FileSecretsConfig(path=str(store)), _make_ctx())
    prov.set("k1", "orig")  # fake-secret

    def _fail_fsync(_fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", _fail_fsync)
    with pytest.raises(OSError, match="disk full"):
        prov.set("k1", "new")  # fake-secret
    assert not list(store.parent.glob("*.tmp"))
    monkeypatch.undo()
    assert prov.get("k1") == "orig"


def test_cli_secrets_set_via_stdin_with_runner_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _setup_cli_runner_project(tmp_path)
    monkeypatch.chdir(proj)
    res = CliRunner().invoke(
        app,
        [
            "--root",
            str(proj),
            "--profile",
            "runner",
            "secrets",
            "set",
            "upstox_analytics_token",
            "--stdin",
        ],
        input="fake-stdin-token\n",  # fake-secret
    )
    assert res.exit_code == 0, res.output
    res_list = CliRunner().invoke(
        app, ["--root", str(proj), "--profile", "runner", "secrets", "list"]
    )
    assert "upstox_analytics_token" in res_list.output


def test_cli_telegram_setup_stores_in_file_provider_under_runner_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _setup_cli_runner_project(tmp_path)
    monkeypatch.chdir(proj)

    class _FakeResp:
        status_code = 200
        text = "ok"

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def post(self, *args: Any, **kwargs: Any) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr("httpx.Client", _FakeClient)
    res = CliRunner().invoke(
        app,
        [
            "--root",
            str(proj),
            "--profile",
            "runner",
            "telegram",
            "setup",
            "--token",
            "fake-bot-tok",  # fake-secret
            "--chat-id",
            "123456",
        ],
    )
    assert res.exit_code == 0, res.output
    res_list = CliRunner().invoke(
        app, ["--root", str(proj), "--profile", "runner", "secrets", "list"]
    )
    assert "telegram_bot_token" in res_list.output
    assert "telegram_chat_id" in res_list.output
