"""Strategy lifecycle SQLite store and evidence evaluation (M8-1)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from algodesk.api.errors import SafetyViolation


class LifecycleState(StrEnum):
    """Allowed strategy lifecycle states (PRD §5)."""

    DRAFT = "draft"
    BACKTESTED = "backtested"
    PAPER = "paper"
    LIVE_CANDIDATE = "live_candidate"
    RETIRED = "retired"


STATE_RANK: dict[LifecycleState, int] = {
    LifecycleState.DRAFT: 0,
    LifecycleState.BACKTESTED: 1,
    LifecycleState.PAPER: 2,
    LifecycleState.LIVE_CANDIDATE: 3,
    LifecycleState.RETIRED: -1,
}

NEEDS_REPROMOTION_LABEL = "needs re-promotion"


@dataclass(frozen=True)
class LifecycleRecord:
    """Stored lifecycle row in strategy_lifecycle."""

    plugin_name: str
    state: LifecycleState
    plugin_code_hash: str
    since: str
    note: str
    evidence: dict[str, Any]


@dataclass(frozen=True)
class LifecycleHistoryEntry:
    """Append-only row in lifecycle_history."""

    id: int
    plugin_name: str
    from_state: LifecycleState
    to_state: LifecycleState
    plugin_code_hash: str
    ts: str
    note: str
    evidence: dict[str, Any]
    action: str


@dataclass(frozen=True)
class EffectiveLifecycle:
    """Effective lifecycle status after comparing stored hash vs current plugin hash."""

    plugin_name: str
    stored_state: LifecycleState
    effective_state: LifecycleState
    effective_label: str
    needs_repromotion: bool
    stored_hash: str
    current_hash: str | None
    since: str | None
    note: str
    evidence: dict[str, Any]


@dataclass(frozen=True)
class EvidenceCheckResult:
    """Structured result of evaluating promotion evidence for a strategy."""

    present: dict[str, Any]
    missing: list[str]
    warnings: list[str]

    @property
    def ok(self) -> bool:
        return len(self.missing) == 0


class LifecycleStore:
    """Persistent WAL SQLite store for strategy lifecycle at data/state/strategies.db."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        """Create strategy_lifecycle, append-only lifecycle_history, and immutability triggers."""
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_lifecycle (
                        plugin_name TEXT PRIMARY KEY,
                        state TEXT NOT NULL CHECK(
                            state IN ('draft', 'backtested', 'paper', 'live_candidate', 'retired')
                        ),
                        plugin_code_hash TEXT NOT NULL,
                        since TEXT NOT NULL,
                        note TEXT NOT NULL,
                        evidence TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS lifecycle_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        plugin_name TEXT NOT NULL,
                        from_state TEXT NOT NULL CHECK(
                            from_state IN (
                                'draft', 'backtested', 'paper', 'live_candidate', 'retired'
                            )
                        ),
                        to_state TEXT NOT NULL CHECK(
                            to_state IN (
                                'draft', 'backtested', 'paper', 'live_candidate', 'retired'
                            )
                        ),
                        plugin_code_hash TEXT NOT NULL,
                        ts TEXT NOT NULL,
                        note TEXT NOT NULL,
                        evidence TEXT NOT NULL,
                        action TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_lifecycle_history_plugin
                    ON lifecycle_history(plugin_name, id)
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_lifecycle_history_no_update
                    BEFORE UPDATE ON lifecycle_history
                    BEGIN
                        SELECT RAISE(ABORT, 'lifecycle_history is append-only: UPDATE forbidden');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_lifecycle_history_no_delete
                    BEFORE DELETE ON lifecycle_history
                    BEGIN
                        SELECT RAISE(ABORT, 'lifecycle_history is append-only: DELETE forbidden');
                    END
                    """
                )
        except sqlite3.Error as exc:
            raise SafetyViolation(
                what=f"Failed to initialize lifecycle store at {self.db_path}: {exc}",
                where="LifecycleStore._init_db",
                fix="Check permissions and disk space for data/state/strategies.db",
            ) from exc

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> LifecycleRecord:
        return LifecycleRecord(
            plugin_name=str(row["plugin_name"]),
            state=LifecycleState(str(row["state"])),
            plugin_code_hash=str(row["plugin_code_hash"]),
            since=str(row["since"]),
            note=str(row["note"]),
            evidence=json.loads(str(row["evidence"])),
        )

    @staticmethod
    def _row_to_history(row: sqlite3.Row) -> LifecycleHistoryEntry:
        return LifecycleHistoryEntry(
            id=int(row["id"]),
            plugin_name=str(row["plugin_name"]),
            from_state=LifecycleState(str(row["from_state"])),
            to_state=LifecycleState(str(row["to_state"])),
            plugin_code_hash=str(row["plugin_code_hash"]),
            ts=str(row["ts"]),
            note=str(row["note"]),
            evidence=json.loads(str(row["evidence"])),
            action=str(row["action"]),
        )

    def get(self, plugin_name: str) -> LifecycleRecord | None:
        """Return the stored lifecycle record for plugin_name, or None if never promoted."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT plugin_name, state, plugin_code_hash, since, note, evidence "
                "FROM strategy_lifecycle WHERE plugin_name = ?",
                (plugin_name,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_all(self) -> list[LifecycleRecord]:
        """Return all stored strategy lifecycle records ordered by plugin_name."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT plugin_name, state, plugin_code_hash, since, note, evidence "
                "FROM strategy_lifecycle ORDER BY plugin_name"
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def history(self, plugin_name: str | None = None) -> list[LifecycleHistoryEntry]:
        """Return append-only lifecycle history entries ordered chronologically."""
        with self._connect() as conn:
            if plugin_name is None:
                rows = conn.execute(
                    "SELECT id, plugin_name, from_state, to_state, plugin_code_hash, "
                    "ts, note, evidence, action FROM lifecycle_history ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, plugin_name, from_state, to_state, plugin_code_hash, "
                    "ts, note, evidence, action FROM lifecycle_history "
                    "WHERE plugin_name = ? ORDER BY id",
                    (plugin_name,),
                ).fetchall()
        return [self._row_to_history(r) for r in rows]

    def effective_status(
        self, plugin_name: str, current_code_hash: str | None
    ) -> EffectiveLifecycle:
        """Compute effective lifecycle state; stale code hash drops to draft-level."""
        rec = self.get(plugin_name)
        if rec is None:
            return EffectiveLifecycle(
                plugin_name=plugin_name,
                stored_state=LifecycleState.DRAFT,
                effective_state=LifecycleState.DRAFT,
                effective_label=LifecycleState.DRAFT.value,
                needs_repromotion=False,
                stored_hash="",
                current_hash=current_code_hash,
                since=None,
                note="",
                evidence={},
            )

        if rec.state == LifecycleState.RETIRED:
            return EffectiveLifecycle(
                plugin_name=plugin_name,
                stored_state=rec.state,
                effective_state=LifecycleState.RETIRED,
                effective_label=LifecycleState.RETIRED.value,
                needs_repromotion=False,
                stored_hash=rec.plugin_code_hash,
                current_hash=current_code_hash,
                since=rec.since,
                note=rec.note,
                evidence=rec.evidence,
            )

        if rec.state == LifecycleState.DRAFT:
            return EffectiveLifecycle(
                plugin_name=plugin_name,
                stored_state=rec.state,
                effective_state=LifecycleState.DRAFT,
                effective_label=LifecycleState.DRAFT.value,
                needs_repromotion=False,
                stored_hash=rec.plugin_code_hash,
                current_hash=current_code_hash,
                since=rec.since,
                note=rec.note,
                evidence=rec.evidence,
            )

        if current_code_hash is not None and rec.plugin_code_hash != current_code_hash:
            return EffectiveLifecycle(
                plugin_name=plugin_name,
                stored_state=rec.state,
                effective_state=LifecycleState.DRAFT,
                effective_label=NEEDS_REPROMOTION_LABEL,
                needs_repromotion=True,
                stored_hash=rec.plugin_code_hash,
                current_hash=current_code_hash,
                since=rec.since,
                note=rec.note,
                evidence=rec.evidence,
            )

        return EffectiveLifecycle(
            plugin_name=plugin_name,
            stored_state=rec.state,
            effective_state=rec.state,
            effective_label=rec.state.value,
            needs_repromotion=False,
            stored_hash=rec.plugin_code_hash,
            current_hash=current_code_hash,
            since=rec.since,
            note=rec.note,
            evidence=rec.evidence,
        )

    def record_transition(
        self,
        *,
        plugin_name: str,
        to_state: LifecycleState,
        plugin_code_hash: str,
        note: str,
        evidence: Mapping[str, Any],
        action: str = "promote",
        ts: str | None = None,
    ) -> LifecycleRecord:
        """Atomically update strategy_lifecycle and append to lifecycle_history (fail-closed)."""
        clean_name = plugin_name.strip()
        clean_hash = plugin_code_hash.strip()
        clean_note = note.strip()
        if not clean_name:
            raise SafetyViolation(
                what="Strategy plugin name cannot be empty",
                where="LifecycleStore.record_transition",
                fix="Provide a valid strategy plugin name",
            )
        if not clean_hash:
            raise SafetyViolation(
                what=f"Plugin code hash is required for lifecycle transition of '{clean_name}'",
                where="LifecycleStore.record_transition",
                fix="Discover the strategy plugin first so its code_hash is computed",
            )
        if not clean_note:
            raise SafetyViolation(
                what=(
                    f"Non-empty note/reason is required for lifecycle transition of '{clean_name}'"
                ),
                where="LifecycleStore.record_transition",
                fix='Pass --note "<reason>" or --reason "<reason>"',
            )
        if not evidence:
            raise SafetyViolation(
                what=f"Evidence payload is required for lifecycle transition of '{clean_name}'",
                where="LifecycleStore.record_transition",
                fix="Provide valid promotion/demotion evidence",
            )

        evidence_json = json.dumps(dict(evidence), sort_keys=True, default=str)

        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if ts is None:
                    ts_val = str(
                        conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')").fetchone()[0]
                    )
                else:
                    ts_val = ts
                prev_row = conn.execute(
                    "SELECT state FROM strategy_lifecycle WHERE plugin_name = ?",
                    (clean_name,),
                ).fetchone()
                from_state = (
                    LifecycleState(str(prev_row["state"]))
                    if prev_row is not None
                    else LifecycleState.DRAFT
                )
                conn.execute(
                    """
                    INSERT INTO strategy_lifecycle (
                        plugin_name, state, plugin_code_hash, since, note, evidence
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(plugin_name) DO UPDATE SET
                        state = excluded.state,
                        plugin_code_hash = excluded.plugin_code_hash,
                        since = excluded.since,
                        note = excluded.note,
                        evidence = excluded.evidence
                    """,
                    (clean_name, to_state.value, clean_hash, ts_val, clean_note, evidence_json),
                )
                conn.execute(
                    """
                    INSERT INTO lifecycle_history (
                        plugin_name, from_state, to_state, plugin_code_hash,
                        ts, note, evidence, action
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_name,
                        from_state.value,
                        to_state.value,
                        clean_hash,
                        ts_val,
                        clean_note,
                        evidence_json,
                        action,
                    ),
                )
        except SafetyViolation:
            raise
        except sqlite3.Error as exc:
            raise SafetyViolation(
                what=f"Failed to record lifecycle transition for '{clean_name}': {exc}",
                where="LifecycleStore.record_transition",
                fix="Verify data/state/strategies.db is writable and not corrupted",
            ) from exc

        return LifecycleRecord(
            plugin_name=clean_name,
            state=to_state,
            plugin_code_hash=clean_hash,
            since=ts_val,
            note=clean_note,
            evidence=dict(evidence),
        )


def parse_machinery_only(raw_value: str | None) -> set[str]:
    """Parse comma-separated lifecycle.machinery_only parameter into a set of plugin names."""
    if not raw_value:
        return set()
    return {part.strip() for part in str(raw_value).split(",") if part.strip()}


def is_machinery_plugin(plugin_name: str, params: Any, *, root: Path | None = None) -> bool:
    """Return True if plugin_name is listed in registry parameter lifecycle.machinery_only."""
    raw: Any = None
    if params is not None:
        try:
            v = params.get("lifecycle.machinery_only")
            raw = getattr(v, "value", v)
        except Exception:
            raw = None
    if raw is None and root is not None:
        lc_toml = Path(root) / "config" / "params" / "lifecycle.toml"
        if lc_toml.is_file():
            try:
                import tomllib

                data = tomllib.loads(lc_toml.read_text(encoding="utf-8"))
                for item in data.get("param", []):
                    if item.get("name") == "lifecycle.machinery_only":
                        raw = item.get("default")
                        break
            except Exception:
                pass
    if raw is None:
        raw = "sma_cross"
    return plugin_name in parse_machinery_only(raw)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


_STRATEGY_CFG_RE = re.compile(r"StrategyConfig\([^)]*?\bplugin\s*=\s*['\"]([^'\"]+)['\"]")


def _extract_strategies_from_text(text: str) -> list[str]:
    """Extract strategy plugin names from serialized RunConfig text."""
    return [m for m in _STRATEGY_CFG_RE.findall(text) if m]


def _extract_run_strategies(
    run_dir: Path,
    manifest: Mapping[str, Any] | None,
    metrics: Mapping[str, Any] | None,
) -> list[str]:
    """Return ordered unique strategy plugin names from effective config or manifest."""
    found: list[str] = []

    cfg_path = run_dir / "config.effective.txt"
    if cfg_path.is_file():
        try:
            found.extend(_extract_strategies_from_text(cfg_path.read_text(encoding="utf-8")))
        except Exception:
            pass

    if manifest is not None:
        raw_strats = manifest.get("strategies")
        if isinstance(raw_strats, list):
            for item in raw_strats:
                if isinstance(item, str) and item:
                    found.append(item)
                elif isinstance(item, Mapping):
                    name = item.get("plugin") or item.get("name")
                    if name:
                        found.append(str(name))
        sp = manifest.get("strategy_parameters")
        if isinstance(sp, Mapping):
            for val in sp.values():
                if isinstance(val, str):
                    found.extend(_extract_strategies_from_text(val))
        if manifest.get("strategy"):
            found.append(str(manifest["strategy"]))

    if not found and metrics is not None and metrics.get("strategy"):
        found.append(str(metrics["strategy"]))

    return list(dict.fromkeys(found))


def _lookup_index_run_type(index_db_path: Path, run_id: str) -> tuple[bool, str | None]:
    """Return (found_in_index, run_type_lower) from results_index.db."""
    if not index_db_path.is_file():
        return False, None
    with sqlite3.connect(index_db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT run_type FROM results_index WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        return False, None
    return True, str(row["run_type"]).lower()


def _extract_run_strategy_hash(manifest: Mapping[str, Any], plugin_name: str) -> str | None:
    pv = manifest.get("plugin_versions")
    if isinstance(pv, Mapping):
        entry = pv.get(plugin_name)
        if isinstance(entry, Mapping) and entry.get("hash"):
            return str(entry["hash"])
    sfh = manifest.get("strategy_file_hash")
    if isinstance(sfh, str) and sfh and sfh != "strategy_0":
        return sfh
    return None


def _check_backtest_metrics(
    *,
    run_id: str,
    metrics: Mapping[str, Any],
    manifest: Mapping[str, Any] | None,
    min_trades: int,
    accept_fee_fallback: bool,
    ack_low_trades: str | None,
    present: dict[str, Any],
    missing: list[str],
) -> tuple[int, int, int]:
    """Check OOS, trial/study, fee fallback, and closed round trips in metrics.json."""
    oos = metrics.get("out_of_sample")
    if isinstance(oos, Mapping) and len(oos) > 0:
        present["out_of_sample"] = dict(oos)
    else:
        missing.append(f"out_of_sample block missing in {run_id}/metrics.json (set oos_from)")

    trial_num = metrics.get("trial_number")
    if trial_num is None:
        trial_num = metrics.get("trial")
    if trial_num is None and manifest is not None:
        trial_num = manifest.get("trial_number")
        if trial_num is None:
            trial_num = manifest.get("trial")
    if trial_num is not None:
        present["trial_number"] = int(trial_num)
    else:
        missing.append(f"trial_number missing in {run_id} (set [backtest] study)")

    study = metrics.get("study") or (manifest.get("study") if manifest is not None else None)
    if study:
        present["study"] = str(study)

    fb_used = int(metrics.get("fees.fallback_used") or 0)
    present["fees_fallback_used"] = fb_used
    if fb_used > 0:
        if not accept_fee_fallback:
            missing.append(
                f"fees.fallback_used={fb_used} in {run_id}/metrics.json "
                "(pass --accept-fee-fallback)"
            )
        else:
            present["accept_fee_fallback"] = True

    trades = int(metrics.get("trades", 0))
    rt_raw = metrics.get("closed_round_trips")
    round_trips = int(rt_raw) if rt_raw is not None else trades
    present["trades"] = trades
    present["closed_round_trips"] = round_trips
    present["min_trades"] = min_trades
    if round_trips < min_trades:
        if ack_low_trades is None or not ack_low_trades.strip():
            missing.append(
                f"closed_round_trips={round_trips} < report.min_trades={min_trades} "
                '(pass --ack-low-trades "<reason>")'
            )
        else:
            present["ack_low_trades"] = ack_low_trades
    return trades, round_trips, fb_used


def evaluate_backtest_evidence(
    *,
    results_dir: Path,
    index_db_path: Path,
    plugin_name: str,
    current_code_hash: str,
    run_id: str | None,
    min_trades: int,
    accept_fee_fallback: bool = False,
    ack_low_trades: str | None = None,
) -> tuple[EvidenceCheckResult, dict[str, Any]]:
    """Verify Draft -> Backtested evidence for a strategy plugin."""
    present: dict[str, Any] = {}
    missing: list[str] = []
    warnings: list[str] = []

    if not run_id:
        missing.append("--run <RUN_ID> (backtest run in results index)")
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    run_dir = results_dir / run_id
    in_index, idx_run_type = _lookup_index_run_type(index_db_path, run_id)
    if not in_index and not run_dir.is_dir():
        if not index_db_path.is_file():
            missing.append(f"results_index.db not found at {index_db_path}")
        else:
            missing.append(f"run '{run_id}' not found in results index")
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    manifest = _read_json_dict(run_dir / "manifest.json")
    metrics = _read_json_dict(run_dir / "metrics.json")
    readiness = _read_json_dict(run_dir / "readiness.json")

    mode_val = (
        str(manifest.get("mode")).lower()
        if manifest and manifest.get("mode")
        else (str(metrics.get("mode")).lower() if metrics and metrics.get("mode") else None)
    )
    run_type = idx_run_type or mode_val
    if run_type != "backtest":
        missing.append(f"run '{run_id}' is '{run_type or 'unknown'}', expected 'backtest'")
    elif mode_val is not None and mode_val != "backtest":
        missing.append(f"run '{run_id}' mode is '{mode_val}', expected 'backtest'")
    else:
        present["run_id"] = run_id
        present["run_type"] = "backtest"

    strategies = _extract_run_strategies(run_dir, manifest, metrics)
    if not strategies:
        missing.append(
            f"strategy list missing in {run_id}/manifest.json and {run_id}/config.effective.txt"
        )
    elif plugin_name not in strategies:
        missing.append(f"run '{run_id}' strategies {strategies} do not include '{plugin_name}'")
    else:
        present["strategies"] = strategies

    if manifest is None:
        missing.append(f"{run_id}/manifest.json missing or invalid")
    else:
        run_hash = _extract_run_strategy_hash(manifest, plugin_name)
        if not run_hash:
            missing.append(
                f"strategy code hash for '{plugin_name}' missing in {run_id}/manifest.json"
            )
        elif run_hash != current_code_hash:
            missing.append(
                f"backtest code hash ({run_hash[:12]}) does not match current "
                f"'{plugin_name}' hash ({current_code_hash[:12]})"
            )
        else:
            present["plugin_code_hash"] = run_hash

    if readiness is None:
        missing.append(f"{run_id}/readiness.json missing")
    else:
        problems = readiness.get("problems")
        if isinstance(problems, list) and len(problems) == 0:
            present["readiness_passed"] = True
        else:
            n_prob = len(problems) if isinstance(problems, list) else "invalid"
            missing.append(f"readiness check failed in {run_id}/readiness.json ({n_prob} problems)")

    if metrics is None:
        missing.append(f"{run_id}/metrics.json missing or invalid")
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    trades, round_trips, fb_used = _check_backtest_metrics(
        run_id=run_id,
        metrics=metrics,
        manifest=manifest,
        min_trades=min_trades,
        accept_fee_fallback=accept_fee_fallback,
        ack_low_trades=ack_low_trades,
        present=present,
        missing=missing,
    )

    evidence_payload = {
        "run_id": run_id,
        "plugin_code_hash": present.get("plugin_code_hash", current_code_hash),
        "readiness_passed": present.get("readiness_passed", False),
        "has_out_of_sample": "out_of_sample" in present,
        "trial_number": present.get("trial_number"),
        "study": present.get("study"),
        "trades": trades,
        "closed_round_trips": round_trips,
        "fees_fallback_used": fb_used,
        "accept_fee_fallback": bool(accept_fee_fallback),
        "ack_low_trades": ack_low_trades if ack_low_trades else None,
    }
    ev = EvidenceCheckResult(present=present, missing=missing, warnings=warnings)
    return ev, evidence_payload


def format_lifecycle_refusal(plugin_name: str, effective_label: str) -> tuple[str, str, str]:
    """Return (what, where, fix) for a lifecycle pre-start refusal."""
    what = (
        f"Strategy '{plugin_name}' has lifecycle state '{effective_label}' "
        "(requires 'paper' or higher)"
    )
    where = "strategy.lifecycle"
    if effective_label == LifecycleState.BACKTESTED.value:
        fix = (
            f"algodesk strategy promote {plugin_name} --to paper "
            '--plan config/campaigns/<plan>.toml --note "<reason>"'
        )
    else:
        fix = (
            f"algodesk strategy promote {plugin_name} --to backtested "
            '--run <RUN_ID> --note "<reason>"'
        )
    return what, where, fix
