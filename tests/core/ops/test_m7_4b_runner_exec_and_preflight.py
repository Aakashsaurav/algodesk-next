"""Tests for M7-4b runner_exec.sh wrapper, runner.remote_script param, and pull preflight."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import DataError
from algodesk.cli.app import app
from algodesk.ops.runner_sync import (
    CommandResult,
    build_remote_exec_command,
    format_preflight_table,
    preflight_runner_pull,
    pull_from_runner,
)
from algodesk.params.registry import ParamRegistry

runner = CliRunner()
_REPO_ROOT = Path(__file__).resolve().parents[3]
_EXEC_SCRIPT = _REPO_ROOT / "scripts" / "runner_exec.sh"
_ENV_SCRIPT = _REPO_ROOT / "scripts" / "env.sh"


def _make_tmp_wrapper_project(tmp_path: Path, *, with_uv_in_home: bool = True) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    scripts_dir = proj / "scripts"
    scripts_dir.mkdir(parents=True)
    shutil.copy2(_EXEC_SCRIPT, scripts_dir / "runner_exec.sh")
    shutil.copy2(_ENV_SCRIPT, scripts_dir / "env.sh")
    os.chmod(scripts_dir / "runner_exec.sh", 0o755)

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    if with_uv_in_home:
        uv_dir = fake_home / ".local" / "bin"
        uv_dir.mkdir(parents=True)
        uv_bin = uv_dir / "uv"
        uv_bin.write_text(
            """#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then
    echo "uv 0.99.1 (test)"
    exit 0
fi
printf 'CWD=%s\\n' "$(pwd -P)"
printf 'PROFILE=%s\\n' "${ALGODESK_PROFILE:-}"
for a in "$@"; do
    printf 'ARG=%s\\n' "$a"
done
""",
            encoding="utf-8",
        )
        uv_bin.chmod(uv_bin.stat().st_mode | stat.S_IXUSR)
    return proj, fake_home


def _clean_env(fake_home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(fake_home),
    }
    if extra:
        env.update(extra)
    return env


def test_runner_exec_has_executable_bit() -> None:
    assert _EXEC_SCRIPT.is_file()
    assert bool(_EXEC_SCRIPT.stat().st_mode & stat.S_IXUSR)


def test_runner_exec_selftest_default_profile_and_home_uv(tmp_path: Path) -> None:
    proj, fake_home = _make_tmp_wrapper_project(tmp_path, with_uv_in_home=True)
    res = subprocess.run(
        ["bash", str(proj / "scripts" / "runner_exec.sh"), "--selftest"],
        cwd=tmp_path,
        env=_clean_env(fake_home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ok uv 0.99.1 profile=runner"


def test_runner_exec_selftest_preserves_profile_override(tmp_path: Path) -> None:
    proj, fake_home = _make_tmp_wrapper_project(tmp_path, with_uv_in_home=True)
    res = subprocess.run(
        ["bash", str(proj / "scripts" / "runner_exec.sh"), "--selftest"],
        cwd=tmp_path,
        env=_clean_env(fake_home, {"ALGODESK_PROFILE": "default"}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ok uv 0.99.1 profile=default"


def test_runner_exec_argument_passthrough_with_spaces(tmp_path: Path) -> None:
    proj, fake_home = _make_tmp_wrapper_project(tmp_path, with_uv_in_home=True)
    res = subprocess.run(
        [
            "bash",
            str(proj / "scripts" / "runner_exec.sh"),
            "runner",
            "manifest",
            "--since",
            "2026-12-11",
            "arg with spaces",
        ],
        cwd=tmp_path,
        env=_clean_env(fake_home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert f"CWD={proj.resolve()}" in lines
    assert "PROFILE=runner" in lines
    assert "ARG=run" in lines
    assert "ARG=algodesk" in lines
    assert "ARG=arg with spaces" in lines


def test_runner_exec_missing_uv_exits_127_with_runbook_message(tmp_path: Path) -> None:
    proj, fake_home = _make_tmp_wrapper_project(tmp_path, with_uv_in_home=False)
    res = subprocess.run(
        ["bash", str(proj / "scripts" / "runner_exec.sh"), "--selftest"],
        cwd=tmp_path,
        env=_clean_env(fake_home),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 127
    combined = res.stdout + res.stderr
    assert "uv not found on this machine; install uv as in docs/RUNBOOK.md" in combined


def test_build_remote_exec_command_uses_shlex_quote() -> None:
    cmd = build_remote_exec_command(
        "algodesk-next",
        "scripts/runner_exec.sh",
        ["runner", "manifest", "--since", "2026-12-11", "two words"],
    )
    assert cmd.startswith("bash algodesk-next/scripts/runner_exec.sh ")
    assert "'two words'" in cmd
    assert "source scripts/env.sh" not in cmd
    assert ".bashrc" not in cmd


def test_runner_remote_script_param_default(tmp_path: Path) -> None:
    with ParamRegistry(tmp_path / "params.db") as reg:
        reg.load_defaults(_REPO_ROOT / "config" / "params")
        assert reg.get("runner.remote_script") == "scripts/runner_exec.sh"


def _make_preflight_runner(
    *,
    fail_at: str | None = None,
    exit_code: int = 1,
    stderr: str = "boom",
    file_count: int = 3,
) -> tuple[object, list[list[str]]]:
    calls: list[list[str]] = []

    def _run(cmd: list[str], stdin_bytes: bytes | None = None) -> CommandResult:
        calls.append(list(cmd))
        if cmd[0] == "rsync":
            return CommandResult(0, "", "")
        remote = cmd[-1]
        if fail_at == "ssh" and remote == "true":
            return CommandResult(exit_code, "", stderr)
        if fail_at == "dir" and remote.startswith("test -d"):
            return CommandResult(exit_code, "", stderr)
        if fail_at == "wrapper" and remote.startswith("test -f"):
            return CommandResult(exit_code, "", stderr)
        if fail_at == "selftest" and "--selftest" in remote:
            return CommandResult(exit_code, "", stderr)
        if fail_at == "rsync" and remote == "command -v rsync":
            return CommandResult(exit_code, "", stderr)
        if fail_at == "manifest" and "runner manifest" in remote:
            return CommandResult(exit_code, "", stderr)

        if "--selftest" in remote:
            return CommandResult(0, "ok uv 0.13.1 profile=runner", "")
        if remote == "command -v rsync":
            return CommandResult(0, "/usr/bin/rsync", "")
        if "runner manifest" in remote:
            files = [
                {"path": f"results/r1/f{i}.json", "bytes": 10, "mtime": "2026-12-11", "sha256": "a"}
                for i in range(file_count)
            ]
            return CommandResult(0, json.dumps({"files": files}), "")
        return CommandResult(0, "", "")

    return _run, calls


def test_preflight_all_ok_returns_six_checks_and_file_count() -> None:
    fake_cmd, _ = _make_preflight_runner(file_count=4)
    summary = preflight_runner_pull(command_runner=fake_cmd)  # type: ignore[arg-type]
    assert summary.all_ok is True
    assert len(summary.checks) == 7
    assert summary.checks[0].name == "ssh key usable"
    assert summary.checks[-1].name == "runner manifest"
    assert summary.checks[-1].detail == "4 file(s)"
    table = format_preflight_table(summary)
    assert "OK" in table
    assert "FAIL" not in table


@pytest.mark.parametrize(
    ("fail_at", "exit_code", "stderr", "expected_fix"),
    [
        ("ssh", 255, "Connection timed out", "check `ssh runner` works and the host key is known"),
        (
            "selftest",
            127,
            "bash: line 1: uv: command not found",
            "install uv as in docs/RUNBOOK.md",
        ),
        ("dir", 1, "", "ensure 'algodesk-next' exists on 'runner'"),
        ("wrapper", 1, "", "on the SERVER run: cd ~/algodesk-next && git pull"),
        ("rsync", 1, "", "install rsync on 'runner'"),
        ("manifest", 2, "manifest failed", "runner manifest --json"),
    ],
)
def test_preflight_failure_classes_and_exact_fixes(
    fail_at: str, exit_code: int, stderr: str, expected_fix: str
) -> None:
    fake_cmd, _ = _make_preflight_runner(fail_at=fail_at, exit_code=exit_code, stderr=stderr)
    summary = preflight_runner_pull(command_runner=fake_cmd)  # type: ignore[arg-type]
    assert summary.all_ok is False
    failed = summary.first_failure
    assert failed is not None
    assert expected_fix in failed.fix
    table = format_preflight_table(summary)
    assert "FAIL" in table
    assert expected_fix in table


def test_pull_refuses_to_start_when_preflight_fails(tmp_path: Path) -> None:
    fake_cmd, calls = _make_preflight_runner(fail_at="wrapper", exit_code=1, stderr="")
    with pytest.raises(DataError, match="on the SERVER run: cd ~/algodesk-next && git pull"):
        pull_from_runner(tmp_path, command_runner=fake_cmd)  # type: ignore[arg-type]
    assert not any(c[0] == "rsync" for c in calls)


def test_cli_runner_pull_check_ok_and_fail_exit_code(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok_cmd, _ = _make_preflight_runner(file_count=2)
    monkeypatch.setattr(
        "algodesk.cli.runner.preflight_runner_pull",
        lambda **kw: preflight_runner_pull(**kw, command_runner=ok_cmd),
    )  # type: ignore[arg-type]
    r_ok = runner.invoke(app, ["--root", str(tmp_project), "runner", "pull", "--check"])
    assert r_ok.exit_code == 0, r_ok.output
    assert "2 file(s)" in r_ok.output

    fail_cmd, _ = _make_preflight_runner(fail_at="ssh", exit_code=255, stderr="timed out")
    monkeypatch.setattr(
        "algodesk.cli.runner.preflight_runner_pull",
        lambda **kw: preflight_runner_pull(**kw, command_runner=fail_cmd),
    )  # type: ignore[arg-type]
    r_fail = runner.invoke(app, ["--root", str(tmp_project), "runner", "pull", "--check"])
    assert r_fail.exit_code == 1
    assert "FAIL" in r_fail.output
    assert "check `ssh runner` works and the host key is known" in r_fail.output
