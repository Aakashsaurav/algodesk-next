"""Dead-man heartbeat ping to Healthchecks using read-only journal inspection."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from algodesk.api.errors import JournalError
from algodesk.api.services import resolve_secret_ref
from algodesk.config.snapshot import build_effective
from algodesk.journal.store import JournalReader
from algodesk.ops.runner_morning import collect_sessions_for_date, resolve_ops_secrets
from algodesk.ops.runtime import Runtime

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("algodesk.ops.runner_heartbeat")


@dataclass(frozen=True)
class HeartbeatResult:
    """Outcome of a single runner heartbeat check and ping."""

    status: str  # "ok" | "fail" | "idle" | "journal_busy" | "missing_secret" | "dry_run"
    ok: bool
    body: str
    ping_sent: bool
    http_status: int | None
    exit_code: int
    message: str


def heartbeat_state_path(data_dir: Path) -> Path:
    """Return path to the persisted last heartbeat result under data/state."""
    return data_dir / "state" / "runner_heartbeat.json"


def read_heartbeat_state(path: Path) -> dict[str, Any] | None:
    """Read last heartbeat result JSON or return None if missing/unreadable."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_heartbeat_state(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write last heartbeat state JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".runner_hb_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_param(rt: Runtime, key: str, default: Any) -> Any:
    if rt.params is not None:
        try:
            val = rt.params.get(key)
            if val is not None:
                return val
        except Exception:
            pass
    return default


def _scrub_url(text: str, ping_url: str | None) -> str:
    """Ensure ping URL or its path UUID never appears in body text."""
    cleaned = text
    if ping_url:
        cleaned = cleaned.replace(ping_url, "[REDACTED]")
        stripped = ping_url.rstrip("/")
        if stripped:
            cleaned = cleaned.replace(stripped, "[REDACTED]")
            uuid_part = stripped.rsplit("/", 1)[-1]
            if len(uuid_part) >= 8:
                cleaned = cleaned.replace(uuid_part, "[REDACTED]")
    return cleaned


def _is_inside_active_window(
    sessions: list[dict[str, str]],
    now_utc: datetime,
    grace_seconds: int,
) -> bool:
    """Return True if now_utc is inside any session window after open grace."""
    grace = timedelta(seconds=max(0, grace_seconds))
    for s in sessions:
        try:
            start = datetime.fromisoformat(s["start_utc"])
            end = datetime.fromisoformat(s["end_utc"])
        except Exception:
            continue
        if start + grace <= now_utc <= end:
            return True
    return False


def _latest_stats_event_age(
    journal_db: Path,
    now_utc: datetime,
    *,
    busy_timeout_ms: int,
) -> tuple[str, str | None, float | None]:
    """Inspect newest run's latest tick.stats/proc.stats via read-only connection.

    Returns (state, run_id, age_seconds) where state is one of:
    'ok', 'no_run', 'no_stats', 'unreadable'.
    """
    if not journal_db.exists():
        return "no_run", None, None
    try:
        with JournalReader(journal_db, busy_timeout_ms=busy_timeout_ms) as reader:
            all_runs = reader.runs()
            if not all_runs:
                return "no_run", None, None
            newest_run = all_runs[-1]
            run_id = str(newest_run["run_id"])
            tick_evs = reader.events(run_id=run_id, kind="tick.stats")
            proc_evs = reader.events(run_id=run_id, kind="proc.stats")
            latest_ts: datetime | None = None
            for ev in tick_evs + proc_evs:
                try:
                    ts = datetime.fromisoformat(str(ev["ts_utc"]))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if latest_ts is None or ts > latest_ts:
                        latest_ts = ts
                except Exception:
                    continue
            if latest_ts is None:
                return "no_stats", run_id, None
            age = max(0.0, (now_utc - latest_ts).total_seconds())
            return "ok", run_id, age
    except (JournalError, sqlite3.Error, OSError) as exc:
        logger.warning("Heartbeat journal read failed (treating as journal busy): %s", exc)
        return "unreadable", None, None


def _default_http_post(url: str, body: str, timeout_s: float) -> int:
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.post(url, content=body.encode("utf-8"))
        return int(resp.status_code)


def run_heartbeat(
    rt: Runtime,
    *,
    run_name: str | None = None,
    dry_run: bool = False,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    calendar_fn: Callable[[date], list[dict[str, str]]] | None = None,
    http_post_fn: Callable[[str, str, float], int] | None = None,
    echo_fn: Callable[[str], None] = print,
) -> HeartbeatResult:
    """Evaluate runner liveness from read-only journal and send at most one Healthchecks ping."""
    resolved_run = run_name or str(_read_param(rt, "runner.default_run", "demo_shadow"))
    eff = build_effective(rt.root, run_name=resolved_run, profile=rt.effective.profile)
    now_utc = now_fn()
    today_ist = now_utc.astimezone(IST).date()

    grace_s = int(_read_param(rt, "runner.heartbeat_open_grace_seconds", 300))
    max_age_s = int(_read_param(rt, "runner.heartbeat_max_age_seconds", 180))

    sessions_today: list[dict[str, str]] = []
    if calendar_fn is not None:
        sessions_today = calendar_fn(today_ist)
    elif eff.run is not None:
        sessions_today = collect_sessions_for_date(rt, eff.run, today_ist)

    in_window = _is_inside_active_window(sessions_today, now_utc, grace_s)

    secrets = resolve_ops_secrets(rt, eff.run)
    ping_url: str | None = None
    if secrets is not None:
        try:
            raw_url = resolve_secret_ref("secret:healthchecks_ping_url", secrets)
            if raw_url and str(raw_url).strip():
                ping_url = str(raw_url).strip()
        except Exception:
            ping_url = None

    journal_db = getattr(getattr(rt, "state", None), "journal_db", None) or (
        rt.paths.data / "state" / "journal.db"
    )

    is_fail = False
    status = "ok"
    if not in_window:
        status = "idle"
        body = "idle"
    else:
        busy_ms = int(_read_param(rt, "journal.busy_timeout_ms", 2000))
        j_state, latest_run_id, age_s = _latest_stats_event_age(
            Path(journal_db), now_utc, busy_timeout_ms=busy_ms
        )
        if j_state == "unreadable":
            status = "journal_busy"
            body = "journal busy"
        elif j_state == "no_run":
            status = "fail"
            is_fail = True
            body = "no run yet"
        elif j_state == "no_stats" or age_s is None:
            status = "fail"
            is_fail = True
            body = f"no stats for {latest_run_id}"
        elif age_s > max_age_s:
            status = "fail"
            is_fail = True
            body = f"stale stats for {latest_run_id} (age={int(age_s)}s > {max_age_s}s)"
        else:
            status = "ok"
            body = f"ok {latest_run_id} age={int(age_s)}s"

    body = _scrub_url(body, ping_url)
    hb_path = heartbeat_state_path(rt.paths.data)

    if not ping_url:
        msg = "Healthchecks ping URL not configured (secret:healthchecks_ping_url); skipping ping."
        echo_fn(msg)
        if not dry_run:
            write_heartbeat_state(
                hb_path,
                {
                    "ts_utc": now_utc.isoformat(),
                    "status": "missing_secret",
                    "ok": True,
                    "body": body,
                    "ping_sent": False,
                    "http_status": None,
                },
            )
        return HeartbeatResult(
            status="missing_secret",
            ok=True,
            body=body,
            ping_sent=False,
            http_status=None,
            exit_code=0,
            message=msg,
        )

    target_url = f"{ping_url.rstrip('/')}/fail" if is_fail else ping_url.rstrip("/")

    if dry_run:
        kind_label = "FAIL" if is_fail else "OK"
        msg = f"[dry-run] Heartbeat {kind_label} ({status}): body={body!r}"
        echo_fn(msg)
        return HeartbeatResult(
            status="dry_run",
            ok=not is_fail,
            body=body,
            ping_sent=False,
            http_status=None,
            exit_code=0,
            message=msg,
        )

    post_fn = http_post_fn or _default_http_post
    http_status: int | None = None
    ping_sent = False
    try:
        http_status = post_fn(target_url, body, 10.0)
        ping_sent = True
    except Exception as exc:
        logger.warning("Healthchecks ping failed safely (ignored): %s", exc)

    write_heartbeat_state(
        hb_path,
        {
            "ts_utc": now_utc.isoformat(),
            "status": status,
            "ok": not is_fail,
            "body": body,
            "ping_sent": ping_sent,
            "http_status": http_status,
        },
    )
    msg = f"Heartbeat {status}: body={body!r}, sent={ping_sent}, http={http_status}"
    echo_fn(msg)
    return HeartbeatResult(
        status=status,
        ok=not is_fail,
        body=body,
        ping_sent=ping_sent,
        http_status=http_status,
        exit_code=0,
        message=msg,
    )


RUNNER_UNITS: tuple[str, ...] = (
    "algodesk-runner.service",
    "algodesk-runner.timer",
    "algodesk-heartbeat.service",
    "algodesk-heartbeat.timer",
)


def _parse_meminfo_avail_swap(text: str) -> tuple[int | None, int | None]:
    """Parse /proc/meminfo into (mem_available_mb, swap_used_mb)."""
    vals: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split(":", 1)
        if len(parts) != 2:
            continue
        key = parts[0].strip()
        num_parts = parts[1].strip().split()
        if num_parts and num_parts[0].isdigit():
            vals[key] = int(num_parts[0])
    avail_kb = vals.get("MemAvailable")
    swap_total_kb = vals.get("SwapTotal")
    swap_free_kb = vals.get("SwapFree")
    mem_avail_mb = avail_kb // 1024 if avail_kb is not None else None
    swap_used_mb = (
        max(0, swap_total_kb - swap_free_kb) // 1024
        if swap_total_kb is not None and swap_free_kb is not None
        else None
    )
    return mem_avail_mb, swap_used_mb


def collect_runner_status(
    rt: Runtime,
    *,
    platform: str | None = None,
    run_cmd: Callable[..., Any] | None = None,
    meminfo_text: str | None = None,
    disk_usage_fn: Callable[[Path], Any] | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Collect one-screen runner operational status without shells or network."""
    import shutil
    import subprocess
    import sys

    from algodesk.ops.runner_morning import read_restart_count, restarts_file_path
    from algodesk.results.index import ResultsIndex

    plat = platform if platform is not None else sys.platform
    unit_states: dict[str, str] = {}
    if plat != "linux":
        for u in RUNNER_UNITS:
            unit_states[u] = "unavailable"
    else:
        cmd_runner = run_cmd or subprocess.run
        cmd_timeout = float(_read_param(rt, "ops.pmset_timeout_s", None) or 5.0)
        for u in RUNNER_UNITS:
            try:
                proc = cmd_runner(
                    ["systemctl", "is-active", u],
                    capture_output=True,
                    text=True,
                    check=False,
                    shell=False,
                    timeout=cmd_timeout,
                )
                out = str(getattr(proc, "stdout", "") or "").strip()
                unit_states[u] = out or "inactive"
            except Exception:
                unit_states[u] = "unavailable"

    last_session: dict[str, Any] = {"run_id": "none", "verdict": "none", "stop_reason": "none"}
    idx_db = rt.paths.data / "state" / "results_index.db"
    if idx_db.is_file():
        try:
            idx = ResultsIndex(idx_db)
            runs = idx.list_runs(limit=1)
            if runs:
                top = runs[0]
                run_id = str(top.get("run_id") or "none")
                verdict = str(top.get("verdict") or "unknown")
                stop_reason = "unknown"
                m_path = rt.paths.results / run_id / "metrics.json"
                if m_path.is_file():
                    try:
                        m_data = json.loads(m_path.read_text(encoding="utf-8"))
                        stop_reason = str(m_data.get("stop_reason") or "unknown")
                    except Exception:
                        pass
                last_session = {"run_id": run_id, "verdict": verdict, "stop_reason": stop_reason}
        except Exception:
            pass

    today_ist = now_fn().astimezone(IST).date()
    max_restarts = int(_read_param(rt, "runner.max_restarts_per_day", 3))
    used, corrupt = read_restart_count(restarts_file_path(rt.paths.data), today_ist)
    restarts_info = {
        "used": used,
        "max": max_restarts,
        "corrupt": corrupt,
        "date_ist": today_ist.isoformat(),
    }

    hb_state = read_heartbeat_state(heartbeat_state_path(rt.paths.data))

    last_backup = "none"
    backup_root = rt.paths.data / "backup"
    if backup_root.is_dir():
        dirs = sorted(d.name for d in backup_root.iterdir() if d.is_dir())
        if dirs:
            last_backup = dirs[-1]

    mem_avail_mb: int | None = None
    swap_used_mb: int | None = None
    if meminfo_text is not None:
        mem_avail_mb, swap_used_mb = _parse_meminfo_avail_swap(meminfo_text)
    elif plat == "linux":
        try:
            txt = Path("/proc/meminfo").read_text(encoding="utf-8")
            mem_avail_mb, swap_used_mb = _parse_meminfo_avail_swap(txt)
        except OSError:
            pass

    disk_free_gb: float | None = None
    try:
        usage = (disk_usage_fn or shutil.disk_usage)(rt.root)
        disk_free_gb = round(float(usage.free) / (1024.0**3), 1)
    except Exception:
        pass

    stale_plugins = 0
    try:
        for p_info in rt.plugins.list():
            if (
                rt.plugins.conformance_status(p_info.manifest.kind, p_info.manifest.name)
                != "current"
            ):
                stale_plugins += 1
    except Exception:
        pass

    return {
        "units": unit_states,
        "last_session": last_session,
        "restarts": restarts_info,
        "last_heartbeat": hb_state,
        "last_backup_date": last_backup,
        "memory_available_mb": mem_avail_mb,
        "swap_used_mb": swap_used_mb,
        "disk_free_gb": disk_free_gb,
        "conformance": {"current": stale_plugins == 0, "stale_count": stale_plugins},
    }


def format_runner_status(status: dict[str, Any]) -> str:
    """Format runner status dictionary into a concise one-screen report."""
    lines = ["=== Runner Status ==="]
    lines.append("Units:")
    for u, st in status.get("units", {}).items():
        lines.append(f"  {u}: {st}")

    ls = status.get("last_session", {})
    lines.append(
        f"Last session: {ls.get('run_id', 'none')} | "
        f"verdict={ls.get('verdict', 'none')} | stop_reason={ls.get('stop_reason', 'none')}"
    )

    rs = status.get("restarts", {})
    rs_txt = f"{rs.get('used', 0)}/{rs.get('max', 3)} ({rs.get('date_ist', '')})"
    if rs.get("corrupt"):
        rs_txt += " [CORRUPT - limit reached]"
    lines.append(f"Restarts today: {rs_txt}")

    hb = status.get("last_heartbeat")
    if isinstance(hb, dict):
        lines.append(
            f"Last heartbeat: {hb.get('status', 'unknown')} at {hb.get('ts_utc', 'unknown')} "
            f"(http={hb.get('http_status')})"
        )
    else:
        lines.append("Last heartbeat: none")

    lines.append(f"Last backup: {status.get('last_backup_date', 'none')}")
    mem_a = status.get("memory_available_mb")
    sw_u = status.get("swap_used_mb")
    d_free = status.get("disk_free_gb")
    mem_s = f"{mem_a} MB" if mem_a is not None else "unavailable"
    sw_s = f"{sw_u} MB" if sw_u is not None else "unavailable"
    d_s = f"{d_free:.1f} GB" if d_free is not None else "unavailable"
    lines.append(f"Resources: memory_available={mem_s} | swap_used={sw_s} | disk_free={d_s}")
    conf = status.get("conformance", {})
    stale_n = int(conf.get("stale_count", 0))
    conf_msg = "conformance: current" if stale_n == 0 else f"conformance: stale ({stale_n} plugins)"
    lines.append(conf_msg)
    return "\n".join(lines)
