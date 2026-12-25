"""M8-14 tests: never-silent screen.failed, half-open 1d bar guard fix, and replay parity."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.api.errors import SafetyViolation
from algodesk.api.kinds import Mode
from algodesk.api.market import Bar, InstrumentId, SeriesKey
from algodesk.api.screens import ScreenResult, ScreenRow, SkipReason
from algodesk.data.manifest import DataManifest
from algodesk.data.service import DataService
from algodesk.data.store import BarStore
from algodesk.journal.kinds import REGISTERED_EVENT_KINDS
from algodesk.ops.checks import build_run_checks
from algodesk.ops.runtime import open_runtime
from algodesk.ops.screens import DataServiceScreenAdapter, RuntimeScreenService

IST = ZoneInfo("Asia/Kolkata")


class _FixedClock:
    def __init__(self, dt: datetime) -> None:
        self._dt = dt

    def now(self) -> datetime:
        return self._dt

    def monotonic(self) -> float:
        return 0.0

    def is_live(self) -> bool:
        return False


class _RecordingJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, dict(payload)))


class _FakeCalendar:
    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5


class _StubScreenRunner:
    def __init__(
        self,
        *,
        result: ScreenResult | None = None,
        exc: Exception | None = None,
        data_reader: Any = None,
    ) -> None:
        self._result = result
        self._exc = exc
        self.data_reader = data_reader
        self.calls: list[date] = []

    def run(
        self,
        *,
        screen: Any,
        symbols: list[str],
        as_of: date,
        group: str | None = None,
        adjust: str = "splits",
        screen_file_hash: str | None = None,
    ) -> ScreenResult:
        self.calls.append(as_of)
        if self._exc is not None:
            raise self._exc
        assert self._result is not None
        return self._result


def _half_open_1d_bar(sym: str, trading_day: date, close: float = 100.0) -> Bar:
    """Build a real Upstox-style half-open 1d bar: [D 00:00 IST, (D+1) 00:00 IST)."""
    s_utc = datetime(
        trading_day.year, trading_day.month, trading_day.day, 0, 0, tzinfo=IST
    ).astimezone(UTC)
    next_d = trading_day + timedelta(days=1)
    e_utc = datetime(next_d.year, next_d.month, next_d.day, 0, 0, tzinfo=IST).astimezone(UTC)
    return Bar(
        instrument=InstrumentId(sym),
        timeframe="1d",
        start_ts=s_utc,
        end_ts=e_utc,
        open=close,
        high=close + 1.0,
        low=close - 1.0,
        close=close,
        volume=1000,
        complete=True,
        synthetic=False,
    )


def _write_real_store(
    tmp_path: Path, bars_by_sym: dict[str, list[Bar]]
) -> DataServiceScreenAdapter:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    cal = _FakeCalendar()
    store = BarStore(data_dir, manifest, calendar=cal)
    for sym, bars in bars_by_sym.items():
        key = SeriesKey(
            instrument=InstrumentId(sym),
            kind="bars",
            timeframe="1d",
            adjustment="raw",
            source="upstox",
        )
        store.commit(key, bars)
    ds = DataService({}, "upstox", store, None, manifests={}, calendar=cal)
    return DataServiceScreenAdapter(ds, default_source="upstox")


def _make_screen_result(
    *,
    name: str = "trend_rank_test",
    as_of: date = date(2026, 12, 22),
    passed: list[str] | None = None,
    verdict: str = "PASS",
    fail_reason: str | None = None,
    skipped: list[tuple[str, SkipReason, str]] | None = None,
) -> ScreenResult:
    rows = tuple(
        ScreenRow(
            symbol=s,
            passed=True,
            score=float(100 - i),
            values={},
        )
        for i, s in enumerate(passed or [])
    )
    return ScreenResult(
        name=name,
        as_of=as_of,
        rows=rows,
        skipped=tuple(skipped or ()),
        verdict=verdict,
        fail_reason=fail_reason,
        result_hash="abc123def456",
    )


def _setup_minimal_workspace(tmp_path: Path) -> Path:
    """Create a minimal workspace reusing the repo's config/ and plugins/ copies."""
    import shutil

    repo = Path(__file__).resolve().parents[3]
    for sub in ("config", "plugins"):
        shutil.copytree(repo / sub, tmp_path / sub)
    (tmp_path / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)
    return tmp_path


class TestHalfOpenDailyBarGuardFix:
    def test_half_open_upstox_1d_bar_passes_paper_guard(self, tmp_path: Path) -> None:
        """Regression for 23 Dec 09:16 deferral: [2026-12-22 00:00 IST, 2026-12-23 00:00 IST)."""
        as_of = date(2026, 12, 22)
        syms = [
            "NSE:EQ:ADANIPORTS",
            "NSE:EQ:APOLLOHOSP",
            "NSE:EQ:AXISBANK",
            "NSE:EQ:BAJAJ-AUTO",
            "NSE:EQ:BSE",
        ]
        adapter = _write_real_store(tmp_path, {s: [_half_open_1d_bar(s, as_of)] for s in syms})
        res = _make_screen_result(as_of=as_of, passed=syms)
        journal = _RecordingJournal()
        fails: list[tuple[str, str]] = []
        missing_calls: list[tuple[list[str], date]] = []

        root = _setup_minimal_workspace(tmp_path)
        with open_runtime(root) as rt:
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(result=res, data_reader=adapter),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                journal=journal,
                on_missing_bars_fn=lambda m, d: missing_calls.append((m, d)),
                on_screen_fail_fn=lambda k, r: fails.append((k, r)),
            )
            sel = svc.screen("trend_rank_test", group="nifty50")

        assert sel.as_of == as_of
        assert list(sel.symbols) == syms
        assert missing_calls == []
        assert fails == []
        assert not [k for k, _ in journal.events if k == "screen.failed"]

    def test_stale_previous_day_bar_still_fails_closed(self, tmp_path: Path) -> None:
        """A bar for 2026-12-18 (prior Friday) must fail closed when as_of=2026-12-22."""
        as_of = date(2026, 12, 22)
        stale_day = date(2026, 12, 18)
        sym = "NSE:EQ:ADANIPORTS"
        adapter = _write_real_store(tmp_path, {sym: [_half_open_1d_bar(sym, stale_day)]})
        res = _make_screen_result(as_of=as_of, passed=[sym])
        journal = _RecordingJournal()
        fails: list[tuple[str, str]] = []

        root = _setup_minimal_workspace(tmp_path)
        with open_runtime(root) as rt:
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(result=res, data_reader=adapter),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                journal=journal,
                on_screen_fail_fn=lambda k, r: fails.append((k, r)),
            )
            with pytest.raises(SafetyViolation, match="Missing daily bar"):
                svc.screen("trend_rank_test", group="nifty50")

        assert len(fails) == 1
        sf = [p for k, p in journal.events if k == "screen.failed"]
        assert len(sf) == 1
        assert sf[0]["as_of"] == "2026-12-22"

    def test_no_bars_fails_closed_with_screen_failed(self, tmp_path: Path) -> None:
        as_of = date(2026, 12, 22)
        sym = "NSE:EQ:RELIANCE"
        adapter = _write_real_store(tmp_path, {})
        res = _make_screen_result(as_of=as_of, passed=[sym])
        journal = _RecordingJournal()
        fails: list[tuple[str, str]] = []

        root = _setup_minimal_workspace(tmp_path)
        with open_runtime(root) as rt:
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(result=res, data_reader=adapter),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                journal=journal,
                on_screen_fail_fn=lambda k, r: fails.append((k, r)),
            )
            with pytest.raises(SafetyViolation, match="Missing daily bar"):
                svc.screen("trend_rank_test", group="nifty50")

        assert len(fails) == 1
        assert [k for k, _ in journal.events if k == "screen.failed"] == ["screen.failed"]

    def test_runner_morning_bars_fresh_accepts_half_open_bar(self, tmp_path: Path) -> None:
        from algodesk.ops.runner_morning import _check_group_bars_fresh

        as_of = date(2026, 12, 22)
        sym = "NSE:EQ:ADANIPORTS"
        root = _setup_minimal_workspace(tmp_path)
        (root / "config" / "groups" / "m814_test.toml").write_text(
            f'name = "m814_test"\nmembers = ["{sym}"]\n', encoding="utf-8"
        )
        _write_real_store(tmp_path, {sym: [_half_open_1d_bar(sym, as_of)]})

        with open_runtime(root) as rt:
            fresh, stale = _check_group_bars_fresh(rt, None, "m814_test", as_of, None)
        assert fresh is True
        assert stale == []

    def test_runner_morning_bars_fresh_rejects_stale_bar(self, tmp_path: Path) -> None:
        from algodesk.ops.runner_morning import _check_group_bars_fresh

        as_of = date(2026, 12, 22)
        stale_day = date(2026, 12, 18)
        sym = "NSE:EQ:ADANIPORTS"
        root = _setup_minimal_workspace(tmp_path)
        (root / "config" / "groups" / "m814_test.toml").write_text(
            f'name = "m814_test"\nmembers = ["{sym}"]\n', encoding="utf-8"
        )
        _write_real_store(tmp_path, {sym: [_half_open_1d_bar(sym, stale_day)]})

        with open_runtime(root) as rt:
            fresh, stale = _check_group_bars_fresh(rt, None, "m814_test", as_of, None)
        assert fresh is False
        assert stale == [sym]


class TestScreenFailedNeverSilent:
    def test_screen_failed_kind_is_registered(self) -> None:
        assert "screen.failed" in REGISTERED_EVENT_KINDS

    def test_verdict_fail_journals_first_five_skips_logs_and_alerts_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        skips = [(f"NSE:EQ:S{i}", SkipReason.GAP_IN_WINDOW, f"detail {i}") for i in range(8)]
        res = _make_screen_result(
            verdict="FAIL",
            fail_reason=(
                "Skipped percentage 100.0% exceeds maximum allowed screen.max_skipped_pct (10.0%)"
            ),
            skipped=skips,
        )
        journal = _RecordingJournal()
        alerts: list[tuple[str, str]] = []
        root = _setup_minimal_workspace(tmp_path)
        with (
            open_runtime(root) as rt,
            caplog.at_level(logging.ERROR, logger="algodesk.ops.screens"),
        ):
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(result=res),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                journal=journal,
                on_screen_fail_fn=lambda k, r: alerts.append((k, r)),
            )
            with pytest.raises(SafetyViolation, match="failed"):
                svc.screen("trend_rank_test", group="nifty50")

        assert len(alerts) == 1
        assert alerts[0][0] == "screen_failed"
        sf_events = [p for k, p in journal.events if k == "screen.failed"]
        assert len(sf_events) == 1
        ev = sf_events[0]
        assert ev["screen"] == "trend_rank_test"
        assert ev["as_of"] == "2026-12-22"
        assert len(ev["skips"]) == 5
        assert ev["skips"][0]["symbol"] == "NSE:EQ:S0"
        assert len([r for r in caplog.records if "screen.failed" in r.message]) == 1

    def test_screen_runner_exception_journals_logs_alerts_and_reraises(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        journal = _RecordingJournal()
        alerts: list[tuple[str, str]] = []
        root = _setup_minimal_workspace(tmp_path)
        with (
            open_runtime(root) as rt,
            caplog.at_level(logging.ERROR, logger="algodesk.ops.screens"),
        ):
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(exc=RuntimeError("boom disk read")),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                journal=journal,
                on_screen_fail_fn=lambda k, r: alerts.append((k, r)),
            )
            with pytest.raises(RuntimeError, match="boom disk read"):
                svc.screen("trend_rank_test", group="nifty50")

        assert len(alerts) == 1
        sf_events = [p for k, p in journal.events if k == "screen.failed"]
        assert len(sf_events) == 1
        assert "RuntimeError: boom disk read" in sf_events[0]["reason"]
        assert len([r for r in caplog.records if "screen.failed" in r.message]) == 1

    def test_stale_screen_as_of_journals_screen_failed_and_alerts(self, tmp_path: Path) -> None:
        stale_as_of = date(2026, 12, 1)
        res = _make_screen_result(as_of=stale_as_of, passed=["NSE:EQ:RELIANCE"])
        journal = _RecordingJournal()
        alerts: list[tuple[str, str]] = []
        root = _setup_minimal_workspace(tmp_path)
        with open_runtime(root) as rt:
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(result=res),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                journal=journal,
                last_completed_session_fn=lambda: stale_as_of,
                on_screen_fail_fn=lambda k, r: alerts.append((k, r)),
            )
            with pytest.raises(SafetyViolation, match="days old"):
                svc.screen("trend_rank_test", group="nifty50")

        assert len(alerts) == 1
        assert alerts[0][0] == "screen_stale"
        assert [k for k, _ in journal.events if k == "screen.failed"] == ["screen.failed"]

    def test_backtest_verdict_fail_also_emits_screen_failed(self, tmp_path: Path) -> None:
        res = _make_screen_result(
            verdict="FAIL",
            fail_reason="too many skips",
            skipped=[("NSE:EQ:TCS", SkipReason.NO_DATA, "missing")],
        )
        journal = _RecordingJournal()
        alerts: list[tuple[str, str]] = []
        root = _setup_minimal_workspace(tmp_path)
        with open_runtime(root) as rt:
            svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=_StubScreenRunner(result=res),  # type: ignore[arg-type]
                clock=_FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC)),
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.BACKTEST,
                journal=journal,
                on_screen_fail_fn=lambda k, r: alerts.append((k, r)),
            )
            svc.screen("trend_rank_test", group="nifty50")

        assert len(alerts) == 1
        sf = [p for k, p in journal.events if k == "screen.failed"]
        assert len(sf) == 1
        assert sf[0]["skips"][0]["symbol"] == "NSE:EQ:TCS"


class TestReplayLifecycleAndRecordedUniverse:
    def test_build_run_checks_skips_lifecycle_for_replay(self, tmp_path: Path) -> None:
        root = _setup_minimal_workspace(tmp_path)
        with open_runtime(root) as rt:
            paper_ids = [c.id for c in build_run_checks(rt, "campaign_rotation")]
            replay_ids = [c.id for c in build_run_checks(rt, "campaign_rotation", for_replay=True)]
        assert "strategy.lifecycle" in paper_ids
        assert "strategy.lifecycle" not in replay_ids

    def test_replay_prestart_doctor_not_blocked_by_lifecycle(self, tmp_path: Path) -> None:
        from algodesk.engine.runner import SessionRunner

        root = _setup_minimal_workspace(tmp_path)
        sess_name = "campaign_rotation_paper_20261223_030030_test"
        sess_dir = root / "results" / sess_name
        sess_dir.mkdir(parents=True)
        (sess_dir / "events.jsonl").write_text("", encoding="utf-8")

        with open_runtime(root) as rt:
            runner = SessionRunner(
                rt,
                mode="replay",
                replay_session=sess_name,
                run_name="campaign_rotation",
            )
            # Even with empty strategies.db (unpromoted), replay doctor must not raise on lifecycle.
            try:
                runner.run_prestart_doctor()
            except SafetyViolation as exc:
                assert "lifecycle" not in str(exc).lower()

    def test_replay_resolve_universe_uses_recorded_universe_frozen(self, tmp_path: Path) -> None:
        from algodesk.config.snapshot import build_effective
        from algodesk.engine.runner import SessionRunner

        root = _setup_minimal_workspace(tmp_path)
        sess_name = "campaign_rotation_paper_20261223_030030_frozen"
        sess_dir = root / "results" / sess_name
        sess_dir.mkdir(parents=True)
        recorded = ["NSE:EQ:ETERNAL", "NSE:EQ:HCLTECH", "NSE:EQ:ICICIBANK"]
        ev = {
            "seq": 1,
            "kind": "universe.frozen",
            "payload_json": json.dumps(
                {"screen": "trend_rank_test", "group": None, "hash": "abc", "instruments": recorded}
            ),
        }
        (sess_dir / "events.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")

        eff = build_effective(root, run_name="campaign_rotation")
        assert eff.run is not None
        with open_runtime(root) as rt:
            runner = SessionRunner(
                rt,
                run_config=eff.run,
                mode="replay",
                replay_session=sess_name,
                run_name="campaign_rotation",
            )
            inst_map = runner._resolve_universe()

        assert sorted(str(k) for k in inst_map.keys()) == sorted(recorded)

    def test_paper_and_replay_ctx_screen_equal_at_0916(self, tmp_path: Path) -> None:
        """At 2026-12-23 09:16 IST with no prior completed bar, both resolve as_of=2026-12-22."""
        as_of = date(2026, 12, 22)
        syms = ["NSE:EQ:ADANIPORTS", "NSE:EQ:HCLTECH"]
        adapter = _write_real_store(tmp_path, {s: [_half_open_1d_bar(s, as_of)] for s in syms})
        res = _make_screen_result(as_of=as_of, passed=syms)
        clock = _FixedClock(datetime(2026, 12, 23, 9, 16, 0, tzinfo=IST).astimezone(UTC))
        root = _setup_minimal_workspace(tmp_path)

        with open_runtime(root) as rt:
            paper_runner = _StubScreenRunner(result=res, data_reader=adapter)
            replay_runner = _StubScreenRunner(result=res, data_reader=adapter)
            paper_svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=paper_runner,  # type: ignore[arg-type]
                clock=clock,
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.PAPER,
                last_completed_session_fn=lambda: None,
            )
            replay_svc = RuntimeScreenService(
                runtime=rt,
                screen_runner=replay_runner,  # type: ignore[arg-type]
                clock=clock,
                calendar=_FakeCalendar(),  # type: ignore[arg-type]
                mode=Mode.BACKTEST,
                last_completed_session_fn=lambda: None,
                is_replay=True,
            )
            p_sel = paper_svc.screen("trend_rank_test", group="nifty50")
            r_sel = replay_svc.screen("trend_rank_test", group="nifty50")

        assert p_sel == r_sel
        assert paper_runner.calls == [date(2026, 12, 22)]
        assert replay_runner.calls == [date(2026, 12, 22)]
