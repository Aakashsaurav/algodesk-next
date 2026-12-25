"""Unattended morning startup, readiness wait, and crash-loop guard for runner hosts."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.checks import Severity
from algodesk.api.errors import ConfigError, JournalError, SafetyViolation
from algodesk.api.kinds import Mode, PluginKind
from algodesk.api.market import parse_id
from algodesk.api.protocols import Message
from algodesk.api.services import resolve_secret_ref
from algodesk.config.snapshot import build_effective
from algodesk.journal.store import JournalReader
from algodesk.ops.checks import _check_killswitch, build_run_checks
from algodesk.ops.context import build_context
from algodesk.ops.doctor import DoctorRegistry
from algodesk.ops.runtime import Runtime

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("algodesk.ops.runner_morning")


@dataclass(frozen=True)
class MorningResult:
    """Outcome of a runner morning invocation."""

    status: str
    run_name: str
    sessions_today: list[dict[str, str]]
    ready: bool
    restarts_used: int
    max_restarts: int
    alerts_sent: int
    exit_code: int
    message: str


@dataclass(frozen=True)
class PriorRunSummary:
    """Summary of the latest journal run started on the current IST date."""

    run_id: str
    status: str
    verdict: str | None
    stop_reason: str | None
    ended_utc: datetime | None


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def _read_end_metadata(
    reader: JournalReader,
    run_row: dict[str, Any],
    results_dir: Path,
) -> tuple[str | None, str | None, datetime | None]:
    run_id = str(run_row["run_id"])
    verdict: str | None = None
    stop_reason: str | None = None
    ended_utc = _parse_iso_utc(run_row.get("ended_utc"))
    end_evs = reader.events(run_id=run_id, kind="run.end")
    if end_evs:
        ev = end_evs[-1]
        raw_payload = ev.get("payload") or ev.get("payload_json") or {}
        if isinstance(raw_payload, str):
            try:
                raw_payload = json.loads(raw_payload)
            except Exception:
                raw_payload = {}
        if isinstance(raw_payload, dict):
            if raw_payload.get("verdict") is not None:
                verdict = str(raw_payload["verdict"])
            elif raw_payload.get("is_fail") is True:
                verdict = "FAIL"
            if raw_payload.get("stop_reason") is not None:
                stop_reason = str(raw_payload["stop_reason"])
        ended_utc = ended_utc or _parse_iso_utc(ev.get("ts_utc"))
    m_path = results_dir / run_id / "metrics.json"
    if m_path.is_file():
        try:
            m_data = json.loads(m_path.read_text(encoding="utf-8"))
            if isinstance(m_data, dict):
                if verdict is None and m_data.get("verdict"):
                    verdict = str(m_data["verdict"])
                if stop_reason is None and m_data.get("stop_reason"):
                    stop_reason = str(m_data["stop_reason"])
        except Exception:
            pass
    return verdict, stop_reason, ended_utc


def _classify_prior_run(
    run_row: dict[str, Any],
    verdict: str | None,
    stop_reason: str | None,
    ended_utc: datetime | None,
    latest_session_end_utc: datetime | None,
) -> str:
    status_lower = str(run_row.get("status") or "").lower()
    verdict_upper = (verdict or "").upper()
    stop_lower = (stop_reason or "").lower()
    if status_lower == "running" and verdict is None:
        return "running"
    early_status = status_lower in ("crashed", "failed", "stopped", "interrupted")
    early_verdict = verdict_upper in ("CRASHED", "STOPPED")
    early_reason = any(
        tok in stop_lower for tok in ("sigterm", "sigkill", "interrupt", "crash", "reboot")
    )
    ended_before_close = (
        ended_utc is not None
        and latest_session_end_utc is not None
        and ended_utc < latest_session_end_utc
    )
    if early_status or early_verdict or early_reason or ended_before_close:
        return "stopped_early"
    return "completed"


def inspect_prior_runs_today(
    journal_db: Path,
    today_ist: date,
    sessions_today: list[dict[str, str]],
    results_dir: Path,
    *,
    busy_timeout_ms: int | None = None,
) -> tuple[str, PriorRunSummary | None]:
    """Inspect journal read-only for today's latest run.

    Returns (state, summary) where state is 'none', 'running', 'completed', or 'stopped_early'.
    """
    if not journal_db.is_file():
        return "none", None
    latest_end: datetime | None = None
    for s in sessions_today:
        dt = _parse_iso_utc(s.get("end_utc"))
        if dt is not None and (latest_end is None or dt > latest_end):
            latest_end = dt
    try:
        reader_cm = (
            JournalReader(journal_db, busy_timeout_ms=busy_timeout_ms)
            if busy_timeout_ms is not None
            else JournalReader(journal_db)
        )
        with reader_cm as reader:
            today_runs: list[dict[str, Any]] = []
            for row in reader.runs():
                if (
                    str(row.get("mode") or "") == "research"
                    and str(row.get("config_hash") or "") == "maint"
                ):
                    continue
                started = _parse_iso_utc(row.get("started_utc"))
                if started is not None and started.astimezone(IST).date() == today_ist:
                    today_runs.append(row)
            if not today_runs:
                return "none", None
            latest = today_runs[-1]
            verdict, stop_reason, ended_utc = _read_end_metadata(reader, latest, results_dir)
            state = _classify_prior_run(latest, verdict, stop_reason, ended_utc, latest_end)
            summary = PriorRunSummary(
                run_id=str(latest["run_id"]),
                status=str(latest.get("status") or ""),
                verdict=verdict,
                stop_reason=stop_reason,
                ended_utc=ended_utc,
            )
            return state, summary
    except (JournalError, sqlite3.Error, OSError) as exc:
        logger.warning("Morning prior-run journal read failed safely: %s", exc)
        return "none", None


def _format_restart_notice(
    run_name: str,
    prior: PriorRunSummary,
    restarts_used: int,
    max_restarts: int,
) -> str:
    end_str = (
        prior.ended_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        if prior.ended_utc is not None
        else "unknown"
    )
    status_parts = [p for p in (prior.status, prior.verdict, prior.stop_reason) if p]
    status_label = " / ".join(dict.fromkeys(status_parts)) if status_parts else "unknown"
    return (
        f"Runner restarted '{run_name}' (restart {restarts_used}/{max_restarts}). "
        f"Previous run {prior.run_id} ended at {end_str} with status: {status_label}."
    )


def restarts_file_path(data_dir: Path) -> Path:
    """Return path to the daily session restart counter file under data/state."""
    return data_dir / "state" / "runner_restarts.json"


def read_restart_count(path: Path, today_ist: date) -> tuple[int, bool]:
    """Read today's restart count from path. Returns (count, is_corrupt)."""
    if not path.exists():
        return 0, False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return 0, True
        rec_date = raw.get("date")
        rec_count = raw.get("count")
        if (
            not isinstance(rec_date, str)
            or isinstance(rec_count, bool)
            or not isinstance(rec_count, int)
        ):
            return 0, True
        if rec_count < 0:
            return 0, True
        if rec_date != today_ist.isoformat():
            return 0, False
        return rec_count, False
    except Exception:
        return 0, True


def write_restart_count(path: Path, today_ist: date, count: int) -> None:
    """Atomically write the daily session restart counter file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"date": today_ist.isoformat(), "count": int(count)}
    fd, tmp_name = tempfile.mkstemp(prefix=".runner_restarts_", suffix=".tmp", dir=str(path.parent))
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


def _parse_ist_hhmm(hhmm: str, d: date) -> datetime:
    """Parse HH:MM IST string on date d into a timezone-aware UTC datetime."""
    parts = hhmm.strip().split(":")
    if len(parts) != 2:
        raise ConfigError(
            what=f"Invalid HH:MM time value '{hhmm}'",
            where="runner_morning",
            fix="Set HH:MM format in config/params/runner.toml (e.g. '09:10')",
        )
    try:
        hour, minute = int(parts[0]), int(parts[1])
        dt_ist = datetime(d.year, d.month, d.day, hour, minute, tzinfo=IST)
    except ValueError as exc:
        raise ConfigError(
            what=f"Invalid time '{hhmm}': {exc}",
            where="runner_morning",
            fix="Set valid HH:MM format in config/params/runner.toml",
        ) from exc
    return dt_ist.astimezone(UTC)


def _read_param(rt: Runtime, key: str, default: Any) -> Any:
    if rt.params is not None:
        try:
            val = rt.params.get(key)
            if val is not None:
                return val
        except Exception:
            pass
    return default


def _parse_expiry_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=IST).astimezone(UTC)
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def resolve_ops_secrets(rt: Runtime, run_cfg: Any | None = None) -> Any:
    """Resolve secrets provider from runtime/run config without importing CLI helpers."""
    existing = getattr(rt, "secrets", None)
    if existing is not None:
        return existing
    eff = getattr(rt, "effective", None)
    cfg = run_cfg if run_cfg is not None else getattr(eff, "run", None)
    p_name = getattr(getattr(cfg, "secrets", None), "plugin", None) or getattr(
        eff, "profile_secrets_plugin", None
    )
    if not p_name:
        p_name = "file" if getattr(eff, "profile", None) == "runner" else "keychain"
    s_cfg = dict(getattr(getattr(cfg, "secrets", None), "config", {}) or {})
    run_mode = str(getattr(getattr(cfg, "run", None), "mode", "research") or "research").lower()
    ctx_mode = Mode.LIVE if run_mode == "live" else Mode.RESEARCH
    if p_name == "file":
        if "path" not in s_cfg:
            raw_p = Path(str(_read_param(rt, "runner.secrets_path", ".algodesk/secrets.toml")))
            if not raw_p.is_absolute():
                raw_p = rt.root / raw_p
            s_cfg["path"] = str(raw_p)
        if run_mode == "live":
            s_cfg["allow_live_secrets"] = True
    try:
        ctx = build_context(
            ctx_mode,
            run_id="ops_secrets",
            params=rt.params,
            scrubber=getattr(rt, "scrubber", None),
        )
        return rt.plugins.create(PluginKind.SECRETS, str(p_name), config=s_cfg, ctx=ctx)
    except Exception:
        return None


def _resolve_secret_safe(secrets: Any, name: str) -> str | None:
    if secrets is None:
        return None
    try:
        val = resolve_secret_ref(f"secret:{name}", secrets)
        return str(val).strip() if val else None
    except Exception:
        return None


def check_run_readiness(
    rt: Runtime,
    run_config: Any,
    secrets: Any,
    now_utc: datetime,
    *,
    validate_fn: Callable[[str, str], bool] | None = None,
) -> tuple[bool, str]:
    """Check whether required data-source (and live broker) tokens are present and not expired."""
    _ = rt
    ds_cfg = getattr(run_config, "data_source", None)
    ds_plugin = str(getattr(ds_cfg, "plugin", "") or "").lower()
    if ds_plugin == "upstox":
        ana_tok = _resolve_secret_safe(secrets, "upstox_analytics_token")
        oauth_tok = _resolve_secret_safe(secrets, "upstox_access_token")
        tok = ana_tok or oauth_tok
        tok_kind = "analytics" if ana_tok else "oauth"
        if not tok:
            return False, "upstox token missing"
        exp_key = (
            "upstox_analytics_token_expires"
            if tok_kind == "analytics"
            else "upstox_access_token_expires"
        )
        exp_raw = _resolve_secret_safe(secrets, exp_key)
        if exp_raw is not None:
            exp_dt = _parse_expiry_utc(exp_raw)
            if exp_dt is None or now_utc > exp_dt:
                return False, f"upstox {tok_kind} token expired"
        if validate_fn is not None and not validate_fn("upstox", tok):
            return False, f"upstox {tok_kind} token failed validation"

    run_mode = str(getattr(getattr(run_config, "run", None), "mode", "paper") or "paper").lower()
    if run_mode == "live":
        z_tok = _resolve_secret_safe(secrets, "zerodha_access_token")
        if not z_tok:
            return False, "zerodha access token missing"
        z_exp_raw = _resolve_secret_safe(secrets, "zerodha_access_token_expires")
        if z_exp_raw is not None:
            z_exp = _parse_expiry_utc(z_exp_raw)
            if z_exp is None or now_utc > z_exp:
                return False, "zerodha access token expired"
        if validate_fn is not None and not validate_fn("zerodha", z_tok):
            return False, "zerodha access token failed validation"

    return True, "ready"


def _calendar_ref_config(cal_ref: Any) -> dict[str, Any]:
    """Extract config dict from a PluginRef, including extra TOML fields like exchange."""
    raw_cfg = getattr(cal_ref, "config", None)
    if isinstance(raw_cfg, dict) and raw_cfg:
        return dict(raw_cfg)
    if hasattr(cal_ref, "model_dump"):
        dumped = cal_ref.model_dump(exclude={"plugin"})
        if isinstance(dumped, dict):
            return {k: v for k, v in dumped.items() if v is not None}
    extra = getattr(cal_ref, "model_extra", None)
    if isinstance(extra, dict):
        return {k: v for k, v in extra.items() if v is not None}
    return {}


def collect_sessions_for_date(rt: Runtime, run_config: Any, d: date) -> list[dict[str, str]]:
    """Query calendar plugins for today's tradable sessions from the run's [[calendars]]."""
    cals: dict[str, Any] = {}
    p_ctx = build_context(Mode.RESEARCH, run_id="runner_morning_cal", params=rt.params)
    pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for cal_ref in getattr(run_config, "calendars", []) or []:
        cfg = _calendar_ref_config(cal_ref)
        exch = str(cfg.get("exchange", "")).upper()
        try:
            inst = rt.plugins.create(PluginKind.CALENDAR, cal_ref.plugin, config=cfg, ctx=p_ctx)
            if exch:
                cals[exch] = inst
        except Exception as exc:
            logger.debug("Could not create calendar %s: %s", cal_ref.plugin, exc)
        if not exch:
            continue
        raw_seg = str(cfg.get("segment") or "").lower()
        seg = raw_seg or ("com" if exch == "MCX" else ("eq" if exch == "NSE" else ""))
        pair = (exch, seg)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            pairs.append(pair)

    if not pairs:
        universe = getattr(run_config, "universe", None)
        for sym in getattr(universe, "symbols", []) or []:
            try:
                parts = parse_id(sym)
                pair = (parts.exchange.upper(), parts.segment.lower())
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    pairs.append(pair)
            except Exception:
                continue

    for exch, _seg in pairs:
        if exch not in cals:
            try:
                cals[exch] = rt.plugins.create(
                    PluginKind.CALENDAR,
                    "exchange",
                    config={"exchange": exch.lower()},
                    ctx=p_ctx,
                )
            except Exception:
                pass

    results: list[dict[str, str]] = []
    for exch, seg in pairs:
        cal = cals.get(exch)
        if cal is None:
            continue
        cal_seg = "com" if exch == "MCX" else seg
        if not cal.is_trading_day(d, segment=cal_seg):
            continue
        for sess in cal.sessions(d, segment=cal_seg):
            if not getattr(sess, "tradable", True):
                continue
            results.append(
                {
                    "exchange": exch,
                    "segment": cal_seg,
                    "name": str(sess.name),
                    "start_ist": sess.start.astimezone(IST).strftime("%H:%M"),
                    "end_ist": sess.end.astimezone(IST).strftime("%H:%M"),
                    "start_utc": sess.start.isoformat(),
                    "end_utc": sess.end.isoformat(),
                }
            )
    return results


def _run_prepare_steps(rt: Runtime, run_name: str, run_config: Any) -> None:
    """Refresh instrument master and run pre-start doctor; raise SafetyViolation on critical."""
    try:
        from algodesk.data.manifest import DataManifest
        from algodesk.data.quarantine import QuarantineManager
        from algodesk.data.session_bars import SessionBarStore

        m_db = rt.paths.data / "state" / "data_manifest.db"
        if not m_db.exists() and (rt.paths.data / "manifest.db").exists():
            m_db = rt.paths.data / "manifest.db"
        if m_db.exists():
            m_inst = DataManifest(m_db)
            QuarantineManager(rt.paths.data, m_inst, params=rt.params).purge_expired()
            m_inst.close()
        SessionBarStore(rt.paths.data, params=rt.params).purge_older_than()
    except Exception:
        pass

    ds_cfg = getattr(run_config, "data_source", None)
    if ds_cfg is not None:
        try:
            p_ds_ctx = build_context(
                Mode.RESEARCH, run_id=f"morning_ds_{run_name}", params=rt.params
            )
            ds_p = rt.plugins.create(PluginKind.BROKER, ds_cfg.plugin, ctx=p_ds_ctx)
            if hasattr(ds_p, "instruments"):
                _ = list(ds_p.instruments())
        except Exception as exc:
            logger.debug("Instrument master refresh skipped/failed: %s", exc)

    checks = build_run_checks(rt, run_name)
    reg = DoctorRegistry()
    reg.register_many(checks)
    report = reg.run()
    ks_res = _check_killswitch(rt)
    crit_results = [r for r in report.results if not r.ok and r.severity == Severity.CRITICAL]
    crit_count = len(crit_results) + (0 if ks_res.ok else 1)
    if crit_count > 0:
        first_msg = ks_res.message if not ks_res.ok else crit_results[0].message
        raw_fix = ks_res.fix if not ks_res.ok else crit_results[0].fix
        first_fix = str(raw_fix or f"Run 'algodesk doctor --run {run_name}'")
        raise SafetyViolation(
            what=f"Pre-start doctor check failed ({crit_count} critical): {first_msg}",
            where="runner.morning",
            fix=first_fix,
        )


def _send_telegram_safe(
    rt: Runtime,
    run_config: Any,
    secrets: Any,
    title: str,
    text: str,
    severity: str = "INFO",
) -> None:
    """Send a notification via configured notifiers; never raises."""
    notifiers = getattr(run_config, "notifiers", []) or []
    for n_ref in notifiers:
        try:
            n_ctx = build_context(
                Mode.RESEARCH,
                run_id="runner_morning_notify",
                params=rt.params,
                secrets=secrets,
                scrubber=getattr(rt, "scrubber", None),
            )
            plugin: Any = rt.plugins.create(
                PluginKind.NOTIFIER,
                n_ref.plugin,
                config=dict(getattr(n_ref, "config", {}) or {}),
                ctx=n_ctx,
            )
            plugin.send(Message(title=title, text=text, severity=severity))
            if hasattr(plugin, "close"):
                plugin.close()
        except Exception as exc:
            logger.debug("Morning notification failed safely: %s", exc)


def _resolve_campaign_screen_group(rt: Runtime, run_config: Any) -> tuple[str | None, int]:
    """Return (screen_group, rebalance_every) for a campaign run."""
    rebalance_every = 21
    screen_name: str | None = None
    group_name: str | None = None
    for s_cfg in getattr(run_config, "strategies", []) or []:
        params = getattr(s_cfg, "params", {}) or {}
        if "rebalance_every" in params:
            try:
                rebalance_every = max(1, int(params["rebalance_every"]))
            except Exception:
                pass
        if params.get("group"):
            group_name = str(params["group"])
        if params.get("screen"):
            screen_name = str(params["screen"])
            break

    if group_name:
        return group_name, rebalance_every
    if not screen_name:
        screen_name = getattr(getattr(run_config, "universe", None), "screen", None)
    if not screen_name:
        return None, rebalance_every

    screen_file = rt.root / "config" / "screens" / f"{screen_name}.toml"
    if screen_file.is_file():
        try:
            from algodesk.screens.models import load_toml_screen

            scr = load_toml_screen(screen_file)
            return str(getattr(scr, "universe", None) or "nifty50"), rebalance_every
        except Exception:
            pass
    return "nifty50", rebalance_every


def _peek_campaign_state(
    rt: Runtime, campaign_name: str, rebalance_every: int
) -> tuple[bool, list[str]]:
    """Return (is_rebalance_day, held_instruments) from CampaignStateStore."""
    from algodesk.results.campaign_state import CampaignStateStore

    store = CampaignStateStore(rt.root, campaign_name)
    snap_path = store.latest_snapshot_path()
    if snap_path is None:
        return True, []
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception:
        return True, []

    positions = data.get("ledger", {}).get("positions", [])
    held = [
        str(p["instrument"])
        for p in (positions if isinstance(positions, list) else [])
        if isinstance(p, dict) and int(p.get("qty", 0)) != 0 and p.get("instrument")
    ]
    strat_map = data.get("strategy", {}) or {}
    is_reb = False
    if not strat_map:
        is_reb = True
    for st in strat_map.values():
        if not isinstance(st, dict):
            continue
        if st.get("deferred_rebalance") or st.get("pending_buy_target"):
            is_reb = True
            break
        next_sess = int(st.get("sessions_seen", 0)) + 1
        if next_sess == 1 or (next_sess - 1) % max(1, rebalance_every) == 0:
            is_reb = True
            break
    return is_reb, held


def _default_accumulate_1d(rt: Runtime, run_config: Any, group: str, secrets: Any) -> bool:
    """Run 1d data accumulation for the campaign screen group."""
    from algodesk.data.accumulate import execute_accumulation
    from algodesk.ops.screens import build_data_service

    ds_plugin = str(
        getattr(getattr(run_config, "data_source", None), "plugin", "upstox") or "upstox"
    )
    p_ctx = build_context(
        Mode.RESEARCH,
        run_id="morning_accumulate",
        params=rt.params,
        secrets=secrets,
        scrubber=getattr(rt, "scrubber", None),
    )
    cal = rt.plugins.create(PluginKind.CALENDAR, "exchange", config={"exchange": "nse"}, ctx=p_ctx)
    ds = build_data_service(rt, source=ds_plugin, calendar=cal)
    report = execute_accumulation(
        group=group,
        source=ds_plugin,
        days=7,
        runtime=rt,
        data_service=ds,
        calendar=cal,
        timeframe="1d",
    )
    return not getattr(report, "failures", None)


def _short_error_reason(exc: BaseException) -> str:
    """Return a concise, single-line reason from an exception."""
    raw = str(getattr(exc, "what", "") or exc)
    one_line = " ".join(raw.splitlines()).strip() or type(exc).__name__
    return one_line[:117] + "..." if len(one_line) > 120 else one_line


def _has_screen_or_campaign(run_config: Any) -> bool:
    """Return True if run_config has a [campaign] section or a [universe] screen."""
    if getattr(run_config, "campaign", None) is not None:
        return True
    return bool(getattr(getattr(run_config, "universe", None), "screen", None))


def _record_universe_empty_event(
    rt: Runtime,
    journal_db: Path,
    run_name: str,
    reason: str,
    now_utc: datetime,
) -> None:
    """Append a durable universe.frozen event for an empty morning universe; never raises."""
    try:
        from algodesk.journal.writer import Journal, JournalSettings

        p = getattr(rt, "params", None)
        s = JournalSettings(
            flush_interval_ms=int(p.get("journal.flush_interval_ms")) if p else 50,
            max_buffer_events=int(p.get("journal.max_buffer_events")) if p else 1000,
            backpressure_timeout_ms=int(p.get("journal.backpressure_timeout_ms")) if p else 5000,
        )
        payload: dict[str, Any] = {
            "phase": "runner_morning",
            "status": "universe_empty",
            "run_name": run_name,
            "count": 0,
            "reason": reason,
            "ts_utc": now_utc.isoformat(),
        }
        with Journal(journal_db, settings=s) as jnl:
            jnl.start_run("research", "core", "maint", "morning_universe_empty")
            jnl.append("universe.frozen", payload, durable=True)
            jnl.end_run("error")
    except Exception as exc:
        logger.debug("Morning empty-universe journal write skipped safely: %s", exc)


def _record_bars_fresh_event(
    rt: Runtime,
    journal_db: Path,
    run_name: str,
    group: str,
    as_of_date: date,
    now_utc: datetime,
) -> None:
    """Append a durable data.accumulate event when morning bars first become fresh."""
    try:
        from algodesk.journal.writer import Journal, JournalSettings

        p = getattr(rt, "params", None)
        s = JournalSettings(
            flush_interval_ms=int(p.get("journal.flush_interval_ms")) if p else 50,
            max_buffer_events=int(p.get("journal.max_buffer_events")) if p else 1000,
            backpressure_timeout_ms=int(p.get("journal.backpressure_timeout_ms")) if p else 5000,
        )
        payload: dict[str, Any] = {
            "phase": "runner_morning",
            "status": "bars_fresh",
            "run_name": run_name,
            "group": group,
            "as_of": as_of_date.isoformat(),
            "ts_utc": now_utc.isoformat(),
        }
        with Journal(journal_db, settings=s) as jnl:
            jnl.start_run("research", "core", "maint", "morning_bars_fresh")
            jnl.append("data.accumulate", payload, durable=True)
            jnl.end_run("ok")
    except Exception as exc:
        logger.debug("Morning bars-fresh journal write skipped safely: %s", exc)


def _last_completed_session_date(rt: Runtime, now_utc: datetime) -> date:
    """Return the last completed NSE trading session date prior to now_utc."""
    from datetime import time as dt_time
    from datetime import timedelta

    ist_now = now_utc.astimezone(IST)
    cur_date = ist_now.date()
    cal: Any = None
    try:
        p_ctx = build_context(Mode.RESEARCH, run_id="morning_last_session", params=rt.params)
        cal = rt.plugins.create(
            PluginKind.CALENDAR, "exchange", config={"exchange": "nse"}, ctx=p_ctx
        )
    except Exception:
        cal = None

    if ist_now.time() >= dt_time(15, 30) and (cal is None or cal.is_trading_day(cur_date)):
        return cur_date
    walk_date = cur_date - timedelta(days=1)
    if cal is not None:
        for _ in range(30):
            try:
                if cal.is_trading_day(walk_date):
                    return walk_date
            except Exception:
                pass
            walk_date -= timedelta(days=1)
    return cur_date - timedelta(days=1)


def _check_group_bars_fresh(
    rt: Runtime,
    run_config: Any,
    group: str,
    as_of_date: date,
    secrets: Any,
) -> tuple[bool, list[str]]:
    """Return (all_fresh, stale_symbols) using the screen adapter reader (cache-only)."""
    from algodesk.api.screens import ScreenRefusal
    from algodesk.data.groups import load_groups
    from algodesk.ops.screens import DataServiceScreenAdapter, build_data_service

    groups = load_groups(rt.root / "config" / "groups")
    members = groups.get(group, [])
    if not members:
        return False, [f"group:{group}(empty)"]

    ds_plugin = str(
        getattr(getattr(run_config, "data_source", None), "plugin", "upstox") or "upstox"
    )
    p_ctx = build_context(
        Mode.RESEARCH,
        run_id="morning_bars_fresh",
        params=rt.params,
        secrets=secrets,
        scrubber=getattr(rt, "scrubber", None),
    )
    cal = rt.plugins.create(PluginKind.CALENDAR, "exchange", config={"exchange": "nse"}, ctx=p_ctx)
    ds = build_data_service(rt, source=ds_plugin, calendar=cal)
    adapter = DataServiceScreenAdapter(ds, default_source=ds_plugin)
    day_start = datetime(
        as_of_date.year, as_of_date.month, as_of_date.day, 0, 0, tzinfo=IST
    ).astimezone(UTC)
    day_end = datetime(
        as_of_date.year, as_of_date.month, as_of_date.day, 23, 59, 59, tzinfo=IST
    ).astimezone(UTC)
    stale: list[str] = []
    for sym in members:
        res = adapter.get_bars(sym, "1d", day_start, day_end, adjust="splits")
        if isinstance(res, ScreenRefusal) or not getattr(res, "bars", ()):
            stale.append(sym)
            continue
        # Daily bars are half-open [D 00:00 IST, (D+1) 00:00 IST); start_ts identifies day D.
        has_as_of = any(
            (
                b.start_ts.astimezone(IST).date()
                if b.start_ts.tzinfo is not None
                else b.start_ts.replace(tzinfo=UTC).astimezone(IST).date()
            )
            == as_of_date
            for b in res.bars
        )
        if not has_as_of:
            stale.append(sym)
    return not stale, stale


def _record_morning_actions_failure(
    rt: Runtime,
    journal_db: Path,
    run_name: str,
    failures: list[tuple[str, str]],
    now_utc: datetime,
) -> None:
    """Append a durable data.actions journal event for failed morning refreshes; never raises."""
    try:
        from algodesk.journal.writer import Journal, JournalSettings

        p = getattr(rt, "params", None)
        s = JournalSettings(
            flush_interval_ms=int(p.get("journal.flush_interval_ms")) if p else 50,
            max_buffer_events=int(p.get("journal.max_buffer_events")) if p else 1000,
            backpressure_timeout_ms=int(p.get("journal.backpressure_timeout_ms")) if p else 5000,
        )
        payload: dict[str, Any] = {
            "phase": "runner_morning",
            "status": "refresh_failed",
            "run_name": run_name,
            "failed_count": len(failures),
            "failures": [{"instrument": sym, "reason": reason} for sym, reason in failures],
            "ts_utc": now_utc.isoformat(),
        }
        with Journal(journal_db, settings=s) as jnl:
            jnl.start_run("research", "core", "maint", "morning_actions_refresh")
            jnl.append("data.actions", payload, durable=True)
            jnl.end_run("ok")
    except Exception as exc:
        logger.debug("Morning actions failure journal write skipped safely: %s", exc)


def _refresh_held_actions_per_symbol(rt: Runtime, held_symbols: list[str]) -> list[tuple[str, str]]:
    """Refresh corporate actions per held instrument; return list of (instrument, short_reason)."""
    if not held_symbols:
        return []
    from algodesk.data.actions_store import ActionsStore, CorporateActionsManager
    from algodesk.data.manifest import DataManifest

    p_ctx = build_context(Mode.RESEARCH, run_id="morning_actions_refresh", params=rt.params)
    nse_plugin = rt.plugins.create(PluginKind.REFERENCE, "nse_actions", config={}, ctx=p_ctx)
    m_db = rt.paths.data / "state" / "data_manifest.db"
    if not m_db.exists() and (rt.paths.data / "manifest.db").exists():
        m_db = rt.paths.data / "manifest.db"
    manifest = DataManifest(m_db) if m_db.exists() else None
    failures: list[tuple[str, str]] = []
    try:
        act_sources: dict[str, Any] = {"nse": nse_plugin}
        mgr = CorporateActionsManager(
            ActionsStore(rt.paths.data, manifest),
            act_sources,
            params=rt.params,
            groups_dir=rt.root / "config" / "groups",
        )
        for sym in held_symbols:
            try:
                mgr.refresh(sym, source="nse")
            except Exception as exc:
                failures.append((sym, _short_error_reason(exc)))
        return failures
    finally:
        if manifest is not None:
            manifest.close()


def _default_actions_refresh(rt: Runtime, held_symbols: list[str]) -> bool:
    """Refresh corporate actions for held instruments via NSE reference source (no OAuth)."""
    return not _refresh_held_actions_per_symbol(rt, held_symbols)


def _run_morning_actions_step(
    rt: Runtime,
    resolved_run: str,
    camp_held: list[str],
    actions_refresh_fn: Callable[[list[str]], bool] | None,
    journal_db: Path,
    now_utc: datetime,
    alert_fn: Callable[[str, str, str], None],
) -> None:
    """Refresh held actions per instrument; alert once and journal on failures without blocking."""
    failures: list[tuple[str, str]] = []
    if actions_refresh_fn is not None:
        try:
            ok = actions_refresh_fn(camp_held)
            if ok is False:
                failures = [(sym, "refresh returned false") for sym in camp_held]
        except Exception as exc:
            reason = _short_error_reason(exc)
            failures = [(sym, reason) for sym in camp_held]
    else:
        try:
            failures = _refresh_held_actions_per_symbol(rt, camp_held)
        except Exception as exc:
            reason = _short_error_reason(exc)
            failures = [(sym, reason) for sym in camp_held]

    if not failures:
        return
    summary = "; ".join(f"{sym}: {reason}" for sym, reason in failures)
    msg = (
        f"'{resolved_run}': {len(failures)} held instrument(s) could not refresh "
        f"corporate actions ({summary}). Held instruments with stale or missing actions "
        "stay hold-blocked for entries (exits allowed)."
    )
    logger.warning("Morning actions refresh failed safely: %s", msg)
    _record_morning_actions_failure(rt, journal_db, resolved_run, failures, now_utc)
    alert_fn("Morning actions refresh failed", msg, "WARNING")


def _handle_morning_calendar_edge(
    rt: Runtime,
    run_config: Any,
    campaign_name: str,
    today_ist: date,
    now_utc: datetime,
    notify_fn: Callable[[str, str, str], None] | None,
    echo_fn: Callable[[str], None],
) -> None:
    """Pause campaign and record missed day if calendar cannot cover today."""
    try:
        from algodesk.results.campaign_registry import (
            CampaignRegistry,
            is_calendar_covered_for_date,
        )

        reg = CampaignRegistry(rt.root, campaign_name)
        if not reg.exists():
            return
        p_ctx = build_context(Mode.RESEARCH, run_id="runner_morning_cal_edge", params=rt.params)
        cal = rt.plugins.create(
            PluginKind.CALENDAR, "exchange", config={"exchange": "nse"}, ctx=p_ctx
        )
        covered, detail = is_calendar_covered_for_date(cal, today_ist)
        if covered:
            return
        msg = (
            f"Campaign '{campaign_name}' paused: calendar does not cover {today_ist.isoformat()} "
            f"({detail}). Load updated lists and run "
            f"'algodesk campaign resume {campaign_name} --note \"...\"'."
        )
        reg.pause(msg, calendar_edge=True, now_utc=now_utc)
        min_cov = float(_read_param(rt, "campaign.min_coverage_pct", 95.0))
        reg.write_day_record(
            ist_date=today_ist,
            min_coverage_pct=min_cov,
            missed_reason=f"calendar_edge: {detail}",
            now_utc=now_utc,
        )
        echo_fn(msg)
        if notify_fn is not None:
            notify_fn("Campaign calendar edge", msg, "CRITICAL")
        else:
            secrets = resolve_ops_secrets(rt, run_config)
            _send_telegram_safe(rt, run_config, secrets, "Campaign calendar edge", msg, "CRITICAL")
    except Exception as exc:
        logger.debug("Campaign calendar-edge check skipped: %s", exc)


def _check_campaign_paused(
    rt: Runtime,
    campaign_name: str,
    resolved_run: str,
    today_ist: date,
    now_utc: datetime,
    sessions_today: list[dict[str, str]],
    restarts_used: int,
    max_restarts: int,
    alert_fn: Callable[[str, str, str], None],
    echo_fn: Callable[[str], None],
) -> MorningResult | None:
    """If campaign is paused or review_required, record missed day and stop start."""
    from algodesk.results.campaign_registry import (
        CAMPAIGN_STATUS_PAUSED,
        CAMPAIGN_STATUS_REVIEW_REQUIRED,
        CampaignRegistry,
    )

    reg = CampaignRegistry(rt.root, campaign_name)
    if not reg.exists():
        return None
    meta = reg.load()
    status = str(meta.get("status") or "active")
    if status not in (CAMPAIGN_STATUS_PAUSED, CAMPAIGN_STATUS_REVIEW_REQUIRED):
        return None
    reason = str(meta.get("pause_reason") or status)
    min_cov = float(_read_param(rt, "campaign.min_coverage_pct", 95.0))
    if reg.load_day_record(today_ist) is None:
        reg.write_day_record(
            ist_date=today_ist,
            min_coverage_pct=min_cov,
            missed_reason=f"{status}: {reason}",
            now_utc=now_utc,
        )
    msg = f"Campaign '{campaign_name}' is {status} ({reason}); session not started."
    alert_fn("Campaign paused", msg, "WARNING")
    echo_fn(msg)
    return MorningResult(
        status="campaign_paused",
        run_name=resolved_run,
        sessions_today=sessions_today,
        ready=False,
        restarts_used=restarts_used,
        max_restarts=max_restarts,
        alerts_sent=1,
        exit_code=0,
        message=msg,
    )


def run_morning(
    rt: Runtime,
    *,
    run_name: str | None = None,
    dry_run: bool = False,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep_fn: Callable[[float], None] = time.sleep,
    calendar_fn: Callable[[date], list[dict[str, str]]] | None = None,
    readiness_fn: Callable[[], tuple[bool, str]] | None = None,
    notify_fn: Callable[[str, str, str], None] | None = None,
    prepare_fn: Callable[[], None] | None = None,
    run_fn: Callable[[str], int] | None = None,
    zerodha_login_fn: Callable[[float], int] | None = None,
    accumulate_fn: Callable[[str], bool] | None = None,
    actions_refresh_fn: Callable[[list[str]], bool] | None = None,
    resolve_universe_fn: Callable[[], list[str]] | None = None,
    bars_fresh_fn: Callable[[str, date], tuple[bool, list[str]]] | None = None,
    journal_db: Path | None = None,
    echo_fn: Callable[[str], None] = print,
) -> MorningResult:
    """Run unattended morning startup: calendar check, prepare, readiness wait, crash-loop guard."""
    resolved_run = run_name or str(_read_param(rt, "runner.default_run", "demo_shadow"))
    eff = build_effective(rt.root, run_name=resolved_run, profile=rt.effective.profile)
    if eff.run is None:
        raise ConfigError(
            what=f"Run configuration '{resolved_run}' not found",
            where="runner.morning",
            fix=f"Verify config/runs/{resolved_run}.toml exists",
        )

    now_utc = now_fn()
    today_ist = now_utc.astimezone(IST).date()
    sessions_today = (
        calendar_fn(today_ist)
        if calendar_fn is not None
        else collect_sessions_for_date(rt, eff.run, today_ist)
    )
    camp_cfg = getattr(eff.run, "campaign", None)
    if not sessions_today:
        if camp_cfg is not None:
            _handle_morning_calendar_edge(
                rt, eff.run, camp_cfg.name, today_ist, now_utc, notify_fn, echo_fn
            )
        echo_fn("market closed today")
        return MorningResult(
            status="market_closed",
            run_name=resolved_run,
            sessions_today=[],
            ready=False,
            restarts_used=0,
            max_restarts=int(_read_param(rt, "runner.max_restarts_per_day", 3)),
            alerts_sent=0,
            exit_code=0,
            message="market closed today",
        )

    wait_until_str = str(_read_param(rt, "runner.login_wait_until", "09:10"))
    poll_seconds = int(_read_param(rt, "runner.ready_poll_seconds", 60))
    reminder_minutes = int(_read_param(rt, "runner.login_reminder_minutes", 15))
    latest_start_str = str(_read_param(rt, "runner.latest_start", "15:00"))
    max_restarts = int(_read_param(rt, "runner.max_restarts_per_day", 3))

    restarts_path = restarts_file_path(rt.paths.data)
    restarts_used, is_corrupt = read_restart_count(restarts_path, today_ist)

    resolved_journal_db = journal_db or (
        getattr(getattr(rt, "state", None), "journal_db", None)
        or (rt.paths.data / "state" / "journal.db")
    )
    results_dir = getattr(rt.paths, "results", rt.paths.data / "results")
    busy_ms = int(_read_param(rt, "journal.busy_timeout_ms", 5000))
    prior_state, prior_run = inspect_prior_runs_today(
        Path(resolved_journal_db),
        today_ist,
        sessions_today,
        Path(results_dir),
        busy_timeout_ms=busy_ms,
    )

    secrets = resolve_ops_secrets(rt, eff.run)

    def _check_ready(ts: datetime) -> tuple[bool, str]:
        if readiness_fn is not None:
            return readiness_fn()
        return check_run_readiness(rt, eff.run, secrets, ts)

    if dry_run:
        ready_now, ready_reason = _check_ready(now_utc)
        sess_desc = ", ".join(
            f"{s['exchange']}:{s['name']}({s['start_ist']}-{s['end_ist']})" for s in sessions_today
        )
        restarts_label = f"{restarts_used}/{max_restarts}" + (" (corrupt)" if is_corrupt else "")
        plan_lines = [
            f"[dry-run] Runner morning plan for '{resolved_run}' ({today_ist.isoformat()} IST)",
            f"  Sessions today:   {sess_desc}",
            f"  Readiness:        {'ready' if ready_now else f'not ready ({ready_reason})'}",
            f"  Wait alert at:    {wait_until_str} IST "
            f"(remind every {reminder_minutes}m, poll {poll_seconds}s)",
            f"  Latest start:     {latest_start_str} IST",
            f"  Restarts used:    {restarts_label}",
            f"  Prior run today:  {prior_state}"
            + (f" ({prior_run.run_id})" if prior_run is not None else ""),
        ]
        for line in plan_lines:
            echo_fn(line)
        return MorningResult(
            status="dry_run",
            run_name=resolved_run,
            sessions_today=sessions_today,
            ready=ready_now,
            restarts_used=restarts_used,
            max_restarts=max_restarts,
            alerts_sent=0,
            exit_code=0,
            message="dry-run complete",
        )

    if prior_state == "running" and prior_run is not None:
        msg = f"session already running today ({prior_run.run_id})"
        echo_fn(msg)
        return MorningResult(
            status="already_running",
            run_name=resolved_run,
            sessions_today=sessions_today,
            ready=False,
            restarts_used=restarts_used,
            max_restarts=max_restarts,
            alerts_sent=0,
            exit_code=0,
            message=msg,
        )

    if prior_state == "completed" and prior_run is not None:
        msg = f"session already completed today ({prior_run.run_id})"
        echo_fn(msg)
        return MorningResult(
            status="already_completed",
            run_name=resolved_run,
            sessions_today=sessions_today,
            ready=False,
            restarts_used=restarts_used,
            max_restarts=max_restarts,
            alerts_sent=0,
            exit_code=0,
            message=msg,
        )

    alerts_sent = 0

    def _alert(title: str, text: str, severity: str = "WARNING") -> None:
        nonlocal alerts_sent
        alerts_sent += 1
        if notify_fn is not None:
            try:
                notify_fn(title, text, severity)
            except Exception as exc:
                logger.debug("notify_fn failed safely: %s", exc)
            return
        _send_telegram_safe(rt, eff.run, secrets, title, text, severity=severity)

    latest_start_utc = _parse_ist_hhmm(latest_start_str, today_ist)
    if prior_state == "stopped_early" and now_utc > latest_start_utc:
        msg = (
            f"Runner missed latest start {latest_start_str} IST "
            f"for '{resolved_run}' after prior stop; no session started."
        )
        _alert("Runner latest start missed", msg, "CRITICAL")
        echo_fn(msg)
        return MorningResult(
            status="latest_start_missed",
            run_name=resolved_run,
            sessions_today=sessions_today,
            ready=False,
            restarts_used=restarts_used,
            max_restarts=max_restarts,
            alerts_sent=alerts_sent,
            exit_code=0,
            message=msg,
        )

    if prepare_fn is not None:
        prepare_fn()
    else:
        _run_prepare_steps(rt, resolved_run, eff.run)

    if is_corrupt or restarts_used >= max_restarts:
        reason = (
            "restart counter corrupt"
            if is_corrupt
            else f"restarts {restarts_used}/{max_restarts} reached"
        )
        msg = f"Runner crash-loop guard stopped '{resolved_run}' ({reason}); no session started."
        _alert("Runner crash-loop guard", msg, "CRITICAL")
        echo_fn(msg)
        return MorningResult(
            status="restart_limit",
            run_name=resolved_run,
            sessions_today=sessions_today,
            ready=False,
            restarts_used=restarts_used,
            max_restarts=max_restarts,
            alerts_sent=alerts_sent,
            exit_code=0,
            message=msg,
        )

    wait_until_utc = _parse_ist_hhmm(wait_until_str, today_ist)
    wait_alert_sent = False
    last_alert_utc: datetime | None = None
    run_mode = str(getattr(getattr(eff.run, "run", None), "mode", "paper") or "paper").lower()
    zerodha_login_attempted = False

    camp_cfg = getattr(eff.run, "campaign", None)
    needs_screen_prep = _has_screen_or_campaign(eff.run)
    camp_group: str | None = None
    camp_held: list[str] = []
    camp_accum_done = False
    camp_actions_done = False
    bars_confirmed_fresh = False
    bars_fresh_journaled = False
    check_freshness = bars_fresh_fn is not None or accumulate_fn is None
    as_of_date = _last_completed_session_date(rt, now_utc)
    if camp_cfg is not None:
        paused_res = _check_campaign_paused(
            rt,
            camp_cfg.name,
            resolved_run,
            today_ist,
            now_utc,
            sessions_today,
            restarts_used,
            max_restarts,
            _alert,
            echo_fn,
        )
        if paused_res is not None:
            return paused_res
        camp_group, reb_every = _resolve_campaign_screen_group(rt, eff.run)
        _is_rebalance, camp_held = _peek_campaign_state(rt, camp_cfg.name, reb_every)
    elif needs_screen_prep:
        camp_group, _reb_every = _resolve_campaign_screen_group(rt, eff.run)

    while True:
        cur_utc = now_fn()
        ready_now, ready_reason = _check_ready(cur_utc)
        if ready_now:
            if cur_utc > latest_start_utc:
                msg = (
                    f"Runner missed latest start {latest_start_str} IST "
                    f"for '{resolved_run}'; no session started."
                )
                _alert("Runner latest start missed", msg, "CRITICAL")
                echo_fn(msg)
                return MorningResult(
                    status="latest_start_missed",
                    run_name=resolved_run,
                    sessions_today=sessions_today,
                    ready=True,
                    restarts_used=restarts_used,
                    max_restarts=max_restarts,
                    alerts_sent=alerts_sent,
                    exit_code=0,
                    message=msg,
                )

            if needs_screen_prep and camp_group and not camp_accum_done:
                accum_ok = False
                accum_err = ""
                try:
                    accum_ok = (
                        accumulate_fn(camp_group)
                        if accumulate_fn is not None
                        else _default_accumulate_1d(rt, eff.run, camp_group, secrets)
                    )
                except Exception as exc:
                    accum_err = str(exc)
                if accum_ok and check_freshness:
                    try:
                        is_fresh, stale_syms = (
                            bars_fresh_fn(camp_group, as_of_date)
                            if bars_fresh_fn is not None
                            else _check_group_bars_fresh(
                                rt, eff.run, camp_group, as_of_date, secrets
                            )
                        )
                    except Exception as exc:
                        is_fresh, stale_syms = False, [_short_error_reason(exc)]
                    if is_fresh:
                        camp_accum_done = True
                        bars_confirmed_fresh = True
                        if not bars_fresh_journaled:
                            _record_bars_fresh_event(
                                rt,
                                Path(resolved_journal_db),
                                resolved_run,
                                camp_group,
                                as_of_date,
                                cur_utc,
                            )
                            bars_fresh_journaled = True
                    elif camp_held and cur_utc >= wait_until_utc:
                        sample = ", ".join(stale_syms[:5])
                        _alert(
                            "Runner starting with stale 1d bars",
                            (
                                f"'{resolved_run}' still missing {as_of_date} bars "
                                f"({len(stale_syms)} stale: {sample}) at {wait_until_str} IST; "
                                "holdings exist, starting with skip-rebalance behaviour."
                            ),
                            "WARNING",
                        )
                        camp_accum_done = True
                        bars_confirmed_fresh = False
                    else:
                        sample = ", ".join(stale_syms[:5])
                        stale_msg = (
                            f"1d bars stale for {as_of_date} ({len(stale_syms)} missing: {sample})"
                        )
                        if not camp_held and cur_utc >= latest_start_utc:
                            msg = (
                                f"Runner 1d bars stayed stale after {latest_start_str} IST "
                                f"for '{resolved_run}' ({stale_msg}); no session started."
                            )
                            _alert("Runner latest start missed", msg, "CRITICAL")
                            echo_fn(msg)
                            return MorningResult(
                                status="latest_start_missed",
                                run_name=resolved_run,
                                sessions_today=sessions_today,
                                ready=True,
                                restarts_used=restarts_used,
                                max_restarts=max_restarts,
                                alerts_sent=alerts_sent,
                                exit_code=0,
                                message=msg,
                            )
                        if not wait_alert_sent:
                            _alert(
                                "Runner waiting for fresh 1d bars",
                                f"'{resolved_run}': {stale_msg}; retrying every {poll_seconds}s.",
                                "WARNING",
                            )
                            wait_alert_sent = True
                            last_alert_utc = cur_utc
                        elif (
                            last_alert_utc is not None
                            and (cur_utc - last_alert_utc).total_seconds() >= reminder_minutes * 60
                        ):
                            _alert(
                                "Runner 1d bars reminder",
                                f"'{resolved_run}': still waiting ({stale_msg}).",
                                "WARNING",
                            )
                            last_alert_utc = cur_utc
                        sleep_fn(float(poll_seconds))
                        continue
                elif accum_ok:
                    camp_accum_done = True
                else:
                    if cur_utc >= latest_start_utc:
                        msg = (
                            f"Runner 1d data accumulation timed out after {latest_start_str} IST "
                            f"for '{resolved_run}' ({accum_err or 'failed'}); no session started."
                        )
                        _alert("Runner latest start missed", msg, "CRITICAL")
                        echo_fn(msg)
                        return MorningResult(
                            status="latest_start_missed",
                            run_name=resolved_run,
                            sessions_today=sessions_today,
                            ready=True,
                            restarts_used=restarts_used,
                            max_restarts=max_restarts,
                            alerts_sent=alerts_sent,
                            exit_code=0,
                            message=msg,
                        )
                    if cur_utc >= wait_until_utc:
                        if not wait_alert_sent:
                            _alert(
                                "Runner waiting for 1d data",
                                (
                                    f"'{resolved_run}' 1d accumulate retrying "
                                    f"({accum_err or 'failed'})."
                                ),
                                "WARNING",
                            )
                            wait_alert_sent = True
                            last_alert_utc = cur_utc
                        elif (
                            last_alert_utc is not None
                            and (cur_utc - last_alert_utc).total_seconds() >= reminder_minutes * 60
                        ):
                            _alert(
                                "Runner 1d data reminder",
                                f"'{resolved_run}' still retrying 1d accumulate.",
                                "WARNING",
                            )
                            last_alert_utc = cur_utc
                    sleep_fn(float(poll_seconds))
                    continue

            if needs_screen_prep and resolve_universe_fn is not None:
                resolved_symbols: list[str] = []
                resolve_err = ""
                try:
                    resolved_symbols = resolve_universe_fn()
                except Exception as exc:
                    resolve_err = _short_error_reason(exc)
                if not resolved_symbols:
                    if bars_confirmed_fresh and not camp_held:
                        base_msg = (
                            f"universe empty: bars are fresh for {as_of_date} "
                            "but screen returned no symbols and no holdings exist"
                        )
                        detail_msg = f"{base_msg} ({resolve_err})" if resolve_err else base_msg
                        _record_universe_empty_event(
                            rt, Path(resolved_journal_db), resolved_run, detail_msg, cur_utc
                        )
                        _alert("Runner universe empty", detail_msg, "CRITICAL")
                        echo_fn(detail_msg)
                        return MorningResult(
                            status="universe_empty",
                            run_name=resolved_run,
                            sessions_today=sessions_today,
                            ready=True,
                            restarts_used=restarts_used,
                            max_restarts=max_restarts,
                            alerts_sent=alerts_sent,
                            exit_code=0,
                            message=detail_msg,
                        )
                    new_count = restarts_used + 1
                    write_restart_count(restarts_path, today_ist, new_count)
                    base_msg = "universe empty: screen returned no symbols or bars are stale"
                    detail_msg = f"{base_msg} ({resolve_err})" if resolve_err else base_msg
                    _record_universe_empty_event(
                        rt, Path(resolved_journal_db), resolved_run, detail_msg, cur_utc
                    )
                    _alert("Runner universe empty", detail_msg, "CRITICAL")
                    echo_fn(detail_msg)
                    return MorningResult(
                        status="universe_empty",
                        run_name=resolved_run,
                        sessions_today=sessions_today,
                        ready=True,
                        restarts_used=new_count,
                        max_restarts=max_restarts,
                        alerts_sent=alerts_sent,
                        exit_code=1,
                        message=detail_msg,
                    )

            if camp_cfg is not None and camp_held and not camp_actions_done:
                camp_actions_done = True
                _run_morning_actions_step(
                    rt=rt,
                    resolved_run=resolved_run,
                    camp_held=camp_held,
                    actions_refresh_fn=actions_refresh_fn,
                    journal_db=Path(resolved_journal_db),
                    now_utc=cur_utc,
                    alert_fn=_alert,
                )

            new_count = restarts_used + 1
            write_restart_count(restarts_path, today_ist, new_count)
            if prior_state == "stopped_early" and prior_run is not None:
                notice = _format_restart_notice(resolved_run, prior_run, new_count, max_restarts)
                _alert("Runner restarted", notice, "WARNING")
            if run_fn is None:
                raise ConfigError(
                    what="No session runner callback provided to run_morning",
                    where="runner.morning",
                    fix="Invoke via 'algodesk runner morning' or pass run_fn",
                )
            rc = run_fn(resolved_run)
            return MorningResult(
                status="started",
                run_name=resolved_run,
                sessions_today=sessions_today,
                ready=True,
                restarts_used=new_count,
                max_restarts=max_restarts,
                alerts_sent=alerts_sent,
                exit_code=rc,
                message=f"started '{resolved_run}' (restart {new_count}/{max_restarts})",
            )

        if cur_utc >= latest_start_utc:
            msg = (
                f"Runner readiness timed out after {latest_start_str} IST for '{resolved_run}' "
                f"({ready_reason}); no session started."
            )
            _alert("Runner latest start missed", msg, "CRITICAL")
            echo_fn(msg)
            return MorningResult(
                status="latest_start_missed",
                run_name=resolved_run,
                sessions_today=sessions_today,
                ready=False,
                restarts_used=restarts_used,
                max_restarts=max_restarts,
                alerts_sent=alerts_sent,
                exit_code=0,
                message=msg,
            )

        if (
            run_mode == "live"
            and not zerodha_login_attempted
            and "zerodha access token" in ready_reason.lower()
        ):
            zerodha_login_attempted = True
            rem_min = max(0.1, (latest_start_utc - cur_utc).total_seconds() / 60.0)
            if zerodha_login_fn is not None:
                zerodha_login_fn(rem_min)
                continue
            has_tg = any(
                getattr(n, "plugin", "") == "telegram"
                for n in (getattr(eff.run, "notifiers", []) or [])
            )
            if has_tg:
                from algodesk.ops.login_ceremony import (
                    LoginCeremony,
                    load_zerodha_auth_flow,
                    run_standalone_zerodha_login,
                )

                l_ctx = build_context(
                    Mode.LIVE,
                    run_id=f"morning_zlogin_{resolved_run}",
                    params=rt.params,
                    secrets=secrets,
                    scrubber=getattr(rt, "scrubber", None),
                )
                auth_flow, parse_fn, mask_fn = load_zerodha_auth_flow(rt, l_ctx)
                tg_notif = rt.plugins.create(PluginKind.NOTIFIER, "telegram", config={}, ctx=l_ctx)
                chat_id = _resolve_secret_safe(secrets, "telegram_chat_id") or ""
                if chat_id:
                    ceremony = LoginCeremony(
                        auth_flow=auth_flow,
                        parse_manual_fn=parse_fn,
                        params=rt.params,
                        notifier=tg_notif,
                        scrubber=getattr(rt, "scrubber", None),
                        mask_client_id_fn=mask_fn,
                    )
                    try:
                        run_standalone_zerodha_login(
                            ceremony,
                            tg_notif,
                            allowed_chat_id=chat_id,
                            timeout_minutes=rem_min,
                            now_fn=now_fn,
                        )
                    finally:
                        if hasattr(tg_notif, "close"):
                            tg_notif.close()
                    continue

        if cur_utc >= wait_until_utc:
            if not wait_alert_sent:
                _alert(
                    "Runner waiting for login",
                    f"'{resolved_run}' not ready at {wait_until_str} IST ({ready_reason}); "
                    f"polling every {poll_seconds}s.",
                    "WARNING",
                )
                wait_alert_sent = True
                last_alert_utc = cur_utc
            elif (
                last_alert_utc is not None
                and (cur_utc - last_alert_utc).total_seconds() >= reminder_minutes * 60
            ):
                _alert(
                    "Runner login reminder",
                    f"'{resolved_run}' still waiting for login ({ready_reason}).",
                    "WARNING",
                )
                last_alert_utc = cur_utc

        sleep_fn(float(poll_seconds))
