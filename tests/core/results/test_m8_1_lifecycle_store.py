"""Tests for M8-1 strategy lifecycle SQLite store and invariants."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from tests.conftest import RealRepoAccessError

from algodesk.api.errors import SafetyViolation
from algodesk.results.lifecycle import (
    NEEDS_REPROMOTION_LABEL,
    STATE_RANK,
    LifecycleState,
    LifecycleStore,
    format_lifecycle_refusal,
    is_machinery_plugin,
    parse_machinery_only,
)


def test_lifecycle_store_wal_and_default_draft(tmp_path: Path) -> None:
    db = tmp_path / "data" / "state" / "strategies.db"
    store = LifecycleStore(db)
    with sqlite3.connect(db) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    assert store.get("screen_rotation") is None
    eff = store.effective_status("screen_rotation", "abc123")
    assert eff.stored_state == LifecycleState.DRAFT
    assert eff.effective_state == LifecycleState.DRAFT
    assert eff.effective_label == "draft"
    assert eff.needs_repromotion is False


def test_lifecycle_store_history_append_only_triggers(tmp_path: Path) -> None:
    db = tmp_path / "strategies.db"
    store = LifecycleStore(db)
    store.record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.BACKTESTED,
        plugin_code_hash="hash_v1",
        note="initial backtest",
        evidence={"run_id": "bt_1"},
        ts="2026-12-16T00:00:00Z",
    )

    with sqlite3.connect(db) as conn:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("UPDATE lifecycle_history SET note = 'tampered' WHERE id = 1")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("DELETE FROM lifecycle_history WHERE id = 1")

    hist = store.history("screen_rotation")
    assert len(hist) == 1
    assert hist[0].from_state == LifecycleState.DRAFT
    assert hist[0].to_state == LifecycleState.BACKTESTED
    assert hist[0].note == "initial backtest"


@pytest.mark.parametrize(
    ("kwargs", "match_text"),
    [
        (
            {
                "plugin_name": "",
                "to_state": LifecycleState.BACKTESTED,
                "plugin_code_hash": "h1",
                "note": "ok",
                "evidence": {"run_id": "r1"},
            },
            "empty",
        ),
        (
            {
                "plugin_name": "p1",
                "to_state": LifecycleState.BACKTESTED,
                "plugin_code_hash": "",
                "note": "ok",
                "evidence": {"run_id": "r1"},
            },
            "code hash",
        ),
        (
            {
                "plugin_name": "p1",
                "to_state": LifecycleState.BACKTESTED,
                "plugin_code_hash": "h1",
                "note": "   ",
                "evidence": {"run_id": "r1"},
            },
            "note/reason",
        ),
        (
            {
                "plugin_name": "p1",
                "to_state": LifecycleState.BACKTESTED,
                "plugin_code_hash": "h1",
                "note": "ok",
                "evidence": {},
            },
            "Evidence payload",
        ),
    ],
)
def test_property_no_state_change_without_evidence(
    tmp_path: Path, kwargs: dict[str, object], match_text: str
) -> None:
    db = tmp_path / "strategies.db"
    store = LifecycleStore(db)
    with pytest.raises(SafetyViolation, match=match_text):
        store.record_transition(**kwargs)  # type: ignore[arg-type]
    assert store.list_all() == []
    assert store.history() == []


@pytest.mark.parametrize("stored_state", list(LifecycleState))
@pytest.mark.parametrize("hash_matches", [True, False])
def test_property_effective_state_never_higher_than_stored(
    tmp_path: Path, stored_state: LifecycleState, hash_matches: bool
) -> None:
    db = tmp_path / f"strat_{stored_state.value}_{hash_matches}.db"
    store = LifecycleStore(db)
    stored_hash = "hash_stored"
    current_hash = stored_hash if hash_matches else "hash_modified"

    if stored_state != LifecycleState.DRAFT:
        store.record_transition(
            plugin_name="strat_a",
            to_state=stored_state,
            plugin_code_hash=stored_hash,
            note="transition",
            evidence={"proof": True},
            ts="2026-12-16T00:00:00Z",
        )

    eff = store.effective_status("strat_a", current_hash)
    if stored_state == LifecycleState.RETIRED:
        assert eff.effective_state == LifecycleState.RETIRED
        assert eff.needs_repromotion is False
    elif stored_state == LifecycleState.DRAFT:
        assert eff.effective_state == LifecycleState.DRAFT
        assert eff.needs_repromotion is False
    else:
        assert STATE_RANK[eff.effective_state] <= STATE_RANK[stored_state]
        if hash_matches:
            assert eff.effective_state == stored_state
            assert eff.needs_repromotion is False
        else:
            assert eff.effective_state == LifecycleState.DRAFT
            assert eff.effective_label == NEEDS_REPROMOTION_LABEL
            assert eff.needs_repromotion is True
            assert STATE_RANK[eff.effective_state] < STATE_RANK[LifecycleState.BACKTESTED]


def test_lifecycle_store_fail_closed_on_corrupt_db(tmp_path: Path) -> None:
    bad_db = tmp_path / "strategies.db"
    bad_db.write_text("not a sqlite database", encoding="utf-8")
    with pytest.raises(SafetyViolation, match="Failed to initialize lifecycle store"):
        LifecycleStore(bad_db)


def test_lifecycle_store_session_guard_blocks_real_repo() -> None:
    real_db = Path(__file__).resolve().parents[3] / "data" / "state" / "strategies.db"
    with pytest.raises(RealRepoAccessError):
        LifecycleStore(real_db)


def test_machinery_only_parsing_and_refusal_format() -> None:
    assert parse_machinery_only("sma_cross, demo_strat ") == {"sma_cross", "demo_strat"}
    assert parse_machinery_only(None) == set()

    class _FakeParams:
        def get(self, key: str) -> str | None:
            return "sma_cross" if key == "lifecycle.machinery_only" else None

    assert is_machinery_plugin("sma_cross", _FakeParams()) is True
    assert is_machinery_plugin("screen_rotation", _FakeParams()) is False

    what, where, fix = format_lifecycle_refusal("screen_rotation", "backtested")
    assert "screen_rotation" in what
    assert where == "strategy.lifecycle"
    assert "algodesk strategy promote screen_rotation --to paper" in fix


def test_lifecycle_journal_kinds_registered() -> None:
    from algodesk.journal.kinds import is_registered_kind

    assert is_registered_kind("lifecycle.change")
    assert is_registered_kind("lifecycle.override")
