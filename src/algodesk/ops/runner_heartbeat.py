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


def _parse_ist_stop_utc(today_ist: date, stop_time_str: str | None) -> datetime | None:
    """Parse HH:MM or HH:MM:SS IST stop_time into UTC datetime on today_ist."""
    if not stop_time_str:
        return None
    parts = str(stop_time_str).strip().split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
        dt_ist = datetime(
            today_ist.year,
            today_ist.month,
            today_ist.day,
            hour,
            minute,
            second,
            tzinfo=IST,
        )
        return dt_ist.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def _is_inside_active_window(
    sessions: list[dict[str, str]],
    now_utc: datetime,
    grace_seconds: int,
    *,
    run_stop_utc: datetime | None = None,
) -> bool:
    """Return True if now_utc is inside any session window after open grace."""
    grace = timedelta(seconds=max(0, grace_seconds))
    for s in sessions:
        try:
            start = datetime.fromisoformat(s["start_utc"])
            end = datetime.fromisoformat(s["end_utc"])
        except Exception:
            continue
        effective_end = min(end, run_stop_utc) + grace if run_stop_utc is not None else end
        if start + grace <= now_utc <= effective_end:
            return True
    return False


def _inspect_newest_run(
    journal_db: Path,
    now_utc: datetime,
    today_ist: date,
    results_dir: Path,
    *,
    busy_timeout_ms: int,
) -> tuple[str, str | None, float | None, str | None]:
    """Inspect newest run's end state and latest tick.stats/proc.stats via read-only connection.

    Returns (state, run_id, age_seconds, final_verdict) where state is one of:
    'ok', 'ended', 'no_run', 'no_stats', 'unreadable'.
    """
    if not journal_db.exists():
        return "no_run", None, None, None
    try:
        with JournalReader(journal_db, busy_timeout_ms=busy_timeout_ms) as reader:
            all_runs = reader.runs()
            if not all_runs:
                return "no_run", None, None, None
            newest_run = all_runs[-1]
            run_id = str(newest_run["run_id"])

            started_today = False
            try:
                started_dt = datetime.fromisoformat(str(newest_run.get("started_utc", "")))
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=UTC)
                started_today = started_dt.astimezone(IST).date() == today_ist
            except Exception:
                started_today = False

            end_evs = reader.events(run_id=run_id, kind="run.end")
            if started_today and end_evs:
                raw_payload = end_evs[-1].get("payload") or end_evs[-1].get("payload_json") or {}
                if isinstance(raw_payload, str):
                    try:
                        raw_payload = json.loads(raw_payload)
                    except Exception:
                        raw_payload = {}
                payload = raw_payload if isinstance(raw_payload, dict) else {}
                default_verdict = "FAIL" if payload.get("is_fail") else "PASS"
                verdict = str(payload.get("verdict") or default_verdict)
                return "ended", run_id, None, verdict

            run_status = str(newest_run.get("status") or "").lower()
            if started_today and run_status and run_status != "running":
                verdict = "FAIL" if run_status == "failed" else "PASS"
                m_path = results_dir / run_id / "metrics.json"
                if m_path.is_file():
                    try:
                        m_data = json.loads(m_path.read_text(encoding="utf-8"))
                        if m_data.get("verdict"):
                            verdict = str(m_data["verdict"])
                    except Exception:
                        pass
                return "ended", run_id, None, verdict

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
                return "no_stats", run_id, None, None
            age = max(0.0, (now_utc - latest_ts).total_seconds())
            return "ok", run_id, age, None
    except (JournalError, sqlite3.Error, OSError) as exc:
        logger.warning("Heartbeat journal read failed (treating as journal busy): %s", exc)
        return "unreadable", None, None, None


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

    run_meta = getattr(eff.run, "run", None) if eff.run is not None else None
    run_stop_utc = (
        _parse_ist_stop_utc(today_ist, getattr(run_meta, "stop_time", None))
        if calendar_fn is None and run_meta is not None
        else None
    )
    in_window = _is_inside_active_window(
        sessions_today,
        now_utc,
        grace_s,
        run_stop_utc=run_stop_utc,
    )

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
    busy_ms = int(_read_param(rt, "journal.busy_timeout_ms", 2000))
    j_state, latest_run_id, age_s, final_verdict = _inspect_newest_run(
        Path(journal_db),
        now_utc,
        today_ist,
        rt.paths.results,
        busy_timeout_ms=busy_ms,
    )

    is_fail = False
    status = "ok"
    if j_state == "ended":
        verdict_upper = str(final_verdict or "").upper()
        if verdict_upper.startswith("FAIL"):
            status = "ok"
            body = "ended: FAIL"
        else:
            status = "idle"
            body = "idle (session ended)"
    elif not in_window:
        status = "idle"
        body = "idle"
    elif j_state == "unreadable":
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
    "algodesk-backup.service",
    "algodesk-backup.timer",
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


def _is_maintenance_or_morning_run(reader: JournalReader, run: dict[str, Any]) -> bool:
    """Return True for maintenance or failed-morning journal records."""
    mode = str(run.get("mode") or "").lower()
    cfg_hash = str(run.get("config_hash") or "").lower()
    run_id = str(run.get("run_id") or "")
    if cfg_hash == "maint":
        return True
    if mode == "research" and (cfg_hash == "maint" or run_id.startswith("morning_")):
        return True
    if run_id.startswith("morning_"):
        return True
    run_name = str(run.get("run_name") or "").lower()
    if run_name.startswith("morning_"):
        return True
    for ev in reader.events(run_id=run_id, kind="universe.frozen"):
        raw = ev.get("payload") or ev.get("payload_json") or {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = {}
        if isinstance(raw, dict) and (
            raw.get("phase") == "runner_morning" or raw.get("status") == "universe_empty"
        ):
            return True
    return False


def _active_session_info(
    journal_db: Path,
    *,
    busy_timeout_ms: int,
) -> dict[str, str] | None:
    """Return active running session info from read-only journal, or None."""
    if not journal_db.is_file():
        return None
    try:
        from algodesk.logs.formatting import format_ist

        with JournalReader(journal_db, busy_timeout_ms=busy_timeout_ms) as reader:
            unclosed = reader.unclosed_runs()
            if not unclosed:
                return None
            for run in reversed(unclosed):
                run_id = str(run.get("run_id") or "")
                if not run_id:
                    continue
                if _is_maintenance_or_morning_run(reader, run):
                    continue
                if reader.events(run_id=run_id, kind="run.end"):
                    continue
                started_utc = str(run.get("started_utc") or "")
                return {
                    "run_id": run_id,
                    "started_utc": started_utc,
                    "started_ist": format_ist(started_utc) if started_utc else "unknown",
                }
    except Exception:
        return None
    return None


def _find_unit_diffs(
    root: Path,
    units: tuple[str, ...],
    systemd_dir: Path,
) -> list[str]:
    """Return unit names whose installed /etc/systemd/system file differs from deploy/runner."""
    diffs: list[str] = []
    repo_dir = root / "deploy" / "runner"
    for u in units:
        repo_file = repo_dir / u
        sys_file = systemd_dir / u
        if not repo_file.is_file() or not sys_file.is_file():
            continue
        try:
            if repo_file.read_text(encoding="utf-8") != sys_file.read_text(encoding="utf-8"):
                diffs.append(u)
        except OSError:
            continue
    return diffs


def collect_runner_status(
    rt: Runtime,
    *,
    platform: str | None = None,
    run_cmd: Callable[..., Any] | None = None,
    meminfo_text: str | None = None,
    disk_usage_fn: Callable[[Path], Any] | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    systemd_dir: Path | None = None,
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
    last_backup_age_hours: float | None = None
    backup_max_age_hours = float(_read_param(rt, "runner.backup_max_age_hours", 36))
    backup_root = rt.paths.data / "backup"
    if backup_root.is_dir():
        dirs = sorted(d for d in backup_root.iterdir() if d.is_dir())
        if dirs:
            latest_dir = dirs[-1]
            last_backup = latest_dir.name
            try:
                mtimes = [p.stat().st_mtime for p in latest_dir.iterdir() if p.is_file()]
                latest_mtime = max(mtimes) if mtimes else latest_dir.stat().st_mtime
                mtime_utc = datetime.fromtimestamp(latest_mtime, tz=UTC)
                last_backup_age_hours = round(
                    max(0.0, (now_fn() - mtime_utc).total_seconds() / 3600.0), 1
                )
            except OSError:
                pass
    backup_stale = last_backup == "none" or (
        last_backup_age_hours is not None and last_backup_age_hours > backup_max_age_hours
    )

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
        from algodesk.ops.checks import check_run_plugins_conformance

        default_run = str(_read_param(rt, "runner.default_run", "demo_shadow"))
        _, missing_or_stale = check_run_plugins_conformance(rt, default_run)
        stale_plugins = len(missing_or_stale)
    except Exception:
        pass

    journal_db = getattr(getattr(rt, "state", None), "journal_db", None) or (
        rt.paths.data / "state" / "journal.db"
    )
    busy_ms = int(_read_param(rt, "journal.busy_timeout_ms", 2000))
    running_session = _active_session_info(Path(journal_db), busy_timeout_ms=busy_ms)

    target_systemd_dir = systemd_dir if systemd_dir is not None else Path("/etc/systemd/system")
    unit_diffs = (
        _find_unit_diffs(rt.root, RUNNER_UNITS, target_systemd_dir)
        if (plat == "linux" or systemd_dir is not None)
        else []
    )

    return {
        "units": unit_states,
        "unit_diffs": unit_diffs,
        "running_session": running_session,
        "last_session": last_session,
        "restarts": restarts_info,
        "last_heartbeat": hb_state,
        "last_backup_date": last_backup,
        "last_backup_age_hours": last_backup_age_hours,
        "backup_max_age_hours": backup_max_age_hours,
        "backup_stale": backup_stale,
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
    for u in status.get("unit_diffs", []):
        lines.append(
            f"  unit differs from repo: {u} - run sudo cp deploy/runner/{u} "
            "/etc/systemd/system/ and sudo systemctl daemon-reload"
        )

    rs_active = status.get("running_session")
    if isinstance(rs_active, dict) and rs_active.get("run_id"):
        lines.append(
            f"Running session: {rs_active['run_id']} "
            f"(started {rs_active.get('started_ist') or rs_active.get('started_utc', 'unknown')})"
        )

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

    lb_date = status.get("last_backup_date", "none")
    lb_age = status.get("last_backup_age_hours")
    lb_max = status.get("backup_max_age_hours")
    lb_stale = bool(status.get("backup_stale", False))
    if lb_date == "none":
        lines.append("Last backup: none [WARN: no backup found]")
    else:
        age_part = f" ({lb_age:.1f}h ago)" if lb_age is not None else ""
        warn_part = (
            f" [WARN: older than {int(float(lb_max))}h]"
            if (lb_stale and lb_max is not None)
            else (" [WARN: backup stale]" if lb_stale else "")
        )
        lines.append(f"Last backup: {lb_date}{age_part}{warn_part}")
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
