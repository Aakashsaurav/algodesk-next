"""Tests for runner profile, runner init, runner params, and runner doctor checks."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api.checks import Severity
from algodesk.cli.app import app
from algodesk.config.loader import load_platform, load_run
from algodesk.ops.checks import build_core_checks
from algodesk.ops.runner_checks import (
    check_runner_disk,
    check_runner_profile,
    check_runner_secrets_permissions,
    check_runner_swap,
    check_runner_time_sync,
)
from algodesk.ops.runtime import open_runtime


def _make_runner_project(tmp_path: Path, *, with_runs: bool = True) -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "algodesk"\nversion = "0.0.0"\n')
    (proj / "config" / "profiles").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "params").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "runs").mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_root / "config" / "platform.toml", proj / "config" / "platform.toml")
    shutil.copy(
        repo_root / "config" / "profiles" / "runner.toml",
        proj / "config" / "profiles" / "runner.toml",
    )
    shutil.copy(
        repo_root / "config" / "params" / "runner.toml",
        proj / "config" / "params" / "runner.toml",
    )
    shutil.copy(
        repo_root / "config" / "params" / "ops.toml",
        proj / "config" / "params" / "ops.toml",
    )
    shutil.copy(
        repo_root / "config" / "params" / "core.toml",
        proj / "config" / "params" / "core.toml",
    )
    if with_runs:
        for rf in ("demo_shadow.toml", "demo_paper_fast.toml"):
            shutil.copy(repo_root / "config" / "runs" / rf, proj / "config" / "runs" / rf)
    shutil.copytree(
        repo_root / "plugins" / "secrets" / "file",
        proj / "plugins" / "secrets" / "file",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return proj


def test_runner_profile_loads_platform_and_overrides_run_secrets(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    plat = load_platform(proj, profile="runner")
    assert plat.paths.data_dir == "data"
    assert plat.paths.logs_dir == "logs"
    assert plat.paths.results_dir == "results"

    shadow_runner = load_run(proj, "demo_shadow", profile="runner")
    assert shadow_runner.secrets.plugin == "file"
    assert shadow_runner.calendars[0].plugin == "exchange"

    paper_runner = load_run(proj, "demo_paper_fast", profile="runner")
    assert paper_runner.secrets.plugin == "file"

    # Without profile, run files keep keychain unchanged
    shadow_default = load_run(proj, "demo_shadow", profile=None)
    assert shadow_default.secrets.plugin == "keychain"


def test_runner_profile_env_still_overrides_profile_secrets(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    cfg = load_run(proj, "demo_shadow", profile="runner", env={"ALGODESK_SECRETS__PLUGIN": "env"})
    assert cfg.secrets.plugin == "env"


def test_runner_profile_sets_keep_awake_false_and_loads_runner_params(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        assert rt.params is not None
        assert rt.params.get("ops.keep_awake") is False
        assert rt.params.get("runner.min_swap_mb") == 1024
        assert rt.params.get("runner.min_free_disk_gb") == 10
        assert rt.params.get("runner.secrets_path") == ".algodesk/secrets.toml"

    with open_runtime(proj, profile=None, ensure=True) as rt_mac:
        assert rt_mac.params is not None
        assert rt_mac.params.get("ops.keep_awake") is True


def test_runner_init_creates_dirs_idempotent_and_preserves_existing(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    runner = CliRunner()

    res1 = runner.invoke(app, ["--root", str(proj), "--profile", "runner", "runner", "init"])
    assert res1.exit_code == 0, res1.output
    assert "created: data" in res1.output
    assert "created: logs" in res1.output
    assert "created: results" in res1.output
    assert "created: .algodesk" in res1.output
    assert stat.S_IMODE((proj / ".algodesk").stat().st_mode) == 0o700

    sentinel = proj / ".algodesk" / "secrets.toml"
    sentinel.write_text('k = "keep-me"\n', encoding="utf-8")
    os.chmod(sentinel, 0o600)

    res2 = runner.invoke(app, ["--root", str(proj), "--profile", "runner", "runner", "init"])
    assert res2.exit_code == 0, res2.output
    assert "left alone: data" in res2.output
    assert "left alone: .algodesk" in res2.output
    assert sentinel.read_text(encoding="utf-8") == 'k = "keep-me"\n'


def test_runner_init_clears_paths_ready_check(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=False) as rt_before:
        checks_before = {c.id: c for c in build_core_checks(rt_before)}
        assert checks_before["paths.ready"].run().ok is False

    res = CliRunner().invoke(app, ["--root", str(proj), "--profile", "runner", "runner", "init"])
    assert res.exit_code == 0

    with open_runtime(proj, profile="runner", ensure=False) as rt_after:
        checks_after = {c.id: c for c in build_core_checks(rt_after)}
        assert checks_after["paths.ready"].run().ok is True


def test_runner_doctor_checks_only_registered_for_runner_profile(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile=None, ensure=True) as rt_default:
        ids_default = {c.id for c in build_core_checks(rt_default)}
        assert "runner.profile" not in ids_default
        assert "runner.swap" not in ids_default

    with open_runtime(proj, profile="runner", ensure=True) as rt_runner:
        ids_runner = {c.id for c in build_core_checks(rt_runner)}
        for expected in (
            "runner.profile",
            "runner.secrets_permissions",
            "runner.swap",
            "runner.disk",
            "runner.time_sync",
            "run.safety.no_order_capable_credentials",
        ):
            assert expected in ids_runner


def test_check_runner_profile_pass_and_fail(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, run="demo_shadow", profile="runner", ensure=True) as rt_ok:
        res = check_runner_profile(rt_ok)
        assert res.ok is True

    with open_runtime(proj, run="demo_shadow", profile=None, ensure=True) as rt_bad:
        res_bad = check_runner_profile(rt_bad)
        assert res_bad.ok is False
        assert res_bad.severity == Severity.CRITICAL


def test_check_runner_secrets_permissions_pass_and_fail(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        # Missing file is OK
        assert check_runner_secrets_permissions(rt).ok is True

        sec_dir = proj / ".algodesk"
        sec_dir.mkdir(mode=0o700, exist_ok=True)
        sec_file = sec_dir / "secrets.toml"
        sec_file.write_text('a = "b"\n', encoding="utf-8")
        os.chmod(sec_file, 0o600)
        assert check_runner_secrets_permissions(rt).ok is True

        # Loose file perms -> CRITICAL
        os.chmod(sec_file, 0o644)
        res_bad = check_runner_secrets_permissions(rt)
        assert res_bad.ok is False
        assert res_bad.severity == Severity.CRITICAL
        assert "chmod 600" in (res_bad.fix or "")

        # Symlink -> CRITICAL
        os.chmod(sec_file, 0o600)
        sec_file.unlink()
        target = proj / "other.toml"
        target.write_text('a = "b"\n', encoding="utf-8")
        sec_file.symlink_to(target)
        res_sym = check_runner_secrets_permissions(rt)
        assert res_sym.ok is False
        assert res_sym.severity == Severity.CRITICAL


def test_check_runner_swap_pass_fail_and_non_linux_skip(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        # Non-Linux skipped
        res_mac = check_runner_swap(rt, platform="darwin")
        assert res_mac.ok is True
        assert "skipped" in res_mac.message.lower()

        # Linux: 951 MB RAM, 2048 MB swap -> PASS
        ok_mem = "MemTotal:         973824 kB\nSwapTotal:       2097152 kB\n"
        assert check_runner_swap(rt, platform="linux", meminfo_text=ok_mem).ok is True

        # Linux: 4096 MB RAM, 0 MB swap -> PASS (RAM >= 2 GB)
        big_mem = "MemTotal:        4194304 kB\nSwapTotal:             0 kB\n"
        assert check_runner_swap(rt, platform="linux", meminfo_text=big_mem).ok is True

        # Linux: 951 MB RAM, 512 MB swap -> WARNING
        low_mem = "MemTotal:         973824 kB\nSwapTotal:        524288 kB\n"
        res_fail = check_runner_swap(rt, platform="linux", meminfo_text=low_mem)
        assert res_fail.ok is False
        assert res_fail.severity == Severity.WARNING


def test_check_runner_disk_pass_and_fail(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:

        def ok_disk(_p: Path) -> SimpleNamespace:
            return SimpleNamespace(free=20 * 1024**3)

        assert check_runner_disk(rt, disk_usage_fn=ok_disk).ok is True

        def low_disk(_p: Path) -> SimpleNamespace:
            return SimpleNamespace(free=3 * 1024**3)

        res_fail = check_runner_disk(rt, disk_usage_fn=low_disk)
        assert res_fail.ok is False
        assert res_fail.severity == Severity.WARNING


def test_check_runner_time_sync_pass_fail_and_non_linux_skip(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        assert check_runner_time_sync(rt, platform="darwin").ok is True

        res_ok = check_runner_time_sync(
            rt,
            platform="linux",
            run_cmd=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="yes\n"),
        )
        assert res_ok.ok is True

        res_no = check_runner_time_sync(
            rt,
            platform="linux",
            run_cmd=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="no\n"),
        )
        assert res_no.ok is False
        assert res_no.severity == Severity.WARNING

        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("timedatectl")

        res_err = check_runner_time_sync(rt, platform="linux", run_cmd=_boom)
        assert res_err.ok is False
        assert res_err.severity == Severity.WARNING


def test_runner_no_order_capable_credentials_pass_and_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_runner_project(tmp_path)
    monkeypatch.chdir(proj)
    sec_dir = proj / ".algodesk"
    sec_dir.mkdir(mode=0o700, exist_ok=True)
    sec_file = sec_dir / "secrets.toml"
    sec_file.write_text('telegram_bot_token = "tok"\n', encoding="utf-8")  # fake-secret
    os.chmod(sec_file, 0o600)

    with open_runtime(proj, profile="runner", ensure=True) as rt:
        checks = {c.id: c for c in build_core_checks(rt)}
        assert checks["run.safety.no_order_capable_credentials"].run().ok is True

    sec_file.write_text(
        'zerodha_access_token = "order-tok"\n',
        encoding="utf-8",  # fake-secret
    )
    os.chmod(sec_file, 0o600)
    with open_runtime(proj, profile="runner", ensure=True) as rt2:
        checks2 = {c.id: c for c in build_core_checks(rt2)}
        res_fail = checks2["run.safety.no_order_capable_credentials"].run()
        assert res_fail.ok is False
        assert res_fail.severity == Severity.CRITICAL


@pytest.mark.parametrize(
    ("mem_mb", "swap_mb", "expected_ok"),
    [
        (2048, 0, True),
        (2047, 1024, True),
        (2047, 1023, False),
        (951, 2048, True),
        (951, 0, False),
    ],
)
def test_check_runner_swap_boundaries(
    tmp_path: Path, mem_mb: int, swap_mb: int, expected_ok: bool
) -> None:
    proj = _make_runner_project(tmp_path)
    meminfo = f"MemTotal:       {mem_mb * 1024} kB\nSwapTotal:      {swap_mb * 1024} kB\n"
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        res = check_runner_swap(rt, platform="linux", meminfo_text=meminfo)
        assert res.ok is expected_ok


@pytest.mark.parametrize(
    ("free_gb", "expected_ok"),
    [(10.0, True), (9.9, False), (50.0, True)],
)
def test_check_runner_disk_boundaries(tmp_path: Path, free_gb: float, expected_ok: bool) -> None:
    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        res = check_runner_disk(
            rt, disk_usage_fn=lambda _p: SimpleNamespace(free=int(free_gb * 1024**3))
        )
        assert res.ok is expected_ok


def test_check_runner_secrets_permissions_wrong_owner_and_loose_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_runner_project(tmp_path)
    sec_dir = proj / ".algodesk"
    sec_dir.mkdir(mode=0o755, exist_ok=True)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        res_dir = check_runner_secrets_permissions(rt)
        assert res_dir.ok is False
        assert res_dir.severity == Severity.CRITICAL
        assert "chmod 700" in (res_dir.fix or "")

    os.chmod(sec_dir, 0o700)
    sec_file = sec_dir / "secrets.toml"
    sec_file.write_text('a = "b"\n', encoding="utf-8")
    os.chmod(sec_file, 0o600)
    real_lstat = os.lstat

    def _fake_lstat(p: Any) -> Any:
        st = real_lstat(p)
        if Path(p) == sec_file:
            return SimpleNamespace(st_mode=st.st_mode, st_uid=os.getuid() + 99)
        return st

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    with open_runtime(proj, profile="runner", ensure=True) as rt2:
        res_own = check_runner_secrets_permissions(rt2)
        assert res_own.ok is False
        assert res_own.severity == Severity.CRITICAL


def test_runner_doctor_cli_only_runner_profile(tmp_path: Path) -> None:
    proj = _make_runner_project(tmp_path)
    res = CliRunner().invoke(
        app,
        [
            "--root",
            str(proj),
            "--profile",
            "runner",
            "doctor",
            "--only",
            "runner.profile",
            "--verbose",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "runner.profile" in res.output


def test_runner_profile_missing_raises_config_error(tmp_path: Path) -> None:
    from algodesk.api.errors import ConfigError

    proj = _make_runner_project(tmp_path)
    with pytest.raises(ConfigError):
        load_platform(proj, profile="nonexistent_profile")


@pytest.mark.parametrize(
    ("param_name", "bad_val"),
    [
        ("runner.min_swap_mb", -1),
        ("runner.min_swap_mb", 999999),
        ("runner.min_free_disk_gb", 0),
        ("runner.min_free_disk_gb", 99999),
    ],
)
def test_runner_params_bounds_reject_out_of_range(
    tmp_path: Path, param_name: str, bad_val: int
) -> None:
    from algodesk.api.errors import ParamError

    proj = _make_runner_project(tmp_path)
    with open_runtime(proj, profile="runner", ensure=True) as rt:
        assert rt.params is not None
        with pytest.raises(ParamError):
            rt.params.set(param_name, bad_val, reason="test bounds check", by="test", channel="cli")
