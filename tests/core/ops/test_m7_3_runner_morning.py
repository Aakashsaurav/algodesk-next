"""Tests for M7-3 runner morning (calendar check, readiness wait, crash-loop guard)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from algodesk.api.errors import SafetyViolation
from algodesk.cli.app import app
from algodesk.ops.runner_morning import (
    check_run_readiness,
    read_restart_count,
    restarts_file_path,
    run_morning,
    write_restart_count,
)
from algodesk.ops.runtime import open_runtime

IST = ZoneInfo("Asia/Kolkata")
cli = CliRunner()


class _FakeSecrets:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self._data = dict(data or {})

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def names(self) -> list[str]:
        return sorted(self._data.keys())


class _FakeClock:
    def __init__(self, start_ist: datetime) -> None:
        self.now_utc = start_ist.astimezone(UTC)

    def now(self) -> datetime:
        return self.now_utc

    def sleep(self, seconds: float) -> None:
        self.now_utc += timedelta(seconds=seconds)


def _sample_sessions(d: date) -> list[dict[str, str]]:
    s_start = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST).astimezone(UTC)
    s_end = datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).astimezone(UTC)
    return [
        {
            "exchange": "NSE",
            "segment": "eq",
            "name": "regular",
            "start_ist": "09:15",
            "end_ist": "15:30",
            "start_utc": s_start.isoformat(),
            "end_utc": s_end.isoformat(),
        }
    ]


def test_morning_holiday_exits_zero_without_session_or_alerts(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 25, 8, 30, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []
    out: list[str] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=lambda _d: [],
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=out.append,
        )

    assert res.status == "market_closed"
    assert res.exit_code == 0
    assert ran == []
    assert alerts == []
    assert any("market closed today" in line for line in out)


def test_morning_ready_at_start_runs_session_and_increments_restarts(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 8, 45, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=lambda _s: None,
        )
        cnt, corrupt = read_restart_count(restarts_file_path(rt.paths.data), date(2026, 12, 14))

    assert res.status == "started"
    assert res.run_name == "demo_shadow"
    assert res.exit_code == 0
    assert ran == ["demo_shadow"]
    assert alerts == []
    assert cnt == 1
    assert not corrupt


def test_morning_waits_until_1100_sends_wait_alert_and_reminders_then_starts(
    tmp_project: Path,
) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 8, 55, tzinfo=IST))
    ready_at = datetime(2026, 12, 14, 11, 0, tzinfo=IST).astimezone(UTC)
    alerts: list[tuple[datetime, str, str]] = []
    ran: list[str] = []

    def _ready() -> tuple[bool, str]:
        if clock.now() >= ready_at:
            return True, "ready"
        return False, "upstox token missing"

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=_ready,
            notify_fn=lambda t, x, _s: alerts.append((clock.now().astimezone(IST), t, x)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "started"
    assert ran == ["demo_shadow"]
    assert clock.now().astimezone(IST).hour == 11
    assert clock.now().astimezone(IST).minute == 0
    # 1 initial alert at 09:10, then reminders at 09:25, 09:40, 09:55, 10:10, 10:25, 10:40, 10:55
    assert len(alerts) == 8
    assert alerts[0][0].strftime("%H:%M") == "09:10"
    assert "waiting" in alerts[0][1].lower()
    assert alerts[1][0].strftime("%H:%M") == "09:25"
    assert alerts[-1][0].strftime("%H:%M") == "10:55"


def test_morning_never_ready_aborts_after_latest_start_with_final_alert(
    tmp_project: Path,
) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 14, 45, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=lambda: (False, "upstox token missing"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "latest_start_missed"
    assert res.exit_code == 0
    assert ran == []
    assert any("missed" in t.lower() for t, _x, _s in alerts)
    assert clock.now().astimezone(IST) >= datetime(2026, 12, 14, 15, 0, tzinfo=IST)


def test_morning_critical_doctor_stops_with_error(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 8, 45, tzinfo=IST))
    ran: list[str] = []

    def _fail_prepare() -> None:
        raise SafetyViolation(
            what="Pre-start doctor check failed (1 critical): kill-switch ACTIVE",
            where="runner.morning",
            fix="Clear kill-switch first",
        )

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        with pytest.raises(SafetyViolation, match="Pre-start doctor check failed"):
            run_morning(
                rt,
                now_fn=clock.now,
                sleep_fn=clock.sleep,
                calendar_fn=_sample_sessions,
                readiness_fn=lambda: (True, "ready"),
                prepare_fn=_fail_prepare,
                run_fn=lambda r: (ran.append(r), 0)[1],
            )
    assert ran == []


def test_morning_restart_counter_reaches_limit_and_blocks_next_start(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 9, 20, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        for _ in range(3):
            res = run_morning(
                rt,
                now_fn=clock.now,
                sleep_fn=clock.sleep,
                calendar_fn=_sample_sessions,
                readiness_fn=lambda: (True, "ready"),
                notify_fn=lambda t, x, s: alerts.append((t, x, s)),
                prepare_fn=lambda: None,
                run_fn=lambda r: (ran.append(r), 0)[1],
                echo_fn=lambda _s: None,
            )
            assert res.status == "started"

        res4 = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=lambda _s: None,
        )

    assert len(ran) == 3
    assert res4.status == "restart_limit"
    assert res4.exit_code == 0
    assert len(alerts) == 1
    assert "crash-loop" in alerts[0][0].lower()


def test_morning_restart_counter_resets_on_new_ist_date(tmp_project: Path) -> None:
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        p = restarts_file_path(rt.paths.data)
        write_restart_count(p, date(2026, 12, 14), 3)
        cnt_next, corrupt = read_restart_count(p, date(2026, 12, 15))
    assert cnt_next == 0
    assert not corrupt


def test_morning_corrupt_restart_counter_treated_as_limit_reached(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 9, 20, tzinfo=IST))
    alerts: list[tuple[str, str, str]] = []
    ran: list[str] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        p = restarts_file_path(rt.paths.data)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{corrupt json", encoding="utf-8")

        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, x, s: alerts.append((t, x, s)),
            prepare_fn=lambda: None,
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=lambda _s: None,
        )

    assert res.status == "restart_limit"
    assert res.exit_code == 0
    assert ran == []
    assert len(alerts) == 1


def test_morning_dry_run_prints_plan_and_starts_nothing(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 8, 30, tzinfo=IST))
    lines: list[str] = []
    ran: list[str] = []

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            dry_run=True,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=lambda: (False, "upstox token missing"),
            run_fn=lambda r: (ran.append(r), 0)[1],
            echo_fn=lines.append,
        )

    assert res.status == "dry_run"
    assert ran == []
    joined = "\n".join(lines)
    assert "demo_shadow" in joined
    assert "09:10 IST" in joined
    assert "15:00 IST" in joined
    assert "0/3" in joined


def test_morning_notify_failure_never_blocks_abort_or_start(tmp_project: Path) -> None:
    clock = _FakeClock(datetime(2026, 12, 14, 15, 5, tzinfo=IST))

    def _boom(_t: str, _x: str, _s: str) -> None:
        raise RuntimeError("telegram down")

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        res = run_morning(
            rt,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            calendar_fn=_sample_sessions,
            readiness_fn=lambda: (False, "missing"),
            notify_fn=_boom,
            prepare_fn=lambda: None,
            echo_fn=lambda _s: None,
        )

    assert res.status == "latest_start_missed"
    assert res.exit_code == 0


def test_readiness_checks_upstox_analytics_and_expiry_offline(tmp_project: Path) -> None:
    now_utc = datetime(2026, 12, 14, 9, 0, tzinfo=IST).astimezone(UTC)
    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        run_cfg = rt.effective.run

        ok_missing, reason_missing = check_run_readiness(rt, run_cfg, _FakeSecrets({}), now_utc)
        assert not ok_missing
        assert "missing" in reason_missing

        ok_valid, _ = check_run_readiness(
            rt,
            run_cfg,
            _FakeSecrets(
                {
                    "upstox_analytics_token": "tok-1",  # fake-secret
                    "upstox_analytics_token_expires": "2027-06-01",
                }
            ),
            now_utc,
        )
        assert ok_valid

        ok_exp, reason_exp = check_run_readiness(
            rt,
            run_cfg,
            _FakeSecrets(
                {
                    "upstox_analytics_token": "tok-1",  # fake-secret
                    "upstox_analytics_token_expires": "2026-12-01",
                }
            ),
            now_utc,
        )
        assert not ok_exp
        assert "expired" in reason_exp


def test_readiness_live_mode_requires_zerodha_token(tmp_project: Path) -> None:
    now_utc = datetime(2026, 12, 14, 9, 0, tzinfo=IST).astimezone(UTC)

    class _FakeRunMeta:
        mode = "live"

    class _FakeDS:
        plugin = "upstox"

    class _FakeRunCfg:
        run = _FakeRunMeta()
        data_source = _FakeDS()

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        ok_no_z, msg = check_run_readiness(
            rt,
            _FakeRunCfg(),
            _FakeSecrets({"upstox_analytics_token": "tok-1"}),  # fake-secret
            now_utc,
        )
        assert not ok_no_z
        assert "zerodha" in msg

        ok_both, _ = check_run_readiness(
            rt,
            _FakeRunCfg(),
            _FakeSecrets(
                {
                    "upstox_analytics_token": "tok-1",  # fake-secret
                    "zerodha_access_token": "ztok-1",  # fake-secret
                    "zerodha_access_token_expires": "2026-12-14T23:59:59+05:30",
                }
            ),
            now_utc,
        )
        assert ok_both


def test_morning_cli_dry_run_smoke(tmp_project: Path) -> None:
    res = cli.invoke(
        app,
        ["--root", str(tmp_project), "--profile", "runner", "runner", "morning", "--dry-run"],
    )
    assert res.exit_code == 0, res.output


def test_collect_sessions_for_date_real_calendar_weekday_and_weekend(tmp_project: Path) -> None:
    from algodesk.ops.runner_morning import collect_sessions_for_date

    with open_runtime(tmp_project, profile="runner", run="demo_shadow") as rt:
        # 2026-12-14 is Monday; 2026-12-13 is Sunday
        mon = collect_sessions_for_date(rt, rt.effective.run, date(2026, 12, 14))
        sun = collect_sessions_for_date(rt, rt.effective.run, date(2026, 12, 13))

    assert any(s["exchange"] == "NSE" for s in mon)
    assert any(s["exchange"] == "MCX" for s in mon)
    assert sun == []


@pytest.mark.parametrize("bad_hhmm", ["9", "25:00", "09:99", "ab:cd"])
def test_parse_ist_hhmm_invalid_raises_config_error(bad_hhmm: str) -> None:
    from algodesk.api.errors import ConfigError
    from algodesk.ops.runner_morning import _parse_ist_hhmm

    with pytest.raises(ConfigError):
        _parse_ist_hhmm(bad_hhmm, date(2026, 12, 14))


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        '{"date": "2026-12-14", "count": -1}',
        '{"date": "2026-12-14", "count": true}',
        '{"date": 123, "count": 1}',
    ],
)
def test_read_restart_count_invalid_schemas_read_as_corrupt(tmp_path: Path, payload: str) -> None:
    p = tmp_path / "runner_restarts.json"
    p.write_text(payload, encoding="utf-8")
    cnt, corrupt = read_restart_count(p, date(2026, 12, 14))
    assert cnt == 0
    assert corrupt


def test_morning_cli_missing_run_exits_one_with_three_line_error(tmp_project: Path) -> None:
    res = cli.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "--profile",
            "runner",
            "runner",
            "morning",
            "--run",
            "does_not_exist",
        ],
    )
    assert res.exit_code == 1
    assert "ERROR:" in res.output
    assert "WHERE:" in res.output
    assert "FIX:" in res.output
