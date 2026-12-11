"""Tests for M7-1b: ALGODESK_PROFILE selection across CLI commands and accurate error messages."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api.checks import Severity
from algodesk.api.errors import ConfigError, NotSupported
from algodesk.api.kinds import Mode
from algodesk.cli.app import app
from algodesk.config.snapshot import build_effective, resolve_profile
from algodesk.ops.checks import build_core_checks
from algodesk.ops.context import build_context
from algodesk.ops.runtime import open_runtime


def _make_project(tmp_path: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "algodesk"\nversion = "0.0.0"\n')
    for sub in ("profiles", "params", "runs"):
        (proj / "config" / sub).mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_root / "config" / "platform.toml", proj / "config" / "platform.toml")
    shutil.copy(
        repo_root / "config" / "profiles" / "runner.toml",
        proj / "config" / "profiles" / "runner.toml",
    )
    shutil.copy(
        repo_root / "config" / "profiles" / "runner.toml",
        proj / "config" / "profiles" / "local.toml",
    )
    for pf in ("runner.toml", "ops.toml", "core.toml", "telegram.toml"):
        src_p = repo_root / "config" / "params" / pf
        if src_p.is_file():
            shutil.copy(src_p, proj / "config" / "params" / pf)
    for rf in ("demo_shadow.toml", "demo_paper_fast.toml"):
        shutil.copy(repo_root / "config" / "runs" / rf, proj / "config" / "runs" / rf)
    for sec in ("file", "env", "keychain"):
        shutil.copytree(
            repo_root / "plugins" / "secrets" / sec,
            proj / "plugins" / "secrets" / sec,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    return proj


def test_resolve_profile_explicit_flag_beats_env() -> None:
    assert resolve_profile("custom", {"ALGODESK_PROFILE": "runner"}) == "custom"


def test_resolve_profile_reads_algodesk_profile_env_and_strips_whitespace() -> None:
    assert resolve_profile(None, {"ALGODESK_PROFILE": "  runner  "}) == "runner"
    assert resolve_profile(None, {"ALGODESK_PROFILE": "   "}) is None
    assert resolve_profile(None, {}) is None


def test_build_effective_honours_algodesk_profile_for_run_secrets(tmp_path: Path) -> None:
    proj = _make_project(tmp_path)
    eff = build_effective(proj, run_name="demo_shadow", env={"ALGODESK_PROFILE": "runner"})
    assert eff.profile == "runner"
    assert eff.profile_secrets_plugin == "file"
    assert eff.run is not None
    assert eff.run.secrets.plugin == "file"


def test_build_effective_explicit_profile_overrides_algodesk_profile(tmp_path: Path) -> None:
    proj = _make_project(tmp_path)
    (proj / "config" / "profiles" / "local.toml").write_text(
        '[secrets]\nplugin = "env"\n', encoding="utf-8"
    )
    eff = build_effective(
        proj,
        run_name="demo_shadow",
        profile="local",
        env={"ALGODESK_PROFILE": "runner"},
    )
    assert eff.profile == "local"
    assert eff.run is not None
    assert eff.run.secrets.plugin == "env"


def test_open_runtime_honours_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    with open_runtime(proj, ensure=True) as rt:
        assert rt.effective.profile == "runner"
        assert rt.effective.profile_secrets_plugin == "file"


def test_cli_secrets_set_list_delete_honour_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.chdir(proj)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    cli = CliRunner()

    # Without --run
    res_set = cli.invoke(
        app,
        ["--root", str(proj), "secrets", "set", "telegram_bot_token", "--stdin"],
        input="tok-123\n",
    )
    assert res_set.exit_code == 0, res_set.output
    assert (proj / ".algodesk" / "secrets.toml").is_file()

    # With --run demo_shadow (which has [secrets] plugin = "keychain" in TOML)
    res_set2 = cli.invoke(
        app,
        [
            "--root",
            str(proj),
            "secrets",
            "set",
            "telegram_chat_id",
            "--stdin",
            "--run",
            "demo_shadow",
        ],
        input="999\n",
    )
    assert res_set2.exit_code == 0, res_set2.output

    res_list = cli.invoke(
        app,
        ["--root", str(proj), "secrets", "list", "--run", "demo_shadow"],
    )
    assert res_list.exit_code == 0, res_list.output
    assert "telegram_bot_token" in res_list.output
    assert "telegram_chat_id" in res_list.output

    res_del = cli.invoke(
        app,
        ["--root", str(proj), "secrets", "delete", "telegram_chat_id", "--run", "demo_shadow"],
    )
    assert res_del.exit_code == 0, res_del.output


def test_cli_secrets_set_explicit_profile_overrides_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.chdir(proj)
    (proj / "config" / "profiles" / "local.toml").write_text(
        '[secrets]\nplugin = "env"\n', encoding="utf-8"
    )
    monkeypatch.setenv("ALGODESK_PROFILE", "local")
    res = CliRunner().invoke(
        app,
        ["--root", str(proj), "--profile", "runner", "secrets", "set", "k1", "--stdin"],
        input="val1\n",
    )
    assert res.exit_code == 0, res.output
    assert (proj / ".algodesk" / "secrets.toml").is_file()


def test_cli_telegram_setup_honours_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.chdir(proj)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"ok": True}

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, *args: Any, **kwargs: Any) -> _FakeResp:
            return _FakeResp()

    import httpx

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    res = CliRunner().invoke(
        app,
        [
            "--root",
            str(proj),
            "telegram",
            "setup",
            "--token",
            "fake-bot-tok",
            "--chat-id",
            "12345",
            "--run",
            "demo_shadow",
        ],
    )
    assert res.exit_code == 0, res.output
    secrets_text = (proj / ".algodesk" / "secrets.toml").read_text(encoding="utf-8")
    assert "telegram_bot_token" in secrets_text
    assert "telegram_chat_id" in secrets_text


def test_cli_doctor_honours_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.chdir(proj)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    res = CliRunner().invoke(app, ["--root", str(proj), "doctor", "--only", "runner.profile", "-v"])
    assert res.exit_code == 0, res.output
    assert "Runner profile active and selects secrets/file provider" in res.output


def test_cli_plugins_test_with_run_honours_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    captured: list[str | None] = []
    import algodesk.cli.plugins as cli_plugins_mod

    orig_build = cli_plugins_mod.build_effective

    def _spy_build(
        root: Any, run_name: str | None = None, profile: str | None = None, **kw: Any
    ) -> Any:
        captured.append(profile)
        return orig_build(root, run_name=run_name, profile=profile, **kw)

    monkeypatch.setattr(cli_plugins_mod, "build_effective", _spy_build)
    res = CliRunner().invoke(app, ["--root", str(proj), "plugins", "test", "--run", "demo_shadow"])
    # Secrets/file is present; other plugins aren't copied into _make_project, so it may exit 1
    # after resolving eff; what matters is profile="runner" was passed to build_effective.
    assert "runner" in captured, (
        f"Expected profile='runner' in build_effective, got {captured} ({res.output})"
    )


def test_cli_run_prepare_and_observe_honour_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    captured_plugins: list[str] = []
    import algodesk.cli.run_replay as rr_mod

    orig_build = rr_mod.build_effective

    def _spy_build(
        root: Any, run_name: str | None = None, profile: str | None = None, **kw: Any
    ) -> Any:
        eff = orig_build(root, run_name=run_name, profile=profile, **kw)
        if eff.run is not None:
            captured_plugins.append(eff.run.secrets.plugin)
        return eff

    monkeypatch.setattr(rr_mod, "build_effective", _spy_build)
    # Trigger run --prepare (will fail on missing plugins in minimal proj, after resolving eff)
    CliRunner().invoke(app, ["--root", str(proj), "run", "demo_shadow", "--prepare"])
    # Trigger run --observe
    CliRunner().invoke(app, ["--root", str(proj), "run", "demo_shadow", "--observe"])
    assert captured_plugins == ["file", "file"]


def test_cli_replay_honours_algodesk_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    captured_profiles: list[str | None] = []
    import algodesk.cli.run_replay as rr_mod

    orig_build = rr_mod.build_effective

    def _spy_build(
        root: Any, run_name: str | None = None, profile: str | None = None, **kw: Any
    ) -> Any:
        captured_profiles.append(profile)
        return orig_build(root, run_name=run_name, profile=profile, **kw)

    monkeypatch.setattr(rr_mod, "build_effective", _spy_build)
    CliRunner().invoke(app, ["--root", str(proj), "replay", "--run", "demo_shadow"])
    assert "runner" in captured_profiles


def test_runner_init_prints_bashrc_line_on_linux_without_editing_bashrc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bashrc = fake_home / ".bashrc"
    bashrc.write_text("# existing\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(sys, "platform", "linux")

    res = CliRunner().invoke(app, ["--root", str(proj), "runner", "init"])
    assert res.exit_code == 0, res.output
    assert "export ALGODESK_PROFILE=runner" in res.output
    assert bashrc.read_text(encoding="utf-8") == "# existing\n"


def test_env_secrets_set_and_delete_error_message_names_runner_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.delenv("ALGODESK_PROFILE", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    res = CliRunner().invoke(
        app,
        ["--root", str(proj), "secrets", "set", "telegram_bot_token", "--stdin"],
        input="tok\n",
    )
    assert res.exit_code == 1
    assert "the 'env' secrets provider is read-only" in res.output
    assert "ALGODESK_PROFILE=runner" in res.output
    assert "--profile runner" in res.output
    assert "Capability 'write' is not supported" not in res.output

    with open_runtime(proj, ensure=False) as rt:
        prov = rt.plugins.create("secrets", "env", config={}, ctx=build_context(Mode.RESEARCH))
        with pytest.raises(NotSupported) as exc_info:
            prov.delete("k")
        assert "ALGODESK_PROFILE=runner" in exc_info.value.what


def test_keychain_on_linux_through_registry_preserves_profile_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    with open_runtime(proj, ensure=False) as rt:
        with pytest.raises(ConfigError) as exc_info:
            rt.plugins.create("secrets", "keychain", config={}, ctx=build_context(Mode.RESEARCH))
        err = exc_info.value
        assert "not supported on platform 'linux'" in err.what
        assert "KeychainSecretsPlugin.__init__" in err.where
        assert "ALGODESK_PROFILE=runner" in err.fix
        assert "--profile runner" in err.fix
        assert "Ensure constructor accepts" not in err.fix


def test_doctor_on_linux_warns_not_critical_when_effective_secrets_is_keychain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.delenv("ALGODESK_PROFILE", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    with open_runtime(proj, run="demo_shadow", ensure=True) as rt:
        checks = {c.id: c for c in build_core_checks(rt)}
        assert "secrets.linux_keychain" in checks
        chk = checks["secrets.linux_keychain"]
        assert chk.severity == Severity.WARNING
        res = chk.run()
        assert not res.ok
        assert "keychain" in res.message
        assert "ALGODESK_PROFILE=runner" in res.fix
        assert "--profile runner" in res.fix
