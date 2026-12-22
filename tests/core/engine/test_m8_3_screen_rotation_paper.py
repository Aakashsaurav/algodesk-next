"""Tests for M8-3: screen_rotation in paper/shadow, morning data, and campaign flows."""

from __future__ import annotations

import asyncio
import json
import shutil
import tomllib
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from algodesk.api.errors import ConfigError, NotSupported, SafetyViolation
from algodesk.api.kinds import Mode, PluginKind
from algodesk.api.market import (
    Bar,
    DataSlice,
    InstrumentId,
    Level,
    Quote,
    SeriesKey,
)
from algodesk.config.models import RunConfig, UniverseConfig
from algodesk.data.actions_store import ActionRecord, ActionsStore
from algodesk.engine.clock import SimClock
from algodesk.engine.context import BarBuffer, build_strategy_context
from algodesk.engine.indicator_manager import IndicatorManager
from algodesk.engine.runner import SessionRunner
from algodesk.ops.context import build_context
from algodesk.ops.runner_morning import (
    _peek_campaign_state,
    _resolve_campaign_screen_group,
    run_morning,
)
from algodesk.ops.runtime import open_runtime
from algodesk.ops.screens import RuntimeScreenService, build_screen_runner
from algodesk.params.registry import ParamRegistry
from algodesk.portfolio.ledger import PortfolioLedger
from algodesk.results.campaign_state import (
    CampaignStateStore,
    check_held_actions_freshness,
)
from algodesk.results.lifecycle import LifecycleState, LifecycleStore

IST = ZoneInfo("Asia/Kolkata")
_SYM_LIST = ("RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "SBIN", "LT")


def _make_daily_bar(sym: str, d: date, close: float) -> Bar:
    inst = InstrumentId(sym if ":" in sym else f"NSE:EQ:{sym}")
    start_ts = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST).astimezone(UTC)
    end_ts = datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).astimezone(UTC)
    p = Decimal(str(close))
    return Bar(
        instrument=inst,
        timeframe="1d",
        start_ts=start_ts,
        end_ts=end_ts,
        open=p,
        high=p + Decimal("5"),
        low=p - Decimal("5"),
        close=p,
        volume=10000,
        complete=True,
    )


def _make_quote(sym: str, ts_ist: datetime, price: float) -> Quote:
    inst = InstrumentId(sym if ":" in sym else f"NSE:EQ:{sym}")
    ts_utc = ts_ist.astimezone(UTC)
    p = Decimal(str(price))
    return Quote(
        instrument=inst,
        exch_ts=ts_utc,
        recv_ts=ts_utc,
        bids=(Level(price=p - Decimal("0.5"), qty=10000),),
        asks=(Level(price=p + Decimal("0.5"), qty=10000),),
        ltp=p,
        volume=1000,
    )


class _FakeDataService:
    """In-memory fake daily bar cache matching DataService.get signature."""

    def __init__(self, bars_by_sym: dict[str, list[Bar]], calendar: Any = None) -> None:
        self._bars = bars_by_sym
        self._calendar = calendar
        self._default_source = "upstox"

    def get(
        self,
        series: SeriesKey,
        start: datetime,
        end: datetime,
        *,
        download: str = "raw",
        adjust: str = "splits",
        fill_only: bool = False,
        source: str = "upstox",
        accept_unverified: bool = False,
        cache_only: bool = False,
        columns: Any = None,
    ) -> DataSlice:
        _ = (download, adjust, fill_only, source, accept_unverified, cache_only, columns)
        inst_s = str(series.instrument)
        sym = inst_s.split(":")[-1]
        raw_bars = self._bars.get(inst_s) or self._bars.get(sym) or []
        matched = tuple(b for b in raw_bars if start <= b.end_ts <= end)
        return DataSlice(
            key=series,
            start=start,
            end=end,
            bars=matched,
            source="upstox",
            adjustment=download,
        )


class _FakeLiveFeed:
    """Fake async feed yielding pre-built Quote events and advancing SimClock."""

    def __init__(self, events: list[Quote], clock: SimClock) -> None:
        self._events = events
        self._clock = clock

    async def stream(self, instruments: Sequence[InstrumentId]) -> AsyncIterator[Quote]:
        _ = instruments
        for ev in self._events:
            if ev.recv_ts > self._clock.now():
                self._clock.set_time(ev.recv_ts)
            yield ev


def _write_fresh_actions(data_dir: Path, symbols: Sequence[str], fetched_at: datetime) -> None:
    store = ActionsStore(data_dir)
    for sym in symbols:
        short = sym.split(":")[-1]
        store.write(
            "NSE",
            short,
            [
                ActionRecord(
                    id=f"div_{short}",
                    exchange="NSE",
                    symbol=short,
                    type="dividend",
                    ex_date=date(2025, 1, 1),
                    ratio=1.0,
                    status="confirmed",
                    source="nse",
                    fetched_at=fetched_at.isoformat(),
                )
            ],
            source="nse",
        )


def _build_campaign_project(
    tmp_path: Path,
    *,
    rebalance_every: int = 21,
    top_n: int = 2,
    weight_pct: float = 20.0,
    with_campaign: bool = True,
    with_machinery: bool = False,
) -> Path:
    real_root = Path(__file__).resolve().parents[3]
    root = tmp_path / "proj"
    for d in (
        "config/runs",
        "config/params",
        "config/groups",
        "config/screens",
        "config/campaigns",
        "data/state",
        "data/campaigns",
        "results",
        "logs",
        "plugins",
    ):
        (root / d).mkdir(parents=True, exist_ok=True)

    # Copy plugins (excluding __pycache__) so NFR-14 path check passes
    (root / "pyproject.toml").write_text('[project]\nname = "algodesk"\n', encoding="utf-8")
    if (real_root / "config" / "platform.toml").is_file():
        (root / "config" / "platform.toml").write_text(
            (real_root / "config" / "platform.toml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    shutil.copytree(
        real_root / "plugins",
        root / "plugins",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    for pf in (real_root / "config" / "params").glob("*.toml"):
        (root / "config" / "params" / pf.name).write_text(
            pf.read_text(encoding="utf-8"), encoding="utf-8"
        )

    (root / "config" / "groups" / "nifty50.toml").write_text(
        'name = "nifty50"\nmembers = [\n'
        + "".join(f'  "NSE:EQ:{s}",\n' for s in _SYM_LIST)
        + "]\n",
        encoding="utf-8",
    )
    (root / "config" / "screens" / "test_rank.toml").write_text(
        'name = "test_rank"\n'
        'universe = "nifty50"\n'
        'timeframe = "1d"\n'
        'adjust = "splits"\n'
        "\n[[require]]\n"
        'left = { ind = "sma", n = 1 }\n'
        'op = ">"\n'
        "right = { const = 0 }\n"
        "\n[rank]\n"
        'by = { ind = "sma", n = 1 }\n'
        'method = "percentile"\n',
        encoding="utf-8",
    )
    (root / "config" / "campaigns" / "c1.toml").write_text(
        'name = "c1"\n'
        'strategy = "screen_rotation"\n'
        'run = "camp_rot"\n'
        'risk_profile = "swing"\n'
        'start_after = "2026-01-01"\n'
        "min_sessions = 1\n"
        "min_trades = 1\n",
        encoding="utf-8",
    )

    camp_block = '\n[campaign]\nname = "c1"\n' if with_campaign else ""
    mach_line = "\nmachinery_test = true" if with_machinery else ""
    (root / "config" / "runs" / "camp_rot.toml").write_text(
        f"""allocated_capital = 1000000

[run]
name = "camp_rot"
mode = "paper"
stop_time = "15:35"
{camp_block}
[data_source]
plugin = "upstox"

[execution_venue]
plugin = "sim"
seed = 7

[shadow]
translator = "zerodha"

[fees]
schedule = "zerodha_nse"
fallback = "earliest"

[[calendars]]
plugin = "exchange"
exchange = "nse"

[secrets]
plugin = "file"
path = ".algodesk/secrets.toml"

[universe]
screen = "test_rank"
include_holdings = true
top_n = {top_n}

[[strategies]]
plugin = "screen_rotation"
risk_profile = "swing"{mach_line}
params = {{ screen = "test_rank", top_n = {top_n}, weight_pct = {weight_pct}, \
rebalance_every = {rebalance_every}, timeframe = "1d", product = "CNC" }}
""",
        encoding="utf-8",
    )

    # Promote screen_rotation to paper in lifecycle store
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt_seed:
        sr_hash = str(rt_seed.plugins.info(PluginKind.STRATEGY, "screen_rotation").code_hash)
    lc = LifecycleStore(root / "data" / "state" / "strategy_lifecycle.db")
    lc.record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.BACKTESTED,
        plugin_code_hash=sr_hash,
        note="seed",
        evidence={"run_id": "bt_seed"},
    )
    lc.record_transition(
        plugin_name="screen_rotation",
        to_state=LifecycleState.PAPER,
        plugin_code_hash=sr_hash,
        note="seed",
        evidence={"plan": "config/campaigns/c1.toml"},
    )
    return root


def _seed_daily_cache(
    prices_by_sym: dict[str, dict[date, float]],
) -> _FakeDataService:
    bars_by_sym: dict[str, list[Bar]] = {}
    for sym, dmap in prices_by_sym.items():
        inst = f"NSE:EQ:{sym}" if ":" not in sym else sym
        bars_by_sym[inst] = [_make_daily_bar(inst, d, p) for d, p in sorted(dmap.items())]
    return _FakeDataService(bars_by_sym)


def _run_paper_session(
    root: Path,
    run_id: str,
    start_ist: datetime,
    quotes: list[Quote],
    fake_ds: _FakeDataService,
    *,
    replay_session: str | None = None,
) -> tuple[dict[str, Any], Path]:
    clock = SimClock(start_ist.astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        runner = SessionRunner(
            runtime=rt,
            run_name="camp_rot",
            mode=Mode.PAPER,
            clock=clock,
            run_id=run_id,
            replay_session=replay_session,
        )
        runner._data_service = fake_ds
        runner.run_prestart_doctor = lambda: None  # type: ignore[method-assign]
        if not replay_session:

            async def _fake_stream(_c: dict[str, Any], clk: SimClock) -> AsyncIterator[Quote]:
                for ev in quotes:
                    if ev.recv_ts > clk.now():
                        clk.set_time(ev.recv_ts)
                    yield ev
                    await asyncio.sleep(0)
                await asyncio.sleep(0.02)
                runner.stop(reason="end of session")

            runner._build_event_stream = _fake_stream  # type: ignore[method-assign]
        res_dir = asyncio.run(runner.run())
        metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
        manifest = json.loads((res_dir / "manifest.json").read_text(encoding="utf-8"))
        metrics.setdefault("verdict", manifest.get("verdict"))
        return metrics, res_dir


# =====================================================================
# 1. Manifest, Params, and Config tests (10 tests)
# =====================================================================


def test_screen_rotation_manifest_allows_paper_and_refuses_live() -> None:
    p = Path("plugins/strategies/screen_rotation/plugin.toml")
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    assert "paper" in data["modes_allowed"]
    assert "backtest" in data["modes_allowed"]
    assert "research" in data["modes_allowed"]
    assert "live" not in data["modes_allowed"]
    assert data["capabilities"]["paper"] is True
    assert data["capabilities"]["backtest"] is True
    assert data["capabilities"]["live"] is False


@pytest.mark.parametrize(
    ("param_name", "expected"),
    [
        ("rotation.open_trigger_time", "09:16"),
        ("rotation.latest_buy_time", "10:30"),
        ("rotation.buy_retry_seconds", 30),
        ("campaign.latest_rebalance_start", "10:30"),
    ],
)
def test_rotation_params_registered_with_defaults(
    tmp_path: Path, param_name: str, expected: Any
) -> None:
    reg = ParamRegistry(tmp_path / "p.db", mode=Mode.PAPER)
    reg.load_defaults(Path("config/params"))
    assert reg.get(param_name) == expected


def test_universe_config_accepts_include_holdings_and_top_n() -> None:
    u = UniverseConfig(screen="trend_rank_test", include_holdings=True, top_n=5)
    assert u.include_holdings is True
    assert u.top_n == 5


def test_universe_config_rejects_nonpositive_top_n() -> None:
    with pytest.raises(ValueError):
        UniverseConfig(screen="trend_rank_test", include_holdings=True, top_n=0)


def test_campaign_rotation_toml_validates_and_matches_plan() -> None:
    raw = tomllib.loads(Path("config/runs/campaign_rotation.toml").read_text(encoding="utf-8"))
    bt = tomllib.loads(Path("config/runs/rotation_5d_bt.toml").read_text(encoding="utf-8"))
    cfg = RunConfig.model_validate(raw)
    assert cfg.run.mode == Mode.PAPER
    assert cfg.campaign is not None
    assert cfg.campaign.name == "rotation_nifty50_c1"
    assert cfg.shadow is not None
    assert cfg.shadow.translator == "zerodha"
    assert len(cfg.calendars) == 1
    assert cfg.calendars[0].model_dump().get("exchange") == "nse"
    assert cfg.strategies[0].plugin == "screen_rotation"
    assert cfg.strategies[0].risk_profile == "swing"
    assert cfg.strategies[0].machinery_test is None
    assert cfg.strategies[0].params == bt["strategies"][0]["params"]
    assert cfg.universe.screen == "trend_rank_test"
    assert cfg.universe.include_holdings is True
    assert cfg.universe.top_n == 5


def test_all_config_runs_validate_with_run_config() -> None:
    for rf in sorted(Path("config/runs").glob("*.toml")):
        raw = tomllib.loads(rf.read_text(encoding="utf-8"))
        cfg = RunConfig.model_validate(raw)
        assert cfg.run.name


def test_campaign_rotation_fails_lifecycle_when_strategy_is_draft(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    # Reset lifecycle DB to fresh (draft)
    (root / "data" / "state" / "strategy_lifecycle.db").unlink()
    from algodesk.ops.checks import build_run_checks

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        checks = {c.id: c for c in build_run_checks(rt, "camp_rot")}
        res = checks["strategy.lifecycle"].run()
        assert res.ok is False
        assert "strategy promote" in str(res.fix)


# =====================================================================
# 2. Screen Service & Live Refusal tests (10 tests)
# =====================================================================


def test_live_mode_ctx_screen_still_raises_notsupported() -> None:
    clock = SimClock(datetime(2026, 12, 17, 4, 0, tzinfo=UTC))
    ctx = build_strategy_context(
        clock=clock,
        instruments={},
        indicator_manager=IndicatorManager(),
        bar_buffer=BarBuffer(),
        screen_service=None,
        mode=Mode.LIVE,
    )
    with pytest.raises(NotSupported):
        ctx.screen("test_rank")


def test_runtime_screen_service_live_raises_notsupported(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    fake_ds = _seed_daily_cache({"RELIANCE": {date(2026, 12, 16): 100.0}})
    clock = SimClock(datetime(2026, 12, 17, 4, 0, tzinfo=UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        sr = build_screen_runner(rt, data_service=fake_ds)
        svc = RuntimeScreenService(rt, sr, clock, mode=Mode.LIVE)
        with pytest.raises(NotSupported):
            svc.screen("test_rank")


def test_runtime_screen_service_paper_serves_cache_and_journals(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i} for i, s in enumerate(_SYM_LIST)})
    clock = SimClock(datetime(2026, 12, 17, 9, 16, tzinfo=IST).astimezone(UTC))
    events: list[tuple[str, dict[str, Any]]] = []

    class _FakeJ:
        def append(self, kind: str, payload: dict[str, Any]) -> None:
            events.append((kind, payload))

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        cal = rt.plugins.create(
            PluginKind.CALENDAR,
            "exchange",
            config={"exchange": "nse"},
            ctx=build_context(Mode.RESEARCH),
        )
        sr = build_screen_runner(rt, data_service=fake_ds, calendar=cal)
        svc = RuntimeScreenService(rt, sr, clock, calendar=cal, mode=Mode.PAPER, journal=_FakeJ())
        sel = svc.screen("test_rank")
        assert sel.as_of == d_prev
        assert len(sel.symbols) == len(_SYM_LIST)
        assert any(k == "universe.frozen" for k, _ in events)


def test_runtime_screen_service_paper_missing_held_bar_fails_closed(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i} for i, s in enumerate(_SYM_LIST)})
    clock = SimClock(datetime(2026, 12, 17, 9, 16, tzinfo=IST).astimezone(UTC))
    missing_calls: list[tuple[list[str], date]] = []

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        cal = rt.plugins.create(
            PluginKind.CALENDAR,
            "exchange",
            config={"exchange": "nse"},
            ctx=build_context(Mode.RESEARCH),
        )
        sr = build_screen_runner(rt, data_service=fake_ds, calendar=cal)
        svc = RuntimeScreenService(
            rt,
            sr,
            clock,
            calendar=cal,
            mode=Mode.PAPER,
            held_symbols_fn=lambda: {"NSE:EQ:WIPRO"},
            on_missing_bars_fn=lambda syms, d: missing_calls.append((syms, d)),
        )
        with pytest.raises(SafetyViolation, match="Missing daily bar"):
            svc.screen("test_rank")
        assert missing_calls == [(["NSE:EQ:WIPRO"], d_prev)]


def test_runtime_screen_service_paper_missing_target_bar_fails_closed(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    d_prev = date(2026, 12, 16)
    # Omit LT's bar on d_prev (still passes with <= 1/7 skipped if max_skipped_pct=15)
    prices = {s: {d_prev: 100.0 + i} for i, s in enumerate(_SYM_LIST[:-1])}
    fake_ds = _seed_daily_cache(prices)
    clock = SimClock(datetime(2026, 12, 17, 9, 16, tzinfo=IST).astimezone(UTC))

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        cal = rt.plugins.create(
            PluginKind.CALENDAR,
            "exchange",
            config={"exchange": "nse"},
            ctx=build_context(Mode.RESEARCH),
        )
        sr = build_screen_runner(rt, data_service=fake_ds, calendar=cal)
        # If held symbol is SBIN (has bar) and target has missing bar -> fails if target missing
        svc = RuntimeScreenService(
            rt,
            sr,
            clock,
            calendar=cal,
            mode=Mode.PAPER,
            held_symbols_fn=lambda: {"NSE:EQ:LT"},
        )
        with pytest.raises(SafetyViolation):
            svc.screen("test_rank")


def test_runtime_screen_service_paper_stale_screen_fails_closed(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    d_old = date(2026, 12, 1)
    fake_ds = _seed_daily_cache({s: {d_old: 100.0} for s in _SYM_LIST})
    clock = SimClock(datetime(2026, 12, 17, 9, 16, tzinfo=IST).astimezone(UTC))
    fails: list[str] = []

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        sr = build_screen_runner(rt, data_service=fake_ds)
        svc = RuntimeScreenService(
            rt,
            sr,
            clock,
            mode=Mode.PAPER,
            last_completed_session_fn=lambda: d_old,
            on_screen_fail_fn=lambda k, _r: fails.append(k),
        )
        with pytest.raises(SafetyViolation, match="max_age_days"):
            svc.screen("test_rank")
        assert fails == ["screen_stale"]


def test_runtime_screen_service_paper_verdict_fail_fails_closed(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    d_prev = date(2026, 12, 16)
    # Only 2 of 7 symbols have bars -> > 10% skipped -> FAIL
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0} for s in _SYM_LIST[:2]})
    clock = SimClock(datetime(2026, 12, 17, 9, 16, tzinfo=IST).astimezone(UTC))
    fails: list[str] = []

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        cal = rt.plugins.create(
            PluginKind.CALENDAR,
            "exchange",
            config={"exchange": "nse"},
            ctx=build_context(Mode.RESEARCH),
        )
        sr = build_screen_runner(rt, data_service=fake_ds, calendar=cal)
        svc = RuntimeScreenService(
            rt,
            sr,
            clock,
            calendar=cal,
            mode=Mode.PAPER,
            on_screen_fail_fn=lambda k, _r: fails.append(k),
        )
        with pytest.raises(SafetyViolation, match="failed"):
            svc.screen("test_rank")
        assert fails == ["screen_failed"]


def test_runtime_screen_service_backtest_before_session_still_raises(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    fake_ds = _seed_daily_cache({})
    clock = SimClock(datetime(2026, 12, 17, 9, 16, tzinfo=IST).astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        sr = build_screen_runner(rt, data_service=fake_ds)
        svc = RuntimeScreenService(
            rt, sr, clock, mode=Mode.BACKTEST, last_completed_session_fn=lambda: None
        )
        with pytest.raises(SafetyViolation, match="No trading session completed"):
            svc.screen("test_rank")


# =====================================================================
# 3. Universe Resolution (holdings union top_n) tests (7 tests)
# =====================================================================


def test_universe_resolution_limits_to_top_n(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    clock = SimClock(datetime(2026, 12, 17, 9, 15, tzinfo=IST).astimezone(UTC))

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(rt, run_name="camp_rot", mode=Mode.PAPER, clock=clock, run_id="u1")
        runner._data_service = fake_ds
        inst_map = runner._resolve_universe()
        # Top 2 by close desc: LT (160), SBIN (150)
        assert sorted(str(k) for k in inst_map.keys()) == ["NSE:EQ:LT", "NSE:EQ:SBIN"]


def test_universe_resolution_unions_holdings_and_top_n(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date=d_prev.isoformat(),
        run_id="prev_run",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={
            "positions": [{"instrument": "NSE:EQ:RELIANCE", "qty": 10}],
            "cash": "900000",
        },
        strategy_state={},
        control_state={},
    )
    clock = SimClock(datetime(2026, 12, 17, 9, 15, tzinfo=IST).astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(rt, run_name="camp_rot", mode=Mode.PAPER, clock=clock, run_id="u2")
        runner._data_service = fake_ds
        inst_map = runner._resolve_universe()
        assert sorted(str(k) for k in inst_map.keys()) == [
            "NSE:EQ:LT",
            "NSE:EQ:RELIANCE",
            "NSE:EQ:SBIN",
        ]


def test_universe_resolution_stale_screen_keeps_holdings_and_flags(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    sc_p = root / "config" / "params" / "screens.toml"
    sc_p.write_text(
        sc_p.read_text(encoding="utf-8").replace("default = 7", "default = 0"), encoding="utf-8"
    )
    d_old = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_old: 100.0} for s in _SYM_LIST})
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="prev_run",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [{"instrument": "NSE:EQ:RELIANCE", "qty": 5}], "cash": "900000"},
        strategy_state={},
        control_state={},
    )
    clock = SimClock(datetime(2026, 12, 17, 9, 15, tzinfo=IST).astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(rt, run_name="camp_rot", mode=Mode.PAPER, clock=clock, run_id="u3")
        runner._data_service = fake_ds
        inst_map = runner._resolve_universe()
        assert list(str(k) for k in inst_map.keys()) == ["NSE:EQ:RELIANCE"]
        assert runner._screen_skip_info is not None


def test_universe_resolution_failed_screen_keeps_holdings_and_flags(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0} for s in _SYM_LIST[:1]})
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date=d_prev.isoformat(),
        run_id="prev_run",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [{"instrument": "NSE:EQ:TCS", "qty": 3}], "cash": "900000"},
        strategy_state={},
        control_state={},
    )
    clock = SimClock(datetime(2026, 12, 17, 9, 15, tzinfo=IST).astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(rt, run_name="camp_rot", mode=Mode.PAPER, clock=clock, run_id="u4")
        runner._data_service = fake_ds
        inst_map = runner._resolve_universe()
        assert list(str(k) for k in inst_map.keys()) == ["NSE:EQ:TCS"]
        assert runner._screen_skip_info is not None


def test_universe_resolution_without_include_holdings_raises_on_stale(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    sc_p = root / "config" / "params" / "screens.toml"
    sc_p.write_text(
        sc_p.read_text(encoding="utf-8").replace("default = 7", "default = 0"), encoding="utf-8"
    )
    run_p = root / "config" / "runs" / "camp_rot.toml"
    run_p.write_text(
        run_p.read_text(encoding="utf-8").replace(
            "include_holdings = true", "include_holdings = false"
        ),
        encoding="utf-8",
    )
    fake_ds = _seed_daily_cache({s: {date(2026, 12, 16): 100.0} for s in _SYM_LIST})
    clock = SimClock(datetime(2026, 12, 17, 9, 15, tzinfo=IST).astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(rt, run_name="camp_rot", mode=Mode.PAPER, clock=clock, run_id="u5")
        runner._data_service = fake_ds
        with pytest.raises(ConfigError, match="max_age_days"):
            runner._resolve_universe()


def test_universe_frozen_event_journaled_at_start(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    q_ts = datetime(2026, 12, 17, 9, 17, tzinfo=IST)
    quotes = [_make_quote(s, q_ts, 100.0 + i) for i, s in enumerate(("LT", "SBIN"))]
    _, res_dir = _run_paper_session(
        root, "u6", datetime(2026, 12, 17, 9, 15, tzinfo=IST), quotes, fake_ds
    )
    evs = [json.loads(line) for line in (res_dir / "events.jsonl").read_text().splitlines() if line]
    frozen = [e for e in evs if e["kind"] == "universe.frozen"]
    assert len(frozen) >= 1
    ev0 = (
        json.loads(frozen[0]["payload_json"])
        if "payload_json" in frozen[0]
        else (frozen[0].get("body") or frozen[0].get("payload") or frozen[0])
    )
    assert "hash" in ev0


def test_peek_campaign_held_symbols_reads_state_in_on_replay(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    res_dir = root / "results" / "rec_sess"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "state_in.json").write_text(
        json.dumps({"ledger": {"positions": [{"instrument": "NSE:EQ:INFY", "qty": 4}]}}),
        encoding="utf-8",
    )
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(rt, run_name="camp_rot", mode=Mode.PAPER, replay_session="rec_sess")
        assert runner._peek_campaign_held_symbols() == {"NSE:EQ:INFY"}


# =====================================================================
# 4. Morning Runner ([campaign]) tests (10 tests)
# =====================================================================


def test_morning_non_campaign_never_calls_accumulate_or_actions(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=False)
    accum_calls: list[str] = []
    act_calls: list[list[str]] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda g: accum_calls.append(g) or True,
            actions_refresh_fn=lambda h: act_calls.append(h) or True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert res.status == "started"
        # M8-11 / ADR-140: screen-universe runs accumulate 1d bars even without [campaign]
        assert accum_calls == ["nifty50"]
        assert act_calls == []


def test_morning_campaign_day1_runs_accumulate_1d(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    accum_calls: list[str] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda g: accum_calls.append(g) or True,
            actions_refresh_fn=lambda _h: True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert res.status == "started"
        assert accum_calls == ["nifty50"]


def test_morning_campaign_non_rebalance_day_skips_accumulate(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [{"instrument": "NSE:EQ:LT", "qty": 5}], "cash": "900000"},
        strategy_state={"screen_rotation": {"sessions_seen": 1}},
        control_state={},
    )
    accum_calls: list[str] = []
    act_calls: list[list[str]] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda g: accum_calls.append(g) or True,
            actions_refresh_fn=lambda h: act_calls.append(h) or True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert res.status == "started"
        # M8-11 / ADR-140: screen-universe runs accumulate 1d bars on every open day
        assert accum_calls == ["nifty50"]
        assert act_calls == [["NSE:EQ:LT"]]


def test_morning_campaign_rebalance_day_runs_accumulate(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=2)
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [], "cash": "1000000"},
        strategy_state={"screen_rotation": {"sessions_seen": 2}},
        control_state={},
    )
    accum_calls: list[str] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda g: accum_calls.append(g) or True,
            actions_refresh_fn=lambda _h: True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert res.status == "started"
        assert accum_calls == ["nifty50"]


def test_morning_campaign_deferred_rebalance_runs_accumulate(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [], "cash": "1000000"},
        strategy_state={"screen_rotation": {"sessions_seen": 1, "deferred_rebalance": True}},
        control_state={},
    )
    accum_calls: list[str] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda g: accum_calls.append(g) or True,
            actions_refresh_fn=lambda _h: True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert accum_calls == ["nifty50"]


def test_morning_campaign_accumulate_retries_and_succeeds(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    attempts = [0]
    now_t = [datetime(2026, 12, 17, 9, 5, tzinfo=IST).astimezone(UTC)]

    def _accum(_g: str) -> bool:
        attempts[0] += 1
        return attempts[0] >= 2

    def _sleep(sec: float) -> None:
        now_t[0] += timedelta(seconds=sec)

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_t[0],
            sleep_fn=_sleep,
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=_accum,
            actions_refresh_fn=lambda _h: True,
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert res.status == "started"
        assert attempts[0] == 2


def test_morning_campaign_accumulate_times_out_at_latest_start(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    now_t = [datetime(2026, 12, 17, 14, 59, tzinfo=IST).astimezone(UTC)]
    alerts: list[tuple[str, str]] = []

    def _sleep(sec: float) -> None:
        now_t[0] += timedelta(seconds=sec)

    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: now_t[0],
            sleep_fn=_sleep,
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            notify_fn=lambda t, _m, sev: alerts.append((t, sev)),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: False,
            actions_refresh_fn=lambda _h: True,
            echo_fn=lambda _m: None,
        )
        assert res.status == "latest_start_missed"
        assert any(sev == "CRITICAL" for _, sev in alerts)


def test_morning_campaign_actions_refresh_failure_is_non_fatal(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True, rebalance_every=21)
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [{"instrument": "NSE:EQ:LT", "qty": 5}], "cash": "900000"},
        strategy_state={"screen_rotation": {"sessions_seen": 1}},
        control_state={},
    )
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            prepare_fn=lambda: None,
            run_fn=lambda _r: 0,
            accumulate_fn=lambda _g: True,
            actions_refresh_fn=lambda _h: (_ for _ in ()).throw(RuntimeError("network down")),
            resolve_universe_fn=lambda: ["NSE:EQ:LT"],
            echo_fn=lambda _m: None,
        )
        assert res.status == "started"


def test_resolve_campaign_screen_group_and_peek_state(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        grp, reb = _resolve_campaign_screen_group(rt, rt.effective.run)
        assert grp == "nifty50"
        assert reb == 21
        is_reb, held = _peek_campaign_state(rt, "c1", reb)
        assert is_reb is True
        assert held == []


# =====================================================================
# 5. Corporate Actions Freshness Hold-Block tests (5 tests)
# =====================================================================


def test_check_held_actions_freshness_fresh_ok(tmp_path: Path) -> None:
    now_utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)
    _write_fresh_actions(tmp_path, ["LT"], now_utc - timedelta(hours=2))
    ledger = PortfolioLedger(clock=SimClock(now_utc), starting_cash=Decimal("100000"))
    from algodesk.api import Product, Side
    from algodesk.api.trading import Fill

    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="o1",
            instrument=InstrumentId("NSE:EQ:LT"),
            side=Side.BUY,
            qty=5,
            price=Decimal("100"),
            product=Product.CNC,
            ts=now_utc,
        )
    )
    assert check_held_actions_freshness(tmp_path, ledger, now_utc, ttl_hours=24) == []


def test_check_held_actions_freshness_missing_flags_actions_unknown(tmp_path: Path) -> None:
    now_utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)
    ledger = PortfolioLedger(clock=SimClock(now_utc), starting_cash=Decimal("100000"))
    from algodesk.api import Product, Side
    from algodesk.api.trading import Fill

    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="o1",
            instrument=InstrumentId("NSE:EQ:LT"),
            side=Side.BUY,
            qty=5,
            price=Decimal("100"),
            product=Product.CNC,
            ts=now_utc,
        )
    )
    hits = check_held_actions_freshness(tmp_path, ledger, now_utc, ttl_hours=24)
    assert len(hits) == 1
    assert hits[0]["instrument"] == "NSE:EQ:LT"
    assert hits[0]["reason"] == "actions unknown"


def test_check_held_actions_freshness_stale_flags_actions_unknown(tmp_path: Path) -> None:
    now_utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)
    _write_fresh_actions(tmp_path, ["LT"], now_utc - timedelta(hours=30))
    ledger = PortfolioLedger(clock=SimClock(now_utc), starting_cash=Decimal("100000"))
    from algodesk.api import Product, Side
    from algodesk.api.trading import Fill

    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="o1",
            instrument=InstrumentId("NSE:EQ:LT"),
            side=Side.BUY,
            qty=5,
            price=Decimal("100"),
            product=Product.CNC,
            ts=now_utc,
        )
    )
    hits = check_held_actions_freshness(tmp_path, ledger, now_utc, ttl_hours=24)
    assert len(hits) == 1
    assert hits[0]["reason"] == "actions unknown"


def test_stale_actions_hold_block_in_session_allows_exit_and_blocks_entry(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=1)
    d1 = date(2026, 12, 16)
    # Day 1 held RELIANCE, Day 2 top_n are LT, SBIN (so RELIANCE is departing -> SELL)
    # RELIANCE has stale actions (48h old), LT/SBIN fresh
    _write_fresh_actions(root / "data", ["RELIANCE"], datetime(2026, 12, 15, 4, 0, tzinfo=UTC))
    _write_fresh_actions(
        root / "data",
        [s for s in _SYM_LIST if s != "RELIANCE"],
        datetime(2026, 12, 17, 3, 0, tzinfo=UTC),
    )
    fake_ds = _seed_daily_cache({s: {d1: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date=d1.isoformat(),
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={
            "starting_cash": "1000000",
            "cash": "900000",
            "start_of_day_equity": "1000000",
            "total_realized": "0",
            "total_charges": "0",
            "positions": [
                {
                    "instrument": "NSE:EQ:RELIANCE",
                    "product": "CNC",
                    "qty": 10,
                    "avg_price": "100",
                    "realized": "0",
                    "unrealized": "0",
                }
            ],
        },
        strategy_state={
            "screen_rotation": {"sessions_seen": 1, "current_target": ["NSE:EQ:RELIANCE"]}
        },
        control_state={},
    )
    t_open = datetime(2026, 12, 17, 9, 16, tzinfo=IST)
    quotes = [
        _make_quote("RELIANCE", t_open, 105.0),
        _make_quote("LT", t_open, 160.0),
        _make_quote("SBIN", t_open, 150.0),
        _make_quote("RELIANCE", t_open + timedelta(seconds=1), 105.0),
    ]
    res, res_dir = _run_paper_session(
        root, "stale_act", datetime(2026, 12, 17, 9, 15, tzinfo=IST), quotes, fake_ds
    )
    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics.get("corp_action_hold_flagged") is True
    assert any(h.get("reason") == "actions unknown" for h in metrics.get("corp_action_holds", []))
    # Exit SELL for RELIANCE was still allowed and filled!
    trades = (res_dir / "trades.csv").read_text(encoding="utf-8")
    assert "RELIANCE" in trades
    assert "SELL" in trades


def test_stale_actions_blocks_new_entry_on_held_symbol(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=1)
    d1 = date(2026, 12, 16)
    # Only LT has stale actions and LT is held
    _write_fresh_actions(root / "data", ["LT"], datetime(2026, 12, 15, 4, 0, tzinfo=UTC))
    fake_ds = _seed_daily_cache({s: {d1: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date=d1.isoformat(),
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={
            "starting_cash": "1000000",
            "cash": "900000",
            "start_of_day_equity": "1000000",
            "total_realized": "0",
            "total_charges": "0",
            "positions": [
                {
                    "instrument": "NSE:EQ:LT",
                    "product": "CNC",
                    "qty": 10,
                    "avg_price": "160",
                    "realized": "0",
                    "unrealized": "0",
                }
            ],
        },
        strategy_state={"screen_rotation": {"sessions_seen": 1, "current_target": ["NSE:EQ:LT"]}},
        control_state={},
    )
    t_open = datetime(2026, 12, 17, 9, 16, tzinfo=IST)
    quotes = [_make_quote("LT", t_open, 160.0), _make_quote("SBIN", t_open, 150.0)]
    _, res_dir = _run_paper_session(
        root, "stale_entry", datetime(2026, 12, 17, 9, 15, tzinfo=IST), quotes, fake_ds
    )
    evs = [json.loads(line) for line in (res_dir / "events.jsonl").read_text().splitlines() if line]
    hb = [e for e in evs if e["kind"] == "corp_action.hold_block"]
    assert len(hb) == 1
    hb0 = (
        json.loads(hb[0]["payload_json"])
        if "payload_json" in hb[0]
        else (hb[0].get("body") or hb[0].get("payload") or hb[0])
    )
    assert hb0["reason"] == "actions unknown"


# =====================================================================
# 6. End-to-End SessionRunner Paper Campaign Flows (23 tests)
# =====================================================================


def test_day1_first_rebalance_emits_cnc_market_buys_at_open_trigger(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    t0 = datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST)
    t1 = datetime(2026, 12, 17, 9, 16, 0, tzinfo=IST)
    t2 = datetime(2026, 12, 17, 9, 16, 2, tzinfo=IST)
    quotes = [
        _make_quote("LT", t0, 160.0),
        _make_quote("SBIN", t0, 150.0),
        _make_quote("LT", t1, 160.0),
        _make_quote("SBIN", t1, 150.0),
        _make_quote("LT", t2, 160.0),
        _make_quote("SBIN", t2, 150.0),
    ]
    res, res_dir = _run_paper_session(
        root, "day1", datetime(2026, 12, 17, 9, 15, tzinfo=IST), quotes, fake_ds
    )
    assert res["verdict"].startswith("PASS")
    trades = (res_dir / "trades.csv").read_text(encoding="utf-8")
    assert "NSE:EQ:LT" in trades
    assert "NSE:EQ:SBIN" in trades
    assert "BUY" in trades
    assert "CNC" in (res_dir / "events.jsonl").read_text(encoding="utf-8")


def test_paper_on_bar_is_noop(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        p_ctx = build_context(Mode.PAPER, run_id="t_bar", params=rt.params)
        strat = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2, "rebalance_every": 1},
            ctx=p_ctx,
        )
        ctx = build_strategy_context(
            clock=SimClock(datetime(2026, 12, 17, 10, 0, tzinfo=UTC)),
            instruments={},
            indicator_manager=IndicatorManager(),
            bar_buffer=BarBuffer(),
            mode=Mode.PAPER,
        )
        assert strat.on_bar(ctx, _make_daily_bar("LT", date(2026, 12, 17), 160.0)) == ()


def test_day2_hold_preserves_holdings_and_increments_counter(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d1 = date(2026, 12, 16)
    d2 = date(2026, 12, 17)
    fake_ds = _seed_daily_cache({s: {d1: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )

    # Day 1
    q1 = [
        _make_quote("LT", datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 3, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 3, tzinfo=IST), 150.0),
    ]
    _run_paper_session(root, "d1", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q1, fake_ds)

    # Day 2 (non-rebalance)
    fake_ds2 = _seed_daily_cache(
        {s: {d1: 100.0 + i * 10, d2: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)}
    )
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 18, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    q2 = [
        _make_quote("LT", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 170.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 155.0),
    ]
    res2, res_dir2 = _run_paper_session(
        root, "d2", datetime(2026, 12, 18, 9, 15, tzinfo=IST), q2, fake_ds2
    )
    assert res2["verdict"].startswith("PASS")
    trades2 = (res_dir2 / "trades.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(trades2) == 1  # header only, no trades on hold day
    snap = json.loads(CampaignStateStore(root, "c1").latest_snapshot_path().read_text())
    assert snap["strategy"]["screen_rotation"]["sessions_seen"] == 2
    assert len(snap["ledger"]["positions"]) == 2


def test_rebalance_day_two_step_departures_and_arrivals(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=2)
    d0 = date(2026, 12, 15)
    d1 = date(2026, 12, 16)
    d2 = date(2026, 12, 17)
    # Day 1 top 2: LT (160), SBIN (150)
    ds1 = _seed_daily_cache({s: {d0: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 16, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    q1 = [
        _make_quote("LT", datetime(2026, 12, 16, 9, 15, 58, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 16, 9, 15, 58, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 16, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 16, 9, 16, 1, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 16, 9, 16, 3, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 16, 9, 16, 3, tzinfo=IST), 150.0),
    ]
    _run_paper_session(root, "r_d1", datetime(2026, 12, 16, 9, 15, tzinfo=IST), q1, ds1)

    # Day 2 hold
    ds2 = _seed_daily_cache(
        {s: {d0: 100.0 + i * 10, d1: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)}
    )
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    q2 = [
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 150.0),
    ]
    _run_paper_session(root, "r_d2", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q2, ds2)

    # Day 3 rebalance: RELIANCE (300) and TCS (250) take top 2; LT & SBIN depart
    prices3 = {s: {d0: 100.0, d1: 100.0, d2: 100.0} for s in _SYM_LIST}
    prices3["RELIANCE"][d2] = 300.0
    prices3["TCS"][d2] = 250.0
    ds3 = _seed_daily_cache(prices3)
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 18, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    t3_pre = datetime(2026, 12, 18, 9, 15, 58, tzinfo=IST)
    t3 = datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST)
    t3_b = datetime(2026, 12, 18, 9, 16, 3, tzinfo=IST)
    q3 = [
        _make_quote("LT", t3_pre, 160.0),
        _make_quote("SBIN", t3_pre, 150.0),
        _make_quote("RELIANCE", t3_pre, 300.0),
        _make_quote("TCS", t3_pre, 250.0),
        _make_quote("LT", t3, 160.0),
        _make_quote("SBIN", t3, 150.0),
        _make_quote("RELIANCE", t3, 300.0),
        _make_quote("TCS", t3, 250.0),
        _make_quote("LT", t3 + timedelta(seconds=1), 160.0),
        _make_quote("SBIN", t3 + timedelta(seconds=1), 150.0),
        _make_quote("RELIANCE", t3 + timedelta(seconds=1), 300.0),
        _make_quote("TCS", t3 + timedelta(seconds=1), 250.0),
        _make_quote("RELIANCE", t3_b, 300.0),
        _make_quote("TCS", t3_b, 250.0),
    ]
    res3, res_dir3 = _run_paper_session(
        root, "r_d3", datetime(2026, 12, 18, 9, 15, tzinfo=IST), q3, ds3
    )
    assert res3["verdict"].startswith("PASS")
    trades_txt = (res_dir3 / "trades.csv").read_text(encoding="utf-8")
    assert "NSE:EQ:LT" in trades_txt and "SELL" in trades_txt
    assert "NSE:EQ:SBIN" in trades_txt
    assert "NSE:EQ:RELIANCE" in trades_txt and "BUY" in trades_txt
    assert "NSE:EQ:TCS" in trades_txt


def test_late_start_after_1030_defers_rebalance_one_day(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    # Start at 10:35 IST (> 10:30 campaign.latest_rebalance_start)
    q_late = [_make_quote("LT", datetime(2026, 12, 17, 10, 36, tzinfo=IST), 160.0)]
    _, res_dir = _run_paper_session(
        root, "late1", datetime(2026, 12, 17, 10, 35, tzinfo=IST), q_late, fake_ds
    )
    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics.get("rebalance_deferred") is True
    trades = (res_dir / "trades.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(trades) == 1  # No trades on deferred day

    # Next morning normal start executes the deferred rebalance!
    d2 = date(2026, 12, 17)
    fake_ds2 = _seed_daily_cache(
        {s: {d_prev: 100.0 + i * 10, d2: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)}
    )
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 18, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    q_next = [
        _make_quote("LT", datetime(2026, 12, 18, 9, 15, 58, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 15, 58, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 18, 9, 16, 3, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 16, 3, tzinfo=IST), 150.0),
    ]
    _, res_dir2 = _run_paper_session(
        root, "late2", datetime(2026, 12, 18, 9, 15, tzinfo=IST), q_next, fake_ds2
    )
    trades2 = (res_dir2 / "trades.csv").read_text(encoding="utf-8")
    assert "NSE:EQ:LT" in trades2 and "BUY" in trades2


def test_buys_not_placed_by_latest_buy_time_defer_to_next_morning(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    # First quote arrives at 10:35 IST (past latest_buy_time 10:30)
    q_late = [
        _make_quote("LT", datetime(2026, 12, 17, 10, 35, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 10, 35, tzinfo=IST), 150.0),
    ]
    _, res_dir = _run_paper_session(
        root, "buydef1", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q_late, fake_ds
    )
    metrics = json.loads((res_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics.get("buys_deferred") is True
    trades = (res_dir / "trades.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(trades) == 1  # No buys placed after 10:30

    # Next morning executes deferred buys
    d2 = date(2026, 12, 17)
    fake_ds2 = _seed_daily_cache(
        {s: {d_prev: 100.0 + i * 10, d2: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)}
    )
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 18, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    q_next = [
        _make_quote("LT", datetime(2026, 12, 18, 9, 15, 58, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 15, 58, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 18, 9, 16, 3, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 16, 3, tzinfo=IST), 150.0),
    ]
    _, res_dir2 = _run_paper_session(
        root, "buydef2", datetime(2026, 12, 18, 9, 15, tzinfo=IST), q_next, fake_ds2
    )
    trades2 = (res_dir2 / "trades.csv").read_text(encoding="utf-8")
    assert "NSE:EQ:LT" in trades2 and "BUY" in trades2


def test_30s_buy_check_timer_emits_pending_buys(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        p_ctx = build_context(Mode.PAPER, run_id="t_30s", params=rt.params)
        strat = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2, "rebalance_every": 1},
            ctx=p_ctx,
        )
        buf = BarBuffer()
        buf.append(_make_daily_bar("LT", date(2026, 12, 16), 160.0))
        ctx = build_strategy_context(
            clock=SimClock(datetime(2026, 12, 17, 9, 16, 30, tzinfo=IST).astimezone(UTC)),
            instruments={},
            indicator_manager=IndicatorManager(),
            bar_buffer=buf,
            portfolio_fn=lambda: type(
                "P",
                (),
                {
                    "equity": 1000000.0,
                    "cash": 1000000.0,
                    "starting_cash": 1000000.0,
                    "positions": {},
                },
            )(),
            mode=Mode.PAPER,
        )
        strat._pending_buy_target = ("NSE:EQ:LT",)
        strat._pending_sells = set()
        intents = strat.on_timer(ctx, "rotation_buy_check")
        assert len(intents) == 1
        assert str(intents[0].spec.instrument) == "NSE:EQ:LT"


def test_two_day_replay_equal_from_state_in(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d1 = date(2026, 12, 16)
    d2 = date(2026, 12, 17)
    ds = _seed_daily_cache(
        {s: {d1: 100.0 + i * 10, d2: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)}
    )
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 18, 8, 0, tzinfo=IST).astimezone(UTC)
    )

    # Day 1
    q1 = [
        _make_quote("LT", datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 3, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 3, tzinfo=IST), 150.0),
    ]
    _run_paper_session(root, "rep_d1", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q1, ds)

    # Day 2 recorded
    q2 = [
        _make_quote("LT", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 165.0),
        _make_quote("SBIN", datetime(2026, 12, 18, 9, 16, 1, tzinfo=IST), 155.0),
    ]
    res2, dir2 = _run_paper_session(
        root, "rep_d2", datetime(2026, 12, 18, 9, 15, tzinfo=IST), q2, ds
    )
    assert (dir2 / "state_in.json").is_file()

    # Replay Day 2 from state_in.json
    res_rep, dir_rep = _run_paper_session(
        root,
        "rep_d2_replay",
        datetime(2026, 12, 18, 9, 15, tzinfo=IST),
        [],
        ds,
        replay_session="rep_d2",
    )
    assert res_rep["verdict"].startswith("PASS")
    m_orig = json.loads((dir2 / "metrics.json").read_text())
    m_rep = json.loads((dir_rep / "metrics.json").read_text())
    assert m_orig["net_pnl"] == m_rep["net_pnl"]
    assert m_orig.get("final_equity") == m_rep.get("final_equity")
    assert (dir2 / "trades.csv").read_text() == (dir_rep / "trades.csv").read_text()


def test_paper_and_backtest_parity_on_same_daily_bars(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d_prev = date(2026, 12, 16)
    prices = {s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)}
    ds = _seed_daily_cache(prices)
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )

    # 1. Backtest strategy decision
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        cal = rt.plugins.create(
            PluginKind.CALENDAR,
            "exchange",
            config={"exchange": "nse"},
            ctx=build_context(Mode.RESEARCH),
        )
        sr = build_screen_runner(rt, data_service=ds, calendar=cal)
        bt_clock = SimClock(datetime(2026, 12, 16, 15, 30, tzinfo=IST).astimezone(UTC))
        bt_svc = RuntimeScreenService(
            rt,
            sr,
            bt_clock,
            calendar=cal,
            mode=Mode.BACKTEST,
            last_completed_session_fn=lambda: d_prev,
        )
        bt_buf = BarBuffer()
        for s in _SYM_LIST:
            bt_buf.append(_make_daily_bar(s, d_prev, prices[s][d_prev]))
        bt_strat = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2, "weight_pct": 20.0, "rebalance_every": 21},
            ctx=build_context(Mode.BACKTEST, run_id="bt_par", params=rt.params),
        )
        bt_ctx = build_strategy_context(
            clock=bt_clock,
            instruments={},
            indicator_manager=IndicatorManager(),
            bar_buffer=bt_buf,
            portfolio_fn=lambda: type(
                "P",
                (),
                {
                    "equity": 1000000.0,
                    "cash": 1000000.0,
                    "starting_cash": 1000000.0,
                    "positions": {},
                },
            )(),
            screen_service=bt_svc,
            mode=Mode.BACKTEST,
        )
        bt_intents = bt_strat.on_bar(bt_ctx, _make_daily_bar("LT", d_prev, prices["LT"][d_prev]))

    # 2. Paper SessionRunner decision on same daily bars
    q1 = [
        _make_quote("LT", datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 15, 58, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 3, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 16, 3, tzinfo=IST), 150.0),
    ]
    _, res_dir = _run_paper_session(
        root, "par_pap", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q1, ds
    )
    trades_lines = (res_dir / "trades.csv").read_text().strip().splitlines()[1:]
    bt_pairs = sorted((str(i.spec.instrument), i.spec.qty) for i in bt_intents)
    pap_pairs = sorted((line.split(",")[3], int(line.split(",")[5])) for line in trades_lines)
    assert bt_pairs == pap_pairs


def test_missing_daily_bar_in_session_fails_closed_no_rebalance(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=1)
    d1 = date(2026, 12, 16)
    # Held WIPRO has no daily bar on d1
    fake_ds = _seed_daily_cache({s: {d1: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data",
        ["WIPRO", *_SYM_LIST],
        datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC),
    )
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date=d1.isoformat(),
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={
            "starting_cash": "1000000",
            "cash": "900000",
            "start_of_day_equity": "1000000",
            "total_realized": "0",
            "total_charges": "0",
            "positions": [
                {
                    "instrument": "NSE:EQ:WIPRO",
                    "product": "CNC",
                    "qty": 5,
                    "avg_price": "400",
                    "realized": "0",
                    "unrealized": "0",
                }
            ],
        },
        strategy_state={"screen_rotation": {"sessions_seen": 1}},
        control_state={},
    )
    q = [
        _make_quote("WIPRO", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 400.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 160.0),
    ]
    _, res_dir = _run_paper_session(
        root, "miss_bar", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q, fake_ds
    )
    metrics = json.loads((res_dir / "metrics.json").read_text())
    assert metrics.get("missing_daily_bar_holds")
    trades = (res_dir / "trades.csv").read_text().strip().splitlines()
    assert len(trades) == 1  # No rebalance orders emitted


def test_stale_screen_in_session_skips_rebalance_and_marks_holdings(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=1)
    sc_p = root / "config" / "params" / "screens.toml"
    sc_p.write_text(
        sc_p.read_text(encoding="utf-8").replace("default = 7", "default = 0"), encoding="utf-8"
    )
    d_old = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_old: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={
            "starting_cash": "1000000",
            "cash": "900000",
            "start_of_day_equity": "1000000",
            "total_realized": "0",
            "total_charges": "0",
            "positions": [
                {
                    "instrument": "NSE:EQ:RELIANCE",
                    "product": "CNC",
                    "qty": 5,
                    "avg_price": "100",
                    "realized": "0",
                    "unrealized": "0",
                }
            ],
        },
        strategy_state={"screen_rotation": {"sessions_seen": 1}},
        control_state={},
    )
    q = [_make_quote("RELIANCE", datetime(2026, 12, 17, 9, 16, 1, tzinfo=IST), 120.0)]
    res, res_dir = _run_paper_session(
        root, "stale_sess", datetime(2026, 12, 17, 9, 15, tzinfo=IST), q, fake_ds
    )
    assert res["verdict"].startswith("PASS")
    metrics = json.loads((res_dir / "metrics.json").read_text())
    assert metrics.get("rebalance_skipped") is True
    assert float(metrics["net_pnl"]) > 0.0  # Holding marked to 120.0 (avg 100.0)


def test_rebalance_every_counts_across_days_from_restored_state(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=3)
    d0 = date(2026, 12, 15)
    d1 = date(2026, 12, 16)
    d2 = date(2026, 12, 17)
    d3 = date(2026, 12, 18)
    ds = _seed_daily_cache(
        {
            s: {d0: 100.0 + i * 10, d1: 100.0 + i * 10, d2: 100.0 + i * 10, d3: 100.0 + i * 10}
            for i, s in enumerate(_SYM_LIST)
        }
    )
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 19, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    for idx, day in enumerate(
        (date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 19)), start=1
    ):
        q = [
            _make_quote("LT", datetime(day.year, day.month, day.day, 9, 16, 1, tzinfo=IST), 160.0),
            _make_quote(
                "SBIN", datetime(day.year, day.month, day.day, 9, 16, 1, tzinfo=IST), 150.0
            ),
        ]
        _run_paper_session(
            root, f"cnt_{idx}", datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST), q, ds
        )
    snap = json.loads(CampaignStateStore(root, "c1").latest_snapshot_path().read_text())
    assert snap["strategy"]["screen_rotation"]["sessions_seen"] == 4
    # Rebalances on session 1 and session 4 (1 + 3)
    assert snap["strategy"]["screen_rotation"]["rebalance_count"] == 2


# =====================================================================
# 7. Additional Unit & Edge-Case Tests (22 tests -> 60+ total)
# =====================================================================


@pytest.mark.parametrize(
    ("kwargs", "valid"),
    [
        ({"screen": "s1", "include_holdings": True, "top_n": 1}, True),
        ({"screen": "s1", "include_holdings": False, "top_n": 10}, True),
        ({"screen": "s1", "symbols": ["NSE:EQ:LT"]}, False),
        ({"screen": "s1", "group": "nifty50"}, False),
    ],
)
def test_universe_config_combinations(kwargs: dict[str, Any], valid: bool) -> None:
    if valid:
        u = UniverseConfig(**kwargs)
        assert u.screen == "s1"
    else:
        with pytest.raises(ValueError):
            UniverseConfig(**kwargs)


@pytest.mark.parametrize(
    ("sessions_seen", "rebalance_every", "deferred", "pending_buys", "expected"),
    [
        (0, 21, False, (), True),
        (1, 21, False, (), False),
        (20, 21, False, (), False),
        (21, 21, False, (), True),
        (5, 21, True, (), True),
        (5, 21, False, ("NSE:EQ:LT",), True),
    ],
)
def test_peek_campaign_state_rebalance_schedule(
    tmp_path: Path,
    sessions_seen: int,
    rebalance_every: int,
    deferred: bool,
    pending_buys: tuple[str, ...],
    expected: bool,
) -> None:
    root = _build_campaign_project(tmp_path, rebalance_every=rebalance_every)
    store = CampaignStateStore(root, "c1")
    store.write_snapshot(
        ist_date="2026-12-16",
        run_id="r1",
        previous_snapshot_hash=None,
        plan_hash=None,
        code_version="0.1.0",
        session_result_hash="srh",
        ledger_state={"positions": [], "cash": "1000000"},
        strategy_state={
            "screen_rotation": {
                "sessions_seen": sessions_seen,
                "deferred_rebalance": deferred,
                "pending_buy_target": list(pending_buys),
            }
        },
        control_state={},
    )
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        is_reb, _ = _peek_campaign_state(rt, "c1", rebalance_every)
        assert is_reb is expected


def test_strategy_state_restore_roundtrip_paper_fields(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        p_ctx = build_context(Mode.PAPER, run_id="sr_rt", params=rt.params)
        s1 = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2},
            ctx=p_ctx,
        )
        s1._sessions_seen = 7
        s1._rebalance_count = 2
        s1._deferred_rebalance = True
        s1._buys_deferred = True
        s1._pending_buy_target = ("NSE:EQ:LT",)
        st = s1.state()

        s2 = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2},
            ctx=p_ctx,
        )
        s2.restore(st)
        assert s2._sessions_seen == 7
        assert s2._rebalance_count == 2
        assert s2._deferred_rebalance is True
        assert s2._buys_deferred is True
        assert s2._pending_buy_target == ("NSE:EQ:LT",)


def test_strategy_doctor_checks_pass(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        p_ctx = build_context(Mode.PAPER, run_id="doc_c", params=rt.params)
        strat = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 5, "rebalance_every": 21},
            ctx=p_ctx,
        )
        for chk in strat.doctor_checks():
            assert chk.run().ok is True


def test_strategy_on_reject_clears_pending_sell_and_records(tmp_path: Path) -> None:
    from algodesk.api import OrderType, Product, Side, Validity
    from algodesk.api.trading import OrderSpec, PlaceOrder, RiskDecision

    root = _build_campaign_project(tmp_path)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        p_ctx = build_context(Mode.PAPER, run_id="rej_c", params=rt.params)
        strat = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2},
            ctx=p_ctx,
        )
        strat._pending_sells = {"NSE:EQ:LT"}
        strat.rebalances.append(
            {
                "rebalance_date": "2026-12-17",
                "screen_result_hash": "h",
                "selected_symbols": "",
                "intended_sold": ["NSE:EQ:LT"],
                "intended_bought": [],
                "executed_sold": [],
                "executed_bought": [],
                "rejected": [],
            }
        )
        ctx = build_strategy_context(
            clock=SimClock(datetime(2026, 12, 17, 4, 0, tzinfo=UTC)),
            instruments={},
            indicator_manager=IndicatorManager(),
            bar_buffer=BarBuffer(),
            mode=Mode.PAPER,
        )
        intent = PlaceOrder(
            spec=OrderSpec(
                instrument=InstrumentId("NSE:EQ:LT"),
                side=Side.SELL,
                qty=1,
                type=OrderType.MARKET,
                product=Product.CNC,
                validity=Validity.DAY,
            ),
            intent_id="id1",
        )
        strat.on_reject(ctx, intent, RiskDecision(allow=False, rule="test_rule", reason="no"))
        assert "NSE:EQ:LT" not in strat._pending_sells
        assert strat.rebalances[-1]["rejected"] == ["NSE:EQ:LT:test_rule"]


def test_check_held_actions_freshness_mixed_fresh_and_stale(tmp_path: Path) -> None:
    from algodesk.api import Product, Side
    from algodesk.api.trading import Fill

    now_utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)
    _write_fresh_actions(tmp_path, ["LT"], now_utc - timedelta(hours=1))
    _write_fresh_actions(tmp_path, ["SBIN"], now_utc - timedelta(hours=48))
    ledger = PortfolioLedger(clock=SimClock(now_utc), starting_cash=Decimal("100000"))
    for sym in ("NSE:EQ:LT", "NSE:EQ:SBIN"):
        ledger.apply_fill(
            Fill(
                fill_id="f1",
                client_ref=f"o_{sym}",
                instrument=InstrumentId(sym),
                side=Side.BUY,
                qty=1,
                price=Decimal("100"),
                product=Product.CNC,
                ts=now_utc,
            )
        )
    hits = check_held_actions_freshness(tmp_path, ledger, now_utc, ttl_hours=24)
    assert [h["instrument"] for h in hits] == ["NSE:EQ:SBIN"]


def test_check_held_actions_freshness_ignores_closed_position(tmp_path: Path) -> None:
    from algodesk.api import Product, Side
    from algodesk.api.trading import Fill

    now_utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)
    ledger = PortfolioLedger(clock=SimClock(now_utc), starting_cash=Decimal("100000"))
    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="b1",
            instrument=InstrumentId("NSE:EQ:LT"),
            side=Side.BUY,
            qty=2,
            price=Decimal("100"),
            product=Product.CNC,
            ts=now_utc,
        )
    )
    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="s1",
            instrument=InstrumentId("NSE:EQ:LT"),
            side=Side.SELL,
            qty=2,
            price=Decimal("105"),
            product=Product.CNC,
            ts=now_utc,
        )
    )
    assert check_held_actions_freshness(tmp_path, ledger, now_utc, ttl_hours=24) == []


def test_check_held_actions_freshness_empty_parquet_uses_mtime(tmp_path: Path) -> None:
    from algodesk.api import Product, Side
    from algodesk.api.trading import Fill

    now_utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)
    store = ActionsStore(tmp_path)
    store.write("NSE", "LT", [], source="nse")
    ledger = PortfolioLedger(clock=SimClock(now_utc), starting_cash=Decimal("100000"))
    ledger.apply_fill(
        Fill(
            fill_id="f1",
            client_ref="b1",
            instrument=InstrumentId("NSE:EQ:LT"),
            side=Side.BUY,
            qty=1,
            price=Decimal("100"),
            product=Product.CNC,
            ts=now_utc,
        )
    )
    # Just written -> mtime is fresh -> empty hits
    assert check_held_actions_freshness(tmp_path, ledger, now_utc, ttl_hours=24) == []


def test_morning_dry_run_works_for_campaign_run(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    lines: list[str] = []
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        res = run_morning(
            rt,
            run_name="camp_rot",
            dry_run=True,
            now_fn=lambda: datetime(2026, 12, 17, 9, 0, tzinfo=IST).astimezone(UTC),
            calendar_fn=lambda _d: [
                {"exchange": "NSE", "name": "regular", "start_ist": "09:15", "end_ist": "15:30"}
            ],
            readiness_fn=lambda: (True, "ready"),
            echo_fn=lines.append,
        )
        assert res.status == "dry_run"
        assert any("camp_rot" in ln for ln in lines)


def test_open_trigger_waits_for_first_quote_even_if_clock_past_0916(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, top_n=2, rebalance_every=21)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    _write_fresh_actions(
        root / "data", _SYM_LIST, datetime(2026, 12, 17, 8, 0, tzinfo=IST).astimezone(UTC)
    )
    # Session starts at 09:20 IST (> 09:16), first quote arrives at 09:21 IST
    q1 = [
        _make_quote("LT", datetime(2026, 12, 17, 9, 21, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 21, tzinfo=IST), 150.0),
        _make_quote("LT", datetime(2026, 12, 17, 9, 21, 5, tzinfo=IST), 160.0),
        _make_quote("SBIN", datetime(2026, 12, 17, 9, 21, 5, tzinfo=IST), 150.0),
    ]
    res, res_dir = _run_paper_session(
        root, "after_0916", datetime(2026, 12, 17, 9, 20, tzinfo=IST), q1, fake_ds
    )
    assert res["verdict"].startswith("PASS")
    trades = (res_dir / "trades.csv").read_text(encoding="utf-8")
    assert "NSE:EQ:LT" in trades and "BUY" in trades


def test_resolve_campaign_screen_group_uses_param_group_override(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path, with_campaign=True)
    run_p = root / "config" / "runs" / "camp_rot.toml"
    run_p.write_text(
        run_p.read_text(encoding="utf-8").replace(
            'params = { screen = "test_rank"',
            'params = { screen = "test_rank", group = "custom_grp"',
        ),
        encoding="utf-8",
    )
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        grp, _ = _resolve_campaign_screen_group(rt, rt.effective.run)
        assert grp == "custom_grp"


def test_paper_strategy_ignores_unknown_timer_names(tmp_path: Path) -> None:
    root = _build_campaign_project(tmp_path)
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        rt.plugins._check_mode_and_safety = lambda *a, **kw: None  # type: ignore[method-assign]
        p_ctx = build_context(Mode.PAPER, run_id="unk_t", params=rt.params)
        strat = rt.plugins.create(
            PluginKind.STRATEGY,
            "screen_rotation",
            config={"screen": "test_rank", "top_n": 2},
            ctx=p_ctx,
        )
        ctx = build_strategy_context(
            clock=SimClock(datetime(2026, 12, 17, 4, 0, tzinfo=UTC)),
            instruments={},
            indicator_manager=IndicatorManager(),
            bar_buffer=BarBuffer(),
            mode=Mode.PAPER,
        )
        assert strat.on_timer(ctx, "exit_time") == ()


@pytest.mark.parametrize("sym", ["RELIANCE", "TCS", "INFY", "HDFCBANK"])
def test_universe_resolution_never_subscribes_non_top_n_unheld_symbols(
    tmp_path: Path, sym: str
) -> None:
    root = _build_campaign_project(tmp_path, top_n=2)
    d_prev = date(2026, 12, 16)
    fake_ds = _seed_daily_cache({s: {d_prev: 100.0 + i * 10} for i, s in enumerate(_SYM_LIST)})
    clock = SimClock(datetime(2026, 12, 17, 9, 15, tzinfo=IST).astimezone(UTC))
    with open_runtime(root=root, run="camp_rot", ensure=True) as rt:
        runner = SessionRunner(
            rt, run_name="camp_rot", mode=Mode.PAPER, clock=clock, run_id=f"sub_{sym}"
        )
        runner._data_service = fake_ds
        inst_map = runner._resolve_universe()
        assert InstrumentId(f"NSE:EQ:{sym}") not in inst_map
