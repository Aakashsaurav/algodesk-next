"""Campaign registry, day counting, pause rules, and calendar-edge checks (M8-4)."""

from __future__ import annotations

import json
import os
import socket
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from algodesk.api.errors import ConfigError, SafetyViolation
from algodesk.api.protocols import Clock, SystemClock
from algodesk.results.campaign_plan import CampaignPlan, validate_campaign_plan_file
from algodesk.results.campaign_state import CampaignStateStore
from algodesk.results.lifecycle import LifecycleState, LifecycleStore

CAMPAIGN_STATUS_ACTIVE = "active"
CAMPAIGN_STATUS_PAUSED = "paused"
CAMPAIGN_STATUS_REVIEW_REQUIRED = "review_required"

_VALID_STATUSES = frozenset(
    {CAMPAIGN_STATUS_ACTIVE, CAMPAIGN_STATUS_PAUSED, CAMPAIGN_STATUS_REVIEW_REQUIRED}
)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON with fsync and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(payload), indent=2, sort_keys=True, default=str) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, delete=False, encoding="utf-8", prefix=f".{path.name}."
    ) as tf:
        tf.write(text)
        tf.flush()
        os.fsync(tf.fileno())
        tmp_name = tf.name
    os.replace(tmp_name, path)


def _now_utc_iso(now_utc: datetime | None = None, *, clock: Clock | None = None) -> str:
    dt = (now_utc or (clock or SystemClock()).now()).astimezone(UTC)
    return dt.isoformat()


def _machine_label(explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    return socket.gethostname() or "unknown"


@dataclass(frozen=True)
class CampaignStatus:
    """Computed status summary for a started campaign."""

    name: str
    status: str
    started: bool
    start_date: str | None
    plan_hash: str | None
    plan_path: str | None
    run_name: str | None
    strategy: str | None
    machine: str | None
    day_number: int
    counted_days: int
    missed_days: int
    paused_days: int
    rebalances_done: int
    deferred_days: int
    flagged_days: int
    pause_reason: str | None
    calendar_edge: bool
    next_rebalance_date: str | None


@dataclass(frozen=True)
class CampaignStartCheck:
    """Result of preflight checks for `campaign start`."""

    ok: bool
    plan: CampaignPlan | None
    plan_hash: str | None
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    accumulate_cmd: str | None = None


def check_calendar_lookahead(calendar: Any, start_date: date, sessions: int) -> tuple[bool, str]:
    """Check whether calendar covers at least `sessions` trading days from start_date."""
    if calendar is None:
        return False, "No calendar configured to check upcoming sessions."
    covered = 0
    cursor = start_date
    limit = max(sessions * 3, 30)
    for _ in range(limit):
        try:
            if calendar.is_trading_day(cursor):
                covered += 1
                if covered >= sessions:
                    return True, ""
        except Exception as exc:
            return (
                False,
                f"Calendar ends before {sessions} upcoming sessions "
                f"(covered {covered}/{sessions}, stopped at {cursor.isoformat()}: {exc}).",
            )
        cursor += timedelta(days=1)
    if covered < sessions:
        return (
            False,
            f"Calendar only covered {covered}/{sessions} upcoming sessions.",
        )
    return True, ""


def is_calendar_covered_for_date(calendar: Any, target: date) -> tuple[bool, str]:
    """Return (covered, detail) for a single date without raising."""
    if calendar is None:
        return False, "calendar unavailable"
    try:
        _ = calendar.is_trading_day(target)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def next_session_covered(calendar: Any, after_date: date) -> tuple[bool, date | None, str]:
    """Check whether calendar covers the next trading session after `after_date`."""
    if calendar is None:
        return False, None, "calendar unavailable"
    cursor = after_date + timedelta(days=1)
    for _ in range(14):
        try:
            if calendar.is_trading_day(cursor):
                return True, cursor, ""
        except Exception as exc:
            return False, cursor, str(exc)
        cursor += timedelta(days=1)
    return False, cursor, "no trading session found within 14 days"


def _resolve_screen_group_from_run(root: Path, run_cfg: Any) -> str | None:
    """Resolve the screen group name from a RunConfig (if any)."""
    screen_name: str | None = None
    for s_cfg in getattr(run_cfg, "strategies", []) or []:
        params = getattr(s_cfg, "params", {}) or {}
        if params.get("group"):
            return str(params["group"])
        if params.get("screen"):
            screen_name = str(params["screen"])
            break
    if not screen_name:
        screen_name = getattr(getattr(run_cfg, "universe", None), "screen", None)
    if not screen_name:
        return None
    screen_file = root / "config" / "screens" / f"{screen_name}.toml"
    if screen_file.is_file():
        try:
            from algodesk.screens.models import load_toml_screen

            scr = load_toml_screen(screen_file)
            return str(getattr(scr, "universe", None) or "nifty50")
        except Exception:
            pass
    return "nifty50"


def _validate_run_link(root: Path, plan: CampaignPlan) -> tuple[Any | None, str | None, list[str]]:
    """Validate run file exists and carries matching [campaign].name."""
    from algodesk.config.snapshot import build_effective

    errors: list[str] = []
    run_file = root / "config" / "runs" / f"{plan.run}.toml"
    if not run_file.is_file():
        errors.append(f"run file 'config/runs/{plan.run}.toml' does not exist")
        return None, None, errors
    try:
        eff = build_effective(root, run_name=plan.run)
        run_cfg = eff.run
    except Exception as exc:
        errors.append(f"failed to load run config '{plan.run}': {exc}")
        return None, None, errors
    if run_cfg is None:
        errors.append(f"run config '{plan.run}' returned empty")
        return None, None, errors
    camp = getattr(run_cfg, "campaign", None)
    if camp is None or getattr(camp, "name", None) != plan.name:
        got = getattr(camp, "name", None)
        errors.append(f"run config '{plan.run}' [campaign].name is {got!r}, expected {plan.name!r}")
    group = _resolve_screen_group_from_run(root, run_cfg)
    return run_cfg, group, errors


def validate_campaign_start(
    root: Path,
    plan_path: Path,
    *,
    known_strategies: dict[str, Any] | None = None,
    known_risk_profiles: set[str] | None = None,
    lifecycle_store: LifecycleStore | None = None,
    calendar: Any | None = None,
    lookahead_sessions: int = 10,
    today_ist: date | None = None,
    has_daily_bars_fn: Any | None = None,
) -> CampaignStartCheck:
    """Run all `campaign start` preflight checks without mutating state."""
    known_names = set(known_strategies.keys()) if known_strategies is not None else None
    p_res = validate_campaign_plan_file(
        plan_path,
        root=root,
        known_strategies=known_names,
        known_risk_profiles=known_risk_profiles,
    )
    errors = [f"{loc}: {msg}" for loc, msg in p_res.errors]
    warnings = [f"{loc}: {msg}" for loc, msg in p_res.warnings]
    if not p_res.ok or p_res.plan is None or p_res.plan_hash is None:
        return CampaignStartCheck(False, None, None, tuple(errors), tuple(warnings))

    plan = p_res.plan
    plan_hash = p_res.plan_hash

    if lifecycle_store is not None:
        cur_hash: str | None = None
        if known_strategies and plan.strategy in known_strategies:
            cur_hash = getattr(known_strategies[plan.strategy], "code_hash", None)
        eff_lc = lifecycle_store.effective_status(plan.strategy, cur_hash)
        if eff_lc.effective_state != LifecycleState.PAPER or eff_lc.needs_repromotion:
            errors.append(
                f"strategy '{plan.strategy}' lifecycle is '{eff_lc.effective_label}' "
                "(requires current 'paper')"
            )

    run_cfg, group, run_errs = _validate_run_link(root, plan)
    errors.extend(run_errs)

    reg = CampaignRegistry(root, plan.name)
    state_store = CampaignStateStore(root, plan.name)
    if reg.exists():
        existing = reg.load()
        if str(existing.get("plan_hash")) != plan_hash:
            errors.append(
                f"plan hash mismatch for existing campaign '{plan.name}' "
                f"(recorded {str(existing.get('plan_hash'))[:12]} != {plan_hash[:12]})"
            )
    elif state_store.list_snapshot_files():
        errors.append(f"state directory '{state_store.state_dir}' is not empty for a new campaign")

    ref_date = today_ist or SystemClock().now().astimezone(UTC).date()
    if calendar is not None:
        cal_ok, cal_msg = check_calendar_lookahead(calendar, ref_date, lookahead_sessions)
        if not cal_ok:
            warnings.append(cal_msg)

    accum_cmd: str | None = None
    if group and has_daily_bars_fn is not None:
        source = str(getattr(getattr(run_cfg, "data_source", None), "plugin", "upstox") or "upstox")
        if not bool(has_daily_bars_fn(group)):
            accum_cmd = f"algodesk data accumulate --group {group} --source {source} --timeframe 1d"
            errors.append(f"daily bars missing for screen group '{group}'; run: {accum_cmd}")

    return CampaignStartCheck(
        ok=len(errors) == 0,
        plan=plan,
        plan_hash=plan_hash,
        errors=tuple(errors),
        warnings=tuple(warnings),
        accumulate_cmd=accum_cmd,
    )


def evaluate_day_count(
    *,
    unhandled_exceptions: int,
    coverage_pct: float,
    min_coverage_pct: float,
    campaign_status: str,
    rebalance_deferred: bool = False,
    corp_action_hold_flag: bool = False,
    missed_reason: str | None = None,
) -> tuple[bool, str, str]:
    """Return (counted, status, reason) for a single campaign session day."""
    if missed_reason:
        return False, "missed", missed_reason
    if campaign_status == CAMPAIGN_STATUS_REVIEW_REQUIRED:
        return False, "paused", "review_required"
    if campaign_status == CAMPAIGN_STATUS_PAUSED:
        return False, "paused", "campaign paused"
    if unhandled_exceptions > 0:
        return False, "missed", f"unhandled_exceptions={unhandled_exceptions}"
    if coverage_pct < min_coverage_pct:
        return (
            False,
            "missed",
            f"coverage_pct={coverage_pct:.1f}% < min_coverage_pct={min_coverage_pct:.1f}%",
        )
    if rebalance_deferred:
        return True, "deferred", "rebalance deferred"
    if corp_action_hold_flag:
        return True, "flagged", "corp_action_hold"
    return True, "counted", "ok"


class CampaignRegistry:
    """Manages data/campaigns/<name>/campaign.json and days/<IST date>.json."""

    def __init__(self, root: Path | str, campaign_name: str) -> None:
        self.root = Path(root)
        self.campaign_name = campaign_name
        self.campaign_dir = self.root / "data" / "campaigns" / campaign_name
        self.meta_path = self.campaign_dir / "campaign.json"
        self.days_dir = self.campaign_dir / "days"

    def exists(self) -> bool:
        """Return True if campaign.json exists."""
        return self.meta_path.is_file()

    def load(self) -> dict[str, Any]:
        """Load campaign.json or raise ConfigError if missing/invalid."""
        if not self.meta_path.is_file():
            raise ConfigError(
                what=f"Campaign '{self.campaign_name}' is not started (missing campaign.json)",
                where=str(self.meta_path),
                fix=f"Run 'algodesk campaign start config/campaigns/{self.campaign_name}.toml'",
            )
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("campaign.json root must be an object")
            return raw
        except Exception as exc:
            raise SafetyViolation(
                what=f"Corrupt campaign registry file {self.meta_path}: {exc}",
                where="CampaignRegistry.load",
                fix="Inspect and restore campaign.json before continuing.",
            ) from exc

    def verify_plan_hash(self, expected_plan_hash: str) -> None:
        """Raise SafetyViolation if stored plan_hash differs from expected_plan_hash."""
        meta = self.load()
        stored = str(meta.get("plan_hash", ""))
        if stored != expected_plan_hash:
            raise SafetyViolation(
                what=(
                    f"Campaign '{self.campaign_name}' plan hash mismatch "
                    f"(stored {stored[:12]} != current {expected_plan_hash[:12]}). "
                    "The campaign plan is immutable after start."
                ),
                where=str(self.meta_path),
                fix="Restore the original plan file or start a new campaign with a new name.",
            )

    def start(
        self,
        *,
        plan: CampaignPlan,
        plan_hash: str,
        plan_path: str,
        start_date: date,
        machine: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Create campaign.json on first start, or verify immutable plan hash if already started."""
        if self.exists():
            self.verify_plan_hash(plan_hash)
            return self.load()
        payload: dict[str, Any] = {
            "version": 1,
            "name": plan.name,
            "strategy": plan.strategy,
            "run": plan.run,
            "risk_profile": plan.risk_profile,
            "backtest_run": plan.backtest_run,
            "plan_path": plan_path,
            "plan_hash": plan_hash,
            "start_date": start_date.isoformat(),
            "started_at_utc": _now_utc_iso(now_utc),
            "machine": _machine_label(machine),
            "status": CAMPAIGN_STATUS_ACTIVE,
            "pause_reason": None,
            "paused_at_utc": None,
            "calendar_edge": False,
            "pause_history": [],
        }
        _atomic_write_json(self.meta_path, payload)
        return payload

    def pause(
        self,
        reason: str,
        *,
        kind: str = CAMPAIGN_STATUS_PAUSED,
        calendar_edge: bool = False,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Pause a campaign or mark it review_required, recording pause history."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ConfigError(
                what="Pause reason cannot be empty",
                where="CampaignRegistry.pause",
                fix='Pass --reason "<why>"',
            )
        target_status = kind if kind in _VALID_STATUSES else CAMPAIGN_STATUS_PAUSED
        if target_status == CAMPAIGN_STATUS_ACTIVE:
            target_status = CAMPAIGN_STATUS_PAUSED
        meta = self.load()
        ts = _now_utc_iso(now_utc)
        history = list(meta.get("pause_history") or [])
        history.append(
            {
                "action": "pause",
                "status": target_status,
                "reason": clean_reason,
                "calendar_edge": bool(calendar_edge),
                "ts_utc": ts,
            }
        )
        meta["status"] = target_status
        meta["pause_reason"] = clean_reason
        meta["paused_at_utc"] = ts
        meta["calendar_edge"] = bool(calendar_edge)
        meta["pause_history"] = history
        _atomic_write_json(self.meta_path, meta)
        return meta

    def resume(self, note: str, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Resume a paused or review_required campaign with a mandatory note."""
        clean_note = note.strip()
        if not clean_note:
            raise ConfigError(
                what="Resume note cannot be empty",
                where="CampaignRegistry.resume",
                fix='Pass --note "<resolution>"',
            )
        meta = self.load()
        ts = _now_utc_iso(now_utc)
        history = list(meta.get("pause_history") or [])
        history.append(
            {
                "action": "resume",
                "previous_status": meta.get("status"),
                "note": clean_note,
                "ts_utc": ts,
            }
        )
        meta["status"] = CAMPAIGN_STATUS_ACTIVE
        meta["pause_reason"] = None
        meta["paused_at_utc"] = None
        meta["calendar_edge"] = False
        meta["pause_history"] = history
        _atomic_write_json(self.meta_path, meta)
        return meta

    def list_day_records(self) -> list[dict[str, Any]]:
        """Return all day records sorted ascending by IST date."""
        if not self.days_dir.is_dir():
            return []
        records: list[dict[str, Any]] = []
        for p in sorted(self.days_dir.glob("*.json"), key=lambda x: x.name):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    records.append(raw)
            except Exception:
                continue
        return records

    def load_day_record(self, ist_date: date | str) -> dict[str, Any] | None:
        """Load a single day record if present."""
        d_str = ist_date.isoformat() if isinstance(ist_date, date) else str(ist_date)
        p = self.days_dir / f"{d_str}.json"
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def write_day_record(
        self,
        *,
        ist_date: date | str,
        run_id: str | None = None,
        coverage_pct: float = 0.0,
        min_coverage_pct: float = 0.0,
        unhandled_exceptions: int = 0,
        rebalance_done: bool = False,
        rebalance_deferred: bool = False,
        corp_action_hold_flag: bool = False,
        block_entries_tripped: bool = False,
        killed: bool = False,
        hard_limit_breaches: int = 0,
        unreviewed_blocks: int = 0,
        equity: float | None = None,
        open_positions: int = 0,
        rejects: int = 0,
        blocks: int = 0,
        state_chain_ok: bool = True,
        next_rebalance_date: str | None = None,
        missed_reason: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Evaluate pause/count rules and atomically write days/<IST date>.json."""
        d_str = ist_date.isoformat() if isinstance(ist_date, date) else str(ist_date)
        meta = self.load()
        cur_status = str(meta.get("status") or CAMPAIGN_STATUS_ACTIVE)

        pause_triggers: list[str] = []
        if block_entries_tripped:
            pause_triggers.append("block_entries monitor tripped")
        if killed:
            pause_triggers.append("kill switch triggered")
        if hard_limit_breaches > 0:
            pause_triggers.append(f"hard_limit_breaches={hard_limit_breaches}")

        if pause_triggers and cur_status != CAMPAIGN_STATUS_REVIEW_REQUIRED:
            meta = self.pause(
                "; ".join(pause_triggers),
                kind=CAMPAIGN_STATUS_REVIEW_REQUIRED,
                now_utc=now_utc,
            )
            cur_status = str(meta["status"])

        counted, status_label, reason = evaluate_day_count(
            unhandled_exceptions=unhandled_exceptions,
            coverage_pct=coverage_pct,
            min_coverage_pct=min_coverage_pct,
            campaign_status=cur_status,
            rebalance_deferred=rebalance_deferred,
            corp_action_hold_flag=corp_action_hold_flag,
            missed_reason=missed_reason,
        )

        existing_days = [r for r in self.list_day_records() if r.get("date") != d_str]
        prior_counted = sum(1 for r in existing_days if r.get("counted"))
        day_number = prior_counted + (1 if counted else 0)

        payload: dict[str, Any] = {
            "version": 1,
            "campaign": self.campaign_name,
            "date": d_str,
            "day_number": day_number,
            "counted": counted,
            "status": status_label,
            "reason": reason,
            "run_id": run_id,
            "coverage_pct": float(coverage_pct),
            "min_coverage_pct": float(min_coverage_pct),
            "unhandled_exceptions": int(unhandled_exceptions),
            "rebalance_done": bool(rebalance_done),
            "rebalance_deferred": bool(rebalance_deferred),
            "corp_action_hold_flag": bool(corp_action_hold_flag),
            "review_required": cur_status == CAMPAIGN_STATUS_REVIEW_REQUIRED,
            "block_entries_tripped": bool(block_entries_tripped),
            "killed": bool(killed),
            "hard_limit_breaches": int(hard_limit_breaches),
            "unreviewed_blocks": int(unreviewed_blocks),
            "equity": equity,
            "open_positions": int(open_positions),
            "rejects": int(rejects),
            "blocks": int(blocks),
            "state_chain_ok": bool(state_chain_ok),
            "next_rebalance_date": next_rebalance_date,
            "written_at_utc": _now_utc_iso(now_utc),
        }
        _atomic_write_json(self.days_dir / f"{d_str}.json", payload)
        return payload

    def status(self, *, next_rebalance_date: str | None = None) -> CampaignStatus:
        """Compute current campaign status from campaign.json and day records."""
        if not self.exists():
            return CampaignStatus(
                name=self.campaign_name,
                status="not_started",
                started=False,
                start_date=None,
                plan_hash=None,
                plan_path=None,
                run_name=None,
                strategy=None,
                machine=None,
                day_number=0,
                counted_days=0,
                missed_days=0,
                paused_days=0,
                rebalances_done=0,
                deferred_days=0,
                flagged_days=0,
                pause_reason=None,
                calendar_edge=False,
                next_rebalance_date=next_rebalance_date,
            )
        meta = self.load()
        days = self.list_day_records()
        counted = sum(1 for d in days if d.get("counted"))
        missed = sum(1 for d in days if d.get("status") == "missed")
        paused = sum(1 for d in days if d.get("status") == "paused")
        rebs = sum(1 for d in days if d.get("rebalance_done"))
        deferred = sum(1 for d in days if d.get("rebalance_deferred"))
        flagged = sum(1 for d in days if d.get("corp_action_hold_flag"))
        last_next_reb = next_rebalance_date
        if last_next_reb is None and days:
            last_next_reb = days[-1].get("next_rebalance_date")
        return CampaignStatus(
            name=self.campaign_name,
            status=str(meta.get("status") or CAMPAIGN_STATUS_ACTIVE),
            started=True,
            start_date=meta.get("start_date"),
            plan_hash=meta.get("plan_hash"),
            plan_path=meta.get("plan_path"),
            run_name=meta.get("run"),
            strategy=meta.get("strategy"),
            machine=meta.get("machine"),
            day_number=counted,
            counted_days=counted,
            missed_days=missed,
            paused_days=paused,
            rebalances_done=rebs,
            deferred_days=deferred,
            flagged_days=flagged,
            pause_reason=meta.get("pause_reason"),
            calendar_edge=bool(meta.get("calendar_edge", False)),
            next_rebalance_date=last_next_reb,
        )


def list_campaigns(root: Path | str) -> list[str]:
    """Return sorted campaign names that have campaign.json under data/campaigns/."""
    base = Path(root) / "data" / "campaigns"
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir() and (p / "campaign.json").is_file())
