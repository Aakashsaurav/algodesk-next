"""Tests for M8-9: campaign start daily bars preflight parity and --dry-run."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from algodesk.api.market import Bar, InstrumentId, SeriesKey
from algodesk.api.protocols import TradingSession
from algodesk.cli.app import app
from algodesk.data.layout import bar_file_path
from algodesk.data.manifest import DataManifest
from algodesk.data.service import DataService
from algodesk.data.store import BarStore
from algodesk.ops.screens import DataServiceScreenAdapter
from algodesk.results.campaign_registry import (
    check_daily_bars_for_group,
    resolve_last_completed_session,
)
from algodesk.results.lifecycle import LifecycleState, LifecycleStore

_IST = ZoneInfo("Asia/Kolkata")


class _WeekdayCalendar:
    """Minimal trading calendar treating Mon-Fri as open trading days."""

    def is_trading_day(self, d: date, segment: str = "EQ") -> bool:
        return d.weekday() < 5

    def sessions(self, d: date, segment: str = "EQ") -> list[TradingSession]:
        if not self.is_trading_day(d, segment):
            return []
        s = datetime(d.year, d.month, d.day, 9, 15, tzinfo=_IST).astimezone(UTC)
        e = datetime(d.year, d.month, d.day, 15, 30, tzinfo=_IST).astimezone(UTC)
        return [TradingSession(name="regular", start=s, end=e, tradable=True)]

    def next_session(self, ts: datetime, segment: str = "EQ") -> TradingSession:
        cur = ts.astimezone(_IST).date()
        for _ in range(14):
            if self.is_trading_day(cur, segment):
                return self.sessions(cur, segment)[0]
            cur += timedelta(days=1)
        raise RuntimeError(f"No session after {ts}")

    def coverage(self) -> tuple[date, date]:
        return date(2020, 1, 1), date(2030, 12, 31)


def _trading_days_ending(end_d: date, count: int) -> list[date]:
    days: list[date] = []
    cur = end_d
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _make_daily_bars(inst: InstrumentId, days: list[date]) -> list[Bar]:
    bars: list[Bar] = []
    for idx, d in enumerate(days):
        start_ts = datetime(d.year, d.month, d.day, 9, 15, tzinfo=_IST).astimezone(UTC)
        end_ts = datetime(d.year, d.month, d.day, 15, 30, tzinfo=_IST).astimezone(UTC)
        px = 1000.0 + float(idx)
        bars.append(
            Bar(
                instrument=inst,
                timeframe="1d",
                start_ts=start_ts,
                end_ts=end_ts,
                open=px,
                high=px + 5.0,
                low=px - 5.0,
                close=px + 2.0,
                volume=100_000,
                complete=True,
            )
        )
    return bars


def _write_upstox_raw_1d_bars(
    data_dir: Path,
    manifest: DataManifest,
    symbol: str,
    days: list[date],
) -> Path:
    """Commit daily bars via real BarStore exactly as `data accumulate --source upstox` does."""
    inst = InstrumentId(symbol if ":" in symbol else f"NSE:EQ:{symbol}")
    key = SeriesKey(
        instrument=inst,
        kind="bars",
        timeframe="1d",
        adjustment="raw",
        source="upstox",
    )
    store = BarStore(data_dir, manifest, calendar=_WeekdayCalendar())
    bars = _make_daily_bars(inst, days)
    store.commit(key, bars)
    return bar_file_path(data_dir, key, datetime.now(UTC))


def _write_group(root: Path, group: str, symbols: list[str]) -> None:
    g_dir = root / "config" / "groups"
    g_dir.mkdir(parents=True, exist_ok=True)
    lines = "\n".join(f'  "{s}",' for s in symbols)
    (g_dir / f"{group}.toml").write_text(
        f'name = "{group}"\nmembers = [\n{lines}\n]\n',
        encoding="utf-8",
    )


def _write_screen_toml(root: Path, name: str, *, sma_n: int = 5) -> None:
    s_dir = root / "config" / "screens"
    s_dir.mkdir(parents=True, exist_ok=True)
    (s_dir / f"{name}.toml").write_text(
        f'name = "{name}"\n'
        'timeframe = "1d"\n'
        'adjust = "splits"\n'
        'universe = "testgrp"\n\n'
        "[[require]]\n"
        f'left = {{ ind = "sma", n = {sma_n} }}\n'
        'op = ">"\n'
        'right = { ind = "sma", n = 2 }\n',
        encoding="utf-8",
    )


def _write_plan_and_run(
    root: Path,
    *,
    plan_name: str = "camp_m89",
    run_name: str = "run_m89",
    screen_name: str = "scr_m89",
    group: str = "testgrp",
) -> Path:
    c_dir = root / "config" / "campaigns"
    r_dir = root / "config" / "runs"
    c_dir.mkdir(parents=True, exist_ok=True)
    r_dir.mkdir(parents=True, exist_ok=True)
    plan_file = c_dir / f"{plan_name}.toml"
    plan_file.write_text(
        f'name = "{plan_name}"\n'
        'strategy = "screen_rotation"\n'
        f'run = "{run_name}"\n'
        'backtest_run = "bt_ref"\n'
        'risk_profile = "swing"\n'
        'start_after = "2026-12-20"\n'
        "min_sessions = 20\n"
        "min_trades = 30\n\n"
        "[criteria]\n"
        "completed_sessions_pct = 95\n"
        "unhandled_exceptions = 0\n"
        "replay_equal_pct = 100\n"
        "signal_agreement_pct = 90\n"
        "median_entry_slippage_bps_max = 10\n"
        "hard_limit_breaches = 0\n"
        "unreviewed_blocks = 0\n",
        encoding="utf-8",
    )
    (r_dir / f"{run_name}.toml").write_text(
        "allocated_capital = 1000000\n\n"
        "[run]\n"
        f'name = "{run_name}"\n'
        'mode = "paper"\n'
        'stop_time = "15:35"\n\n'
        "[campaign]\n"
        f'name = "{plan_name}"\n\n'
        "[data_source]\n"
        'plugin = "upstox"\n\n'
        "[execution_venue]\n"
        'plugin = "sim"\n\n'
        "[fees]\n"
        'schedule = "zerodha_nse"\n'
        'fallback = "earliest"\n\n'
        "[[calendars]]\n"
        'plugin = "exchange"\n'
        'exchange = "nse"\n\n'
        "[secrets]\n"
        'plugin = "keychain"\n\n'
        "[universe]\n"
        f'screen = "{screen_name}"\n'
        "include_holdings = true\n"
        "top_n = 2\n\n"
        "[[strategies]]\n"
        'plugin = "screen_rotation"\n'
        'risk_profile = "swing"\n'
        f'params = {{ screen = "{screen_name}", group = "{group}", '
        "top_n = 2, weight_pct = 20.0, rebalance_every = 5, "
        'timeframe = "1d", product = "CNC" }\n',
        encoding="utf-8",
    )
    return plan_file


def _build_real_ds(data_dir: Path, manifest: DataManifest) -> DataService:
    cal = _WeekdayCalendar()
    store = BarStore(data_dir, manifest, calendar=cal)
    return DataService({}, "upstox", store, None, calendar=cal)


def _promote_screen_rotation_to_paper(root: Path) -> None:
    """Record a current 'paper' lifecycle entry matching the installed screen_rotation hash."""
    from algodesk.api.kinds import PluginKind
    from algodesk.ops.runtime import open_runtime

    with open_runtime(root=root, ensure=False) as rt:
        code_hash = None
        for p in rt.plugins.list(PluginKind.STRATEGY):
            if p.name == "screen_rotation":
                code_hash = p.code_hash
                break
    lc = LifecycleStore(root / "data" / "state" / "strategies.db")
    lc.record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.PAPER,
        plugin_code_hash=code_hash or "test",
        note="M8-9 test promotion",
        evidence={"plan": "m89.toml"},
    )
    # Checkpoint and close WAL sidecars so snapshots before read-only CLI calls are deterministic.
    with lc._connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


def _snapshot_tree(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if (p.is_file() or p.is_dir()) and not p.name.endswith((".db-shm", ".db-wal"))
    }


def test_preflight_passes_real_upstox_raw_1d_store(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    as_of = resolve_last_completed_session(_WeekdayCalendar(), today_ist=date(2026, 12, 21))
    days = _trading_days_ending(as_of, 25)
    symbols = ["NSE:EQ:RELIANCE", "NSE:EQ:TCS"]
    _write_group(tmp_path, "testgrp", symbols)
    for sym in symbols:
        p = _write_upstox_raw_1d_bars(data_dir, manifest, sym, days)
        assert "source=upstox" in str(p)
        assert "adj=raw" in str(p)
        assert p.name == "daily.parquet"

    ds = _build_real_ds(data_dir, manifest)
    res = check_daily_bars_for_group(
        tmp_path,
        "testgrp",
        source="upstox",
        timeframe="1d",
        adjust="splits",
        min_bars=20,
        as_of=as_of,
        data_service=ds,
        data_reader=DataServiceScreenAdapter(ds, default_source="upstox"),
        calendar=_WeekdayCalendar(),
    )
    assert res.ok is True, res.summary
    assert res.passed_symbols == 2
    assert res.adjustment == "raw"
    assert "2/2 OK" in res.summary


def test_preflight_fails_names_missing_symbol(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    as_of = date(2026, 12, 18)
    days = _trading_days_ending(as_of, 25)
    _write_group(tmp_path, "testgrp", ["NSE:EQ:RELIANCE", "NSE:EQ:INFY"])
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:RELIANCE", days)

    ds = _build_real_ds(data_dir, manifest)
    res = check_daily_bars_for_group(
        tmp_path,
        "testgrp",
        source="upstox",
        timeframe="1d",
        adjust="splits",
        min_bars=20,
        as_of=as_of,
        data_service=ds,
        data_reader=DataServiceScreenAdapter(ds, default_source="upstox"),
        calendar=_WeekdayCalendar(),
    )
    assert res.ok is False
    assert len(res.failures) == 1
    assert "NSE:EQ:INFY" in res.summary
    assert "source=upstox, adj=raw, tf=1d" in res.summary
    assert "bars=0/20" in res.summary
    assert "last=none" in res.summary
    assert (
        res.accumulate_cmd
        == "algodesk data accumulate --group testgrp --source upstox --timeframe 1d"
    )


def test_preflight_fails_stale_last_bar(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    as_of = date(2026, 12, 18)
    stale_end = date(2026, 12, 16)
    days = _trading_days_ending(stale_end, 25)
    _write_group(tmp_path, "testgrp", ["NSE:EQ:HDFCBANK"])
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:HDFCBANK", days)

    ds = _build_real_ds(data_dir, manifest)
    res = check_daily_bars_for_group(
        tmp_path,
        "testgrp",
        source="upstox",
        timeframe="1d",
        adjust="splits",
        min_bars=20,
        as_of=as_of,
        data_service=ds,
        data_reader=DataServiceScreenAdapter(ds, default_source="upstox"),
        calendar=_WeekdayCalendar(),
    )
    assert res.ok is False
    assert "NSE:EQ:HDFCBANK" in res.summary
    assert "last=2026-12-16" in res.summary
    assert "expected 2026-12-18" in res.summary


def test_preflight_fails_too_few_bars(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    as_of = date(2026, 12, 18)
    days = _trading_days_ending(as_of, 10)
    _write_group(tmp_path, "testgrp", ["NSE:EQ:SBIN"])
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:SBIN", days)

    ds = _build_real_ds(data_dir, manifest)
    res = check_daily_bars_for_group(
        tmp_path,
        "testgrp",
        source="upstox",
        timeframe="1d",
        adjust="splits",
        min_bars=20,
        as_of=as_of,
        data_service=ds,
        data_reader=DataServiceScreenAdapter(ds, default_source="upstox"),
        calendar=_WeekdayCalendar(),
    )
    assert res.ok is False
    assert "NSE:EQ:SBIN" in res.summary
    assert "bars=10/20" in res.summary
    assert "last=2026-12-18" in res.summary
    assert "too few bars" in res.summary


def test_preflight_caps_failure_examples_at_five(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    syms = [f"NSE:EQ:SYM{i}" for i in range(7)]
    _write_group(tmp_path, "testgrp", syms)
    ds = _build_real_ds(data_dir, manifest)
    res = check_daily_bars_for_group(
        tmp_path,
        "testgrp",
        source="upstox",
        timeframe="1d",
        adjust="splits",
        min_bars=5,
        as_of=date(2026, 12, 18),
        data_service=ds,
        data_reader=DataServiceScreenAdapter(ds, default_source="upstox"),
        calendar=_WeekdayCalendar(),
    )
    assert res.ok is False
    assert len(res.failures) == 7
    assert "... and 2 more" in res.summary
    assert "NSE:EQ:SYM0" in res.summary
    assert "NSE:EQ:SYM4" in res.summary
    assert "NSE:EQ:SYM5" not in res.summary


def test_preflight_missing_group_fails_actionably(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    state_dir.mkdir(parents=True)
    manifest = DataManifest(state_dir / "data_manifest.db")
    _write_group(tmp_path, "existing_grp", ["NSE:EQ:RELIANCE"])
    ds = _build_real_ds(data_dir, manifest)
    res = check_daily_bars_for_group(
        tmp_path,
        "missing_grp",
        source="upstox",
        timeframe="1d",
        adjust="splits",
        min_bars=5,
        as_of=date(2026, 12, 18),
        data_service=ds,
        data_reader=DataServiceScreenAdapter(ds, default_source="upstox"),
        calendar=_WeekdayCalendar(),
    )
    assert res.ok is False
    assert "missing_grp" in res.summary
    assert "existing_grp" in res.summary
    assert (
        res.accumulate_cmd
        == "algodesk data accumulate --group missing_grp --source upstox --timeframe 1d"
    )


def test_resolve_last_completed_session_settle_cutoff() -> None:
    cal = _WeekdayCalendar()
    # Monday 10:00 IST -> previous Friday
    before_settle = datetime.combine(date(2026, 12, 21), time(10, 0), tzinfo=_IST).astimezone(UTC)
    assert resolve_last_completed_session(cal, now_utc=before_settle) == date(2026, 12, 18)
    # Monday 16:00 IST -> same Monday
    after_settle = datetime.combine(date(2026, 12, 21), time(16, 0), tzinfo=_IST).astimezone(UTC)
    assert resolve_last_completed_session(cal, now_utc=after_settle) == date(2026, 12, 21)
    # Sunday 18:00 IST -> previous Friday
    sunday = datetime.combine(date(2026, 12, 20), time(18, 0), tzinfo=_IST).astimezone(UTC)
    assert resolve_last_completed_session(cal, now_utc=sunday) == date(2026, 12, 18)


def test_cli_campaign_start_dry_run_passes_writes_nothing(tmp_project: Path) -> None:
    _write_group(tmp_project, "testgrp", ["NSE:EQ:RELIANCE", "NSE:EQ:TCS"])
    _write_screen_toml(tmp_project, "scr_m89", sma_n=5)
    plan_file = _write_plan_and_run(tmp_project)
    _promote_screen_rotation_to_paper(tmp_project)

    data_dir = tmp_project / "data"
    manifest = DataManifest(data_dir / "state" / "data_manifest.db")
    as_of = resolve_last_completed_session(_WeekdayCalendar())
    days = _trading_days_ending(as_of, 30)
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:RELIANCE", days)
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:TCS", days)
    manifest.close()

    before = _snapshot_tree(tmp_project / "data")
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "start", str(plan_file), "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "OK: plan" in result.output
    assert "OK: lifecycle" in result.output
    assert "OK: daily_bars" in result.output
    assert "nothing written" in result.output
    assert _snapshot_tree(tmp_project / "data") == before
    assert not (tmp_project / "data" / "campaigns").exists()


def test_cli_campaign_start_dry_run_without_state_dir_writes_nothing(tmp_project: Path) -> None:
    _write_group(tmp_project, "testgrp", ["NSE:EQ:RELIANCE"])
    _write_screen_toml(tmp_project, "scr_m89", sma_n=5)
    plan_file = _write_plan_and_run(tmp_project)
    assert not (tmp_project / "data" / "state").exists()

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "start", str(plan_file), "--dry-run"],
    )
    assert result.exit_code == 1
    assert "OK: plan" in result.output
    assert "FAIL: lifecycle" in result.output
    assert "FAIL: daily_bars" in result.output
    assert "FIX: algodesk data accumulate --group testgrp --source upstox --timeframe 1d" in (
        result.output
    )
    assert not (tmp_project / "data" / "state").exists()
    assert not (tmp_project / "data" / "campaigns").exists()


def test_cli_campaign_start_dry_run_fails_json_and_writes_nothing(tmp_project: Path) -> None:
    _write_group(tmp_project, "testgrp", ["NSE:EQ:RELIANCE"])
    _write_screen_toml(tmp_project, "scr_m89", sma_n=5)
    plan_file = _write_plan_and_run(tmp_project)

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--root", str(tmp_project), "--json", "campaign", "start", str(plan_file), "--dry-run"],
    )
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["dry_run"] is True
    assert payload["accumulate_cmd"] == (
        "algodesk data accumulate --group testgrp --source upstox --timeframe 1d"
    )
    assert any(c["name"] == "daily_bars" and c["ok"] is False for c in payload["checks"])
    assert not (tmp_project / "data" / "campaigns").exists()


def test_cli_campaign_start_real_succeeds_with_upstox_raw_store(tmp_project: Path) -> None:
    _write_group(tmp_project, "testgrp", ["NSE:EQ:RELIANCE", "NSE:EQ:TCS"])
    _write_screen_toml(tmp_project, "scr_m89", sma_n=5)
    plan_file = _write_plan_and_run(tmp_project)
    _promote_screen_rotation_to_paper(tmp_project)

    data_dir = tmp_project / "data"
    manifest = DataManifest(data_dir / "state" / "data_manifest.db")
    as_of = resolve_last_completed_session(_WeekdayCalendar())
    days = _trading_days_ending(as_of, 30)
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:RELIANCE", days)
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:TCS", days)

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "start", str(plan_file)],
    )
    assert result.exit_code == 0, result.output
    assert "Campaign started: camp_m89" in result.output
    meta_path = tmp_project / "data" / "campaigns" / "camp_m89" / "campaign.json"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["name"] == "camp_m89"


def test_cli_campaign_start_real_fails_prints_exact_error_and_fix(tmp_project: Path) -> None:
    _write_group(tmp_project, "testgrp", ["NSE:EQ:RELIANCE", "NSE:EQ:INFY"])
    _write_screen_toml(tmp_project, "scr_m89", sma_n=5)
    plan_file = _write_plan_and_run(tmp_project)
    _promote_screen_rotation_to_paper(tmp_project)

    data_dir = tmp_project / "data"
    manifest = DataManifest(data_dir / "state" / "data_manifest.db")
    as_of = resolve_last_completed_session(_WeekdayCalendar())
    days = _trading_days_ending(as_of, 30)
    _write_upstox_raw_1d_bars(data_dir, manifest, "NSE:EQ:RELIANCE", days)

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--root", str(tmp_project), "campaign", "start", str(plan_file)],
    )
    assert result.exit_code == 1
    assert "NSE:EQ:INFY" in result.output
    assert "source=upstox, adj=raw, tf=1d" in result.output
    assert "algodesk data accumulate --group testgrp --source upstox --timeframe 1d" in (
        result.output
    )
    assert not (tmp_project / "data" / "campaigns" / "camp_m89" / "campaign.json").exists()
