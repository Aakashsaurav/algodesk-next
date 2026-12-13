"""Runner profile diagnostic doctor checks (Linux / headless host readiness)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from algodesk.api.checks import CheckResult, DoctorCheck, Severity

if TYPE_CHECKING:
    from algodesk.ops.runtime import Runtime

_MEMINFO_KB_RE = re.compile(r"^(\w+):\s+(\d+)\s+kB", re.MULTILINE)


def _read_runner_param(runtime: Runtime, key: str, default: Any) -> Any:
    if runtime.params is not None:
        try:
            val = runtime.params.get(key)
            if val is not None:
                return val
        except Exception:
            pass
    return default


def parse_meminfo_mb(text: str) -> tuple[int | None, int | None]:
    """Parse /proc/meminfo text into (mem_total_mb, swap_total_mb)."""
    values: dict[str, int] = {}
    for match in _MEMINFO_KB_RE.finditer(text):
        values[match.group(1)] = int(match.group(2))
    mem_kb = values.get("MemTotal")
    swap_kb = values.get("SwapTotal")
    return (
        mem_kb // 1024 if mem_kb is not None else None,
        swap_kb // 1024 if swap_kb is not None else None,
    )


def check_runner_profile(runtime: Runtime) -> CheckResult:
    """Verify the runner profile is active and selects the file secrets provider."""
    eff = getattr(runtime, "effective", None)
    profile = getattr(eff, "profile", None) if eff is not None else None
    prof_sec = getattr(eff, "profile_secrets_plugin", None) if eff is not None else None
    run_cfg = getattr(eff, "run", None) if eff is not None else None
    run_sec = getattr(getattr(run_cfg, "secrets", None), "plugin", None) if run_cfg else None

    if profile != "runner":
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Runner profile is not active (got {profile!r})",
            fix="Run with ALGODESK_PROFILE=runner or --profile runner",
        )
    if prof_sec != "file":
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Runner profile must select secrets plugin 'file', got {prof_sec!r}",
            fix="Set [secrets] plugin = 'file' in config/profiles/runner.toml",
        )
    if run_cfg is not None and run_sec != "file":
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Effective run secrets plugin is {run_sec!r}, expected 'file'",
            fix="Ensure profile [secrets] override is active for runner",
        )
    return CheckResult(
        ok=True,
        message="Runner profile active and selects secrets/file provider",
    )


def _check_secrets_store_permissions(
    runtime: Runtime,
    *,
    param_key: str,
    default_rel: str,
    label: str,
    missing_msg: str,
) -> CheckResult:
    """Verify a secrets/file store path and parent directory ownership, mode, and non-symlink."""
    raw_path = str(_read_runner_param(runtime, param_key, default_rel))
    p = Path(raw_path)
    if not p.is_absolute():
        p = runtime.root / p
    parent = p.parent

    uid = os.getuid() if hasattr(os, "getuid") else None

    if parent.exists() or parent.is_symlink():
        try:
            st_dir = os.lstat(parent)
        except OSError as exc:
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=f"Cannot inspect {label.lower()} directory '{parent}': {exc}",
                fix=f"Ensure '{parent}' exists with mode 700",
            )
        if stat.S_ISLNK(st_dir.st_mode):
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=f"{label} directory '{parent}' must not be a symlink",
                fix=f"Replace symlink '{parent}' with a real directory (chmod 700 {parent})",
            )
        if uid is not None and st_dir.st_uid != uid:
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=(
                    f"{label} directory '{parent}' owned by uid {st_dir.st_uid}, expected {uid}"
                ),
                fix=f"Run: chown {uid} {parent}",
            )
        if (st_dir.st_mode & 0o077) != 0:
            bad_dir_mode = oct(st_dir.st_mode & 0o777)
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=f"{label} directory '{parent}' has unsafe mode {bad_dir_mode}",
                fix=f"Run: chmod 700 {parent}",
            )

    try:
        st_file = os.lstat(p)
    except FileNotFoundError:
        return CheckResult(
            ok=True,
            message=missing_msg.format(path=p),
        )
    except OSError as exc:
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Cannot inspect {label.lower()} file '{p}': {exc}",
            fix=f"Ensure '{p}' is a regular file with mode 600",
        )

    if stat.S_ISLNK(st_file.st_mode):
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"{label} file '{p}' must not be a symlink",
            fix=f"Remove symlink '{p}' and store secrets in a regular file",
        )
    if not stat.S_ISREG(st_file.st_mode):
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"{label} path '{p}' is not a regular file",
            fix=f"Remove '{p}' and create a regular file with chmod 600 {p}",
        )
    if uid is not None and st_file.st_uid != uid:
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"{label} file '{p}' owned by uid {st_file.st_uid}, expected {uid}",
            fix=f"Run: chown {uid} {p}",
        )
    if (st_file.st_mode & 0o077) != 0:
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"{label} file '{p}' has unsafe mode {oct(st_file.st_mode & 0o777)}",
            fix=f"Run: chmod 600 {p}",
        )
    return CheckResult(
        ok=True,
        message=f"{label} file '{p}' present (mode 600, ownership OK)",
    )


def check_runner_secrets_permissions(runtime: Runtime) -> CheckResult:
    """Verify secrets/file path and parent directory ownership, mode, and non-symlink."""
    return _check_secrets_store_permissions(
        runtime,
        param_key="runner.secrets_path",
        default_rel=".algodesk/secrets.toml",
        label="Secrets",
        missing_msg="Secrets file '{path}' not created yet (empty store)",
    )


def check_runner_live_secrets(runtime: Runtime) -> CheckResult:
    """Report live-only secrets store presence and permissions (never any value)."""
    return _check_secrets_store_permissions(
        runtime,
        param_key="runner.live_secrets_path",
        default_rel=".algodesk/secrets_live.toml",
        label="Live secrets",
        missing_msg="Live secrets file '{path}' absent (not configured)",
    )


def check_runner_swap(
    runtime: Runtime,
    *,
    platform: str | None = None,
    meminfo_text: str | None = None,
) -> CheckResult:
    """Warn on Linux when total RAM is below 2 GB and active swap is below runner.min_swap_mb."""
    plat = platform if platform is not None else sys.platform
    if plat != "linux":
        return CheckResult(
            ok=True,
            message=f"Swap check skipped on {plat} (Linux only)",
        )

    min_swap_mb = int(_read_runner_param(runtime, "runner.min_swap_mb", 1024))
    text = meminfo_text
    if text is None:
        try:
            text = Path("/proc/meminfo").read_text(encoding="utf-8")
        except OSError as exc:
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=f"Could not read /proc/meminfo: {exc}",
                fix="Verify /proc/meminfo is readable on Linux",
            )

    mem_mb, swap_mb = parse_meminfo_mb(text)
    if mem_mb is None or swap_mb is None:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message="Could not parse MemTotal or SwapTotal from /proc/meminfo",
            fix="Check swap configuration with 'free -m'",
        )

    if mem_mb < 2048 and swap_mb < min_swap_mb:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=(f"Low RAM ({mem_mb} MB < 2048 MB) and swap ({swap_mb} MB < {min_swap_mb} MB)"),
            fix=f"Activate at least {min_swap_mb} MB swap file before running live/paper sessions",
        )

    return CheckResult(
        ok=True,
        message=f"Memory/swap OK (RAM {mem_mb} MB, swap {swap_mb} MB >= {min_swap_mb} MB)",
    )


def check_runner_disk(
    runtime: Runtime,
    *,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
) -> CheckResult:
    """Warn when free disk space is below runner.min_free_disk_gb."""
    min_gb = float(_read_runner_param(runtime, "runner.min_free_disk_gb", 10))
    try:
        usage = disk_usage_fn(runtime.root)
        free_gb = float(usage.free) / (1024.0**3)
    except Exception as exc:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Failed to query disk space: {exc}",
            fix="Inspect disk usage on host",
        )

    if free_gb < min_gb:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Free disk space {free_gb:.1f} GB is below {min_gb:.0f} GB",
            fix="Free up disk space or adjust runner.min_free_disk_gb",
        )
    return CheckResult(
        ok=True,
        message=f"Free disk space {free_gb:.1f} GB (>= {min_gb:.0f} GB)",
    )


def check_runner_time_sync(
    runtime: Runtime,
    *,
    platform: str | None = None,
    run_cmd: Callable[..., Any] = subprocess.run,
) -> CheckResult:
    """Check Linux NTP synchronization via timedatectl without a shell; skip on other OS."""
    _ = runtime
    plat = platform if platform is not None else sys.platform
    if plat != "linux":
        return CheckResult(
            ok=True,
            message=f"Time sync check skipped on {plat} (Linux only)",
        )

    cmd_timeout = float(_read_runner_param(runtime, "ops.pmset_timeout_s", None) or 5.0)
    try:
        proc = run_cmd(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            check=False,
            shell=False,
            timeout=cmd_timeout,
        )
    except Exception as exc:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Failed to query timedatectl: {exc}",
            fix="Ensure systemd-timesyncd or chrony is active",
        )

    out = str(getattr(proc, "stdout", "") or "").strip().lower()
    if getattr(proc, "returncode", 1) == 0 and out == "yes":
        return CheckResult(ok=True, message="Linux NTP time sync active (NTPSynchronized=yes)")

    return CheckResult(
        ok=False,
        severity=Severity.WARNING,
        message=f"Linux NTP time sync not confirmed (NTPSynchronized={out or 'unknown'})",
        fix="Enable NTP time sync: sudo timedatectl set-ntp true",
    )


def check_runner_heartbeat(runtime: Runtime) -> CheckResult:
    """Warn when secret:healthchecks_ping_url is not configured on the runner profile."""
    from algodesk.api.services import resolve_secret_ref
    from algodesk.ops.runner_morning import resolve_ops_secrets

    secrets = resolve_ops_secrets(runtime)

    val: str | None = None
    if secrets is not None:
        try:
            raw = resolve_secret_ref("secret:healthchecks_ping_url", secrets)
            if raw and str(raw).strip():
                val = str(raw).strip()
        except Exception:
            val = None

    if not val:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message="Healthchecks ping URL is not configured (secret:healthchecks_ping_url)",
            fix="Run 'bash scripts/runner_exec.sh secrets set healthchecks_ping_url'",
        )
    return CheckResult(
        ok=True,
        message="Healthchecks ping URL is configured (secret:healthchecks_ping_url)",
    )


def build_runner_checks(runtime: Runtime) -> list[DoctorCheck]:
    """Build runner-profile-specific doctor checks."""
    C, W = Severity.CRITICAL, Severity.WARNING
    return [
        DoctorCheck(id="runner.profile", severity=C, run=lambda: check_runner_profile(runtime)),
        DoctorCheck(
            id="runner.secrets_permissions",
            severity=C,
            run=lambda: check_runner_secrets_permissions(runtime),
        ),
        DoctorCheck(
            id="runner.live_secrets",
            severity=C,
            run=lambda: check_runner_live_secrets(runtime),
        ),
        DoctorCheck(id="runner.swap", severity=W, run=lambda: check_runner_swap(runtime)),
        DoctorCheck(id="runner.disk", severity=W, run=lambda: check_runner_disk(runtime)),
        DoctorCheck(id="runner.time_sync", severity=W, run=lambda: check_runner_time_sync(runtime)),
        DoctorCheck(id="runner.heartbeat", severity=W, run=lambda: check_runner_heartbeat(runtime)),
    ]
