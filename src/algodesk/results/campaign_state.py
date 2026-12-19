"""Campaign daily state snapshots, hash-chain verification, and state-in/out persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from algodesk.api.errors import SafetyViolation
from algodesk.api.protocols import Clock, SystemClock

_DATE_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
_REQUIRED_KEYS = frozenset(
    {
        "version",
        "campaign",
        "date",
        "run_id",
        "previous_snapshot_hash",
        "plan_hash",
        "code_version",
        "session_result_hash",
        "ledger",
        "strategy",
        "control",
        "snapshot_hash",
    }
)


def compute_snapshot_hash(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of a snapshot payload excluding snapshot_hash."""
    body = {k: v for k, v in payload.items() if k != "snapshot_hash"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_snapshot_payload(
    data: Mapping[str, Any],
    *,
    expected_plan_hash: str | None = None,
    source: str = "snapshot",
) -> None:
    """Verify required keys, canonical snapshot_hash, and optional plan_hash."""
    missing = sorted(_REQUIRED_KEYS - set(data.keys()))
    if missing:
        raise SafetyViolation(
            what=f"Campaign state snapshot missing required fields: {', '.join(missing)}",
            where=source,
            fix=("Restore a valid snapshot or inspect with 'algodesk campaign state verify'."),
        )
    expected_hash = compute_snapshot_hash(data)
    actual_hash = str(data.get("snapshot_hash", ""))
    if actual_hash != expected_hash:
        raise SafetyViolation(
            what=(
                f"Campaign state snapshot hash mismatch "
                f"(expected {expected_hash[:12]}, got {actual_hash[:12]})"
            ),
            where=source,
            fix=("Do not start with altered state; inspect with 'algodesk campaign state verify'."),
        )
    if expected_plan_hash is not None:
        snap_plan_hash = data.get("plan_hash")
        if snap_plan_hash is not None and str(snap_plan_hash) != str(expected_plan_hash):
            raise SafetyViolation(
                what=(
                    f"Campaign plan_hash mismatch "
                    f"(snapshot {str(snap_plan_hash)[:12]} != "
                    f"configured {str(expected_plan_hash)[:12]})"
                ),
                where=source,
                fix="Use the campaign plan matching the snapshot or start a new campaign.",
            )


class CampaignStateStore:
    """Manages daily atomic snapshots under data/campaigns/<name>/state/<IST date>.json."""

    def __init__(self, root: Path | str, campaign_name: str) -> None:
        self.root = Path(root)
        self.campaign_name = campaign_name
        self.campaign_dir = self.root / "data" / "campaigns" / campaign_name
        self.state_dir = self.campaign_dir / "state"

    def list_snapshot_files(self) -> list[Path]:
        """Return all state JSON files sorted ascending by filename (date)."""
        if not self.state_dir.is_dir():
            return []
        files = [p for p in self.state_dir.iterdir() if p.is_file() and p.suffix == ".json"]
        return sorted(files, key=lambda p: p.name)

    def latest_snapshot_path(self) -> Path | None:
        """Return path to the latest date snapshot file, or None if none exist."""
        files = [p for p in self.list_snapshot_files() if _DATE_FILE_RE.match(p.name)]
        return files[-1] if files else None

    def verify_chain(
        self, expected_plan_hash: str | None = None
    ) -> tuple[bool, list[str], dict[str, Any] | None]:
        """Verify all snapshots in chronological order; return (ok, errors, latest_data)."""
        files = self.list_snapshot_files()
        if not files:
            return True, [], None

        errors: list[str] = []
        prev_hash: str | None = None
        latest_data: dict[str, Any] | None = None

        for idx, path in enumerate(files):
            if not _DATE_FILE_RE.match(path.name):
                errors.append(f"{path.name}: unexpected file in campaign state directory")
                continue
            try:
                raw = path.read_text(encoding="utf-8")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("Snapshot root must be a JSON object")
                verify_snapshot_payload(
                    data, expected_plan_hash=expected_plan_hash, source=str(path)
                )
            except Exception as exc:
                errors.append(f"{path.name}: {exc}")
                continue

            if idx == 0:
                if data.get("previous_snapshot_hash") is not None:
                    errors.append(
                        f"{path.name}: first snapshot must have previous_snapshot_hash=null"
                    )
            else:
                if prev_hash is not None and data.get("previous_snapshot_hash") != prev_hash:
                    errors.append(
                        f"{path.name}: chain hash break "
                        f"(previous_snapshot_hash={data.get('previous_snapshot_hash')!r} "
                        f"!= {prev_hash!r})"
                    )
            prev_hash = str(data["snapshot_hash"])
            latest_data = data

        return len(errors) == 0, errors, latest_data

    def load_latest(self, expected_plan_hash: str | None = None) -> dict[str, Any] | None:
        """Verify full chain and return latest snapshot, or None on day 1. Fails closed."""
        files = self.list_snapshot_files()
        if not files:
            return None
        ok, errors, latest = self.verify_chain(expected_plan_hash=expected_plan_hash)
        if not ok or latest is None:
            detail = errors[0] if errors else "unknown snapshot verification failure"
            raise SafetyViolation(
                what=f"Campaign '{self.campaign_name}' state verification failed: {detail}",
                where=str(self.state_dir),
                fix=(
                    "Inspect with 'algodesk campaign state verify' "
                    "and repair or reset campaign state."
                ),
            )
        return latest

    def write_snapshot(
        self,
        *,
        ist_date: str,
        run_id: str,
        previous_snapshot_hash: str | None,
        plan_hash: str | None,
        code_version: str,
        session_result_hash: str,
        ledger_state: Mapping[str, Any],
        strategy_state: Mapping[str, Any],
        control_state: Mapping[str, Any],
        clock: Clock | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        """Atomically write <IST date>.json and return (path, full_payload)."""
        now_utc = (clock or SystemClock()).now().astimezone(UTC)
        payload: dict[str, Any] = {
            "version": 1,
            "campaign": self.campaign_name,
            "date": ist_date,
            "run_id": run_id,
            "written_at_utc": now_utc.isoformat(),
            "previous_snapshot_hash": previous_snapshot_hash,
            "plan_hash": plan_hash,
            "code_version": code_version,
            "session_result_hash": session_result_hash,
            "ledger": dict(ledger_state),
            "strategy": dict(strategy_state),
            "control": dict(control_state),
        }
        payload["snapshot_hash"] = compute_snapshot_hash(payload)

        self.state_dir.mkdir(parents=True, exist_ok=True)
        target = self.state_dir / f"{ist_date}.json"
        content = json.dumps(payload, indent=2, sort_keys=True, default=str)
        with tempfile.NamedTemporaryFile(
            "w", dir=self.state_dir, delete=False, encoding="utf-8"
        ) as tf:
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
            temp_name = tf.name
        os.replace(temp_name, target)
        return target, payload


HOLD_ACTION_STATUSES = frozenset(
    {
        "confirmed",
        "confirmed (implied)",
        "unverified",
        "conflict",
        "manual_required",
        "manual-required",
    }
)


def check_held_corp_actions(
    data_dir: Path | str,
    ledger: Any,
    ist_date: date,
) -> list[dict[str, Any]]:
    """Read-only check of corporate actions with ex_date == ist_date for held instruments."""
    from algodesk.api.market import parse_id
    from algodesk.data.actions_store import ActionsStore

    if ledger is None:
        return []
    positions = getattr(ledger, "positions", None)
    if not positions:
        return []

    store = ActionsStore(Path(data_dir))
    seen_insts: set[str] = set()
    hits: list[dict[str, Any]] = []

    for pos in positions.values():
        if getattr(pos, "qty", 0) == 0:
            continue
        inst_str = str(pos.instrument)
        if inst_str in seen_insts:
            continue
        seen_insts.add(inst_str)
        try:
            parts = parse_id(inst_str)
        except Exception:
            continue
        records = store.read(parts.exchange, parts.symbol)
        for act in records:
            if act.ex_date == ist_date and str(act.status).lower() in HOLD_ACTION_STATUSES:
                hits.append(
                    {
                        "instrument": inst_str,
                        "exchange": parts.exchange,
                        "symbol": parts.symbol,
                        "action_id": act.id,
                        "type": act.type,
                        "status": act.status,
                        "ex_date": act.ex_date.isoformat(),
                        "reason": act.reason,
                    }
                )
    return hits


def check_held_actions_freshness(
    data_dir: Path | str,
    ledger: Any,
    now_utc: datetime,
    ttl_hours: int,
) -> list[dict[str, Any]]:
    """Return held instruments whose corporate actions are missing or older than ttl_hours."""
    from algodesk.api.market import parse_id
    from algodesk.data.actions_store import ActionsStore

    if ledger is None:
        return []
    positions = getattr(ledger, "positions", None)
    if not positions:
        return []

    base_dir = Path(data_dir)
    store = ActionsStore(base_dir)
    seen_insts: set[str] = set()
    stale: list[dict[str, Any]] = []

    for pos in positions.values():
        if getattr(pos, "qty", 0) == 0:
            continue
        inst_str = str(pos.instrument)
        if inst_str in seen_insts:
            continue
        seen_insts.add(inst_str)
        try:
            parts = parse_id(inst_str)
        except Exception:
            continue

        records = store.read(parts.exchange, parts.symbol)
        latest_dt: datetime | None = None
        for rec in records:
            if rec.fetched_at:
                try:
                    dt = datetime.fromisoformat(rec.fetched_at)
                    dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
                    if latest_dt is None or dt > latest_dt:
                        latest_dt = dt
                except Exception:
                    pass
        if latest_dt is None:
            pq_path = (
                base_dir
                / "actions"
                / f"exchange={parts.exchange.upper()}"
                / f"symbol={parts.symbol.upper()}"
                / "actions.parquet"
            )
            if pq_path.is_file():
                latest_dt = datetime.fromtimestamp(pq_path.stat().st_mtime, tz=UTC)

        is_stale = latest_dt is None or (now_utc - latest_dt).total_seconds() / 3600.0 >= float(
            ttl_hours
        )
        if is_stale:
            stale.append(
                {
                    "instrument": inst_str,
                    "exchange": parts.exchange,
                    "symbol": parts.symbol,
                    "reason": "actions unknown",
                    "ttl_hours": ttl_hours,
                }
            )
    return stale
