"""Trip policy and persistent risk state (blocks/halts) with atomic writes."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.protocols import Clock, SystemClock
from algodesk.api.services import JournalWriter

_IST = ZoneInfo("Asia/Kolkata")


class Scope(StrEnum):
    """Scope of a risk block."""

    GLOBAL = "global"
    STRATEGY = "strategy"
    INSTRUMENT = "instrument"


class TripAction(StrEnum):
    """Action taken when a risk monitor trips (ordered least -> most restrictive)."""

    WARN = "warn"
    BLOCK_ENTRIES = "block_entries"
    KILL = "kill"


_ACTION_RANK: dict[TripAction, int] = {
    TripAction.WARN: 0,
    TripAction.BLOCK_ENTRIES: 1,
    TripAction.KILL: 2,
}


def action_rank(action: TripAction) -> int:
    """Return numeric restrictiveness rank for a TripAction."""
    return _ACTION_RANK[action]


class ResetRule(StrEnum):
    """When a risk block is automatically or manually cleared."""

    NEXT_SESSION = "next_session"
    NEXT_WEEK = "next_week"
    AUTO = "auto"
    MANUAL = "manual"


@dataclass(frozen=True)
class TripPolicy:
    """Policy governing scope, action, and reset rule for a risk monitor."""

    scope: Scope
    action: TripAction
    reset: ResetRule
    clear_seconds: float | None = None


@dataclass
class RiskBlock:
    """An active risk block stored in RiskState."""

    scope: Scope
    rule: str
    reason: str
    values: dict[str, Any] = field(default_factory=dict)
    start_time: str = ""
    session_date: str = ""
    reset_rule: ResetRule = ResetRule.NEXT_SESSION
    action: TripAction = TripAction.BLOCK_ENTRIES
    target: str = ""
    expires_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize block to JSON-compatible dictionary."""
        return {
            "scope": self.scope.value,
            "target": self.target,
            "rule": self.rule,
            "reason": self.reason,
            "values": dict(self.values),
            "start_time": self.start_time,
            "session_date": self.session_date,
            "reset_rule": self.reset_rule.value,
            "action": self.action.value,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RiskBlock:
        """Deserialize block from dictionary, validating required enums."""
        return cls(
            scope=Scope(data["scope"]),
            target=str(data.get("target", "")),
            rule=str(data["rule"]),
            reason=str(data["reason"]),
            values=dict(data.get("values") or {}),
            start_time=str(data["start_time"]),
            session_date=str(data["session_date"]),
            reset_rule=ResetRule(data["reset_rule"]),
            action=TripAction(data.get("action", TripAction.BLOCK_ENTRIES.value)),
            expires_at=data.get("expires_at"),
        )


def _ist_date_str(dt: datetime) -> str:
    """Return YYYY-MM-DD in IST for a timezone-aware datetime."""
    return dt.astimezone(_IST).date().isoformat()


def _should_reset_on_session(block: RiskBlock, new_session_date: str) -> bool:
    """Determine if a block lifts when transitioning to new_session_date (IST)."""
    if not block.session_date or new_session_date <= block.session_date:
        return False
    if block.reset_rule == ResetRule.NEXT_SESSION:
        return True
    if block.reset_rule == ResetRule.NEXT_WEEK:
        old_iso = date.fromisoformat(block.session_date).isocalendar()[:2]
        new_iso = date.fromisoformat(new_session_date).isocalendar()[:2]
        return new_iso > old_iso
    return False


class RiskState:
    """Persistent risk state managing scoped blocks with atomic writes and mtime sync."""

    def __init__(
        self,
        state_file: Path | str | None = None,
        journal: JournalWriter | Any | None = None,
        clock: Clock | None = None,
        in_memory: bool = False,
    ) -> None:
        self.state_file = Path(state_file or "data/state/risk_state.json")
        self.journal = journal
        self.clock = clock or SystemClock()
        self.in_memory = in_memory
        self._last_mtime: int | None = None
        self._blocks: list[RiskBlock] = []
        self._corrupt: bool = False
        self._corrupt_error: str | None = None
        if not self.in_memory:
            self._sync()

    @property
    def is_corrupt(self) -> bool:
        """Whether the persisted state file is corrupt or unreadable."""
        if not self.in_memory:
            self._sync()
        return self._corrupt

    def _corrupt_block(self) -> RiskBlock:
        """Synthetic fail-closed global block when state file is corrupt/unreadable."""
        now_dt = self.clock.now()
        return RiskBlock(
            scope=Scope.GLOBAL,
            target="",
            rule="risk_state.corrupt",
            reason=f"Risk state unreadable: {self._corrupt_error or 'unknown error'}",
            values={"state_file": str(self.state_file)},
            start_time=now_dt.astimezone(UTC).isoformat(),
            session_date=_ist_date_str(now_dt),
            reset_rule=ResetRule.MANUAL,
            action=TripAction.BLOCK_ENTRIES,
        )

    def _sync(self) -> None:
        """Reload state from disk if mtime changed. Missing -> empty; corrupt -> fail-closed."""
        if self.in_memory:
            return
        if not self.state_file.exists():
            self._last_mtime = None
            self._blocks = []
            self._corrupt = False
            self._corrupt_error = None
            return

        try:
            st = os.stat(self.state_file)
            mtime = st.st_mtime_ns
            if mtime != self._last_mtime:
                raw = self.state_file.read_text(encoding="utf-8")
                payload = json.loads(raw)
                if not isinstance(payload, dict) or not isinstance(payload.get("blocks"), list):
                    raise ValueError("Expected JSON object with 'blocks' list")
                self._blocks = [RiskBlock.from_dict(b) for b in payload["blocks"]]
                self._last_mtime = mtime
                self._corrupt = False
                self._corrupt_error = None
        except Exception as exc:
            self._corrupt = True
            self._corrupt_error = str(exc)
            self._blocks = []

    def _write_atomic(self) -> None:
        """Persist current blocks atomically via temp file + fsync + os.replace."""
        if self.in_memory:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "blocks": [b.to_dict() for b in self._blocks]}
        content = json.dumps(payload, indent=2)
        with tempfile.NamedTemporaryFile(
            "w", dir=self.state_file.parent, delete=False, encoding="utf-8"
        ) as tf:
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
            temp_name = tf.name
        os.replace(temp_name, self.state_file)
        try:
            self._last_mtime = os.stat(self.state_file).st_mtime_ns
        except Exception:
            self._last_mtime = None

    def _journal(self, kind: str, payload: dict[str, Any], durable: bool = True) -> None:
        if self.journal is not None and hasattr(self.journal, "append"):
            try:
                self.journal.append(kind, payload, durable=durable)
            except TypeError:
                self.journal.append(kind, payload)

    def active_blocks(self, now: datetime | None = None) -> list[RiskBlock]:
        """Return currently active blocks (pruning expired auto blocks)."""
        if not self.in_memory:
            self._sync()
        if self._corrupt:
            return [self._corrupt_block()]
        self.prune_expired(now)
        return list(self._blocks)

    def prune_expired(self, now: datetime | None = None) -> list[RiskBlock]:
        """Remove auto-reset blocks whose expires_at <= now."""
        if self._corrupt or not self._blocks:
            return []
        now_dt = (now or self.clock.now()).astimezone(UTC)
        kept: list[RiskBlock] = []
        cleared: list[RiskBlock] = []
        for b in self._blocks:
            if b.reset_rule == ResetRule.AUTO and b.expires_at:
                exp = datetime.fromisoformat(b.expires_at).astimezone(UTC)
                if now_dt >= exp:
                    cleared.append(b)
                    continue
            kept.append(b)
        if cleared:
            self._blocks = kept
            self._write_atomic()
            for b in cleared:
                self._journal(
                    "risk.cleared",
                    {
                        "rule": b.rule,
                        "scope": b.scope.value,
                        "target": b.target,
                        "reason": "auto_expired",
                        "ts": now_dt.isoformat(),
                    },
                )
        return cleared

    def advance_session(
        self, session_date_ist: str, now: datetime | None = None
    ) -> list[RiskBlock]:
        """Apply session/week reset rules for a new IST session date."""
        if not self.in_memory:
            self._sync()
        if self._corrupt or not self._blocks:
            return []
        now_dt = (now or self.clock.now()).astimezone(UTC)
        kept: list[RiskBlock] = []
        cleared: list[RiskBlock] = []
        for b in self._blocks:
            if _should_reset_on_session(b, session_date_ist):
                cleared.append(b)
            else:
                kept.append(b)
        if cleared:
            self._blocks = kept
            self._write_atomic()
            for b in cleared:
                self._journal(
                    "risk.cleared",
                    {
                        "rule": b.rule,
                        "scope": b.scope.value,
                        "target": b.target,
                        "reason": f"session_advance:{b.reset_rule.value}",
                        "session_date": session_date_ist,
                        "ts": now_dt.isoformat(),
                    },
                )
        return cleared

    def add_block(
        self,
        *,
        policy: TripPolicy,
        rule: str,
        reason: str,
        values: dict[str, Any] | None = None,
        target: str = "",
        session_date: str | None = None,
        now: datetime | None = None,
    ) -> RiskBlock:
        """Add or update an active risk block, persisting atomically and journaling."""
        if not self.in_memory:
            self._sync()
        now_dt = (now or self.clock.now()).astimezone(UTC)
        sess_date = session_date or _ist_date_str(now_dt)
        expires_at: str | None = None
        if policy.reset == ResetRule.AUTO and policy.clear_seconds is not None:
            expires_at = (now_dt + timedelta(seconds=float(policy.clear_seconds))).isoformat()

        block = RiskBlock(
            scope=policy.scope,
            target=target,
            rule=rule,
            reason=reason,
            values=dict(values or {}),
            start_time=now_dt.isoformat(),
            session_date=sess_date,
            reset_rule=policy.reset,
            action=policy.action,
            expires_at=expires_at,
        )

        # Replace existing block with same (scope, target, rule)
        self._blocks = [
            b
            for b in self._blocks
            if not (b.scope == block.scope and b.target == block.target and b.rule == block.rule)
        ]
        self._blocks.append(block)
        self._corrupt = False
        self._corrupt_error = None
        self._write_atomic()
        self._journal(
            "risk.state",
            {
                "action": block.action.value,
                "scope": block.scope.value,
                "target": block.target,
                "rule": block.rule,
                "reason": block.reason,
                "values": {k: str(v) for k, v in block.values.items()},
                "session_date": block.session_date,
                "reset_rule": block.reset_rule.value,
                "start_time": block.start_time,
                "expires_at": block.expires_at,
            },
        )
        return block

    def clear(self, rule: str | None = None, reason: str = "manual", by: str = "manual") -> int:
        """Manually clear matching blocks (or all blocks if rule is None)."""
        if not self.in_memory:
            self._sync()
        now_dt = self.clock.now().astimezone(UTC)
        if rule is None:
            cleared = list(self._blocks)
            self._blocks = []
            self._corrupt = False
            self._corrupt_error = None
        else:
            cleared = [b for b in self._blocks if b.rule == rule]
            self._blocks = [b for b in self._blocks if b.rule != rule]

        if cleared or not self.state_file.exists():
            self._write_atomic()
        for b in cleared:
            self._journal(
                "risk.cleared",
                {
                    "rule": b.rule,
                    "scope": b.scope.value,
                    "target": b.target,
                    "reason": reason,
                    "by": by,
                    "ts": now_dt.isoformat(),
                },
            )
        return len(cleared)

    def clear_target(
        self,
        rule: str,
        target: str = "",
        reason: str = "auto",
        by: str = "auto",
        now: datetime | None = None,
    ) -> int:
        """Clear blocks matching both rule and target."""
        if not self.in_memory:
            self._sync()
        now_dt = (now or self.clock.now()).astimezone(UTC)
        cleared = [b for b in self._blocks if b.rule == rule and b.target == target]
        if not cleared:
            return 0
        self._blocks = [b for b in self._blocks if not (b.rule == rule and b.target == target)]
        self._write_atomic()
        for b in cleared:
            self._journal(
                "risk.cleared",
                {
                    "rule": b.rule,
                    "scope": b.scope.value,
                    "target": b.target,
                    "reason": reason,
                    "by": by,
                    "ts": now_dt.isoformat(),
                },
            )
        return len(cleared)

    def pause_scope(
        self,
        strategy: str | None = None,
        *,
        who: str = "telegram",
        reason: str = "manual pause",
        now: datetime | None = None,
    ) -> RiskBlock:
        """Apply a manual block_entries pause on global or strategy scope."""
        scope = Scope.STRATEGY if strategy else Scope.GLOBAL
        target = strategy or ""
        return self.add_block(
            policy=TripPolicy(action=TripAction.BLOCK_ENTRIES, scope=scope, reset=ResetRule.MANUAL),
            rule="manual.pause",
            reason=reason,
            target=target,
            now=now,
        )

    def resume_scope(
        self,
        strategy: str | None = None,
        *,
        who: str = "telegram",
        now: datetime | None = None,
    ) -> int:
        """Lift only manual.pause blocks for the given scope; never lifts monitor trips."""
        target = strategy or ""
        return self.clear_target(
            "manual.pause",
            target=target,
            reason="manual resume",
            by=who,
            now=now,
        )

    def effective_action(
        self,
        *,
        strategy: str | None = None,
        instrument: str | None = None,
        now: datetime | None = None,
    ) -> tuple[TripAction | None, RiskBlock | None]:
        """Return the most restrictive matching (TripAction, RiskBlock), or (None, None)."""
        blocks = self.active_blocks(now=now)
        best_action: TripAction | None = None
        best_block: RiskBlock | None = None
        for b in blocks:
            if b.scope == Scope.GLOBAL:
                matches = True
            elif b.scope == Scope.STRATEGY:
                matches = strategy is not None and b.target == strategy
            elif b.scope == Scope.INSTRUMENT:
                matches = instrument is not None and b.target == instrument
            else:
                matches = False
            if not matches:
                continue
            if best_action is None or action_rank(b.action) > action_rank(best_action):
                best_action = b.action
                best_block = b
        return best_action, best_block

    def export_state(self) -> dict[str, Any]:
        """Serialize current risk blocks for campaign state snapshots."""
        if not self.in_memory:
            self._sync()
        return {
            "version": 1,
            "corrupt": self._corrupt,
            "blocks": [b.to_dict() for b in self._blocks],
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Restore risk blocks from snapshot; never less restrictive than existing state."""
        try:
            if not isinstance(state, Mapping) or not isinstance(state.get("blocks"), list):
                raise ValueError("Expected mapping with 'blocks' list")
            if state.get("corrupt"):
                raise ValueError("Saved risk state was marked corrupt")
            restored = [RiskBlock.from_dict(b) for b in state["blocks"]]
        except Exception as exc:
            self._corrupt = True
            self._corrupt_error = str(exc)
            return

        # Merge with any existing blocks, keeping the stricter action per (scope, target, rule)
        by_key: dict[tuple[Scope, str, str], RiskBlock] = {}
        for blk in list(self._blocks) + restored:
            k = (blk.scope, blk.target, blk.rule)
            prev = by_key.get(k)
            if prev is None or action_rank(blk.action) >= action_rank(prev.action):
                by_key[k] = blk
        self._blocks = list(by_key.values())
        if not self.in_memory:
            self._write_atomic()

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        """Return read-only status summary of risk state."""
        blocks = self.active_blocks(now=now)
        eff_action, _ = self.effective_action(now=now)
        return {
            "corrupt": self._corrupt,
            "error": self._corrupt_error,
            "effective_action": eff_action.value if eff_action is not None else None,
            "blocks": [b.to_dict() for b in blocks],
        }
