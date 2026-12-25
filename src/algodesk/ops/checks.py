"""Core platform doctor diagnostic checks (read-only)."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import sys
import tomllib
import urllib.parse
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from algodesk.api.checks import CheckResult, DoctorCheck, Severity
from algodesk.api.errors import ConfigError
from algodesk.api.kinds import Mode, PluginKind
from algodesk.journal.store import unclosed_runs, verify_journal
from algodesk.params.store import SCHEMA_VERSION
from algodesk.registry.base_checks import registry_doctor_checks

if TYPE_CHECKING:
    from algodesk.ops.runtime import Runtime


def _satisfies_requires_python(ver: tuple[int, int, int], spec: str) -> bool:
    ops: dict[str, Callable[[tuple[int, ...]], bool]] = {
        ">=": lambda t: ver[: len(t)] >= t,
        "<=": lambda t: ver[: len(t)] <= t,
        "<": lambda t: ver[: len(t)] < t,
        ">": lambda t: ver[: len(t)] > t,
        "==": lambda t: ver[: len(t)] == t,
    }
    for clause in (c.strip() for c in spec.split(",") if c.strip()):
        for op, fn in ops.items():
            if clause.startswith(op):
                t = tuple(int(x) for x in clause[len(op) :].rstrip(".*").split("."))
                if not fn(t):
                    return False
                break
    return True


def _check_python_version(root: Path) -> CheckResult:
    pyproject = root / "pyproject.toml"
    req_spec = ">=3.13,<3.14"
    if pyproject.is_file():
        try:
            with open(pyproject, "rb") as f:
                data = tomllib.load(f)
            req_spec = str(data.get("project", {}).get("requires-python", req_spec))
        except Exception:
            pass

    ver = sys.version_info
    cur = f"{ver.major}.{ver.minor}.{ver.micro}"
    if _satisfies_requires_python((ver.major, ver.minor, ver.micro), req_spec):
        return CheckResult(ok=True, message=f"Python {cur} satisfies requires-python ({req_spec})")
    return CheckResult(
        ok=False,
        message=f"Python {cur} does not satisfy requires-python ({req_spec})",
        fix=f"Use Python matching '{req_spec}'",
    )


def _check_env_isolated(root: Path) -> CheckResult:
    root_resolved = root.resolve()
    interp_real = Path(os.path.realpath(sys.executable))
    expected_py = root_resolved / ".local" / "python"
    if not (interp_real.is_relative_to(expected_py) or interp_real == expected_py):
        return CheckResult(
            ok=False,
            message=f"Interpreter realpath '{interp_real}' is not under '{expected_py}'",
            fix="Run 'source scripts/env.sh' to use isolated Python",
        )

    prefix_real = Path(os.path.realpath(sys.prefix))
    expected_venv = root_resolved / ".venv"
    if not (prefix_real.is_relative_to(expected_venv) or prefix_real == expected_venv):
        return CheckResult(
            ok=False,
            message=f"Virtual environment prefix '{prefix_real}' is not under '{expected_venv}'",
            fix="Run 'source scripts/env.sh' to activate project virtualenv",
        )

    if os.environ.get("PYTHONNOUSERSITE") != "1":
        return CheckResult(
            ok=False,
            message="PYTHONNOUSERSITE is not set to 1",
            fix="Run 'source scripts/env.sh' to disable user site packages",
        )

    uv_paths = {
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PYTHON_BIN_DIR",
        "UV_TOOL_DIR",
        "UV_TOOL_BIN_DIR",
        "UV_PROJECT_ENVIRONMENT",
    }
    for var in uv_paths:
        val = os.environ.get(var)
        if val:
            p = Path(val).resolve()
            if not (p.is_relative_to(root_resolved) or p == root_resolved):
                return CheckResult(
                    ok=False,
                    message=f"{var} points outside project: '{val}'",
                    fix="Run 'source scripts/env.sh' to isolate UV environment",
                )

    return CheckResult(ok=True, message="Environment is fully isolated inside workspace root")


def _check_config_valid(runtime: Runtime) -> CheckResult:
    if runtime.effective is None or runtime.effective.platform is None:
        return CheckResult(
            ok=False,
            message="Platform configuration is not loaded",
            fix="Check config/platform.toml syntax and validity",
        )
    return CheckResult(
        ok=True,
        message=f"Configuration valid (hash {runtime.effective.hash[:16]})",
    )


def _check_paths_ready(runtime: Runtime) -> CheckResult:
    root_resolved = runtime.root.resolve()
    dirs = [
        runtime.paths.data,
        runtime.paths.logs,
        runtime.paths.results,
        runtime.paths.local,
    ]
    missing: list[Path] = []
    unwritable: list[Path] = []

    for d in dirs:
        d_res = d.resolve()
        if not (d_res.is_relative_to(root_resolved) or d_res == root_resolved):
            return CheckResult(
                ok=False,
                message=f"Path '{d}' escapes project root '{root_resolved}'",
                fix="Configure paths to reside inside project workspace",
                severity=Severity.CRITICAL,
            )
        if not d.exists():
            missing.append(d)
        elif not os.access(d, os.W_OK | os.X_OK):
            unwritable.append(d)

    if unwritable:
        names = ", ".join(str(p) for p in unwritable)
        return CheckResult(
            ok=False,
            message=f"Directories are not writable: {names}",
            fix="Grant write permissions to workspace directories",
            severity=Severity.CRITICAL,
        )

    if missing:
        names = ", ".join(str(p) for p in missing)
        return CheckResult(
            ok=False,
            message=f"Directories not created yet: {names}",
            fix="Run runtime with ensure=True or create directories",
            severity=Severity.WARNING,
        )

    return CheckResult(ok=True, message="All runtime paths exist inside project and are writable")


def _check_params_db(runtime: Runtime) -> CheckResult:
    db_path = runtime.state.params_db
    if not db_path.exists():
        return CheckResult(ok=True, message="params.db absent (will be initialized on first write)")

    try:
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            cur = conn.execute("PRAGMA quick_check;")
            row = cur.fetchone()
            if not row or row[0] != "ok":
                return CheckResult(
                    ok=False,
                    message="params.db failed quick integrity check",
                    fix="Restore params.db from backup or re-initialize",
                )
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version';"
            )
            if cur.fetchone():
                cur = conn.execute("SELECT MAX(version) FROM schema_version;")
                v_row = cur.fetchone()
                ver = v_row[0] if v_row and v_row[0] is not None else 0
                if ver > SCHEMA_VERSION:
                    return CheckResult(
                        ok=False,
                        message=f"params.db schema version {ver} is newer than supported",
                        fix="Upgrade algodesk",
                    )
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='param_history';"
            )
            if cur.fetchone():
                cur = conn.execute(
                    """
                    SELECT h.name, h.scope, h.reason
                    FROM param_history h
                    INNER JOIN (
                        SELECT name, scope, MAX(id) as max_id
                        FROM param_history
                        GROUP BY name, scope
                    ) latest ON h.id = latest.max_id
                    WHERE h.status = 'invalidated';
                    """
                )
                inv_row = cur.fetchone()
                if inv_row:
                    return CheckResult(
                        ok=False,
                        severity=Severity.WARNING,
                        message=f"Parameter override invalidated: {inv_row[0]}@{inv_row[1]}",
                        fix="Review parameter overrides and update configuration",
                    )
        finally:
            conn.close()
        return CheckResult(ok=True, message="params.db opened cleanly with current schema")
    except Exception as exc:
        return CheckResult(
            ok=False,
            message=f"Failed to open params.db: {exc}",
            fix="Restore params.db from backup",
        )


def _find_shipped_core_toml() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "config" / "params" / "core.toml"
        if candidate.is_file():
            return candidate
    return None


def _read_toml_param(path: Path, name: str) -> Any:
    if path.is_file():
        try:
            for item in tomllib.loads(path.read_text("utf-8")).get("param", []):
                if item.get("name") == name:
                    return item.get("default")
        except Exception:
            pass
    return None


def _resolve_min_free_disk_gb(runtime: Runtime) -> float:
    if runtime.params is not None:
        try:
            if (val := runtime.params.get("ops.min_free_disk_gb")) is not None:
                return float(val)
        except Exception:
            pass
    core = runtime.root / "config" / "params" / "core.toml"
    p = core if core.is_file() else (_find_shipped_core_toml() or core)
    if (v := _read_toml_param(p, "ops.min_free_disk_gb")) is not None:
        return float(v)
    raise ConfigError(
        what="Missing required parameter 'ops.min_free_disk_gb'",
        where="ops.disk",
        fix="Define ops.min_free_disk_gb in config/params/core.toml",
    )


def _resolve_max_clock_offset_ms(runtime: Runtime) -> int:
    if runtime.params is not None:
        try:
            if (val := runtime.params.get("ops.max_clock_offset_ms")) is not None:
                return int(val)
        except Exception:
            pass
    rt_toml = runtime.root / "config" / "params" / "runtime.toml"
    v = _read_toml_param(rt_toml, "ops.max_clock_offset_ms")
    return int(v) if v is not None else 500


def _check_disk_free(runtime: Runtime) -> CheckResult:
    required_gb = _resolve_min_free_disk_gb(runtime)

    try:
        usage = shutil.disk_usage(runtime.root)
        free_gb = usage.free / (1024**3)
        if free_gb >= required_gb:
            return CheckResult(
                ok=True,
                message=(
                    f"Free disk space {free_gb:.1f} GB meets guidance (>= {required_gb:.1f} GB)"
                ),
            )
        return CheckResult(
            ok=False,
            message=f"Free disk space {free_gb:.1f} GB is below minimum {required_gb:.1f} GB",
            fix="Free up disk space on the volume hosting the workspace",
        )
    except Exception as exc:
        return CheckResult(
            ok=False,
            message=f"Failed to check disk space: {exc}",
            fix="Inspect disk usage on host machine",
        )


def _check_journal_integrity(runtime: Runtime) -> CheckResult:
    j_path = runtime.state.journal_db
    if not j_path.exists():
        return CheckResult(
            ok=True,
            message="journal.db absent (will be created on first write)",
        )

    res = verify_journal(j_path)
    if res.ok:
        return CheckResult(
            ok=True,
            message=f"Journal integrity verified: {res.checked} events",
        )
    return CheckResult(
        ok=False,
        message=f"Journal integrity check failed: {res.reason}",
        fix="Inspect corrupted journal or restore from backup",
    )


def _check_journal_closed_cleanly(runtime: Runtime) -> CheckResult:
    j_path = runtime.state.journal_db
    if not j_path.exists():
        return CheckResult(ok=True, message="journal.db absent")

    unclosed = unclosed_runs(j_path)
    if not unclosed:
        return CheckResult(ok=True, message="All journal runs closed cleanly")

    run_ids = [str(r.get("run_id", r)) for r in unclosed]
    return CheckResult(
        ok=False,
        message=f"{len(unclosed)} unclosed run(s) found in journal: {', '.join(run_ids)}",
        fix="Investigate aborted runs or mark them closed",
    )


def _build_env_checks(runtime: Runtime) -> list[DoctorCheck]:
    C = Severity.CRITICAL
    return [
        DoctorCheck(
            id="python.version", severity=C, run=lambda: _check_python_version(runtime.root)
        ),
        DoctorCheck(id="env.isolated", severity=C, run=lambda: _check_env_isolated(runtime.root)),
        DoctorCheck(id="config.valid", severity=C, run=lambda: _check_config_valid(runtime)),
        DoctorCheck(id="paths.ready", severity=C, run=lambda: _check_paths_ready(runtime)),
        DoctorCheck(id="params.db", severity=C, run=lambda: _check_params_db(runtime)),
    ]


def _check_ticks_projection(runtime: Runtime) -> CheckResult:
    """Doctor check: warn when projected 10 days of ticks exceed registry fraction of free disk."""
    fraction = 0.5
    if runtime.params is not None:
        try:
            val = runtime.params.get("recorder.max_disk_fraction")
            if val is not None:
                fraction = float(val)
        except Exception:
            pass
    if fraction == 0.5:
        data_toml = runtime.root / "config" / "params" / "data.toml"
        v = _read_toml_param(data_toml, "recorder.max_disk_fraction")
        if v is not None:
            fraction = float(v)

    try:
        usage = shutil.disk_usage(runtime.root)
        free_bytes = float(usage.free)
        warn_limit_bytes = free_bytes * fraction

        proj_day_bytes: float | None = None
        results_dir = runtime.paths.results
        if results_dir.is_dir():
            for m_path in sorted(results_dir.glob("*/metrics.json"), reverse=True):
                try:
                    m_data = json.loads(m_path.read_text(encoding="utf-8"))
                    if (
                        "projected_full_day_mb" in m_data
                        and float(m_data["projected_full_day_mb"]) > 0
                    ):
                        proj_day_bytes = float(m_data["projected_full_day_mb"]) * 1024.0 * 1024.0
                        break
                    rec_bytes = float(m_data.get("recorder_bytes", 0))
                    cov_pct = float(m_data.get("session_coverage_pct", 0.0))
                    if rec_bytes > 0 and cov_pct > 0.0:
                        proj_day_bytes = rec_bytes / (cov_pct / 100.0)
                        break
                except Exception:
                    pass

        if proj_day_bytes is None:
            num_inst = 6
            proj_day_bytes = num_inst * 50.0 * 1024.0 * 1024.0

        proj_10d_bytes = proj_day_bytes * 10.0
        proj_10d_gb = proj_10d_bytes / (1024.0**3)
        free_gb = free_bytes / (1024.0**3)

        if proj_10d_bytes > warn_limit_bytes:
            return CheckResult(
                ok=False,
                message=(
                    f"Projected 10-day tick volume ({proj_10d_gb:.2f} GB) exceeds "
                    f"{fraction:.0%} of free disk space ({free_gb:.1f} GB)"
                ),
                fix="Free up disk space or adjust recorder.max_disk_fraction in parameter registry",
            )
        return CheckResult(
            ok=True,
            message=(
                f"Projected 10-day tick volume ({proj_10d_gb:.2f} GB) is within "
                f"{fraction:.0%} of free disk space ({free_gb:.1f} GB)"
            ),
        )
    except Exception as exc:
        return CheckResult(
            ok=False,
            message=f"Failed to check disk ticks projection: {exc}",
            fix="Inspect disk usage on host machine",
        )


def _build_journal_and_disk_checks(runtime: Runtime) -> list[DoctorCheck]:
    W, C = Severity.WARNING, Severity.CRITICAL
    return [
        DoctorCheck(id="disk.free", severity=W, run=lambda: _check_disk_free(runtime)),
        DoctorCheck(
            id="disk.ticks_projection",
            severity=W,
            run=lambda: _check_ticks_projection(runtime),
        ),
        DoctorCheck(
            id="journal.integrity", severity=C, run=lambda: _check_journal_integrity(runtime)
        ),
        DoctorCheck(
            id="journal.closed_cleanly",
            severity=W,
            run=lambda: _check_journal_closed_cleanly(runtime),
        ),
        DoctorCheck(
            id="control.telegram",
            severity=W,
            run=lambda: _check_control_telegram(runtime),
        ),
    ]


def _resolve_doctor_secrets(runtime: Runtime) -> Any:
    secrets = getattr(runtime, "secrets", None)
    if secrets is not None:
        return secrets
    plugins = getattr(runtime, "plugins", None)
    if plugins is None:
        return None
    p_name: str | None = None
    eff = getattr(runtime, "effective", None)
    run_cfg = getattr(eff, "run", None) if eff is not None else None
    if run_cfg is not None and getattr(run_cfg, "secrets", None) is not None:
        p_name = run_cfg.secrets.plugin
    elif eff is not None and getattr(eff, "profile_secrets_plugin", None):
        p_name = str(eff.profile_secrets_plugin)
    elif sys.platform == "darwin":
        p_name = "keychain"
    else:
        p_name = "env"
    try:
        from algodesk.ops.context import build_context

        p_ctx = build_context(
            Mode.RESEARCH, run_id="doctor_control", params=getattr(runtime, "params", None)
        )
        return plugins.create("secrets", p_name, config={}, ctx=p_ctx)
    except Exception:
        return None


def _has_secret(secrets: Any, names: set[str], key: str) -> bool:
    if key in names:
        return True
    try:
        val = secrets.get(key)
        return bool(str(val).strip())
    except Exception:
        return False


def resolve_control_state(
    params: Any,
    secrets: Any,
    mode: Mode | str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Compute effective Telegram control state and reason without network calls."""
    param_enabled = True
    if params is not None:
        try:
            raw_en = params.get("control.enabled")
            param_enabled = bool(getattr(raw_en, "value", raw_en))
        except Exception:
            param_enabled = True

    has_token = False
    has_chat = False
    if secrets is not None:
        names: set[str] = set()
        try:
            names = set(secrets.names())
        except Exception:
            pass
        has_token = _has_secret(secrets, names, "telegram_bot_token")
        has_chat = _has_secret(secrets, names, "telegram_chat_id")

    missing = [
        n for n, ok in (("telegram_bot_token", has_token), ("telegram_chat_id", has_chat)) if not ok
    ]
    mode_str = (
        (mode.value if hasattr(mode, "value") else str(mode)).lower() if mode is not None else None
    )
    mode_ok = mode_str is None or mode_str in ("paper", "live")
    effective = bool(param_enabled and has_token and has_chat and mode_ok)

    reasons: list[str] = []
    if not param_enabled:
        reasons.append("control.enabled=false")
    if missing:
        reasons.append(f"missing secrets: {', '.join(missing)}")
    if not mode_ok:
        reasons.append(f"mode={mode_str} (requires paper or live)")
    reason = "enabled" if effective else "; ".join(reasons)
    details = {
        "param_enabled": param_enabled,
        "has_token": has_token,
        "has_chat": has_chat,
        "missing": missing,
        "mode": mode_str,
    }
    return effective, reason, details


def _check_control_telegram(runtime: Runtime) -> CheckResult:
    """Check Telegram control secrets and effective enabled state without network calls."""
    secrets = _resolve_doctor_secrets(runtime)
    eff_cfg = getattr(runtime, "effective", None)
    run_cfg = getattr(eff_cfg, "run", None) if eff_cfg is not None else None
    mode = getattr(run_cfg, "mode", None) if run_cfg is not None else None
    effective, reason, details = resolve_control_state(
        params=getattr(runtime, "params", None),
        secrets=secrets,
        mode=mode,
    )
    if effective:
        scope_note = f"mode={details['mode']}" if details["mode"] else "paper/live"
        return CheckResult(
            ok=True,
            message=(
                f"Telegram control enabled ({scope_note}; secrets present, control.enabled=true)"
            ),
        )
    if not details["param_enabled"] or details["mode"] not in (None, "paper", "live"):
        return CheckResult(
            ok=True,
            message=f"Telegram control disabled ({reason})",
        )
    return CheckResult(
        ok=False,
        severity=Severity.WARNING,
        message=f"Telegram control disabled ({reason})",
        fix="Run 'algodesk telegram setup' to configure bot token and chat id",
    )


def _check_data_verify_quick(runtime: Runtime) -> CheckResult:
    data_dir = runtime.paths.data
    manifest_db = data_dir / "state" / "data_manifest.db"
    if not manifest_db.exists() and (data_dir / "manifest.db").exists():
        manifest_db = data_dir / "manifest.db"
    if not manifest_db.exists():
        return CheckResult(ok=True, message="Data manifest absent (will be created on first write)")
    try:
        from algodesk.data.manifest import DataManifest

        m = DataManifest(manifest_db)
        files = m.get_files()
        parts = m.get_parts()
        m.close()
        return CheckResult(
            ok=True,
            message=f"Data store ready ({len(files)} tick parts, {len(parts)} bar parts)",
        )
    except Exception as exc:
        return CheckResult(
            ok=False,
            message=f"Data manifest check failed: {exc}",
            fix="Inspect data_manifest.db or run 'algodesk data verify'",
        )


def _check_data_quarantine(runtime: Runtime) -> CheckResult:
    data_dir = runtime.paths.data
    manifest_db = data_dir / "state" / "data_manifest.db"
    if not manifest_db.exists() and (data_dir / "manifest.db").exists():
        manifest_db = data_dir / "manifest.db"
    q_dir = data_dir / ".quarantine"
    unpurged_count = 0
    if manifest_db.exists():
        try:
            from algodesk.data.manifest import DataManifest

            m = DataManifest(manifest_db)
            q_items = m.get_quarantine(status="quarantined")
            unpurged_count = len(q_items)
            m.close()
        except Exception:
            pass
    elif q_dir.exists():
        unpurged_count = len([d for d in q_dir.iterdir() if d.is_dir()])

    if unpurged_count > 0:
        return CheckResult(
            ok=False,
            message=f"{unpurged_count} quarantined chunk(s) found in data store",
            severity=Severity.WARNING,
            fix="Inspect with 'algodesk data quarantine list' and purge or release",
        )
    return CheckResult(ok=True, message="Quarantine clean (0 items)")


def _check_data_warmup_source(runtime: Runtime) -> CheckResult:
    try:
        brokers = runtime.plugins.list("broker")
    except Exception:
        # pyrefly: ignore[implicit-any-empty-container]
        brokers = []
    src: str | None = None
    if runtime.params is not None:
        try:
            val = runtime.params.get("data.warmup_source")
            if val:
                src = str(val)
        except Exception:
            pass
    if src is None and not brokers:
        return CheckResult(
            ok=True,
            message="No broker plugins configured; warmup source check skipped",
        )
    src_to_check = src or "upstox"
    try:
        p_info = runtime.plugins.info("broker", src_to_check)
        if p_info:
            return CheckResult(
                ok=True,
                message=f"Warm-up data source '{src_to_check}' is valid and registered",
            )
    except Exception:
        pass
    return CheckResult(
        ok=False,
        severity=Severity.CRITICAL,
        message=(
            f"Configured warm-up data source '{src_to_check}' is not registered as a broker plugin"
        ),
        fix=(
            f"Ensure broker plugin '{src_to_check}' exists or configure 'data.warmup_source' "
            "in config/params/data.toml"
        ),
    )


def _check_calendar_coverage_horizon(runtime: Runtime) -> CheckResult:
    from datetime import date

    warn_days = 30
    if runtime.params is not None:
        try:
            val = runtime.params.get("calendar.warn_days")
            if val is not None:
                warn_days = int(val)
        except Exception:
            pass

    today = date.today()
    cal_data_dir = runtime.root / "plugins" / "calendars" / "exchange" / "data"
    if not cal_data_dir.is_dir():
        return CheckResult(ok=True, message="No calendar data directory found")

    expiring: list[str] = []
    for f in sorted(cal_data_dir.glob("*.toml")):
        try:
            with open(f, "rb") as fh:
                data = tomllib.load(fh)
            c_end = data.get("coverage_end")
            exch = data.get("exchange", f.stem)
            if isinstance(c_end, date):
                days_left = (c_end - today).days
                if days_left <= warn_days:
                    expiring.append(f"{exch} ({days_left}d left)")
        except Exception:
            pass

    if expiring:
        exp_list = ", ".join(expiring)
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Calendar coverage horizon warning: {exp_list} (<= {warn_days} days)",
            fix="Update calendar data TOML with upcoming year holidays",
        )
    return CheckResult(
        ok=True,
        message=f"Calendar coverage valid for all exchanges (> {warn_days} days remaining)",
    )


def _check_market_closure_disagreements(runtime: Runtime) -> CheckResult:
    data_dir = runtime.paths.data
    m_path = data_dir / "state" / "data_manifest.db"
    if not m_path.exists() and (data_dir / "manifest.db").exists():
        m_path = data_dir / "manifest.db"
    if not m_path.exists():
        return CheckResult(ok=True, message="No data manifest found")

    try:
        from algodesk.data.closures import check_market_closure_disagreements
        from algodesk.data.manifest import DataManifest
        from algodesk.ops.context import build_context

        manifest = DataManifest(m_path)
        p_ctx = build_context(Mode.RESEARCH, run_id="doctor_check_closures")
        total = 0
        for exch in ("NSE", "BSE", "MCX"):
            cal_plugin = None
            try:
                cal_plugin = runtime.plugins.create(
                    PluginKind.CALENDAR, "exchange", config={"exchange": exch.lower()}, ctx=p_ctx
                )
            except Exception:
                pass
            from algodesk.api.protocols import Calendar

            cal_typed: Calendar | None = cal_plugin if isinstance(cal_plugin, Calendar) else None
            total += len(check_market_closure_disagreements(manifest, cal_typed, exch))

        if total > 0:
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=f"{total} unresolved market closure disagreement(s) found",
                fix="Run 'algodesk data closures check' and update calendar data",
            )
    except Exception as exc:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Error checking market closure disagreements: {exc}",
            fix="Run 'algodesk data closures check' and inspect manifest or calendar plugins",
        )
    return CheckResult(ok=True, message="No unresolved market closure disagreements")


def _check_legacy_instrument_ids(runtime: Runtime) -> CheckResult:
    try:
        data_dir = runtime.paths.data
        if not data_dir.exists():
            return CheckResult(ok=True, message="No legacy instrument IDs remaining")
        manifest_db = data_dir / "state" / "data_manifest.db"
        if not manifest_db.exists() and (data_dir / "manifest.db").exists():
            manifest_db = data_dir / "manifest.db"
        if not manifest_db.exists():
            return CheckResult(ok=True, message="No legacy instrument IDs remaining")

        from algodesk.data.manifest import DataManifest
        from algodesk.data.migration import build_migration_plan

        manifest = DataManifest(manifest_db)
        plan = build_migration_plan(runtime.paths.data, manifest)
        if plan.total_files > 0:
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=(
                    f"{plan.total_files} legacy partition file(s) remain across legacy identifiers"
                ),
                fix=(
                    "Run 'algodesk data migrate-ids --apply' then "
                    "'algodesk data migrate-ids --finalize'"
                ),
            )
    except Exception as exc:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Error checking legacy instrument IDs: {exc}",
            fix="Inspect manifest and data directories",
        )
    return CheckResult(ok=True, message="No legacy instrument IDs remaining")


def _check_instrument_master_diff(runtime: Runtime) -> CheckResult:
    try:
        data_dir = runtime.paths.data
        if not (data_dir / "instruments").exists():
            return CheckResult(
                ok=True,
                message="Instrument master diff: insufficient history for diff",
            )
        from algodesk.api.alias import resolve_alias
        from algodesk.data.groups import load_groups
        from algodesk.data.instruments_store import InstrumentStore

        store = InstrumentStore(data_dir)
        dates = store.list_dates("upstox")
        if len(dates) < 2:
            return CheckResult(
                ok=True,
                message="Instrument master diff: insufficient history for diff",
            )

        report = store.diff("upstox", dates[-2], dates[-1])
        if not report.has_changes:
            return CheckResult(ok=True, message="Instrument master diff: no changes detected")

        groups_dir = runtime.root / "config" / "groups"
        if not groups_dir.exists():
            return CheckResult(ok=True, message="Instrument master diff: no groups config")
        groups = load_groups(groups_dir)
        all_members: set[str] = set()
        for g_members in groups.values():
            all_members.update(str(resolve_alias(m)) for m in g_members)

        changed_universe = [c for c in report.changed if str(c.id) in all_members]
        removed_universe = [i for i in report.removed if str(i.id) in all_members]

        if changed_universe or removed_universe:
            details = []
            for c in changed_universe:
                f_diffs = [f"{k}: {v[0]}->{v[1]}" for k, v in c.changes.items()]
                details.append(f"{c.id} ({', '.join(f_diffs)})")
            for r in removed_universe:
                details.append(f"{r.id} (REMOVED)")
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=(
                    "Instrument master diff detected changes to universe members: "
                    f"{'; '.join(details)}"
                ),
                fix="Inspect universe member specifications and parameter constraints",
            )
    except Exception as exc:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Error checking instrument master diff: {exc}",
            fix="Inspect data/instruments store",
        )
    return CheckResult(ok=True, message="Instrument master diff: no universe members affected")


def _find_latest_complete_trading_day(cal: Any, today: date, now_ist: datetime) -> date:
    """Determine the latest trading session that has completed market close."""
    check_date = today if now_ist.time() >= time(15, 30) else today - timedelta(days=1)
    while check_date >= today - timedelta(days=60):
        try:
            if cal.is_trading_day(check_date):
                break
        except Exception:
            pass
        check_date -= timedelta(days=1)
    return check_date


def _compute_instrument_lag(
    instruments: list[str],
    latest_by_inst: dict[str, date],
    latest_complete_date: date,
    cal: Any,
    warn_days: int,
) -> tuple[int, str | None]:
    """Calculate maximum trading days lag across instruments."""
    max_lag, lagging_inst = 0, None
    for inst in instruments:
        last_dt = latest_by_inst.get(inst)
        if last_dt is None:
            lag = warn_days + 1
        elif last_dt >= latest_complete_date:
            lag = 0
        else:
            cur = last_dt + timedelta(days=1)
            lag = 0
            while cur <= latest_complete_date:
                try:
                    if cal.is_trading_day(cur):
                        lag += 1
                except Exception:
                    pass
                cur += timedelta(days=1)
        if lag > max_lag:
            max_lag, lagging_inst = lag, inst
    return max_lag, lagging_inst


def _load_latest_1m_bar_dates(manifest_db: Path) -> dict[str, date]:
    """Scan manifest for latest 1m bar dates by instrument."""
    from algodesk.data.manifest import DataManifest

    m = DataManifest(manifest_db)
    latest_by_inst: dict[str, date] = {}
    try:
        datasets = {ds.dataset_id: ds for ds in m.list_datasets(kind="bars", timeframe="1m")}
        for p in m.get_parts():
            if (ds := datasets.get(p.dataset_id)) and p.first_ts:
                p_date = date.fromisoformat(p.first_ts[:10])
                if ds.instrument not in latest_by_inst or p_date > latest_by_inst[ds.instrument]:
                    latest_by_inst[ds.instrument] = p_date
    finally:
        m.close()
    return latest_by_inst


def _check_data_accumulation_lag(runtime: Runtime) -> CheckResult:
    """Doctor check: warns if data accumulation lag exceeds data.accumulate_lag_warn_days."""
    warn_days = 3
    if runtime.params is not None:
        try:
            val = runtime.params.get("data.accumulate_lag_warn_days")
            if val is not None:
                warn_days = int(val)
        except Exception:
            pass

    manifest_db = runtime.paths.data / "state" / "data_manifest.db"
    if not manifest_db.exists() and (runtime.paths.data / "manifest.db").exists():
        manifest_db = runtime.paths.data / "manifest.db"
    if not manifest_db.exists():
        return CheckResult(
            ok=True, message="No data manifest found, skipping accumulation lag check"
        )

    import zoneinfo

    from algodesk.api import Mode, PluginKind
    from algodesk.data.groups import get_group, load_groups
    from algodesk.ops.context import build_context

    now_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata"))
    try:
        p_ctx = build_context(Mode.RESEARCH, run_id="doctor_accumulate_lag", params=runtime.params)
        cal = runtime.plugins.create(
            PluginKind.CALENDAR, "exchange", config={"exchange": "nse"}, ctx=p_ctx
        )
    except Exception:
        return CheckResult(
            ok=True, message="Calendar not available, skipping accumulation lag check"
        )

    latest_complete_date = _find_latest_complete_trading_day(cal, now_ist.date(), now_ist)
    groups_dir = runtime.root / "config" / "groups"
    instruments = get_group("demo5", groups_dir) or [
        m for g in load_groups(groups_dir).values() for m in g
    ]
    if not instruments:
        return CheckResult(ok=True, message="No instruments configured for accumulation check")

    latest_by_inst = _load_latest_1m_bar_dates(manifest_db)
    max_lag, lagging_inst = _compute_instrument_lag(
        instruments, latest_by_inst, latest_complete_date, cal, warn_days
    )
    if max_lag > warn_days:
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=(
                f"Accumulation lag is {max_lag} trading day(s) for {lagging_inst} "
                f"(exceeds {warn_days} days)"
            ),
            fix="Run 'algodesk data accumulate' to backfill intraday bars",
        )
    return CheckResult(
        ok=True, message=f"Accumulation lag is within threshold ({max_lag} <= {warn_days} days)"
    )


def _build_data_doctor_checks(runtime: Runtime) -> list[DoctorCheck]:
    return [
        DoctorCheck(
            id="data.verify_quick",
            severity=Severity.WARNING,
            run=lambda: _check_data_verify_quick(runtime),
        ),
        DoctorCheck(
            id="data.quarantine",
            severity=Severity.WARNING,
            run=lambda: _check_data_quarantine(runtime),
        ),
        DoctorCheck(
            id="data.warmup_source",
            severity=Severity.CRITICAL,
            run=lambda: _check_data_warmup_source(runtime),
        ),
        DoctorCheck(
            id="calendar.coverage_horizon",
            severity=Severity.WARNING,
            run=lambda: _check_calendar_coverage_horizon(runtime),
        ),
        DoctorCheck(
            id="data.closure_disagreements",
            severity=Severity.WARNING,
            run=lambda: _check_market_closure_disagreements(runtime),
        ),
        DoctorCheck(
            id="data.legacy_ids",
            severity=Severity.WARNING,
            run=lambda: _check_legacy_instrument_ids(runtime),
        ),
        DoctorCheck(
            id="instruments.diff_warnings",
            severity=Severity.WARNING,
            run=lambda: _check_instrument_master_diff(runtime),
        ),
        DoctorCheck(
            id="data.accumulation_lag",
            severity=Severity.WARNING,
            run=lambda: _check_data_accumulation_lag(runtime),
        ),
    ]


def format_killswitch_active_message(status: dict[str, Any]) -> str:
    """Format the critical active kill-switch message, calling out test/prop leftovers."""
    reason = str(status.get("reason") or "unknown")
    by = str(status.get("by") or "unknown")
    since = str(status.get("ts") or "unknown")
    leftover = (
        " (probably a test leftover)"
        if (
            by.strip().lower() in ("test", "prop")
            or reason.strip().lower() in ("test", "prop")
            or "by test" in reason.lower()
        )
        else ""
    )
    return f"kill-switch is ACTIVE ({reason}, {by}, {since}): no orders will be placed{leftover}"


def _check_killswitch(runtime: Runtime, *, severity: Severity = Severity.CRITICAL) -> CheckResult:
    from algodesk.risk.killswitch import KillSwitch

    state_file = runtime.paths.data / "state" / "killswitch.json"
    ks = KillSwitch(state_file=state_file)
    if not ks.is_active():
        return CheckResult(ok=True, message="Kill-switch is CLEAR")
    msg = format_killswitch_active_message(ks.status())
    return CheckResult(
        ok=False,
        severity=severity,
        message=msg,
        fix="Inspect the trip reason and run 'algodesk killswitch off --reason \"<why>\"' if safe",
    )


def _check_risk_state(runtime: Runtime) -> CheckResult:
    from algodesk.risk.state import RiskState

    state_file = runtime.paths.data / "state" / "risk_state.json"
    rs = RiskState(state_file=state_file)
    info = rs.status()
    if info["corrupt"]:
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Risk state file is corrupt or unreadable: {info['error']}",
            fix=f"Inspect or repair {state_file}",
        )
    blocks = info["blocks"]
    if blocks:
        rules = ", ".join(b["rule"] for b in blocks)
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"{len(blocks)} active risk block(s): {rules}",
            fix="Run 'algodesk risk status' to inspect active blocks",
        )
    return CheckResult(ok=True, message="Risk state clear (no active blocks)")


def _is_zerodha_token_storage_explicit_day(params: Any) -> bool:
    """Return True if zerodha.token_storage == 'day' was explicitly set."""
    if params is None:
        return False
    try:
        val = str(params.get("zerodha.token_storage") or "none").strip().lower()
    except Exception:
        return False
    if val != "day":
        return False
    overrides = getattr(params, "_overrides", None)
    if isinstance(overrides, dict):
        return any(k[0] == "zerodha.token_storage" for k in overrides)
    return True


def _check_zerodha_token(runtime: Runtime, *, run_mode: str = "research") -> CheckResult:
    """Check Zerodha access token presence, expiry, and storage-mode safety."""
    secrets = _resolve_doctor_secrets(runtime)
    names: set[str] = set()
    if secrets is not None and hasattr(secrets, "names"):
        try:
            names = set(secrets.names())
        except Exception:
            names = set()

    has_tok = _has_secret(secrets, names, "zerodha_access_token")
    storage = "none"
    params_obj = getattr(runtime, "params", None)
    if params_obj is not None:
        try:
            storage = str(params_obj.get("zerodha.token_storage") or "none").strip().lower()
        except Exception:
            storage = "none"

    is_live = run_mode == "live"
    if not has_tok:
        sev = Severity.CRITICAL if is_live else Severity.WARNING
        msg = (
            "Zerodha access token missing in live mode"
            if is_live
            else "Zerodha access token not configured (non-live mode)"
        )
        fix = (
            "Run 'algodesk login zerodha'"
            if is_live
            else "Run 'algodesk login zerodha --check-only' to verify credentials"
        )
        return CheckResult(ok=False, severity=sev, message=msg, fix=fix)

    exp_raw = ""
    if secrets is not None:
        try:
            exp_raw = str(secrets.get("zerodha_access_token_expires") or "")
        except Exception:
            exp_raw = ""

    hours_left: float | None = None
    expired = False
    if exp_raw:
        try:
            exp_dt = datetime.fromisoformat(exp_raw)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=UTC)
            delta_s = (exp_dt - datetime.now(UTC)).total_seconds()
            hours_left = delta_s / 3600.0
            expired = delta_s <= 0
        except Exception:
            expired = True
    else:
        expired = True

    if expired:
        sev = Severity.CRITICAL if is_live else Severity.WARNING
        return CheckResult(
            ok=False,
            severity=sev,
            message="Zerodha access token expired or missing expiry",
            fix="Run 'algodesk login zerodha' to refresh token",
        )

    assert hours_left is not None
    if not is_live:
        if storage == "none":
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=(
                    f"Zerodha order-capable token stored on non-live machine with "
                    f"zerodha.token_storage=none ({hours_left:.1f}h left)"
                ),
                fix="Delete zerodha_access_token or set zerodha.token_storage=day explicitly",
            )
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=(
                f"Zerodha order-capable token present on non-live machine "
                f"(token_storage=day, {hours_left:.1f}h left)"
            ),
            fix="Ensure home IP is not whitelisted in Zerodha developer console",
        )

    return CheckResult(
        ok=True,
        message=f"Zerodha token valid ({hours_left:.1f}h left)",
    )


def _check_zerodha_redirect(runtime: Runtime) -> CheckResult:
    """Validate zerodha.redirect_uri and check that its loopback port is free."""
    uri = "http://127.0.0.1:5010/"
    params_obj = getattr(runtime, "params", None)
    if params_obj is not None:
        try:
            uri = str(params_obj.get("zerodha.redirect_uri") or uri)
        except Exception:
            pass
    parsed = urllib.parse.urlparse(uri.strip())
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Invalid zerodha.redirect_uri '{uri}': must be http://127.0.0.1:<port>/",
            fix="Set zerodha.redirect_uri to http://127.0.0.1:5010/",
        )
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None or port == 80:
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=f"Invalid zerodha.redirect_uri port ({port}) in '{uri}'",
            fix="Use an explicit non-80 port such as http://127.0.0.1:5010/",
        )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=f"Zerodha redirect URI '{uri}' valid, but port {port} is busy ({exc})",
                fix=f"Free port {port} or use 'algodesk login zerodha --manual'",
            )
    return CheckResult(
        ok=True,
        message=f"Zerodha redirect URI '{uri}' valid and port {port} is free",
    )


def _check_paper_credentials(runtime: Runtime) -> CheckResult:
    """Verify no order-capable credentials are active in paper/backtest."""
    secrets = _resolve_doctor_secrets(runtime)
    names: set[str] = set()
    if secrets is not None and hasattr(secrets, "names"):
        try:
            names = set(secrets.names())
        except Exception:
            names = set()
    has_main_tok = _has_secret(secrets, names, "zerodha_access_token")
    if not has_main_tok and secrets is not None and hasattr(secrets, "path"):
        main_p = getattr(secrets, "path", None)
        if main_p is not None and Path(main_p).is_file():
            try:
                import tomllib

                raw_keys = tomllib.loads(Path(main_p).read_text(encoding="utf-8"))
                if isinstance(raw_keys, dict) and "zerodha_access_token" in raw_keys:
                    has_main_tok = True
            except Exception:
                pass
    if has_main_tok:
        if _is_zerodha_token_storage_explicit_day(getattr(runtime, "params", None)):
            return CheckResult(
                ok=True,
                message=(
                    "No blocking order-capable credentials in paper "
                    "(zerodha_access_token ignored: zerodha.token_storage=day explicitly set)"
                ),
            )
        return CheckResult(
            ok=False,
            severity=Severity.CRITICAL,
            message=(
                "Order-capable credential 'zerodha_access_token' present in paper/backtest "
                "without explicit zerodha.token_storage=day"
            ),
            fix="Delete zerodha_access_token or explicitly set zerodha.token_storage=day",
        )
    return CheckResult(
        ok=True,
        message="No order-capable credentials present in paper/backtest",
    )


def build_core_checks(runtime: Runtime) -> list[DoctorCheck]:
    """Build all diagnostic doctor checks for the platform runtime (read-only)."""
    from algodesk.ops.power import check_power

    checks = _build_env_checks(runtime)
    checks.append(
        DoctorCheck(
            id="ops.power",
            severity=Severity.WARNING,
            run=lambda: check_power(runtime),
        )
    )
    checks.append(
        DoctorCheck(
            id="risk.killswitch",
            severity=Severity.CRITICAL,
            run=lambda: _check_killswitch(runtime),
        )
    )
    checks.append(
        DoctorCheck(
            id="risk.state",
            severity=Severity.WARNING,
            run=lambda: _check_risk_state(runtime),
        )
    )
    checks.extend(registry_doctor_checks(runtime.plugins))
    checks.extend(_build_journal_and_disk_checks(runtime))
    checks.extend(_build_data_doctor_checks(runtime))
    checks.append(
        DoctorCheck(
            id="zerodha.token",
            severity=Severity.WARNING,
            run=lambda: _check_zerodha_token(runtime, run_mode="research"),
        )
    )
    checks.append(
        DoctorCheck(
            id="zerodha.redirect",
            severity=Severity.WARNING,
            run=lambda: _check_zerodha_redirect(runtime),
        )
    )
    eff = getattr(runtime, "effective", None)
    if eff is not None and getattr(eff, "profile", None) == "runner":
        from algodesk.ops.runner_checks import build_runner_checks

        checks.extend(build_runner_checks(runtime))
        if getattr(eff, "run", None) is None:
            checks.append(
                DoctorCheck(
                    id="run.safety.no_order_capable_credentials",
                    severity=Severity.CRITICAL,
                    run=lambda: _check_paper_credentials(runtime),
                )
            )
    checks.extend(_build_linux_keychain_and_tick_diff_checks(runtime))
    return checks


def check_run_plugins_conformance(
    runtime: Runtime,
    run_name: str,
) -> tuple[int, list[tuple[str, str, str]]]:
    """Return (total_required, missing_or_stale) for a run config's plugins."""
    from algodesk.config.snapshot import build_effective
    from algodesk.registry import get_run_config_plugins

    eff = build_effective(runtime.root, run_name=run_name, profile=runtime.effective.profile)
    if eff.run is None:
        return 0, []
    req_plugins = get_run_config_plugins(eff.run)
    missing_or_stale: list[tuple[str, str, str]] = []
    for k, name in req_plugins:
        status = runtime.plugins.conformance_status(k, name)
        if status != "current":
            missing_or_stale.append((str(k.value if hasattr(k, "value") else k), name, status))
    return len(req_plugins), missing_or_stale


def build_run_checks(
    runtime: Runtime, run_name: str, *, for_replay: bool = False
) -> list[DoctorCheck]:
    """Build diagnostic doctor checks for a specific run configuration."""
    from algodesk.api.kinds import Mode
    from algodesk.config.snapshot import build_effective
    from algodesk.ops.context import build_context

    checks: list[DoctorCheck] = []
    try:
        active_profile = getattr(getattr(runtime, "effective", None), "profile", None)
        eff = build_effective(runtime.root, run_name=run_name, profile=active_profile)
    except Exception as exc:
        err = str(exc)
        checks.append(
            DoctorCheck(
                id=f"run.{run_name}.config",
                severity=Severity.CRITICAL,
                run=lambda: CheckResult(
                    ok=False,
                    message=f"Failed to load run configuration '{run_name}': {err}",
                    fix=f"Verify TOML syntax in config/runs/{run_name}.toml",
                ),
            )
        )
        return checks

    if eff.run is None:
        return checks

    sec_plugin: Any = None

    def _try_plugin(k: str, obj: Any, role: str, c_id: str) -> Any:
        pn = obj.plugin
        cfg = {k: v for k, v in obj.model_dump().items() if k != "plugin"}
        try:
            c = build_context(
                Mode.RESEARCH, run_id=f"doc_{k}_{pn}", params=runtime.params, secrets=sec_plugin
            )
            p = runtime.plugins.create(k, pn, config=cfg, ctx=c)
            if hasattr(p, "doctor_checks"):
                checks.extend(p.doctor_checks())
            return p
        except Exception as exc:
            from algodesk.api.errors import AlgoDeskError

            err = str(exc)
            fix_msg = exc.fix if isinstance(exc, AlgoDeskError) else f"Check {role} configuration"

            def _fail() -> CheckResult:
                return CheckResult(
                    ok=False,
                    message=f"Could not initialize {role}: {err}",
                    fix=fix_msg,
                )

            checks.append(DoctorCheck(id=c_id, severity=Severity.WARNING, run=_fail))
            return None

    if getattr(eff.run, "secrets", None) is not None:
        sec_plugin = _try_plugin(
            "secrets", eff.run.secrets, "secrets provider", f"run.secrets.{eff.run.secrets.plugin}"
        )
    if getattr(eff.run, "data_source", None) is not None:
        _try_plugin(
            "broker",
            eff.run.data_source,
            "data source plugin",
            f"run.data_source.{eff.run.data_source.plugin}",
        )
    for notif in getattr(eff.run, "notifiers", None) or []:
        _try_plugin(
            "notifier", notif, f"notifier plugin {notif.plugin}", f"run.notifiers.{notif.plugin}"
        )

    # 4. Calendars coverage check (covers today and next 30 days)
    if getattr(eff.run, "calendars", None):

        def _check_calendars() -> CheckResult:
            from datetime import date, timedelta

            today = date.today()
            target_date = today + timedelta(days=30)
            assert eff.run is not None
            for cal in eff.run.calendars:
                c_name = cal.plugin
                ex_name = getattr(cal, "exchange", "nse")
                try:
                    c_ctx = build_context(Mode.RESEARCH, run_id=f"doc_cal_{ex_name}")
                    cal_p = runtime.plugins.create(
                        "calendar", c_name, config={"exchange": ex_name}, ctx=c_ctx
                    )
                    cov_end = getattr(cal_p, "coverage_end", None)
                    if cov_end and cov_end < target_date:
                        return CheckResult(
                            ok=False,
                            severity=Severity.WARNING,
                            message=f"Calendar {ex_name} coverage ends {cov_end} (< 30 days ahead)",
                            fix=f"Update calendar data in plugins/calendars/{c_name}",
                        )
                except Exception as exc:
                    return CheckResult(
                        ok=False,
                        severity=Severity.WARNING,
                        message=f"Could not load calendar for exchange {ex_name}: {exc}",
                        fix="Verify calendar configuration",
                    )
            cal_count = len(eff.run.calendars)
            return CheckResult(
                ok=True,
                message=f"Calendars cover today and next 30 days ({cal_count} exchange(s))",
            )

        checks.append(
            DoctorCheck(
                id="run.calendars",
                severity=Severity.WARNING,
                run=_check_calendars,
            )
        )

    # 5. SNTP clock offset check
    def _check_sntp() -> CheckResult:
        from algodesk.ops.runner_probe import measure_sntp_offset_ms

        allowed_offset_ms = _resolve_max_clock_offset_ms(runtime)
        offset_ms = measure_sntp_offset_ms("time.google.com", timeout_s=1.0)
        if offset_ms is None:
            return CheckResult(
                ok=True,
                message="SNTP clock check skipped or offline",
            )
        if offset_ms <= allowed_offset_ms:
            msg = f"Clock offset {offset_ms:.1f} ms meets guidance (<= {allowed_offset_ms} ms)"
            return CheckResult(ok=True, message=msg)
        return CheckResult(
            ok=False,
            severity=Severity.WARNING,
            message=f"Clock offset {offset_ms:.1f} ms exceeds limit {allowed_offset_ms} ms",
            fix="Sync system clock with NTP reference",
        )

    checks.append(
        DoctorCheck(
            id="clock.sntp_offset",
            severity=Severity.WARNING,
            run=_check_sntp,
        )
    )

    # 6. Safety check for paper sessions
    run_mode = getattr(getattr(eff.run, "run", None), "mode", None)
    if run_mode in ("paper", "backtest"):

        def _check_paper_safety() -> CheckResult:
            assert eff.run is not None
            venue = getattr(eff.run, "execution_venue", None)
            v_name = getattr(venue, "plugin", "") if venue else ""
            if v_name != "sim":
                return CheckResult(
                    ok=False,
                    severity=Severity.CRITICAL,
                    message=f"Paper/backtest run cannot use live venue '{v_name}'",
                    fix="Set execution_venue.plugin = 'sim' in run config",
                )
            return CheckResult(
                ok=True,
                message="Paper session safely configured with simulated venue",
            )

        checks.append(
            DoctorCheck(
                id="run.safety.sim_venue",
                severity=Severity.CRITICAL,
                run=_check_paper_safety,
            )
        )
        checks.append(
            DoctorCheck(
                id="run.safety.no_order_capable_credentials",
                severity=Severity.CRITICAL,
                run=lambda: _check_paper_credentials(runtime),
            )
        )

    mode_str = str(run_mode or "research")
    checks.append(
        DoctorCheck(
            id="zerodha.token",
            severity=Severity.CRITICAL if mode_str == "live" else Severity.WARNING,
            run=lambda: _check_zerodha_token(runtime, run_mode=mode_str),
        )
    )
    checks.append(
        DoctorCheck(
            id="zerodha.redirect",
            severity=Severity.WARNING,
            run=lambda: _check_zerodha_redirect(runtime),
        )
    )

    def _check_plugins_conformance() -> CheckResult:
        total_req, missing_or_stale = check_run_plugins_conformance(runtime, run_name)
        if missing_or_stale:
            first_k, first_n, _ = missing_or_stale[0]
            names_str = ", ".join(f"{k}/{n} ({st})" for k, n, st in missing_or_stale)
            fix_cmd = (
                f"bash scripts/runner_exec.sh plugins test --all --run {run_name}"
                if active_profile == "runner"
                else f"algodesk plugins test {first_k} {first_n}"
            )
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=f"Plugin conformance missing or stale for: {names_str}",
                fix=fix_cmd,
            )
        return CheckResult(
            ok=True,
            message=f"All {total_req} run plugins have current conformance records",
        )

    checks.append(
        DoctorCheck(
            id="plugins.conformance",
            severity=Severity.CRITICAL,
            run=_check_plugins_conformance,
        )
    )

    from algodesk.ops.power import check_power

    checks.append(
        DoctorCheck(
            id="ops.power",
            severity=Severity.WARNING,
            run=lambda: check_power(runtime),
        )
    )
    if mode_str != "backtest":
        checks.append(
            DoctorCheck(
                id="risk.killswitch",
                severity=Severity.WARNING,
                run=lambda: _check_killswitch(runtime, severity=Severity.WARNING),
            )
        )
    checks.append(
        DoctorCheck(
            id="risk.state",
            severity=Severity.WARNING,
            run=lambda: _check_risk_state(runtime),
        )
    )
    if getattr(eff, "profile", None) == "runner":
        from algodesk.ops.runner_checks import build_runner_checks

        checks.extend(build_runner_checks(runtime))

    checks.extend(_build_linux_keychain_and_tick_diff_checks(runtime))
    if mode_str in ("paper", "shadow", "observe", "live"):
        checks.append(_build_universe_expiry_check(runtime, eff.run))
        checks.append(_build_universe_sessions_check(runtime, eff.run))
        if not for_replay:
            checks.append(_build_strategy_lifecycle_check(runtime, eff.run))
    return checks


def _build_strategy_lifecycle_check(runtime: Runtime, run_cfg: Any) -> DoctorCheck:
    """Enforce strategy lifecycle state >= paper on paper/shadow/live runs."""

    def _run() -> CheckResult:
        from algodesk.api.kinds import PluginKind
        from algodesk.results.lifecycle import (
            LifecycleState,
            LifecycleStore,
            format_lifecycle_refusal,
            is_machinery_plugin,
        )

        strats = getattr(run_cfg, "strategies", None) or []
        store = LifecycleStore(runtime.paths.data / "state" / "strategies.db")
        machinery_used: list[str] = []

        for s_cfg in strats:
            p_name = s_cfg.plugin
            if getattr(s_cfg, "machinery_test", False):
                if not is_machinery_plugin(p_name, runtime.params, root=runtime.root):
                    return CheckResult(
                        ok=False,
                        severity=Severity.CRITICAL,
                        message=(
                            f"Strategy '{p_name}' sets machinery_test=true "
                            "but is not in lifecycle.machinery_only"
                        ),
                        fix=f"Remove machinery_test=true or promote '{p_name}' to paper",
                    )
                machinery_used.append(p_name)
                continue

            try:
                p_info = runtime.plugins.info(PluginKind.STRATEGY, p_name)
            except Exception as exc:
                return CheckResult(
                    ok=False,
                    severity=Severity.CRITICAL,
                    message=f"Strategy plugin '{p_name}' not found: {exc}",
                    fix=f"Ensure strategy plugin '{p_name}' exists under plugins/strategies/",
                )

            eff_status = store.effective_status(p_name, p_info.code_hash)
            if eff_status.effective_state not in (
                LifecycleState.PAPER,
                LifecycleState.LIVE_CANDIDATE,
            ):
                what, _where, fix = format_lifecycle_refusal(p_name, eff_status.effective_label)
                return CheckResult(
                    ok=False,
                    severity=Severity.CRITICAL,
                    message=what,
                    fix=fix,
                )

        if machinery_used:
            return CheckResult(
                ok=True,
                message=(
                    f"Strategy lifecycle OK (machinery test, no lifecycle claim: "
                    f"{', '.join(machinery_used)})"
                ),
            )
        return CheckResult(ok=True, message="All strategies meet paper lifecycle requirement")

    return DoctorCheck(
        id="strategy.lifecycle",
        severity=Severity.CRITICAL,
        run=_run,
    )


def _resolve_expiry_warn_days(runtime: Runtime) -> int:
    if getattr(runtime, "params", None) is not None:
        try:
            val = runtime.params.get("instruments.expiry_warn_days")
            if val is not None:
                return int(val)
        except Exception:
            pass
    inst_toml = runtime.root / "config" / "params" / "instruments.toml"
    v = _read_toml_param(inst_toml, "instruments.expiry_warn_days")
    return int(v) if v is not None else 3


def _collect_universe_symbol_strings(runtime: Runtime, run_cfg: Any) -> list[str]:
    u_cfg = getattr(run_cfg, "universe", None)
    if u_cfg is None:
        return []
    if getattr(u_cfg, "symbols", None):
        return [str(s) for s in u_cfg.symbols]
    if getattr(u_cfg, "group", None):
        try:
            from algodesk.data.catalog import resolve_selector
            from algodesk.data.manifest import DataManifest

            manifest_db = runtime.paths.data / "state" / "data_manifest.db"
            if not manifest_db.exists() and (runtime.paths.data / "manifest.db").exists():
                manifest_db = runtime.paths.data / "manifest.db"
            manifest = DataManifest(manifest_db)
            groups_dir = runtime.root / "config" / "groups"
            raw_syms = resolve_selector(f"@{u_cfg.group}", manifest, groups_dir=groups_dir)
            return [str(s) for s in raw_syms]
        except Exception:
            return []
    return []


def _build_universe_expiry_check(runtime: Runtime, run_cfg: Any) -> DoctorCheck:
    """Build critical/warning check for expired or expiring contracts in the run universe."""

    def _check_expiry() -> CheckResult:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from algodesk.api.market import parse_id
        from algodesk.data.aliases import resolve_alias

        today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        warn_days = _resolve_expiry_warn_days(runtime)
        symbols = _collect_universe_symbol_strings(runtime, run_cfg)

        expired: list[tuple[str, str, str, str, Any]] = []
        expiring: list[tuple[str, str, str, str, Any, int]] = []
        for raw_sym in symbols:
            try:
                cid = resolve_alias(raw_sym)
                parts = parse_id(cid)
            except Exception:
                continue
            if parts.expiry is None:
                continue
            und = parts.underlying or parts.symbol
            if parts.expiry < today_ist:
                expired.append((str(cid), und, parts.exchange, parts.segment, parts.expiry))
            else:
                days_left = (parts.expiry - today_ist).days
                if days_left <= warn_days:
                    expiring.append(
                        (str(cid), und, parts.exchange, parts.segment, parts.expiry, days_left)
                    )

        if expired:
            exp_cid, und, exch, seg, exp = expired[0]
            k_flag = "opt" if seg == "OPT" else "fut"
            find_cmd = f"algodesk instruments find {und} --exchange {exch} --kind {k_flag}"
            extra = f" (+{len(expired) - 1} more)" if len(expired) > 1 else ""
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=(
                    f"Expired contract in universe: {exp_cid} (expired {exp.isoformat()}){extra}"
                ),
                fix=f"Replace with a live contract: {find_cmd}",
            )
        if expiring:
            exp_cid, und, exch, seg, exp, days_left = expiring[0]
            k_flag = "opt" if seg == "OPT" else "fut"
            find_cmd = f"algodesk instruments find {und} --exchange {exch} --kind {k_flag}"
            extra = f" (+{len(expiring) - 1} more)" if len(expiring) > 1 else ""
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=(
                    f"Contract in universe expiring soon: {exp_cid} "
                    f"(expires {exp.isoformat()}, in {days_left}d){extra}"
                ),
                fix=f"Check next contract: {find_cmd}",
            )
        return CheckResult(
            ok=True,
            message=f"All universe contracts are live ({len(symbols)} instrument(s) checked)",
        )

    return DoctorCheck(
        id="universe.expiry",
        severity=Severity.CRITICAL,
        run=_check_expiry,
    )


def _build_universe_sessions_check(runtime: Runtime, run_cfg: Any) -> DoctorCheck:
    """Build critical check ensuring every universe instrument resolves to a configured session."""

    def _has_market_registry_keys(exch_l: str, seg_l: str) -> bool:
        prefix = f"market.{exch_l}.{seg_l}."
        params_obj = getattr(runtime, "params", None)
        if params_obj is not None:
            for suffix in ("weekdays", "regular.open", "morning.open"):
                try:
                    if params_obj.get(f"{prefix}{suffix}") is not None:
                        return True
                except Exception:
                    pass
        markets_toml = runtime.root / "config" / "params" / "markets.toml"
        if markets_toml.is_file():
            try:
                with open(markets_toml, "rb") as f:
                    mdata = tomllib.load(f)
                for param in mdata.get("param", []):
                    if str(param.get("name", "")).startswith(prefix):
                        return True
            except Exception:
                pass
        return False

    def _check_sessions() -> CheckResult:
        from collections.abc import Mapping
        from importlib import import_module

        from algodesk.api.market import parse_id
        from algodesk.data.aliases import resolve_alias

        resolve_market_segment = import_module(
            "algodesk.engine.market_mapping"
        ).resolve_market_segment

        symbols = _collect_universe_symbol_strings(runtime, run_cfg)
        cal_exchanges: set[str] = set()
        for cal_ref in getattr(run_cfg, "calendars", None) or []:
            ex = getattr(cal_ref, "exchange", None)
            if not ex and isinstance(getattr(cal_ref, "config", None), Mapping):
                ex = cal_ref.config.get("exchange")
            if ex:
                cal_exchanges.add(str(ex).strip().lower())

        for raw_sym in symbols:
            try:
                cid = str(resolve_alias(raw_sym))
                parts = parse_id(cid)
            except Exception:
                continue

            exch_l = parts.exchange.lower()
            seg = resolve_market_segment(parts.exchange, parts.segment)
            if seg is None:
                return CheckResult(
                    ok=False,
                    severity=Severity.CRITICAL,
                    message=(
                        f"No market session mapping for {cid} "
                        f"(exchange={parts.exchange}, segment={parts.segment})"
                    ),
                    fix=(
                        f"Remove unsupported instrument or add "
                        f"market.{exch_l}.{parts.segment.lower()} to config/params/markets.toml"
                    ),
                )
            if exch_l not in cal_exchanges:
                return CheckResult(
                    ok=False,
                    severity=Severity.CRITICAL,
                    message=(
                        f"No market calendar configured for {cid} "
                        f"(exchange={parts.exchange}, segment={parts.segment})"
                    ),
                    fix=f'add [[calendars]] exchange = "{exch_l}"',
                )
            if not _has_market_registry_keys(exch_l, seg):
                return CheckResult(
                    ok=False,
                    severity=Severity.CRITICAL,
                    message=(
                        f"Missing market session registry key for {cid} "
                        f"(exchange={parts.exchange}, segment={parts.segment}, "
                        f"key=market.{exch_l}.{seg}.*)"
                    ),
                    fix=f"Add market.{exch_l}.{seg}.* keys to config/params/markets.toml",
                )

        return CheckResult(
            ok=True,
            message=(
                "All universe instruments resolve to configured market sessions "
                f"({len(symbols)} instrument(s) checked)"
            ),
        )

    return DoctorCheck(
        id="universe.sessions",
        severity=Severity.CRITICAL,
        run=_check_sessions,
    )


def _build_linux_keychain_and_tick_diff_checks(runtime: Runtime) -> list[DoctorCheck]:
    """Build Linux keychain warning and Zerodha map tick-difference warning checks."""
    checks: list[DoctorCheck] = []
    eff = getattr(runtime, "effective", None)

    if sys.platform.startswith("linux"):

        def _check_linux_keychain() -> CheckResult:
            sec_name: str | None = None
            if eff is not None:
                if eff.run is not None and getattr(eff.run, "secrets", None) is not None:
                    sec_name = eff.run.secrets.plugin
                elif getattr(eff, "profile_secrets_plugin", None):
                    sec_name = str(eff.profile_secrets_plugin)
            if sec_name == "keychain":
                return CheckResult(
                    ok=False,
                    message=(
                        "Effective secrets plugin is 'keychain', which is not supported on Linux"
                    ),
                    fix=(
                        "Use the runner profile (set ALGODESK_PROFILE=runner) "
                        "or pass --profile runner"
                    ),
                )
            return CheckResult(ok=True, message="Linux secrets provider is not keychain")

        checks.append(
            DoctorCheck(
                id="secrets.linux_keychain",
                severity=Severity.WARNING,
                run=_check_linux_keychain,
            )
        )

    def _check_zerodha_tick_diffs() -> CheckResult:
        from decimal import Decimal

        from algodesk.data.aliases import resolve_alias
        from algodesk.data.groups import get_group
        from algodesk.data.instruments_store import InstrumentStore
        from algodesk.data.zerodha_map import (
            extract_tick_differences_from_proposed,
            load_zerodha_map,
        )

        root_dir = Path(runtime.root)
        map_path = root_dir / "config" / "instruments" / "zerodha_map.toml"
        if not map_path.is_file():
            return CheckResult(ok=True, message="0 Zerodha map tick_size differences")
        z_map = load_zerodha_map(map_path)
        if not z_map:
            return CheckResult(ok=True, message="0 Zerodha map tick_size differences")

        univ_ids: set[str] | None = None
        run_cfg = getattr(eff, "run", None) if eff is not None else None
        if run_cfg is not None and getattr(run_cfg, "universe", None) is not None:
            univ_ids = {str(resolve_alias(s)) for s in (run_cfg.universe.symbols or [])}
            if run_cfg.universe.group:
                try:
                    for s in get_group(run_cfg.universe.group) or []:
                        univ_ids.add(str(resolve_alias(s)))
                except Exception:
                    pass

        diff_syms: list[str] = []
        store = InstrumentStore(runtime.paths.data)
        dates = store.list_dates("upstox")
        if dates:
            for inst in store.load_master("upstox", dates[-1], apply_map=False):
                cid = str(inst.id)
                if univ_ids is not None and cid not in univ_ids:
                    continue
                entry = z_map.get(cid)
                if entry is not None and inst.tick_size != entry.tick_size:
                    diff_syms.append(cid)
        elif univ_ids is not None:
            for cid in sorted(univ_ids):
                entry = z_map.get(cid)
                if entry is not None and entry.tick_size != Decimal("0.05"):
                    diff_syms.append(cid)
        else:
            prop_path = root_dir / "config" / "instruments" / "zerodha_map.proposed.toml"
            diff_syms = extract_tick_differences_from_proposed(prop_path)

        count = len(diff_syms)
        if count > 0:
            return CheckResult(
                ok=False,
                message=(
                    f"{count} instrument(s) have Zerodha map tick_size differences "
                    "(Upstox tick kept for sim; Zerodha tick used for translator)"
                ),
                fix="Review config/instruments/zerodha_map.toml (informational per ADR-115)",
            )
        return CheckResult(ok=True, message="0 Zerodha map tick_size differences")

    checks.append(
        DoctorCheck(
            id="instruments.tick_diff",
            severity=Severity.WARNING,
            run=_check_zerodha_tick_diffs,
        )
    )

    return checks
