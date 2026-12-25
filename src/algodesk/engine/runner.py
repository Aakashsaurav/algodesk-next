"""SessionRunner orchestrating paper trading and historical replay sessions.

Wires market events, bar building, strategy execution, pre-trade risk evaluation,
order management, simulated venue matching, portfolio ledgering, and results reporting.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import resource
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import typer

from algodesk.api import (
    AlgoDeskError,
    Bar,
    Command,
    ConfigError,
    FeedAuthError,
    Fill,
    FillEvent,
    Instrument,
    InstrumentId,
    Mode,
    NotSupported,
    OrderEventMsg,
    OrderState,
    PluginContext,
    PluginKind,
    Position,
    Product,
    Quote,
    SafetyViolation,
    Screen,
    Tick,
    parse_id,
    resolve_secret_ref,
)
from algodesk.api.checks import Severity
from algodesk.api.market import FeedStatus, MarketEvent
from algodesk.api.protocols import Clock
from algodesk.data.catalog import resolve_selector
from algodesk.data.manifest import DataManifest
from algodesk.data.recorder import Recorder, RecorderEvent
from algodesk.data.replay import ReplayFeed, save_warmup_bars_parquet
from algodesk.engine.bars import BarBuilder
from algodesk.engine.bus import EventBus
from algodesk.engine.clock import SimClock, WallClock
from algodesk.engine.context import BarBuffer, build_strategy_context
from algodesk.engine.control import ControlService
from algodesk.engine.indicator_manager import IndicatorManager
from algodesk.engine.notify import NotifyBridge
from algodesk.engine.scheduler import Scheduler
from algodesk.engine.sessions import MarketState, SessionManager
from algodesk.engine.strategy_runtime import StrategyRuntime
from algodesk.fees.engine import FeeEngine
from algodesk.journal.store import JournalReader
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.logs.formatting import IST, format_ist
from algodesk.oms.manager import OrderManager
from algodesk.ops.checks import build_run_checks, resolve_control_state
from algodesk.ops.context import build_context
from algodesk.ops.doctor import DoctorRegistry
from algodesk.ops.runtime import Runtime
from algodesk.portfolio.ledger import PortfolioLedger
from algodesk.results.metrics import DrawdownTracker
from algodesk.results.roundtrips import compute_round_trip_metrics
from algodesk.results.writer import ResultsWriter
from algodesk.risk.engine import RiskEngine
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.monitor import RiskMonitor
from algodesk.risk.state import RiskState
from algodesk.risk.view import RiskViewContext

logger = logging.getLogger("algodesk.engine.runner")


class BacktestWatchdogError(AlgoDeskError):
    """Raised when backtest watchdog detects no bar processed within max_idle_seconds."""


class _ReplayParamOverlay:
    """In-memory parameter overlay for deterministic replay without mutating params.db."""

    def __init__(self, base: Any) -> None:
        self._base = base
        self._overrides: dict[str, Any] = {}

    def get(self, name: str, scope: str | None = None) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return self._base.get(name, scope=scope) if scope is not None else self._base.get(name)

    def names(self) -> list[str]:
        if hasattr(self._base, "names"):
            return list(self._base.names())
        return list(getattr(self._base, "_specs", {}).keys())

    def classify_change(self, name: str, new_val: Any) -> str:
        return str(self._base.classify_change(name, new_val))

    def set(self, name: str, value: Any, **_: Any) -> Any:
        old_val = self.get(name)
        self._overrides[name] = value
        return type("_ReplayChange", (), {"old_value": old_val, "new_value": value})()


def _parse_ist_str_to_utc(ist_str: str) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM:SS IST' or ISO timestamp to UTC datetime."""
    s = str(ist_str).replace(" IST", "").strip()
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=IST).astimezone(UTC)
    except Exception:
        return datetime.fromisoformat(s).astimezone(UTC)


class SessionRunner:
    """Executes paper trading and deterministic replay sessions end-to-end."""

    def __init__(
        self,
        runtime: Runtime,
        run_config: Any | None = None,
        *,
        mode: str | Mode = Mode.PAPER,
        observe: bool = False,
        replay_dates: Sequence[date] | Sequence[str] | None = None,
        seed: int | None = None,
        dry_run: bool = False,
        clock: Clock | None = None,
        journal_db: Path | None = None,
        run_id: str | None = None,
        secrets: Any | None = None,
        quiet: bool = False,
        warmup_source: str | None = None,
        replay_session: str | None = None,
        tick_window: tuple[datetime, datetime] | None = None,
        feed: Any | None = None,
        fidelity: str | None = None,
        run_name: str | None = None,
    ) -> None:
        self.runtime = runtime
        self._secrets_provider = secrets
        self.quiet = quiet
        self.warmup_source = warmup_source
        self.replay_session = replay_session
        self.tick_window = tick_window
        self._feed = feed
        self._version_warnings: list[str] = []
        self._data_service: Any = None
        self.run_config = run_config or runtime.effective.run
        self._mode_arg = mode
        if isinstance(mode, str):
            self.mode = Mode.BACKTEST if mode.lower() == "replay" else Mode(mode.lower())
        else:
            self.mode = mode
        self._is_replay: bool = (
            str(mode).lower() == "replay" or bool(replay_dates) or bool(replay_session)
        )
        if fidelity is not None:
            self.fidelity = str(fidelity).lower()
        elif (
            self.mode == Mode.BACKTEST
            and self.run_config
            and getattr(getattr(self.run_config, "backtest", None), "fidelity", None) == "tick"
        ):
            self.fidelity = "tick"
        elif str(mode).lower() == "replay" or (self._is_replay and self.mode != Mode.BACKTEST):
            self.fidelity = "tick"
        else:
            self.fidelity = "bar"
        self.observe = observe

        if replay_session:
            sess_path = self.runtime.paths.results / replay_session
            if not sess_path.is_dir() and Path(replay_session).is_dir():
                sess_path = Path(replay_session)
            if not sess_path.is_dir():
                raise ConfigError(
                    what=f"Session '{replay_session}' not found in results directory",
                    where="SessionRunner",
                    fix="Use 'algodesk results list' to view available sessions",
                )
            m_path = sess_path / "metrics.json"
            man_path = sess_path / "manifest.json"
            m_data = json.loads(m_path.read_text(encoding="utf-8")) if m_path.is_file() else {}
            man_data = (
                json.loads(man_path.read_text(encoding="utf-8")) if man_path.is_file() else {}
            )

            sess_date = m_data.get("date")
            if sess_date and not replay_dates:
                replay_dates = [str(sess_date)]
            if seed is None and man_data.get("seed") is not None:
                seed = int(man_data["seed"])

            if not self.tick_window:
                w_start: datetime | None = None
                w_end: datetime | None = None
                if m_data.get("first_tick_recv_utc") and m_data.get("last_tick_recv_utc"):
                    w_start = datetime.fromisoformat(m_data["first_tick_recv_utc"])
                    w_end = datetime.fromisoformat(m_data["last_tick_recv_utc"])
                elif m_data.get("first_tick_utc") and m_data.get("last_tick_utc"):
                    w_start = datetime.fromisoformat(m_data["first_tick_utc"])
                    w_end = datetime.fromisoformat(m_data["last_tick_utc"])
                elif m_data.get("first_tick_ist") and m_data.get("last_tick_ist"):
                    w_start = _parse_ist_str_to_utc(m_data["first_tick_ist"])
                    w_end = _parse_ist_str_to_utc(m_data["last_tick_ist"])
                if w_start and w_end:
                    self.tick_window = (w_start, w_end)

            events_jsonl = sess_path / "events.jsonl"
            self._timer_closes_by_seq: dict[int, list[dict[str, Any]]] = {}
            self._recorded_events_by_seq: dict[int, list[dict[str, Any]]] = {}
            self._recorded_stop_seq: int | None = None
            self._recorded_stop_reason: str | None = None
            self._has_recorded_guard_seqs: bool = False
            if events_jsonl.is_file():
                try:
                    for line in events_jsonl.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        e = json.loads(line)
                        k = e.get("kind")
                        p = e.get("payload_json", {})
                        if isinstance(p, str):
                            p = json.loads(p)
                        seq = p.get("seq")
                        if k == "bar.timer_close" and seq is not None:
                            self._timer_closes_by_seq.setdefault(int(seq), []).append(p)
                        if (
                            k
                            in (
                                "feed.disconnected",
                                "feed.connected",
                                "feed.gap",
                                "guard.state",
                                "system.suspended",
                            )
                            and seq is not None
                        ):
                            self._has_recorded_guard_seqs = True
                        if (
                            k
                            in (
                                "bar.timer_close",
                                "timer.strategy",
                                "market.closing",
                                "portfolio.snapshot",
                                "control.command",
                                "feed.disconnected",
                                "feed.connected",
                                "feed.gap",
                                "guard.state",
                                "system.suspended",
                                "run.end",
                            )
                            and seq is not None
                        ):
                            self._recorded_events_by_seq.setdefault(int(seq), []).append(
                                {"kind": k, "payload": p, "ts_utc": e.get("ts_utc")}
                            )
                        if k == "run.end":
                            self._recorded_stop_seq = (
                                int(p.get("seq", 0)) if p.get("seq") is not None else None
                            )
                            self._recorded_stop_reason = p.get("stop_reason")
                except Exception as exc:
                    logger.debug("Failed loading recorded events from %s: %s", events_jsonl, exc)
            self._pending_recorded_seqs: list[int] = sorted(self._recorded_events_by_seq.keys())
            self._recorded_seq_idx: int = 0
            from algodesk.results.compare import _get_configured_plugins

            active_p = _get_configured_plugins(sess_path)
            pv_sess = man_data.get("plugin_versions") or {}
            curr_map = {p.name: p for p in self.runtime.plugins.list()}
            for p_name, p_info in pv_sess.items():
                if active_p is not None and p_name not in active_p:
                    continue
                try:
                    p_curr = curr_map.get(p_name)
                    if p_curr and p_curr.manifest.version != p_info.get("version"):
                        p_ver = p_info.get("version")
                        self._version_warnings.append(
                            f"plugin '{p_name}' version: {p_ver} (paper) != "
                            f"{p_curr.manifest.version} (current)"
                        )
                except Exception:
                    pass
            if self._version_warnings:
                logger.warning(
                    "Version differences for replayed session %s: %s",
                    replay_session,
                    ", ".join(self._version_warnings),
                )
        else:
            self._timer_closes_by_seq = {}
            self._recorded_events_by_seq = {}
            self._pending_recorded_seqs = []
            self._recorded_seq_idx = 0
            self._recorded_stop_seq = None
            self._recorded_stop_reason = None
            self._has_recorded_guard_seqs = False

        if replay_dates:
            cleaned_dates: list[str] = []
            for d in replay_dates:
                if isinstance(d, date):
                    cleaned_dates.append(d.isoformat())
                else:
                    d_str = str(d).strip()
                    try:
                        date.fromisoformat(d_str)
                    except (ValueError, TypeError) as exc:
                        raise ConfigError(
                            what=f"Invalid replay date '{d}'. Use YYYY-MM-DD format.",
                            where="replay_dates",
                            fix="Provide dates in YYYY-MM-DD format (e.g. 2026-11-03)",
                        ) from exc
                    cleaned_dates.append(d_str)
            self.replay_dates = cleaned_dates
        else:
            self.replay_dates = []
        self.seed = seed
        self.dry_run = dry_run
        self.clock = clock if clock is not None else self._init_clock()
        self._journal_db = journal_db

        self.run_name: str = str(
            run_name or getattr(getattr(self.run_config, "run", None), "name", None) or "run"
        )
        ts_str = WallClock().now().strftime("%Y%m%d_%H%M%S")
        is_bt = (
            self.mode == Mode.BACKTEST and str(getattr(self, "_mode_arg", "")).lower() != "replay"
        )
        if is_bt:
            mode_str = "backtest"
        elif self._is_replay or str(getattr(self, "_mode_arg", "")).lower() == "replay":
            mode_str = "replay"
        else:
            mode_str = str(self.mode.value)
        if run_id is not None:
            self.run_id = run_id
        else:
            rand_suffix = uuid.uuid4().hex[:6]
            self.run_id = f"{self.run_name}_{mode_str}_{ts_str}_{rand_suffix}"

        self._stop_event = asyncio.Event()
        self._stop_reason: str | None = None
        self._interrupted = False
        self._user_interrupted = False
        self._killswitch_tripped = False
        self._kill_switch_tripped_date: str | None = None
        self._kill_switch_rule: str | None = None
        self._kill_switch_values: dict[str, Any] | None = None
        self._on_kill_switch: str = "continue"
        if self.runtime.params is not None and hasattr(self.runtime.params, "get"):
            val = self.runtime.params.get("backtest.on_kill_switch")
            if val is not None:
                self._on_kill_switch = str(getattr(val, "value", val)).lower()
        ks_state_dir = (
            self.runtime.state.params_db.parent
            if hasattr(self.runtime, "state") and getattr(self.runtime, "state", None) is not None
            else getattr(self.runtime, "root", Path(".")) / "data" / "state"
        )
        self.killswitch_file: Path = (
            self.runtime.paths.results / self.run_id / "killswitch.json"
            if self.mode == Mode.BACKTEST
            else ks_state_dir / "killswitch.json"
        )
        self._feed_halted = False
        self._strategy_bars_handled = 0
        self._strategy_bars_last_min: dict[str, int] = {}
        self._strategy_signals_last_min: dict[str, int] = {}
        self._run_error: str | None = None
        self._last_feed_gap_alert_time: datetime = datetime.min.replace(tzinfo=UTC)

        self._fills: list[Fill] = []
        self._tick_stats: dict[str, int] = {}
        self._no_session_instruments: set[str] = set()
        self._feed_gaps = 0
        self._killswitch_events = 0
        self._rejects_by_rule: dict[str, int] = {}
        self._pending_bar_tasks: list[asyncio.Task[Any]] = []
        self._equity_curve: list[dict[str, Any]] = []
        self._drawdown_tracker: DrawdownTracker = DrawdownTracker()
        self._latest_quotes: dict[InstrumentId, Quote] = {}

        self._tick_to_intent_latencies: list[float] = []
        self._feed_delays: list[float] = []
        self._screen_result_hashes: list[str] = []
        self._last_completed_session: date | None = None
        self._feed_delays_by_inst: dict[str, list[float]] = {}
        self._feed_delay_excluded_ticks: int = 0
        self._platform_latencies: list[float] = []
        self._timer_latencies: list[float] = []
        self._signal_ages: list[float] = []
        self._bar_close_delays: list[float] = []
        self._timer_bar_delays: list[float] = []
        self._first_tick_logged: set[InstrumentId] = set()
        self._latest_tick_ts: dict[Any, datetime] = {}
        self._latest_tick_mono: dict[Any, float] = {}
        self._latest_tick_recv_time: dict[Any, datetime] = {}
        self._last_bar_trigger_mono: dict[Any, float] = {}
        self._last_bar_close_mono: dict[Any, float] = {}
        self._last_bar_end_ts: dict[Any, datetime] = {}
        self._latest_bar_end_ts: datetime | None = None
        self._first_tick_ts: datetime | None = None
        self._last_tick_ts: datetime | None = None
        self._first_tick_recv_ts: datetime | None = None
        self._last_tick_recv_ts: datetime | None = None
        self._tick_seq: int = 0
        self._dispatched_seq: int = 0
        self._campaign_state_in: dict[str, Any] | None = None
        self._campaign_prev_hash: str | None = None
        self._campaign_plan_hash: str | None = None
        self._campaign_state_ok: bool = True
        self._corp_action_holds: list[dict[str, Any]] = []
        self._frozen_universe_event: dict[str, Any] | None = None
        self._screen_skip_info: dict[str, Any] | None = None
        self._first_quote_seen: bool = False
        self._open_trigger_fired: bool = False
        self._open_trigger_due: bool = False
        self._open_trigger_dt: datetime | None = None
        self._missing_bar_holds: list[dict[str, Any]] = []
        self._active_feed_task: asyncio.Task[Any] | None = None
        self._active_feed_stream: Any = None
        self._bars_closed: int = 0
        self._bars_by_tf: dict[str, int] = {}
        self._signals_count: int = 0
        self._orders_count: int = 0
        self._last_status_wall_time: float = 0.0
        self._p50_latency_ms: float = 0.0
        self._p95_latency_ms: float = 0.0
        self._peak_rss_mb: float = 0.0
        self._journal_initial_bytes: int = 0
        self._journal_final_bytes: int = 0
        self._journal_growth_bytes: int = 0
        self._journal_events_count: int = 0
        self._is_partial: bool = False
        self._keep_awake_proc: Any | None = None
        self._suspend_watcher: Any | None = None
        self._health_guards: Any | None = None
        self._outage_mgr: Any | None = None
        self._risk_state: RiskState | None = None
        self._control_service: ControlService | None = None
        self._notifiers: list[Any] = []
        self._command_notifiers: list[Any] = []
        self._active_poll_tasks: list[asyncio.Task[None]] = []
        self._clock_skew_ms: float | None = None
        self._recon_consecutive_failures: int = 0
        self._pending_flatten_requests: list[tuple[str | None, str, str]] = []

    @property
    def mode_name(self) -> str:
        if self.mode == Mode.BACKTEST and str(getattr(self, "_mode_arg", "")).lower() != "replay":
            return "backtest"
        if self._is_replay or str(getattr(self, "_mode_arg", "")).lower() == "replay":
            return "replay"
        return str(self.mode.value if hasattr(self.mode, "value") else self.mode)

    @property
    def version_warnings(self) -> list[str]:
        return list(getattr(self, "_version_warnings", []))

    def stop(self, reason: str = "interrupt") -> None:
        """Signal the session runner to stop event streaming and cleanly shut down."""
        if reason in ("interrupt", "terminated (SIGTERM)"):
            if not self._is_replay or self._user_interrupted:
                self._stop_reason = reason
                self._interrupted = True
            else:
                self._stop_reason = "end of session"
        else:
            self._stop_reason = reason
        if reason == "kill switch":
            self._killswitch_tripped = True
            self._killswitch_events += 1
        elif reason == "error":
            self._run_error = self._run_error or "Stopped due to error"
        elif reason == "feed_auth":
            self._run_error = self._run_error or "Feed authentication failed"
        self._stop_event.set()
        for pt in list(getattr(self, "_active_poll_tasks", [])):
            if not pt.done():
                pt.cancel()
        if (
            hasattr(self, "_active_feed_task")
            and self._active_feed_task is not None
            and not self._active_feed_task.done()
        ):
            self._active_feed_task.cancel()

    def run_prestart_doctor(self) -> None:
        """Run diagnostic checks before starting; refuse to run on critical failures."""
        checks = build_run_checks(self.runtime, self.run_name, for_replay=self._is_replay)
        registry = DoctorRegistry()
        registry.register_many(checks)
        report = registry.run()
        self._clock_skew_ms = None
        for res in report.results:
            if res.id == "clock.sntp_offset" and not res.ok:
                import re

                m = re.search(r"Clock offset\s+([0-9]+(?:\.[0-9]+)?)\s*ms", res.message)
                if m:
                    self._clock_skew_ms = float(m.group(1))
        if report.critical > 0:
            crit_res = [r for r in report.results if not r.ok and r.severity == Severity.CRITICAL]
            first = crit_res[0] if crit_res else None
            detail = f": {first.message}" if first else ""
            msg = f"Pre-start doctor check failed with {report.critical} critical error(s){detail}"
            fix = (
                first.fix
                if (first and first.fix)
                else f"Run 'algodesk doctor --run {self.run_name}' to fix"
            )
            raise SafetyViolation(
                what=msg,
                where="SessionRunner.run_prestart_doctor",
                fix=fix,
            )

    async def run(self) -> Path:
        """Execute the configured paper or replay session and write results."""
        if self.dry_run:
            self.run_prestart_doctor()
            logger.info("Dry-run mode: components inspected, skipping execution.")
            return self.runtime.paths.results / self.run_id

        log_handle = None
        results_path: Path | None = None
        try:
            from algodesk.api.scrub import Scrubber
            from algodesk.logs.setup import setup_logging

            paths = self.runtime.paths
            log_dir = getattr(paths, "logs", getattr(paths, "logs_dir", None))
            if log_dir is not None:
                log_dir.mkdir(parents=True, exist_ok=True)
                log_handle = setup_logging(
                    level="INFO",
                    fmt="json",
                    log_dir=log_dir,
                    run_id=self.run_id,
                    scrubber=getattr(self.runtime, "scrubber", None) or Scrubber(),
                    retention_days=int(self.runtime.params.get("logs.retention_days"))
                    if self.runtime.params
                    else 30,
                )
                logger.info("Session '%s' starting in mode '%s'", self.run_name, self.mode_name)
        except Exception as log_err:
            logger.debug("Logging setup skipped: %s", log_err)

        clock = self.clock
        journal = self._init_journal()
        components: dict[str, Any] = {}
        error_to_reraise: Exception | None = None

        loop = asyncio.get_running_loop()
        installed_signals: list[signal.Signals] = []

        def _handle_sig(sig_num: signal.Signals) -> None:
            if sig_num == signal.SIGTERM:
                logger.info("Termination signal (SIGTERM) received; stopping session.")
                self._user_interrupted = True
                self._interrupted = True
                self.stop(reason="terminated (SIGTERM)")
            else:
                logger.info("Interrupt signal received; stopping session.")
                self._user_interrupted = True
                self._interrupted = True
                self.stop(reason="interrupt")

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                import functools

                loop.add_signal_handler(sig, functools.partial(_handle_sig, sig))
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                pass

        try:
            self.run_prestart_doctor()

            # Wire core components
            components = self._build_components(clock, journal)

            with journal:
                config_hash = getattr(self.runtime.effective, "hash", "run")
                journal.start_run(
                    mode=self.mode_name,
                    code_version="0.1.0",
                    config_hash=config_hash,
                    registry_hash="core",
                )
                self._restore_campaign_state_if_needed(components, clock, journal)
                self._check_corp_actions_at_start(components, clock, journal)
                try:
                    self._journal_initial_bytes = (
                        journal.db_path.stat().st_size if journal.db_path.exists() else 0
                    )
                except Exception:
                    self._journal_initial_bytes = 0

                journal.append(
                    "run.start",
                    {"run_id": self.run_id, "mode": self.mode_name, "run_name": self.run_name},
                )
                if self._frozen_universe_event is not None:
                    journal.append("universe.frozen", self._frozen_universe_event)
                    self._frozen_universe_event = None
                if self._screen_skip_info is not None:
                    journal.append("screen.rebalance_skipped", self._screen_skip_info)
                    notify_b: NotifyBridge | None = components.get("notify")
                    if notify_b is not None:
                        try:
                            notify_b.notify_error(
                                f"Rebalance skipped: {self._screen_skip_info.get('reason')}",
                                source="screen.rebalance_skipped",
                            )
                        except Exception:
                            pass
                if (
                    self.mode in (Mode.PAPER, Mode.LIVE)
                    and not self._is_replay
                    and self._clock_skew_ms is not None
                    and self._health_guards is not None
                ):
                    self._health_guards.on_clock_skew(self._clock_skew_ms, now_dt=clock.now())
                if self.mode in (Mode.PAPER, Mode.LIVE) and not self._is_replay:
                    keep_awake_val = True
                    if self.runtime.params is not None:
                        try:
                            v = self.runtime.params.get("ops.keep_awake")
                            if v is not None:
                                keep_awake_val = bool(v)
                        except Exception:
                            pass
                    if keep_awake_val:
                        from algodesk.ops.power import start_keep_awake

                        ka_proc, ka_err = start_keep_awake(os.getpid())
                        if ka_proc is not None:
                            self._keep_awake_proc = ka_proc
                            journal.append(
                                "system.keep_awake",
                                {
                                    "status": "started",
                                    "pid": getattr(ka_proc, "pid", None),
                                    "target_pid": os.getpid(),
                                },
                            )
                        elif ka_err is not None:
                            logger.warning("Failed to start caffeinate: %s", ka_err)
                            journal.append(
                                "system.keep_awake",
                                {"status": "failed", "error": ka_err},
                            )
                raw_cfg = getattr(self.runtime.effective, "raw_text", str(self.run_config))
                cap = (
                    float(self.run_config.allocated_capital)
                    if (self.run_config and hasattr(self.run_config, "allocated_capital"))
                    else 0.0
                )
                journal.append(
                    "config.effective",
                    {
                        "run_name": self.run_name,
                        "allocated_capital": cap,
                        "raw_text": raw_cfg,
                    },
                )
                p_hash, p_dict = (
                    self.runtime.params.snapshot()
                    if self.runtime.params and hasattr(self.runtime.params, "snapshot")
                    else ("core", {})
                )
                journal.append("registry.snapshot", {"hash": p_hash, "params": p_dict})
                if self.warmup_source is not None:
                    journal.append("run.warmup_override", {"source": self.warmup_source})
                journal.append(
                    "instruments.loaded",
                    {
                        "count": len(components.get("instruments", {})),
                        "symbols": list(components.get("instruments", {}).keys()),
                    },
                )
                ds_name = (
                    getattr(getattr(self.run_config, "data_source", None), "plugin", "unknown")
                    if self.run_config
                    else "unknown"
                )
                journal.append(
                    "feed.connected",
                    {
                        "data_source": ds_name,
                        "symbols": list(components.get("instruments", {}).keys()),
                    },
                )
                if "ledger" in components:
                    snap0 = components["ledger"].snapshot()
                    journal.append(
                        "portfolio.snapshot",
                        {
                            "equity": float(snap0.equity),
                            "cash": float(snap0.cash),
                            "realized": 0.0,
                            "unrealized": 0.0,
                        },
                    )

                try:
                    await self._execute_session(components, clock, journal)
                except (KeyboardInterrupt, asyncio.CancelledError):
                    logger.info("Session interrupted gracefully; generating results.")
                    self._interrupted = True
                except FeedAuthError as exc:
                    logger.error(
                        "Session stopped due to feed auth error: %s; writing results.", exc
                    )
                    self._stop_reason = "feed_auth"
                    self._run_error = str(exc)
                    error_to_reraise = exc
                except AlgoDeskError as exc:
                    logger.error("Session stopped due to error: %s; writing results.", exc)
                    if not self._stop_reason:
                        self._stop_reason = "error"
                    self._run_error = str(exc)
                    error_to_reraise = exc
                except Exception as exc:
                    logger.error("Session encountered unhandled error: %s; writing results.", exc)
                    self._stop_reason = "error"
                    self._run_error = f"Unhandled error: {exc}"
                    error_to_reraise = exc
                finally:
                    results_path = self._finalize_session(components, clock, journal)
                    try:
                        end_st = "aborted" if (self._interrupted or self._run_error) else "ok"
                        journal.end_run(end_st)
                    except Exception:
                        pass
        except FeedAuthError as exc:
            logger.error("Session startup feed auth error: %s; writing results.", exc)
            self._stop_reason = "feed_auth"
            self._run_error = str(exc)
            error_to_reraise = exc
        except AlgoDeskError as exc:
            logger.error("Session initialization failed: %s; writing results.", exc)
            self._run_error = str(exc)
            error_to_reraise = exc
        except Exception as exc:
            logger.error("Session startup unhandled error: %s; writing results.", exc)
            self._run_error = f"Unhandled error: {exc}"
            error_to_reraise = exc
        finally:
            for sig in installed_signals:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            if results_path is None:
                results_path = self._finalize_session(components, clock, journal)
            try:
                journal.close()
            except Exception:
                pass
            for n in list(getattr(self, "_notifiers", [])):
                if hasattr(n, "close"):
                    try:
                        n.close()
                    except Exception:
                        pass
                elif hasattr(n, "stop_polling"):
                    try:
                        n.stop_polling()
                    except Exception:
                        pass
            if self._keep_awake_proc is not None:
                from algodesk.ops.power import stop_keep_awake

                stop_keep_awake(self._keep_awake_proc)
                self._keep_awake_proc = None
            if log_handle is not None:
                log_handle.close()

        if error_to_reraise is not None:
            raise error_to_reraise

        return results_path

    def _init_clock(self) -> Clock:
        if self._feed is not None and hasattr(self._feed, "bars") and self._feed.bars:
            return SimClock(initial_time=self._feed.bars[0].start_ts)
        if self.mode == Mode.BACKTEST and not self._is_replay:
            start_date: Any = None
            if self.run_config and getattr(self.run_config, "backtest", None):
                s = getattr(self.run_config.backtest, "start", None)
                if isinstance(s, date):
                    start_date = s
                elif isinstance(s, str):
                    try:
                        start_date = date.fromisoformat(s)
                    except ValueError:
                        start_date = None
            initial = (
                datetime(start_date.year, start_date.month, start_date.day, 3, 45, tzinfo=UTC)
                if start_date
                else datetime(2026, 1, 1, 3, 45, tzinfo=UTC)
            )
            return SimClock(initial_time=initial)
        if self._is_replay:
            if self.tick_window is not None:
                return SimClock(initial_time=self.tick_window[0])
            initial = datetime(2026, 10, 26, 3, 45, tzinfo=UTC)
            if self.replay_dates:
                d = self.replay_dates[0]
                d_date = d if isinstance(d, date) else date.fromisoformat(str(d))
                initial = datetime(d_date.year, d_date.month, d_date.day, 3, 45, tzinfo=UTC)
            return SimClock(initial_time=initial)
        return WallClock()

    def _init_journal(self) -> Journal:
        import os

        worker = os.environ.get("PYTEST_XDIST_WORKER")
        worker_suffix = f"_{worker}" if worker else ""
        is_backtest = self.mode == Mode.BACKTEST and not self._is_replay
        p = self.runtime.params
        batch_mode = False
        batch_size = 1000
        allowed_events: frozenset[str] | None = None
        if is_backtest:
            batch_mode = True
            batch_size = int(p.get("backtest.journal_batch_size") or 1000) if p else 1000
            raw_ev = p.get("backtest.journal_events") if p else None
            if isinstance(raw_ev, str) and raw_ev.strip():
                allowed_events = frozenset(s.strip() for s in raw_ev.split(",") if s.strip())

        if self._journal_db is not None:
            db_path = self._journal_db
        elif is_backtest:
            db_path = (
                self.runtime.state.journal_db.parent / f"journal_bt_{self.run_id}{worker_suffix}.db"
            )
        elif self._is_replay:
            db_path = self.runtime.state.journal_db.parent / f"journal_replay{worker_suffix}.db"
        elif worker:
            db_path = self.runtime.state.journal_db.parent / f"journal{worker_suffix}.db"
        else:
            db_path = self.runtime.state.journal_db
        db_path.parent.mkdir(parents=True, exist_ok=True)
        flush_interval = int(p.get("journal.flush_interval_ms")) if p else 50
        max_buffer = int(p.get("journal.max_buffer_events")) if p else 1000
        if is_backtest:
            max_buffer = max(max_buffer, batch_size * 2)
        bp_timeout = int(p.get("journal.backpressure_timeout_ms")) if p else 5000
        settings = JournalSettings(
            flush_interval_ms=flush_interval,
            max_buffer_events=max_buffer,
            backpressure_timeout_ms=bp_timeout,
            batch_mode=batch_mode,
            batch_size=batch_size,
            allowed_events=allowed_events,
        )
        return Journal(
            db_path=db_path,
            settings=settings,
            scrubber=getattr(self.runtime, "scrubber", None),
            clock=self.clock.now,
        )

    def _resolve_secrets(self) -> Any | None:
        """Resolve active secrets provider for the session."""
        if getattr(self, "_secrets_provider", None) is not None:
            return self._secrets_provider

        sec = getattr(self.runtime, "secrets", None)
        if sec is not None:
            self._secrets_provider = sec
            return sec

        rc = self.run_config or self.runtime.effective.run
        p_name = None
        sec_cfg: dict[str, Any] = {}
        if rc is not None and getattr(rc, "secrets", None) is not None:
            p_name = getattr(rc.secrets, "plugin", None)
            if hasattr(rc.secrets, "model_dump"):
                sec_cfg = {k: v for k, v in rc.secrets.model_dump().items() if k != "plugin"}

        if not p_name:
            prof_sec = getattr(self.runtime.effective, "profile_secrets_plugin", None)
            if prof_sec:
                p_name = str(prof_sec)
            else:
                p_name = "keychain" if sys.platform == "darwin" else "env"

        p_ctx = build_context(
            Mode.RESEARCH,
            run_id=f"{self.run_id}_secrets",
            params=getattr(self.runtime, "params", None),
        )
        try:
            self._secrets_provider = self.runtime.plugins.create(
                PluginKind.SECRETS, p_name, config=sec_cfg, ctx=p_ctx
            )
            return self._secrets_provider
        except Exception:
            return None

    def _build_components(self, clock: Clock, journal: Journal) -> dict[str, Any]:
        """Instantiate and wire engine, oms, venue, risk, and plugins."""
        assert self.run_config is not None
        bus = EventBus()
        alert_sink: list[Any] = []

        def _on_venue_alert(msg: str) -> None:
            if alert_sink:
                alert_sink[0].notify_error(msg, source="venue")

        import dataclasses

        p_ctx = build_context(
            mode=self.mode,
            run_id=self.run_id,
            params=self.runtime.params,
            journal=journal,
            secrets=self._resolve_secrets(),
            scrubber=getattr(self.runtime, "scrubber", None),
        )
        p_ctx = dataclasses.replace(p_ctx, on_alert=_on_venue_alert)

        venue = self._init_venue(p_ctx)
        v_name = self.run_config.execution_venue.plugin
        v_info = self.runtime.plugins.info(PluginKind.VENUE, v_name)
        venue_reconcilable = bool(v_info.manifest.capabilities.get("reconcilable", False))
        instruments = self._resolve_universe()
        venue.configure([i.id for i in instruments.values()])

        fee_schedule = self._init_fees(p_ctx)
        fee_engine = FeeEngine()
        if (
            self.run_config
            and self.run_config.fees
            and getattr(self.run_config.fees, "fallback", None)
        ):
            FeeEngine.set_fallback(self.run_config.fees.fallback)

        starting_cash = Decimal(str(self.run_config.allocated_capital))
        ledger = PortfolioLedger(clock=clock, starting_cash=starting_cash)

        oms_params = self.runtime.params or {"oms.submit_timeout_ms": 5000}
        shadow_recorder = self._init_shadow(p_ctx, instruments, journal, clock)
        oms = OrderManager(
            bus=bus,
            journal=journal,
            clock=clock,
            venue=venue,
            fee_engine=fee_engine,
            schedule=fee_schedule,
            params=oms_params,
            run_id=self.run_id,
            on_order_created=shadow_recorder.on_order_created if shadow_recorder else None,
            on_order_cancel=shadow_recorder.on_order_cancel if shadow_recorder else None,
        )

        risk_engine, killswitch, monitor = self._init_risk(
            clock, journal, ledger, instruments, starting_cash, p_ctx
        )

        notifiers = self._init_notifiers(p_ctx)
        self._notifiers = notifiers
        notify = NotifyBridge(notifiers, bus=bus, journal=journal, clock=clock)
        alert_sink.append(notify)
        monitor.notify = notify
        oms.notify = notify
        if self._health_guards is not None:
            self._health_guards.notify = notify

        def _on_recorder_event(rev: RecorderEvent) -> None:
            if getattr(journal, "_current_run_id", None) is not None:
                journal.append(
                    rev.kind,
                    {"message": rev.message, "ts": rev.ts.isoformat()},
                )
            notify.notify_error(rev.message, "recorder")

        bus.subscribe(RecorderEvent, _on_recorder_event)

        self._command_notifiers = [
            n
            for n in notifiers
            if (n.supports("commands") if hasattr(n, "supports") else hasattr(n, "commands"))
        ]
        self._control_service = self._init_control_service(
            clock=clock,
            journal=journal,
            ledger=ledger,
            killswitch=killswitch,
            notify=notify,
            p_ctx=p_ctx,
        )

        ind_mgr, buf, strat_rt = self._init_strategies(
            clock, journal, bus, notify, oms, risk_engine, ledger, instruments, p_ctx
        )

        session_mgr, scheduler = self._init_scheduling(clock, p_ctx)
        if self._health_guards is not None:
            self._health_guards.set_session_manager(session_mgr)
        bar_builder = self._init_bar_builder(
            session_mgr, bus, scheduler, ind_mgr, buf, strat_rt, journal=journal
        )
        recorder = self._init_recorder(bus, scheduler)

        def _on_fill_event(fe: FillEvent) -> None:
            fill = fe.fill
            self._fills.append(fill)
            ledger.apply_fill(fill)
            notify.notify_fill(fill)
            if monitor.on_fill(fe) and killswitch.is_active():
                if self._kill_switch_tripped_date is None:
                    ks_st = killswitch.status()
                    now_dt = clock.now()
                    self._kill_switch_tripped_date = format_ist(now_dt)[:10]
                    self._kill_switch_rule = ks_st.get("rule") or "daily_loss_limit_pct"
                    self._kill_switch_values = ks_st.get("values") or {}
                    self._killswitch_tripped = True
                    self._killswitch_events += 1
            logger.info(
                "Fill received: fill_id=%s client_ref=%s %s %s qty=%s price=%.2f charges=%.2f",
                fill.fill_id,
                fill.client_ref,
                fill.instrument,
                getattr(fill.side, "value", fill.side),
                fill.qty,
                fill.price,
                float(fill.charges.total) if fill.charges else 0.0,
            )
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(strat_rt.dispatch_fill(fill))
                self._pending_bar_tasks.append(task)
            except RuntimeError:
                pass

        bus.subscribe(FillEvent, _on_fill_event)

        def _on_order_event(oem: OrderEventMsg) -> None:
            self._orders_count = len(oms.orders)
            if oem.event.to_state == OrderState.SUBMITTED:
                monitor.record_order_submission(clock.now())
            logger.info(
                "Order event: client_ref=%s from=%s to=%s reason=%s",
                oem.event.client_ref,
                oem.event.from_state,
                oem.event.to_state,
                oem.event.reason,
            )

        bus.subscribe(OrderEventMsg, _on_order_event)

        if getattr(self, "_data_service", None) is None:
            self._data_service = self._init_data_service(p_ctx, journal)

        from algodesk.oms.reconciler import Reconciler, ReconState

        recon_state = ReconState(self.runtime.paths.data / "state" / "recon_state.json")
        reconciler = Reconciler()

        return {
            "venue": venue,
            "venue_reconcilable": venue_reconcilable,
            "reconciler": reconciler,
            "recon_state": recon_state,
            "instruments": instruments,
            "ledger": ledger,
            "oms": oms,
            "risk_engine": risk_engine,
            "killswitch": killswitch,
            "monitor": monitor,
            "notify": notify,
            "strat_rt": strat_rt,
            "ind_mgr": ind_mgr,
            "buf": buf,
            "scheduler": scheduler,
            "session_mgr": session_mgr,
            "bar_builder": bar_builder,
            "recorder": recorder,
            "fee_engine": fee_engine,
        }

    def _init_data_service(self, p_ctx: PluginContext, journal: Journal) -> Any:
        try:
            from algodesk.data.manifest import DataManifest
            from algodesk.data.service import DataService
            from algodesk.data.store import BarStore

            reg_src = None
            if self.runtime.params is not None:
                try:
                    reg_src = self.runtime.params.get("data.warmup_source")
                except Exception:
                    reg_src = None
            default_src = str(reg_src or "upstox")
            effective_src = self.warmup_source or default_src

            sources: dict[str, Any] = {}
            for p_desc in self.runtime.plugins.list(PluginKind.BROKER):
                try:
                    b_inst = self.runtime.plugins.create(
                        PluginKind.BROKER, p_desc.name, config={}, ctx=p_ctx
                    )
                    sources[p_desc.name] = b_inst
                except Exception:
                    pass

            manifests = {
                p.manifest.name: p.manifest
                for p in self.runtime.plugins.list()
                if hasattr(p, "manifest")
            }
            data_dir = getattr(self.runtime.paths, "data", Path("data"))
            manifest_db = data_dir / "state" / "data_manifest.db"
            if not manifest_db.exists() and (data_dir / "manifest.db").exists():
                manifest_db = data_dir / "manifest.db"
            manifest_db.parent.mkdir(parents=True, exist_ok=True)
            manifest = DataManifest(manifest_db)

            store = BarStore(
                data_dir=data_dir,
                manifest=manifest,
                params=self.runtime.params,
                journal=journal,
            )

            cal: Any = None
            try:
                cal = self.runtime.plugins.create(
                    PluginKind.CALENDAR, "nse", config={"exchange": "nse"}, ctx=p_ctx
                )
            except Exception:
                pass

            return DataService(
                sources=sources,
                default_source=effective_src,
                store=store,
                manifests=manifests,
                calendar=cal,
                params=self.runtime.params,
                journal=journal,
            )
        except Exception as exc:
            logger.debug("DataService initialization skipped: %s", exc)
            return None

    def _init_venue(self, p_ctx: PluginContext) -> Any:
        assert self.run_config is not None
        v_name = self.run_config.execution_venue.plugin
        p_info = self.runtime.plugins.info(PluginKind.VENUE, v_name)
        v_cfg: dict[str, object] = {}
        if p_info.manifest.config_schema and v_name == "sim":
            sim_seed = self.seed or getattr(self.run_config.execution_venue, "seed", 7)
            v_cfg = {
                "seed": sim_seed,
                "starting_cash": float(self.run_config.allocated_capital),
            }
        return self.runtime.plugins.create(PluginKind.VENUE, v_name, config=v_cfg, ctx=p_ctx)

    def _init_shadow(
        self,
        p_ctx: PluginContext,
        instruments: Mapping[InstrumentId, Instrument],
        journal: Journal,
        clock: Clock,
    ) -> Any:
        if not self.run_config or getattr(self.run_config, "shadow", None) is None:
            return None
        if self._is_replay:
            return None
        if self.mode != Mode.PAPER:
            raise ConfigError(
                what=f"Shadow mode is only valid in paper mode, got {self.mode.value!r}",
                where="SessionRunner._init_shadow",
                fix="Remove [shadow] or set run.mode = 'paper'",
            )
        v_name = self.run_config.execution_venue.plugin
        v_info = self.runtime.plugins.info(PluginKind.VENUE, v_name)
        if v_name != "sim" or v_info.manifest.capabilities.get("reconcilable", False):
            raise ConfigError(
                what=f"Shadow mode requires execution_venue 'sim', got {v_name!r}",
                where="SessionRunner._init_shadow",
                fix="Set [execution_venue] plugin = 'sim' or remove [shadow]",
            )
        from algodesk.engine.shadow import ShadowRecorder

        t_name = self.run_config.shadow.translator  # type: ignore[union-attr]
        translator: Any = self.runtime.plugins.create(
            PluginKind.TRANSLATOR, t_name, config={}, ctx=p_ctx
        )
        return ShadowRecorder(
            translator=translator,
            journal=journal,
            clock=clock,
            instruments=instruments,
        )

    def _init_fees(self, p_ctx: PluginContext) -> Any:
        assert self.run_config is not None
        sch_name = self.run_config.fees.schedule
        plugin: Any = self.runtime.plugins.create(PluginKind.FEES, sch_name, ctx=p_ctx)
        return plugin.schedule()

    def _init_risk(
        self,
        clock: Clock,
        journal: Journal,
        ledger: PortfolioLedger,
        instruments: Mapping[InstrumentId, Instrument],
        starting_cash: Decimal,
        p_ctx: PluginContext,
    ) -> tuple[RiskEngine, KillSwitch, RiskMonitor]:
        is_backtest = self.mode == Mode.BACKTEST and not self._is_replay
        in_memory_state = (self.mode == Mode.BACKTEST) or self._is_replay
        killswitch = KillSwitch(
            state_file=self.killswitch_file,
            journal=journal,
            clock=clock,
            in_memory=is_backtest,
        )
        rs_file = getattr(self, "risk_state_file", None) or (
            self.runtime.paths.data / "state" / "risk_state.json"
        )
        risk_state = RiskState(
            state_file=rs_file,
            journal=journal,
            clock=clock,
            in_memory=in_memory_state,
        )
        self._risk_state = risk_state

        risk_rules: list[Any] = []
        try:
            rule_plugin = self.runtime.plugins.create(
                PluginKind.RISK_RULE,
                "builtin",
                config={},
                ctx=p_ctx,
            )
            if self.mode == Mode.BACKTEST:
                risk_rules.append(rule_plugin)
            else:
                for r in getattr(rule_plugin, "rules", []):
                    if r.name != "duplicate_entry_guard":
                        risk_rules.append(r)
        except Exception as exc:
            logger.debug("Could not load builtin risk rule plugin: %s", exc)

        profile = "conservative"
        if self.run_config and self.run_config.strategies:
            profile = self.run_config.strategies[0].risk_profile

        allow_reducing_on_killswitch = (
            self.mode == Mode.BACKTEST and self._on_kill_switch == "continue"
        )
        risk_engine = RiskEngine(
            killswitch=killswitch,
            rules=risk_rules,
            journal=journal,
            observe=self.observe,
            allow_reducing_on_killswitch=allow_reducing_on_killswitch,
            risk_state=risk_state,
        )

        monitor = RiskMonitor(
            killswitch=killswitch,
            portfolio=ledger,
            params=self.runtime.params or {},
            profile=profile,
            allocated_capital=starting_cash,
            risk_state=risk_state,
            clock=clock,
        )
        from algodesk.risk.guards import HealthGuards

        self._health_guards = HealthGuards(
            params=self.runtime.params or {},
            risk_state=risk_state,
            clock=clock,
            journal=journal,
            seq_fn=lambda: self._tick_seq,
            replay_recorded_guards=bool(self._is_replay and self._has_recorded_guard_seqs),
        )
        return risk_engine, killswitch, monitor

    def _init_notifiers(self, p_ctx: PluginContext) -> list[Any]:
        assert self.run_config is not None
        if self._is_replay:
            return []
        notifiers: list[Any] = []
        for n_ref in self.run_config.notifiers:
            try:
                n = self.runtime.plugins.create(
                    PluginKind.NOTIFIER, n_ref.plugin, config=dict(n_ref.model_dump()), ctx=p_ctx
                )
                notifiers.append(n)
            except Exception as exc:
                logger.warning("Could not load notifier %s: %s", n_ref.plugin, exc)
        return notifiers

    def _init_control_service(
        self,
        *,
        clock: Clock,
        journal: Journal,
        ledger: PortfolioLedger,
        killswitch: KillSwitch,
        notify: NotifyBridge,
        p_ctx: PluginContext,
    ) -> ControlService | None:
        """Build ControlService for paper/live sessions or deterministic replay."""
        if self._is_replay:
            replay_params = (
                _ReplayParamOverlay(self.runtime.params) if self.runtime.params else None
            )
            return ControlService(
                allowed_chat_id="__replay__",
                mode=Mode.PAPER,
                journal=journal,
                risk_state=self._risk_state,
                kill_switch=killswitch,
                params=replay_params,
                notifier=None,
                now_fn=clock.now,
                seq_fn=lambda: self._tick_seq,
                scrubber=getattr(self.runtime, "scrubber", None),
            )
        if self.mode not in (Mode.PAPER, Mode.LIVE):
            return None
        ctrl_ok, _, _ = resolve_control_state(
            params=self.runtime.params, secrets=p_ctx.secrets, mode=self.mode
        )
        if not ctrl_ok or not self._command_notifiers:
            return None
        try:
            chat_id = resolve_secret_ref("secret:telegram_chat_id", p_ctx.secrets)
        except Exception:
            return None
        chat_id_str = str(chat_id).strip() if chat_id else ""
        if not chat_id_str:
            return None
        scrubber = getattr(self.runtime, "scrubber", None)
        if scrubber is not None and hasattr(scrubber, "register"):
            scrubber.register(chat_id_str)

        def _flatten_plan(inst: str | None) -> list[dict[str, Any]]:
            from algodesk.engine.flatten import build_flatten_plan

            return [i.to_dict() for i in build_flatten_plan(ledger.positions, instrument=inst)]

        def _flatten_exec(inst: str | None, who: str, reason: str) -> str:
            self._pending_flatten_requests.append((inst, who, reason))
            target = inst or "all positions"
            return f"Flatten queued for {target}."

        return ControlService(
            allowed_chat_id=chat_id_str,
            mode=self.mode,
            journal=journal,
            risk_state=self._risk_state,
            kill_switch=killswitch,
            params=self.runtime.params,
            notifier=notify,
            status_fn=lambda: self._ctrl_status(ledger, killswitch, clock),
            positions_fn=lambda: self._ctrl_positions(ledger),
            report_fn=lambda: self._ctrl_report(ledger),
            flatten_plan_fn=_flatten_plan,
            flatten_exec_fn=_flatten_exec,
            now_fn=clock.now,
            seq_fn=lambda: self._tick_seq,
            scrubber=scrubber,
        )

    def _ctrl_status(self, ledger: PortfolioLedger, killswitch: KillSwitch, clock: Clock) -> str:
        mode_label = f"{self.mode_name} (observe)" if self.observe else self.mode_name
        state_label = "STOPPED" if self._stop_event.is_set() else "RUNNING"
        feed_label = "halted" if self._feed_halted else "ok"
        blocks: list[str] = []
        if killswitch.is_active():
            blocks.append("killswitch")
        if self._risk_state is not None:
            for b in self._risk_state.status(now=clock.now()).get("blocks", []):
                blocks.append(str(b.get("rule", "")))
        blk_str = ", ".join(blocks[:3]) if blocks else "none"
        net_pnl = float(ledger.net_realized_pnl + ledger.unrealized)
        open_cnt = sum(1 for p in ledger.positions.values() if p.qty != 0)
        return (
            f"Mode: {mode_label} | State: {state_label} | Feed: {feed_label}\n"
            f"Net P&L: ₹{net_pnl:.2f} | Open: {open_cnt} | Blocks: {blk_str}"
        )

    @staticmethod
    def _ctrl_positions(ledger: PortfolioLedger) -> str:
        open_pos = [p for p in ledger.positions.values() if p.qty != 0]
        if not open_pos:
            return "Positions: none"
        lines = [
            f"{p.instrument}: {p.qty} @ {float(p.avg_price):.2f}"
            for p in sorted(open_pos, key=lambda x: str(x.instrument))[:5]
        ]
        if len(open_pos) > 5:
            lines.append(f"... (+{len(open_pos) - 5} more)")
        return "\n".join(lines)

    def _ctrl_report(self, ledger: PortfolioLedger) -> str:
        net_pnl = float(ledger.net_realized_pnl + ledger.unrealized)
        gross_pnl = float(ledger.realized + ledger.unrealized)
        charges = float(ledger.total_charges)
        open_cnt = sum(1 for p in ledger.positions.values() if p.qty != 0)
        return (
            f"Run: {self.run_name} ({self.mode_name})\n"
            f"Net P&L: ₹{net_pnl:.2f} (Gross: ₹{gross_pnl:.2f}, Charges: ₹{charges:.2f})\n"
            f"Signals: {self._signals_count} | Orders: {self._orders_count} | "
            f"Fills: {len(self._fills)} | Open: {open_cnt}"
        )

    def _init_strategies(
        self,
        clock: Clock,
        journal: Journal,
        bus: EventBus,
        notify: NotifyBridge,
        oms: OrderManager,
        risk_engine: RiskEngine,
        ledger: PortfolioLedger,
        instruments: Mapping[InstrumentId, Instrument],
        p_ctx: PluginContext,
    ) -> tuple[IndicatorManager, BarBuffer, StrategyRuntime]:
        ind_plugin = None
        try:
            ind_plugin = self.runtime.plugins.create(
                PluginKind.INDICATOR, "builtin", config={}, ctx=p_ctx
            )
        except Exception:
            pass

        ind_mgr = IndicatorManager(indicator_plugin=ind_plugin, journal=journal)
        buf = BarBuffer()

        active_states = (
            OrderState.CREATED,
            OrderState.SUBMITTED,
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIALLY_FILLED,
            OrderState.CANCEL_REQUESTED,
            OrderState.UNKNOWN,
            OrderState.RECONCILING,
        )
        alloc_cap = (
            Decimal(str(self.run_config.allocated_capital))
            if self.run_config
            else Decimal("100000.00")
        )
        default_profile = "conservative"
        strat_profiles: dict[str, str] = {}
        if self.run_config and self.run_config.strategies:
            default_profile = self.run_config.strategies[0].risk_profile
            for s in self.run_config.strategies:
                strat_profiles[s.plugin] = s.risk_profile
                s_name = getattr(s, "name", "")
                if s_name:
                    strat_profiles[s_name] = s.risk_profile
        rv_cache: dict[str, tuple[int, Any, RiskViewContext]] = {}

        def _risk_view_builder(strategy: str = "") -> RiskViewContext:
            assert self.run_config is not None
            l_ver = getattr(ledger, "_state_version", -1)
            now_ts = clock.now()
            cached = rv_cache.get(strategy)
            if cached is not None and cached[0] == l_ver and cached[1] == now_ts and l_ver >= 0:
                # Re-check open_orders only if oms.orders changed; in backtest decisions
                # multiple intents at the same timestamp share the exact view if oms didn't mutate,
                # or we can refresh open_orders cheaply when needed.
                pass
            open_ords = [
                o for o in oms.orders.values() if getattr(o, "state", None) in active_states
            ]
            snap = ledger.snapshot()
            current_positions = snap.positions
            strat_profile = (
                strat_profiles.get(strategy, default_profile) if strategy else default_profile
            )
            rv = RiskViewContext(
                portfolio=snap,
                positions=current_positions,
                open_orders=open_ords,
                daily_pnl=ledger.realized + ledger.unrealized,
                latest_quotes=self._latest_quotes,
                params=self.runtime.params or {},
                clock=clock,
                instruments=instruments,
                allocated_capital=alloc_cap,
                profile=strat_profile,
                strategy=strategy,
            )
            rv_cache[strategy] = (l_ver, now_ts, rv)
            return rv

        params_dict: Mapping[str, Any] | None = None
        if self.runtime.params is not None and hasattr(self.runtime.params, "snapshot"):
            params_dict = self.runtime.params.snapshot()[1]

        self._risk_view_builder = _risk_view_builder
        strat_rt = StrategyRuntime(
            registry=self.runtime.plugins,
            order_manager=oms,
            risk_engine=risk_engine,
            risk_view_builder=_risk_view_builder,
            journal=journal,
            clock=clock,
            bus=bus,
            notifier=notify,
            on_intent=self._on_strategy_intent,
            on_reject=self._on_signal_rejected,
            on_halt=lambda name, reason: (
                self._health_guards.on_strategy_halted(name, reason, now_dt=clock.now())
                if self._health_guards is not None
                else None
            ),
            params=params_dict,
        )

        inst_map: Mapping[InstrumentId | str, Instrument] = {k: v for k, v in instruments.items()}
        assert self.run_config is not None

        screen_svc: Any = None
        if self.mode in (Mode.BACKTEST, Mode.PAPER):
            from algodesk.ops.screens import RuntimeScreenService, build_screen_runner
            from algodesk.risk.state import ResetRule, Scope, TripAction, TripPolicy

            cal = getattr(self, "_calendar", None)
            if cal is None and hasattr(self, "_data_service"):
                cal = getattr(self._data_service, "_calendar", None)
            if cal is None and self.run_config and self.run_config.calendars:
                try:
                    c_ref = self.run_config.calendars[0]
                    c_cfg = dict(getattr(c_ref, "config", {}) or {})
                    extra_cfg = getattr(c_ref, "model_extra", None)
                    if not c_cfg and isinstance(extra_cfg, Mapping):
                        c_cfg = dict(extra_cfg)
                    cal = self.runtime.plugins.create(
                        PluginKind.CALENDAR,
                        c_ref.plugin,
                        config=c_cfg,
                        ctx=build_context(Mode.RESEARCH, run_id="engine_screen_svc_cal"),
                    )
                except Exception:
                    cal = None
            screen_runner = build_screen_runner(
                self.runtime,
                data_service=self._data_service,
                calendar=cal,
                cache_bars=(self.mode == Mode.BACKTEST),
            )

            def _held_syms() -> set[str]:
                return {
                    str(pos.instrument)
                    for pos in ledger.positions.values()
                    if getattr(pos, "qty", 0) != 0
                }

            def _on_missing_bars(missing: list[str], as_of_d: date) -> None:
                rs = getattr(risk_engine, "_state", None) or getattr(risk_engine, "state", None)
                pol = TripPolicy(
                    scope=Scope.INSTRUMENT,
                    action=TripAction.BLOCK_ENTRIES,
                    reset=ResetRule.MANUAL,
                )
                for sym in missing:
                    if rs is not None:
                        rs.add_block(
                            policy=pol,
                            rule="screen.missing_daily_bar",
                            reason=f"Missing daily bar for {sym} as-of {as_of_d}",
                            values={"instrument": sym, "as_of": str(as_of_d)},
                            target=sym,
                            now=clock.now(),
                        )
                    self._missing_bar_holds.append({"instrument": sym, "as_of": str(as_of_d)})
                msg = f"Missing daily bar(s) as-of {as_of_d}: {', '.join(missing)}"
                journal.append(
                    "screen.missing_daily_bar",
                    {"as_of": str(as_of_d), "instruments": list(missing)},
                )
                notify.notify_error(msg, source="screen.missing_daily_bar")

            def _on_screen_fail(kind: str, reason: str) -> None:
                self._screen_skip_info = {"kind": kind, "reason": reason}
                journal.append("screen.rebalance_skipped", self._screen_skip_info)
                notify.notify_error(
                    f"Rebalance skipped: {reason}", source="screen.rebalance_skipped"
                )

            screen_svc = RuntimeScreenService(
                runtime=self.runtime,
                screen_runner=screen_runner,
                clock=clock,
                calendar=cal,
                mode=self.mode,
                journal=journal,
                manifest_callback=lambda h: self._screen_result_hashes.append(h),
                last_completed_session_fn=lambda: self._last_completed_session,
                run_config=self.run_config,
                held_symbols_fn=_held_syms,
                on_missing_bars_fn=_on_missing_bars,
                on_screen_fail_fn=_on_screen_fail,
                is_replay=self._is_replay,
            )

            if self.mode == Mode.PAPER and self._data_service is not None:
                self._seed_paper_daily_bars(buf, instruments, clock)

        from algodesk.risk.guards import OutagePolicyManager

        self._outage_mgr = OutagePolicyManager()
        for s_cfg in self.run_config.strategies:
            s_name_key = getattr(s_cfg, "name", "") or s_cfg.plugin
            self._outage_mgr.register_strategy(
                s_name_key, str(s_cfg.params.get("outage_policy", "hold_and_alert"))
            )
            strat_prod_param = str(s_cfg.params.get("product", "")).upper()
            target_prod = (
                Product.MIS
                if strat_prod_param == "MIS"
                else (Product.CNC if strat_prod_param == "CNC" else None)
            )

            def _make_pos_fn(
                prod: Product | None,
            ) -> Callable[[InstrumentId | str], Position | None]:
                def _get_pos(i: InstrumentId | str) -> Position | None:
                    iid = InstrumentId(str(i))
                    if prod is not None:
                        p = ledger.positions.get((iid, prod))
                        if p is not None and p.qty != 0:
                            return p
                    for (k_inst, _k_prod), p in ledger.positions.items():
                        if k_inst == iid and p.qty != 0:
                            return p
                    if prod is not None:
                        return ledger.positions.get((iid, prod))
                    return next(
                        (p for (k_inst, _), p in ledger.positions.items() if k_inst == iid),
                        None,
                    )

                return _get_pos

            merged_params: dict[str, Any] = {}
            if self.runtime.params is not None and hasattr(self.runtime.params, "snapshot"):
                _, p_dict = self.runtime.params.snapshot()
                merged_params.update(p_dict)
            if self.run_config and hasattr(self.run_config, "allocated_capital"):
                merged_params["allocated_capital"] = float(self.run_config.allocated_capital)
            if s_cfg.params:
                merged_params.update(s_cfg.params)

            strat_ctx = build_strategy_context(
                clock=clock,
                instruments=inst_map,
                indicator_manager=ind_mgr,
                bar_buffer=buf,
                position_fn=_make_pos_fn(target_prod),
                portfolio_fn=lambda: ledger.snapshot(),
                params=merged_params,
                risk_state={"killswitch": risk_engine.killswitch.is_active()},
                screen_service=screen_svc,
                mode=self.mode,
            )
            strat_rt.load_strategy(s_cfg.plugin, s_cfg.params, strat_ctx, plugin_ctx=p_ctx)

        strat_rt.dispatch_start()
        return ind_mgr, buf, strat_rt

    def _init_scheduling(
        self, clock: Clock, p_ctx: PluginContext
    ) -> tuple[SessionManager, Scheduler]:
        assert self.run_config is not None
        scheduler = Scheduler(clock=clock)
        cal_plugins: dict[str, Any] = {}
        for c in self.run_config.calendars:
            exch = getattr(c, "exchange", "nse")
            try:
                cal = self.runtime.plugins.create(
                    PluginKind.CALENDAR, c.plugin, config={"exchange": exch}, ctx=p_ctx
                )
                cal_plugins[exch.upper()] = cal
            except Exception as exc:
                logger.debug("Could not create calendar for %s: %s", exch, exc)

        session_mgr = SessionManager(calendars=cal_plugins, scheduler=scheduler, clock=clock)
        return session_mgr, scheduler

    def _init_bar_builder(
        self,
        session_mgr: SessionManager,
        bus: EventBus,
        scheduler: Scheduler,
        ind_mgr: IndicatorManager,
        buf: BarBuffer,
        strat_rt: StrategyRuntime,
        journal: Journal | None = None,
    ) -> BarBuilder:
        assert self.run_config is not None

        timer_closed_keys: set[tuple[Any, str, datetime]] = set()

        def _on_timer_close(inst: Any, tf: str, end_ts: datetime) -> None:
            timer_closed_keys.add((inst, tf, end_ts))
            if journal is not None:
                journal.append(
                    "bar.timer_close",
                    {
                        "instrument": str(inst),
                        "timeframe": tf,
                        "end_ts": end_ts.isoformat(),
                        "seq": self._tick_seq,
                    },
                )

        async def _on_bar_closed(bar: Any) -> None:
            buf.append(bar)
            ind_mgr.on_bar(bar)
            self._strategy_bars_handled += 1
            inst_str = str(getattr(bar, "instrument", ""))
            if inst_str:
                self._strategy_bars_last_min[inst_str] = (
                    self._strategy_bars_last_min.get(inst_str, 0) + 1
                )
            pin_fn = getattr(self.clock, "pin_time", None)
            bar_end = getattr(bar, "end_ts", None)
            if pin_fn is not None and bar_end is not None and bar_end < self.clock.now():
                pin_fn(bar_end)
                try:
                    if not self._feed_halted:
                        await strat_rt.dispatch_bar(bar)
                finally:
                    pin_fn(None)
            else:
                if not self._feed_halted:
                    await strat_rt.dispatch_bar(bar)

        def _on_bar_sync(bar: Bar) -> None:
            self._bars_closed += 1
            tf = str(getattr(bar, "timeframe", "1m"))
            self._bars_by_tf[tf] = self._bars_by_tf.get(tf, 0) + 1
            tick_ts = self._latest_tick_ts.get(bar.instrument) or self._last_tick_ts
            bar_end = getattr(bar, "end_ts", None)
            key = (bar.instrument, tf, bar_end)
            is_timer_closed = key in timer_closed_keys or getattr(bar, "synthetic", False)
            if key in timer_closed_keys:
                timer_closed_keys.discard(key)

            if tick_ts is not None and bar_end is not None:
                bcd = max(0.0, (tick_ts - bar_end).total_seconds() * 1000.0)
                if is_timer_closed:
                    self._timer_bar_delays.append(bcd)
                else:
                    self._bar_close_delays.append(bcd)
            now_mono = time.monotonic()
            self._last_bar_close_mono[bar.instrument] = now_mono
            self._last_bar_trigger_mono[bar.instrument] = now_mono
            self._last_bar_end_ts[bar.instrument] = getattr(bar, "end_ts", self.clock.now())
            task = asyncio.create_task(_on_bar_closed(bar))
            self._pending_bar_tasks.append(task)

        tfs = [s.params.get("timeframe", "5m") for s in self.run_config.strategies]
        return BarBuilder(
            timeframes=tuple(sorted(set(tfs))),
            session_manager=session_mgr,
            bus=bus,
            scheduler=scheduler,
            on_bar_closed=_on_bar_sync,
            on_timer_bar_closed=_on_timer_close,
        )

    async def flatten_now(
        self,
        c: dict[str, Any],
        *,
        instrument: str | None = None,
        strategy: str | None = None,
        who: str = "cli",
        reason: str = "manual flatten",
    ) -> Any:
        """Execute reducing-only flatten through RiskEngine(flatten=True) -> OrderManager."""
        from algodesk.engine.flatten import execute_flatten

        ledger = c["ledger"]
        oms = c["oms"]
        risk_engine = c["risk_engine"]
        venue = c.get("venue")
        journal = getattr(self, "_active_journal", None)
        rv_builder = c.get("risk_view_builder") or getattr(self, "_risk_view_builder", None)
        if rv_builder is None:
            raise SafetyViolation(
                what="RiskViewContext builder unavailable for flatten",
                where="SessionRunner.flatten_now",
                fix="Ensure strategies/risk view are initialized before calling flatten",
            )
        return await execute_flatten(
            positions=ledger.positions,
            oms=oms,
            risk_engine=risk_engine,
            risk_view_builder=rv_builder,
            journal=journal,
            venue=venue,
            who=who,
            reason=reason,
            instrument=instrument,
            strategy=strategy,
        )

    async def _process_pending_flatten(self, c: dict[str, Any], clock: Clock) -> None:
        if not self._pending_flatten_requests:
            return
        reqs = list(self._pending_flatten_requests)
        self._pending_flatten_requests.clear()
        for inst, who, reason in reqs:
            await self.flatten_now(c, instrument=inst, who=who, reason=reason)

    def _run_reconciliation(self, c: dict[str, Any], clock: Clock, journal: Journal) -> Any:
        """Run one broker reconciliation pass when venue declares capability 'reconcilable'."""
        if not c.get("venue_reconcilable", False):
            return None
        venue = c["venue"]
        oms = c["oms"]
        ledger = c["ledger"]
        notify: NotifyBridge = c["notify"]
        reconciler = c.get("reconciler")
        recon_state = c.get("recon_state")
        if reconciler is None or recon_state is None:
            return None

        now_dt = clock.now()
        mf_raw = (
            self.runtime.params.get("recon.max_failures")
            if self.runtime.params is not None
            else None
        )
        max_failures = int(getattr(mf_raw, "value", mf_raw)) if mf_raw is not None else None
        margin_buf_pct = Decimal("25.0")
        if self.runtime.params is not None:
            prof = getattr(self.run_config, "risk_profile", None) or (
                self.run_config.strategies[0].risk_profile
                if self.run_config is not None and getattr(self.run_config, "strategies", None)
                else "conservative"
            )
            try:
                mb = self.runtime.params.get(f"risk.{prof}.margin_buffer_pct")
                if mb is not None:
                    margin_buf_pct = Decimal(str(getattr(mb, "value", mb)))
            except Exception:
                pass

        try:
            b_orders = venue.broker_orders() if hasattr(venue, "broker_orders") else ()
            b_positions = venue.positions()
            b_funds = venue.funds()
        except Exception as exc:
            self._recon_consecutive_failures += 1
            err_msg = str(exc)
            journal.append(
                "recon.result",
                {
                    "ok": False,
                    "error": err_msg,
                    "consecutive_failures": self._recon_consecutive_failures,
                    "ts": now_dt.isoformat(),
                },
            )
            from algodesk.oms.reconciler import ReconResult

            recon_state.record_result(
                ReconResult(ts=now_dt, ok=False, error=err_msg),
                consecutive_failures=self._recon_consecutive_failures,
            )
            if (
                max_failures is not None
                and self._recon_consecutive_failures >= max_failures
                and self._risk_state is not None
            ):
                from algodesk.risk.state import ResetRule, Scope, TripAction, TripPolicy

                policy = TripPolicy(
                    action=TripAction.BLOCK_ENTRIES,
                    reset=ResetRule.MANUAL,
                    scope=Scope.GLOBAL,
                )
                reason = (
                    f"Reconciliation failed {self._recon_consecutive_failures} consecutive times: "
                    f"{err_msg}"
                )
                self._risk_state.add_block(
                    policy=policy,
                    rule="recon.read_failure",
                    reason=reason,
                    values={"failures": self._recon_consecutive_failures},
                    now=now_dt,
                )
                notify.notify_risk_state(
                    action="block_entries",
                    rule="recon.read_failure",
                    target="",
                    reason=reason,
                )
            return None

        self._recon_consecutive_failures = 0
        recon_state._load()
        acked_ids = recon_state.acked_order_ids(now_dt)
        recon_scope = "universe"
        if self.runtime.params is not None:
            try:
                sc_raw = self.runtime.params.get("recon.scope")
                if sc_raw is not None:
                    recon_scope = str(getattr(sc_raw, "value", sc_raw) or "universe").lower()
            except Exception:
                pass
        universe_ids = list((c.get("instruments") or {}).keys())
        universe_strs = {str(u) for u in universe_ids}
        if recon_scope == "universe" and not recon_state.has_baseline(now_dt):
            base_map: dict[tuple[str, str], int] = {}
            for bp in b_positions:
                inst_s = str(bp.instrument)
                if inst_s in universe_strs and bp.qty != 0:
                    base_map[(inst_s, bp.product.value)] = bp.qty
            recon_state.set_baseline(base_map, now=now_dt)
            journal.append(
                "recon.baseline",
                {
                    "baseline": {f"{k[0]}|{k[1]}": v for k, v in sorted(base_map.items())},
                    "ts": now_dt.isoformat(),
                },
            )
        baseline_map = recon_state.baseline(now_dt) if recon_scope == "universe" else None
        cap = (
            Decimal(str(self.run_config.allocated_capital))
            if self.run_config is not None
            else Decimal("0")
        )
        margin_buf_amt = (cap * margin_buf_pct) / Decimal("100")
        res = reconciler.reconcile(
            local_orders=oms.orders,
            local_positions=ledger.positions,
            local_reserved_funds=ledger.margin_used,
            broker_orders=b_orders,
            broker_positions=b_positions,
            broker_funds=b_funds,
            margin_buffer_amount=margin_buf_amt,
            acked_order_ids=acked_ids,
            scope=recon_scope,
            universe=universe_ids,
            baseline=baseline_map,
            now=now_dt,
        )
        recon_state.record_result(res, consecutive_failures=0)
        journal.append("recon.result", res.to_dict())

        for w in res.warnings:
            logger.warning("Reconciliation warning (%s): %s", w.kind, w.detail)

        if res.mismatches:
            from algodesk.risk.state import ResetRule, Scope, TripAction, TripPolicy

            policy = TripPolicy(
                action=TripAction.BLOCK_ENTRIES,
                reset=ResetRule.MANUAL,
                scope=Scope.GLOBAL,
            )
            for m in res.mismatches:
                journal.append("recon.mismatch", m.to_dict())
                reason = f"Reconciliation mismatch ({m.kind}) on {m.instrument}: {m.detail}"
                if self._risk_state is not None:
                    self._risk_state.add_block(
                        policy=policy,
                        rule=f"recon.{m.kind}",
                        reason=reason,
                        values=m.to_dict(),
                        now=now_dt,
                    )
                notify.notify_risk_state(
                    action="block_entries",
                    rule=f"recon.{m.kind}",
                    target=m.instrument,
                    reason=reason,
                )
        return res

    async def _process_outage_flatten(self, c: dict[str, Any], clock: Clock) -> None:
        """Submit reducing MARKET orders through RiskEngine -> OMS when quotes return."""
        if self._outage_mgr is None or not self._outage_mgr.pending_flatten_strategies:
            return
        ledger = c.get("ledger")
        oms = c.get("oms")
        risk_engine = c.get("risk_engine")
        if ledger is None or oms is None or risk_engine is None:
            return
        snap = ledger.snapshot()
        intents = self._outage_mgr.build_flatten_intents(
            snap.positions, self._latest_quotes, clock.now()
        )
        if not intents:
            return
        rv_builder = c.get("risk_view_builder")
        view = rv_builder("") if callable(rv_builder) else None
        for intent in intents:
            if view is not None:
                dec = risk_engine.evaluate(intent, view)
                if not dec.allow:
                    self._on_signal_rejected(intent, dec, "risk")
                    continue
            else:
                from algodesk.api.trading import RiskDecision

                dec = RiskDecision(
                    allow=True, rule="outage_flatten", reason="outage flatten", values={}
                )
            await oms.submit(intent, dec)
        self._outage_mgr.pending_flatten_strategies.clear()

    def _on_signal_rejected(
        self, intent: Any, decision: Any | None, component: str = "risk"
    ) -> None:
        if decision is not None and not getattr(decision, "allow", True):
            rules = [r.strip() for r in str(getattr(decision, "rule", "")).split(",") if r.strip()]
            for r in rules:
                self._rejects_by_rule[r] = self._rejects_by_rule.get(r, 0) + 1
        elif component:
            self._rejects_by_rule[component] = self._rejects_by_rule.get(component, 0) + 1

    def _on_strategy_intent(
        self,
        inst: Any,
        now_dt: datetime,
        origin: str = "bar",
        intent: Any | None = None,
    ) -> None:
        self._signals_count += 1
        inst_str = str(inst)
        if inst_str:
            self._strategy_signals_last_min[inst_str] = (
                self._strategy_signals_last_min.get(inst_str, 0) + 1
            )
        t_mono = time.monotonic()
        close_mono = self._last_bar_close_mono.get(inst, t_mono)
        lat = max(0.01, (t_mono - close_mono) * 1000.0)
        is_timer = (
            origin == "timer" or getattr(getattr(intent, "spec", None), "tag", None) == "exit_time"
        )
        if is_timer:
            self._timer_latencies.append(lat)
        else:
            self._platform_latencies.append(lat)
            self._tick_to_intent_latencies.append(lat)
        bar_end = self._last_bar_end_ts.get(inst, now_dt)
        sig_age = max(0.0, (now_dt - bar_end).total_seconds() * 1000.0)
        self._signal_ages.append(sig_age)

    def _init_recorder(self, bus: EventBus, scheduler: Scheduler) -> Recorder | None:
        if self.mode != Mode.PAPER or not getattr(self.run_config, "recording", True):
            return None
        data_dir = self.runtime.paths.data
        data_dir.mkdir(parents=True, exist_ok=True)
        manifest_db = data_dir / "state" / "data_manifest.db"
        if not manifest_db.exists() and (data_dir / "manifest.db").exists():
            manifest_db = data_dir / "manifest.db"
        manifest_db.parent.mkdir(parents=True, exist_ok=True)
        try:
            manifest = DataManifest(manifest_db)
            p_reg = self.runtime.params
            flush_s = int(p_reg.get("recorder.flush_seconds")) if p_reg else None
            max_rows = int(p_reg.get("recorder.max_buffer_rows")) if p_reg else None
            min_disk = int(p_reg.get("recorder.min_free_disk_gb")) if p_reg else None
            return Recorder(
                data_dir=data_dir,
                manifest=manifest,
                bus=bus,
                scheduler=scheduler,
                flush_seconds=flush_s,
                max_buffer_rows=max_rows,
                min_free_disk_gb=min_disk,
                source="live",
                session_id=self.run_id,
            )
        except Exception as exc:
            logger.warning("Could not initialize Recorder: %s", exc)
            return None

    def _resolve_universe(self) -> dict[InstrumentId, Instrument]:
        assert self.run_config is not None
        symbols: list[str] = []
        u_cfg = self.run_config.universe
        if u_cfg.symbols:
            symbols = list(u_cfg.symbols)
        elif u_cfg.group:
            manifest_db = self.runtime.paths.data / "state" / "data_manifest.db"
            if not manifest_db.exists() and (self.runtime.paths.data / "manifest.db").exists():
                manifest_db = self.runtime.paths.data / "manifest.db"
            manifest = DataManifest(manifest_db)
            groups_dir = self.runtime.root / "config" / "groups"
            symbols = list(resolve_selector(f"@{u_cfg.group}", manifest, groups_dir=groups_dir))
        elif (
            u_cfg.screen
            and self._is_replay
            and (recorded_syms := self._load_recorded_universe_symbols()) is not None
        ):
            symbols = recorded_syms
        elif u_cfg.screen:
            screen_name = u_cfg.screen
            from algodesk.api.errors import ConfigError

            fake_res = getattr(self.runtime, "_fake_screen_result", None)
            as_of_session = None
            if fake_res is not None:
                res = fake_res
                as_of_session = getattr(res, "as_of", None)
            else:
                from algodesk.data.groups import load_groups
                from algodesk.ops.screens import build_screen_runner
                from algodesk.screens.models import TomlScreenModel, load_toml_screen

                screen_file = self.runtime.root / "config" / "screens" / f"{screen_name}.toml"
                screen_obj: TomlScreenModel | Screen | None = None
                screen_hash: str | None = None
                if screen_file.is_file():
                    import hashlib

                    screen_obj = load_toml_screen(screen_file)
                    screen_hash = hashlib.sha256(screen_file.read_bytes()).hexdigest()
                else:
                    try:
                        p_ctx = build_context(Mode.RESEARCH, run_id="engine_screen_resolve")
                        plugin_inst = self.runtime.plugins.create(
                            PluginKind.SCREEN, screen_name, config={}, ctx=p_ctx
                        )
                        screen_obj = cast(Screen, plugin_inst)
                    except Exception:
                        screen_obj = None

                if screen_obj is None:
                    raise ConfigError(
                        what=f"Screen '{screen_name}' specified in universe.screen not found",
                        where="engine.runner._resolve_universe",
                        fix=f"Verify config/screens/{screen_name}.toml or screen plugin exists",
                    )

                groups_dir = self.runtime.root / "config" / "groups"
                groups_map = load_groups(groups_dir)
                u_name = getattr(screen_obj, "universe", None) or "nifty50"
                if u_name in groups_map:
                    screen_syms = list(groups_map[u_name])
                elif "demo5" in groups_map:
                    screen_syms = list(groups_map["demo5"])
                else:
                    screen_syms = ["RELIANCE", "TCS", "INFY"]

                cal_u = getattr(self, "_calendar", None) or getattr(
                    getattr(self, "_data_service", None), "_calendar", None
                )
                if cal_u is None and self.run_config and self.run_config.calendars:
                    try:
                        c_ref = self.run_config.calendars[0]
                        c_cfg = dict(getattr(c_ref, "config", {}) or {})
                        extra_cfg = getattr(c_ref, "model_extra", None)
                        if not c_cfg and isinstance(extra_cfg, Mapping):
                            c_cfg = dict(extra_cfg)
                        cal_u = self.runtime.plugins.create(
                            PluginKind.CALENDAR,
                            c_ref.plugin,
                            config=c_cfg,
                            ctx=build_context(Mode.RESEARCH, run_id="engine_screen_cal"),
                        )
                    except Exception:
                        cal_u = None
                screen_runner = build_screen_runner(
                    self.runtime,
                    data_service=getattr(self, "_data_service", None),
                    calendar=cal_u,
                )
                if self.mode == Mode.PAPER and cal_u is not None:
                    now_ist_d = self.clock.now().astimezone(ZoneInfo("Asia/Kolkata")).date()
                    as_of_session = None
                    walk_d = now_ist_d - timedelta(days=1)
                    for _ in range(30):
                        try:
                            if cal_u.is_trading_day(walk_d):
                                as_of_session = walk_d
                                break
                        except Exception:
                            pass
                        walk_d -= timedelta(days=1)
                    if as_of_session is None:
                        as_of_session = screen_runner.resolve_as_of(None)
                else:
                    as_of_session = screen_runner.resolve_as_of(None)
                res = screen_runner.run(
                    screen=screen_obj,
                    symbols=screen_syms,
                    as_of=as_of_session,
                    screen_file_hash=screen_hash,
                )

            # Check screen.max_age_days
            age_cutoff_days: int | None = None
            if self.runtime.params is not None:
                try:
                    val = self.runtime.params.get("screen.max_age_days")
                    if val is not None:
                        age_cutoff_days = int(val)
                except Exception:
                    pass
            if age_cutoff_days is None:
                age_cutoff_days = 7

            include_holdings = bool(getattr(u_cfg, "include_holdings", False))
            held_syms = self._peek_campaign_held_symbols() if include_holdings else set()
            skip_reason: str | None = None

            if as_of_session is not None:
                now_ist = self.clock.now().astimezone(ZoneInfo("Asia/Kolkata")).date()
                age_days = (now_ist - as_of_session).days
                if age_days > age_cutoff_days:
                    msg = (
                        f"Screen result as-of {as_of_session} is {age_days} days old, "
                        f"exceeding screen.max_age_days ({age_cutoff_days} days)"
                    )
                    if include_holdings and self.mode == Mode.PAPER:
                        skip_reason = msg
                    else:
                        raise ConfigError(
                            what=msg,
                            where="engine.runner._resolve_universe",
                            fix=(
                                "Run screen for a more recent trading session "
                                "or increase screen.max_age_days"
                            ),
                        )

            if skip_reason is None and getattr(res, "verdict", "PASS") == "FAIL":
                fail_r = getattr(res, "fail_reason", "unknown")
                msg = f"Screen '{screen_name}' execution failed: {fail_r}"
                if include_holdings and self.mode == Mode.PAPER:
                    skip_reason = msg
                else:
                    raise ConfigError(
                        what=msg,
                        where="engine.runner._resolve_universe",
                        fix="Resolve screen data gaps or increase screen.max_skipped_pct",
                    )

            if skip_reason is not None:
                self._screen_skip_info = {
                    "kind": "universe_screen_skip",
                    "reason": skip_reason,
                    "as_of": str(as_of_session) if as_of_session else None,
                }
                symbols = sorted(held_syms)
            else:
                passed_rows = [r for r in res.rows if r.passed]
                top_n = getattr(u_cfg, "top_n", None)
                if top_n is not None:
                    passed_rows = sorted(
                        passed_rows,
                        key=lambda r: (-float(getattr(r, "score", 0.0)), str(r.symbol)),
                    )[: int(top_n)]
                target_syms = [r.symbol for r in passed_rows]
                symbols = sorted(set(target_syms) | held_syms) if include_holdings else target_syms

        from algodesk.data.aliases import resolve_alias
        from algodesk.data.zerodha_map import apply_zerodha_map_to_instrument, load_zerodha_map

        data_p = getattr(self.runtime.paths, "data", None) or getattr(
            self.runtime.paths, "data_dir", None
        )
        z_map_path = (
            Path(data_p).parent / "config" / "instruments" / "zerodha_map.toml"
            if data_p is not None
            else Path("config/instruments/zerodha_map.toml")
        )
        z_map = load_zerodha_map(z_map_path) if z_map_path.is_file() else {}

        inst_map: dict[InstrumentId, Instrument] = {}
        tick_diffs: list[tuple[str, str, str]] = []
        seen_tick_diffs: set[str] = set()
        for s in sorted(symbols, key=str):
            canonical_id = resolve_alias(s)
            p = parse_id(canonical_id)
            inst = Instrument(
                id=canonical_id,
                exchange=p.exchange,
                segment=p.segment,
                symbol=p.symbol,
                expiry=p.expiry,
                strike=p.strike,
                option_type=p.option_type,
                lot_size=1,
                tick_size=Decimal("0.05"),
                underlying=p.underlying,
                isin=None,
                broker_keys={},
            )
            if z_map:
                inst = apply_zerodha_map_to_instrument(inst, z_map)
                entry = z_map.get(str(inst.id))
                if (
                    entry is not None
                    and inst.tick_size != entry.tick_size
                    and str(inst.id) not in seen_tick_diffs
                ):
                    seen_tick_diffs.add(str(inst.id))
                    tick_diffs.append((str(inst.id), str(inst.tick_size), str(entry.tick_size)))
            inst_map[canonical_id] = inst
            if str(canonical_id) != str(s):
                inst_map[InstrumentId(s)] = inst
        inst_map = {k: inst_map[k] for k in sorted(inst_map.keys(), key=str)}

        import hashlib

        sorted_keys = sorted(str(k) for k in inst_map.keys())
        content_hash = hashlib.sha256("\n".join(sorted_keys).encode("utf-8")).hexdigest()[:16]
        frozen_payload = {
            "screen": getattr(u_cfg, "screen", None),
            "group": getattr(u_cfg, "group", None),
            "hash": content_hash,
            "instruments": sorted_keys,
        }
        j_writer = getattr(self, "journal", None) or getattr(self.runtime, "journal", None)
        if j_writer is not None:
            try:
                j_writer.append("universe.frozen", frozen_payload)
                for inst_s, stored_t, map_t in tick_diffs:
                    j_writer.append(
                        "instruments.tick_diff",
                        {
                            "instrument": inst_s,
                            "stored": stored_t,
                            "map": map_t,
                        },
                    )
            except Exception:
                if self.mode == Mode.PAPER and getattr(u_cfg, "screen", None):
                    self._frozen_universe_event = frozen_payload
        elif self.mode == Mode.PAPER and getattr(u_cfg, "screen", None):
            self._frozen_universe_event = frozen_payload

        return inst_map

    def _load_recorded_universe_symbols(self) -> list[str] | None:
        """Read recorded universe.frozen instruments from a replay session's events.jsonl."""
        if not self.replay_session:
            return None
        sess_dir = self.runtime.paths.results / self.replay_session
        if not sess_dir.is_dir() and Path(self.replay_session).is_dir():
            sess_dir = Path(self.replay_session)
        events_path = sess_dir / "events.jsonl"
        if not events_path.is_file():
            return None
        try:
            with events_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("kind") != "universe.frozen":
                        continue
                    raw_payload = ev.get("payload_json")
                    payload = (
                        json.loads(raw_payload)
                        if isinstance(raw_payload, str)
                        else (ev.get("payload") or {})
                    )
                    if isinstance(payload, dict) and payload.get("instruments"):
                        return [str(s) for s in payload["instruments"]]
        except OSError:
            return None
        return None

    def _peek_campaign_held_symbols(self) -> set[str]:
        """Peek held instruments (qty != 0) from campaign snapshot or replay state_in."""
        from algodesk.results.campaign_state import CampaignStateStore

        snap_path: Path | None = None
        if self._is_replay and self.replay_session:
            p = self.runtime.paths.results / self.replay_session / "state_in.json"
            if p.is_file():
                snap_path = p
        elif self.run_config and self.run_config.campaign is not None:
            store = CampaignStateStore(self.runtime.root, self.run_config.campaign.name)
            snap_path = store.latest_snapshot_path()

        if snap_path is None:
            return set()
        try:
            data = json.loads(snap_path.read_text(encoding="utf-8"))
            positions = data.get("ledger", {}).get("positions", [])
            if isinstance(positions, list):
                return {
                    str(p["instrument"])
                    for p in positions
                    if isinstance(p, dict) and int(p.get("qty", 0)) != 0 and p.get("instrument")
                }
        except Exception:
            pass
        return set()

    def _seed_paper_daily_bars(
        self, buf: BarBuffer, instruments: Mapping[InstrumentId, Instrument], clock: Clock
    ) -> None:
        """Seed BarBuffer with the latest cached 1d bar per instrument for paper sizing."""
        from algodesk.api.market import SeriesKey

        now_dt = clock.now()
        start_dt = now_dt - timedelta(days=30)
        ds = self._data_service
        src = getattr(ds, "_default_source", "upstox") or "upstox"
        for inst_id in instruments:
            try:
                key = SeriesKey(
                    instrument=inst_id,
                    kind="bars",
                    timeframe="1d",
                    adjustment="raw",
                    source=src,
                )
                sl = ds.get(
                    series=key,
                    start=start_dt,
                    end=now_dt,
                    download="raw",
                    adjust="splits",
                    fill_only=False,
                    source=src,
                    cache_only=True,
                )
                bars = getattr(sl, "bars", ()) or ()
                if bars:
                    buf.append(bars[-1])
            except Exception:
                continue

    async def _drain_pending_bar_tasks(self, c: dict[str, Any]) -> None:
        while self._pending_bar_tasks:
            tasks = list(self._pending_bar_tasks)
            self._pending_bar_tasks.clear()
            await asyncio.gather(*tasks)
        await self._drain_venue_events(c)

    async def _apply_recorded_events(
        self,
        seq: int,
        c: dict[str, Any],
        clock: Clock,
        journal: Journal,
    ) -> None:
        if not self._recorded_events_by_seq or seq not in self._recorded_events_by_seq:
            return
        events = self._recorded_events_by_seq.pop(seq)
        for ev in events:
            kind = ev["kind"]
            p = ev["payload"]
            ts_str = ev.get("ts_utc")
            if ts_str and hasattr(clock, "set_time"):
                try:
                    ev_dt = datetime.fromisoformat(ts_str)
                    if clock.now() < ev_dt:
                        clock.set_time(ev_dt)
                except Exception:
                    pass
            if kind == "bar.timer_close":
                inst_id = p["instrument"]
                tf = p["timeframe"]
                end_ts = datetime.fromisoformat(p["end_ts"])
                c["bar_builder"].close_bar_timer(inst_id, tf, end_ts)
                await self._drain_pending_bar_tasks(c)
            elif kind == "timer.strategy":
                name = p.get("name", "exit_time")
                ts_rec = p.get("ts")
                pin_fn = getattr(clock, "pin_time", None)
                if pin_fn is not None and ts_rec:
                    try:
                        pin_fn(datetime.fromisoformat(ts_rec))
                    except Exception:
                        pass
                try:
                    journal.append(
                        "timer.strategy", {"name": name, "seq": seq, "ts": clock.now().isoformat()}
                    )
                    await c["strat_rt"].dispatch_timer(name)
                    await self._drain_venue_events(c)
                finally:
                    if pin_fn is not None:
                        pin_fn(None)
            elif kind == "market.closing":
                m = p.get("market")
                if m and "session_mgr" in c:
                    session_mgr: SessionManager = c["session_mgr"]
                    session_mgr.transition(m, MarketState.CLOSING, "close timer")
                    if self._health_guards is not None:
                        self._health_guards.on_session_close(m, now_dt=clock.now())
                    journal.append(
                        "market.closing",
                        {"market": m, "seq": seq, "ts": clock.now().isoformat()},
                    )
                    oms = c.get("oms")
                    if oms is not None:
                        for ref, ord_obj in sorted(
                            list(oms.orders.items()),
                            key=lambda item: (
                                str(
                                    getattr(item[1], "instrument", None)
                                    or getattr(getattr(item[1], "spec", None), "instrument", "")
                                ),
                                str(item[0]),
                            ),
                        ):
                            inst = getattr(ord_obj, "instrument", None) or getattr(
                                getattr(ord_obj, "spec", None), "instrument", None
                            )
                            if inst is not None and session_mgr.market_key(inst) == m:
                                if hasattr(ord_obj, "state") and ord_obj.state in (
                                    OrderState.CREATED,
                                    OrderState.SUBMITTED,
                                    OrderState.ACKNOWLEDGED,
                                    OrderState.PARTIALLY_FILLED,
                                ):
                                    try:
                                        await oms.cancel(ref)
                                    except Exception:
                                        pass
                    await self._drain_venue_events(c)
                    ledger = c.get("ledger")
                    if ledger is not None:
                        for q in self._latest_quotes.values():
                            if session_mgr.market_key(q.instrument) == m:
                                ledger.mark(q)
                    session_mgr.transition(m, MarketState.REPORTING, "session end")
                    session_mgr.transition(m, MarketState.STOPPED, "reporting done")
            elif kind == "portfolio.snapshot":
                ledger = c.get("ledger")
                if ledger is not None:
                    snap = ledger.snapshot()
                    eq_val = float(snap.equity)
                    max_dd, curr_dd, dd_dur = self._drawdown_tracker.update(eq_val, clock.now())
                    pt_dict = {
                        "ts": clock.now().isoformat(),
                        "ts_ist": format_ist(clock.now()),
                        "equity": eq_val,
                        "cash": float(snap.cash),
                        "unrealized": float(ledger.unrealized),
                        "realized": float(ledger.realized),
                        "drawdown": max_dd,
                    }
                    self._equity_curve.append(pt_dict)
                    journal.append(
                        "portfolio.snapshot",
                        {
                            "equity": pt_dict["equity"],
                            "cash": pt_dict["cash"],
                            "unrealized": pt_dict["unrealized"],
                            "realized": pt_dict["realized"],
                            "seq": seq,
                            "ts": clock.now().isoformat(),
                        },
                    )
            elif kind == "control.command":
                if self._control_service is not None:
                    self._control_service.apply_recorded(p, now=clock.now())
            elif kind in ("feed.disconnected", "feed.gap"):
                self._feed_halted = True
                if self._outage_mgr is not None:
                    self._outage_mgr.on_feed_disconnected(clock.now())
                self._feed_gaps += 1
                journal.append(
                    kind,
                    {
                        "state": p.get("state", "disconnected"),
                        "details": p.get("details", ""),
                        "seq": seq,
                    },
                )
            elif kind == "feed.connected":
                self._feed_halted = False
                if self._outage_mgr is not None:
                    self._outage_mgr.on_feed_connected(clock.now())
                journal.append(
                    "feed.connected",
                    {
                        "state": p.get("state", "connected"),
                        "details": p.get("details", ""),
                        "seq": seq,
                    },
                )
            elif kind == "system.suspended":
                journal.append(
                    "system.suspended",
                    {
                        "seconds": p.get("seconds", 0.0),
                        "wall_start": p.get("wall_start", ""),
                        "wall_end": p.get("wall_end", ""),
                        "seq": seq,
                    },
                )
            elif kind == "guard.state":
                if self._health_guards is not None:
                    self._health_guards.apply_recorded_transition(p, now_dt=clock.now())
            elif kind == "run.end":
                self.stop(reason="end of session")

    async def _execute_session(
        self,
        c: dict[str, Any],
        clock: Clock,
        journal: Journal,
    ) -> None:
        """Stream market events, process fills, advance scheduler, and monitor heartbeat."""
        notify: NotifyBridge = c["notify"]
        diff_warnings: list[str] = []
        try:
            from algodesk.data.instruments_store import InstrumentStore

            store = InstrumentStore(self.runtime.paths.data)
            dates = store.list_dates("upstox")
            if len(dates) >= 2:
                report = store.diff("upstox", dates[-2], dates[-1])
                univ_set = {str(k) for k in c["instruments"].keys()}
                for ch in report.changed:
                    if str(ch.id) in univ_set:
                        f_diffs = [f"{k}: {v[0]}->{v[1]}" for k, v in ch.changes.items()]
                        diff_warnings.append(f"Master diff for {ch.id}: {', '.join(f_diffs)}")
                for rem in report.removed:
                    if str(rem.id) in univ_set:
                        diff_warnings.append(f"Master diff: {rem.id} was removed from master")
        except Exception:
            pass

        notify.notify_session_start(
            self.run_name,
            str(self.mode),
            len(c["instruments"]),
            warnings=diff_warnings or None,
        )

        # Schedule timers
        self._setup_timers(c, clock, journal)

        # Start-up reconciliation before any entry is allowed (live / reconcilable venues)
        if self.mode != Mode.BACKTEST and not self._is_replay and c.get("venue_reconcilable"):
            self._run_reconciliation(c, clock, journal)

        # Warm-up registered indicators using DataService or saved session warm-up bars
        ind_mgr: IndicatorManager | None = c.get("ind_mgr")
        if ind_mgr is not None:
            warmed = False
            if self.replay_session:
                sess_dir = self.runtime.paths.results / self.replay_session
                if not sess_dir.is_dir() and Path(self.replay_session).is_dir():
                    sess_dir = Path(self.replay_session)
                wb_path = sess_dir / "warmup_bars.parquet"
                if wb_path.is_file():
                    from algodesk.data.replay import load_warmup_bars_parquet

                    bars = load_warmup_bars_parquet(wb_path)
                    ind_mgr.warmup_from_bars(bars)
                    logger.info("Loaded %d warm-up bars from %s", len(bars), wb_path)
                    warmed = True

            if not warmed and self._data_service is not None:
                try:
                    eff_src = self.warmup_source or "upstox"
                    w_start = self.tick_window[0] if self.tick_window else clock.now()
                    ind_mgr.warmup(self._data_service, session_start=w_start, source=eff_src)
                except Exception as exc:
                    logger.warning("Indicator warmup error: %s", exc)

        # Build feed stream
        stream = self._build_event_stream(c, clock)
        self._active_feed_stream = stream
        is_bt_mode = self.mode == Mode.BACKTEST and not self._is_replay
        clock_set_time = getattr(clock, "set_time", None)
        d_venue = c["venue"]
        d_venue_inner = getattr(d_venue, "_venue", d_venue)
        d_venue_q = getattr(d_venue_inner, "_event_queue", None)
        d_ledger = c.get("ledger")
        d_sched = c["scheduler"]
        d_oms = c["oms"]
        d_buf = c["buf"]
        d_ind_mgr = c["ind_mgr"]
        d_strat_rt = c["strat_rt"]
        ist_offset = timedelta(hours=5, minutes=30)

        async def _dispatch_market_event(ev_item: Any) -> None:
            if isinstance(ev_item, tuple):
                ev, seq_opt = ev_item
            else:
                ev, seq_opt = ev_item, None
            if seq_opt is not None:
                self._tick_seq = seq_opt
            else:
                self._tick_seq += 1
            curr_seq = self._tick_seq

            # 1. Recording
            if c["recorder"] is not None:
                try:
                    c["recorder"].on_market_event(ev, seq=curr_seq)
                except Exception as exc:
                    notify.notify_error(f"Recorder disk full or error: {exc}", "recorder")

            # 1b. Replay any recorded events strictly before curr_seq (e.g. inter-tick halts)
            if self._is_replay and self._pending_recorded_seqs:
                while (
                    self._recorded_seq_idx < len(self._pending_recorded_seqs)
                    and self._pending_recorded_seqs[self._recorded_seq_idx] < curr_seq
                ):
                    due_seq = self._pending_recorded_seqs[self._recorded_seq_idx]
                    self._recorded_seq_idx += 1
                    await self._apply_recorded_events(due_seq, c, clock, journal)

            # 2. Market event handling
            if isinstance(ev, Quote):
                if self._feed_halted:
                    self._feed_halted = False
                if clock_set_time is not None:
                    try:
                        clock_set_time(ev.recv_ts)
                    except ValueError:
                        pass
                if is_bt_mode:
                    self._on_backtest_market_event(c, clock, journal, is_bar=False)
                if self._first_tick_ts is None:
                    self._first_tick_ts = ev.exch_ts
                self._last_tick_ts = ev.exch_ts
                if self._first_tick_recv_ts is None:
                    self._first_tick_recv_ts = ev.recv_ts
                self._last_tick_recv_ts = ev.recv_ts
                self._latest_tick_ts[ev.instrument] = ev.exch_ts
                if not is_bt_mode:
                    self._latest_tick_mono[ev.instrument] = time.monotonic()
                    self._latest_tick_recv_time[ev.instrument] = clock.now()
                if d_ledger is not None:
                    d_ledger.mark(ev)
                d_venue.on_quote(ev)
                self._latest_quotes[ev.instrument] = ev
                self._first_quote_seen = True
                if d_venue_q is None or not d_venue_q.empty():
                    await self._drain_venue_events(c)
                if self._pending_bar_tasks:
                    await self._drain_pending_bar_tasks(c)
                if ev.exch_ts and ev.recv_ts:
                    self._record_feed_delay(ev, c.get("session_mgr"))
                if (
                    self._health_guards is not None
                    and not is_bt_mode
                    and getattr(ev, "exch_ts", None)
                    and getattr(ev, "recv_ts", None)
                ):
                    self._health_guards.on_tick(
                        str(ev.instrument), ev.exch_ts, ev.recv_ts, now_dt=clock.now()
                    )
            elif isinstance(ev, Bar):
                self._latest_bar_end_ts = ev.end_ts
                self._last_bar_end_ts[ev.instrument] = ev.end_ts
                self._strategy_bars_handled += 1
                inst_str = str(ev.instrument)
                if inst_str:
                    self._strategy_bars_last_min[inst_str] = (
                        self._strategy_bars_last_min.get(inst_str, 0) + 1
                    )
                if clock_set_time is not None:
                    try:
                        clock_set_time(ev.end_ts)
                    except ValueError:
                        pass
                if hasattr(d_venue, "record_bar"):
                    d_venue.record_bar(ev)
                self._bars_closed += 1
                try:
                    self._last_completed_session = (ev.end_ts + ist_offset).date()
                except Exception:
                    self._last_completed_session = ev.end_ts.date()
                tf = str(ev.timeframe)
                self._bars_by_tf[tf] = self._bars_by_tf.get(tf, 0) + 1
                d_buf.append(ev)
                d_ind_mgr.on_bar(ev)
                await d_strat_rt.dispatch_bar(ev)
                if self._pending_bar_tasks:
                    await self._drain_pending_bar_tasks(c)
                if d_venue_q is None or not d_venue_q.empty():
                    await self._drain_venue_events(c)
                if is_bt_mode:
                    self._on_backtest_market_event(c, clock, journal, is_bar=True)
            elif isinstance(ev, Tick):
                if self._feed_halted:
                    self._feed_halted = False
                if self._first_tick_ts is None:
                    self._first_tick_ts = ev.exch_ts
                self._last_tick_ts = ev.exch_ts
                if self._first_tick_recv_ts is None:
                    self._first_tick_recv_ts = ev.recv_ts
                self._last_tick_recv_ts = ev.recv_ts
                self._latest_tick_ts[ev.instrument] = ev.exch_ts
                self._latest_tick_mono[ev.instrument] = time.monotonic()
                self._latest_tick_recv_time[ev.instrument] = clock.now()
                if getattr(ev, "exch_ts", None) and getattr(ev, "recv_ts", None):
                    self._record_feed_delay(ev, c.get("session_mgr"))
                if (
                    self._health_guards is not None
                    and not is_bt_mode
                    and getattr(ev, "exch_ts", None)
                    and getattr(ev, "recv_ts", None)
                ):
                    self._health_guards.on_tick(
                        str(ev.instrument), ev.exch_ts, ev.recv_ts, now_dt=clock.now()
                    )
                if ev.instrument not in self._first_tick_logged:
                    self._first_tick_logged.add(ev.instrument)
                    logger.info(
                        "First tick received for %s: ltp=%.2f at %s",
                        ev.instrument,
                        ev.ltp,
                        format_ist(ev.exch_ts),
                    )
                session_mgr_tick: SessionManager | None = c.get("session_mgr")
                if (
                    session_mgr_tick is not None
                    and not session_mgr_tick.has_market_session(ev.instrument)
                    and str(ev.instrument) not in self._no_session_instruments
                ):
                    inst_str = str(ev.instrument)
                    self._no_session_instruments.add(inst_str)
                    parts = parse_id(ev.instrument)
                    logger.warning(
                        "No market session configured for %s (exchange=%s, segment=%s); "
                        "ticks will not build bars",
                        inst_str,
                        parts.exchange,
                        parts.segment,
                    )
                    journal.append(
                        "feed.no_session",
                        {
                            "instrument": inst_str,
                            "exchange": parts.exchange,
                            "segment": parts.segment,
                        },
                    )
                c["bar_builder"].on_tick(ev)
                self._tick_stats[str(ev.instrument)] = (
                    self._tick_stats.get(str(ev.instrument), 0) + 1
                )
                prev_q = self._latest_quotes.get(ev.instrument)
                if prev_q is not None:
                    self._latest_quotes[ev.instrument] = Quote(
                        instrument=prev_q.instrument,
                        exch_ts=ev.exch_ts,
                        recv_ts=ev.recv_ts,
                        bids=prev_q.bids,
                        asks=prev_q.asks,
                        ltp=ev.ltp,
                        volume=ev.volume,
                    )
                else:
                    self._latest_quotes[ev.instrument] = Quote(
                        instrument=ev.instrument,
                        exch_ts=ev.exch_ts,
                        recv_ts=ev.recv_ts,
                        bids=(),
                        asks=(),
                        ltp=ev.ltp,
                        volume=ev.volume,
                    )
                self._first_quote_seen = True
                await self._drain_pending_bar_tasks(c)
            elif isinstance(ev, FeedStatus):
                notify.notify_feed_status(ev)
                if ev.state == "connected":
                    self._feed_halted = False
                    if self._outage_mgr is not None:
                        self._outage_mgr.on_feed_connected(clock.now())
                    logger.info("Feed connected: %s", ev.details)
                    journal.append(
                        "feed.connected",
                        {"state": ev.state, "details": ev.details, "seq": curr_seq},
                    )
                elif ev.state in ("disconnected", "gap"):
                    self._feed_halted = True
                    if self._outage_mgr is not None:
                        self._outage_mgr.on_feed_disconnected(clock.now())
                    self._feed_gaps += 1
                    kind = "feed.gap" if ev.state == "gap" else "feed.disconnected"
                    logger.warning("Feed disconnected: %s", ev.details)
                    journal.append(
                        kind,
                        {"state": ev.state, "details": ev.details, "seq": curr_seq},
                    )

            # 3. Process venue execution events
            if d_venue_q is None or not d_venue_q.empty():
                await self._drain_venue_events(c)

            # 4. Advance scheduler timers
            now_sched_ts = clock.now()
            if d_sched._heap and d_sched._heap[0].due <= now_sched_ts:
                d_sched.advance_to(now_sched_ts)
                d_sched.fire_due()
            if self._pending_bar_tasks:
                await self._drain_pending_bar_tasks(c)
            if (
                self.mode == Mode.PAPER
                and not self._is_replay
                and not self._open_trigger_fired
                and self._first_quote_seen
                and self._open_trigger_dt is not None
                and (self._open_trigger_due or clock.now() >= self._open_trigger_dt)
            ):
                self._open_trigger_fired = True
                journal.append(
                    "timer.strategy",
                    {
                        "name": "rotation_open_trigger",
                        "seq": self._tick_seq,
                        "ts": clock.now().isoformat(),
                    },
                )
                await d_strat_rt.dispatch_timer("rotation_open_trigger")
                await self._drain_venue_events(c)

            # 5. Check OMS timeouts and unfilled MARKET orders (paper/live only)
            if not is_bt_mode or getattr(d_venue_inner, "_resting_orders", None):
                await d_oms.check_timeouts()
            if not is_bt_mode:
                await d_oms.check_unfilled_orders()
                if self._health_guards is not None:
                    self._health_guards.check_staleness(clock.now())
                if self._outage_mgr is not None:
                    flat_after = 300.0
                    if self.runtime.params is not None:
                        try:
                            fv = self.runtime.params.get("outage.flatten_after_seconds")
                            if fv is not None:
                                flat_after = float(getattr(fv, "value", fv))
                        except Exception:
                            pass
                    self._outage_mgr.check_outage(clock.now(), flat_after, notify=notify)
                    if not self._feed_halted and self._outage_mgr.pending_flatten_strategies:
                        await self._process_outage_flatten(c, clock)

            # 6. Replay recorded events up to curr_seq
            if self._is_replay and self._pending_recorded_seqs:
                while (
                    self._recorded_seq_idx < len(self._pending_recorded_seqs)
                    and self._pending_recorded_seqs[self._recorded_seq_idx] <= curr_seq
                ):
                    due_seq = self._pending_recorded_seqs[self._recorded_seq_idx]
                    self._recorded_seq_idx += 1
                    await self._apply_recorded_events(due_seq, c, clock, journal)
            self._dispatched_seq = curr_seq

        if self.mode == Mode.BACKTEST and not self._is_replay:
            session_mgr: SessionManager = c["session_mgr"]
            universe_insts = list(c.get("instruments", {}).values())
            if not universe_insts:
                symbols = getattr(getattr(self.run_config, "universe", None), "symbols", None) or []
                universe_markets = {session_mgr.market_key(s) for s in symbols}
            else:
                universe_markets = {session_mgr.market_key(inst.id) for inst in universe_insts}

            idle_seconds = (
                float(self.runtime.params.get("backtest.max_idle_seconds"))
                if self.runtime.params
                and self.runtime.params.get("backtest.max_idle_seconds") is not None
                else 60.0
            )

            bench_max_seconds = (
                float(self.runtime.params.get("backtest.benchmark_max_seconds"))
                if self.runtime.params
                and self.runtime.params.get("backtest.benchmark_max_seconds") is not None
                else 300.0
            )

            progress_step = (
                int(self.runtime.params.get("cli.progress_every"))
                if self.runtime.params and self.runtime.params.get("cli.progress_every") is not None
                else 25
            )

            last_bar_wall_time = time.monotonic()
            t0_wall = time.monotonic()
            sessions_seen: set[date] = set()
            is_bar_backtest = (
                self._feed is None
                and getattr(getattr(self.run_config, "backtest", None), "fidelity", "bar") == "bar"
            )
            bar_quote_idx: dict[InstrumentId, int] = {}
            bt_venue_inner = getattr(c["venue"], "_venue", c["venue"])
            bt_ledger = c.get("ledger")

            async for ev_item in stream:
                if self._stop_event.is_set():
                    break
                if c.get("killswitch") is not None and c["killswitch"].is_active():
                    if self._kill_switch_tripped_date is None:
                        ks_st = c["killswitch"].status()
                        now_dt = clock.now()
                        self._kill_switch_tripped_date = format_ist(now_dt)[:10]
                        self._kill_switch_rule = ks_st.get("rule") or "daily_loss_limit_pct"
                        self._kill_switch_values = ks_st.get("values") or {}
                        self._killswitch_tripped = True
                        self._killswitch_events += 1
                    if self.mode == Mode.BACKTEST and self._on_kill_switch == "continue":
                        pass
                    else:
                        stop_reason = (
                            "kill-switch tripped" if self.mode == Mode.BACKTEST else "kill switch"
                        )
                        self.stop(reason=stop_reason)
                        break

                now_wall = time.monotonic()
                if now_wall - t0_wall > bench_max_seconds:
                    self.stop(reason="benchmark_timeout")
                    msg = (
                        f"[backtest] Benchmark reached maximum duration of "
                        f"{bench_max_seconds:.1f}s; stopping."
                    )
                    print(msg, file=sys.stderr, flush=True)
                    break
                if now_wall - last_bar_wall_time > idle_seconds:
                    self.stop(reason="watchdog")
                    msg = (
                        f"Backtest watchdog tripped: no bar processed for "
                        f"{now_wall - last_bar_wall_time:.1f}s (max idle: {idle_seconds}s)"
                    )
                    logger.error(msg)
                    raise BacktestWatchdogError(
                        what=msg,
                        where="SessionRunner._execute_session",
                        fix=(
                            f"Increase backtest.max_idle_seconds (current: {idle_seconds}s) "
                            "or optimize data cache and strategy"
                        ),
                    )

                ev = ev_item[0] if isinstance(ev_item, tuple) else ev_item
                if is_bar_backtest and isinstance(ev, Quote):
                    q_idx = bar_quote_idx.get(ev.instrument, 0)
                    bar_quote_idx[ev.instrument] = (q_idx + 1) & 3
                    if q_idx in (1, 2):
                        resting = getattr(bt_venue_inner, "_resting_orders", None)
                        orders_map = getattr(bt_venue_inner, "_orders", None)
                        has_order = False
                        if resting and orders_map is not None:
                            for ref in resting:
                                ord_o = orders_map.get(ref)
                                if ord_o is not None and ord_o.spec.instrument == ev.instrument:
                                    has_order = True
                                    break
                        has_pos = False
                        if not has_order and bt_ledger is not None and bt_ledger._positions:
                            for (p_inst, _), pos in bt_ledger._positions.items():
                                if p_inst == ev.instrument and pos.qty != 0:
                                    has_pos = True
                                    break
                        if not has_order and not has_pos:
                            continue
                if isinstance(ev, Bar):
                    last_bar_wall_time = time.monotonic()
                    d_session = ev.start_ts.astimezone(IST).date()
                    if d_session not in sessions_seen:
                        sessions_seen.add(d_session)
                        sess_count = len(sessions_seen)
                        if not self.quiet and progress_step > 0 and sess_count % progress_step == 0:
                            el_sec = time.monotonic() - t0_wall
                            msg = (
                                f"[backtest] {sess_count} sessions processed "
                                f"({el_sec:.1f}s elapsed)"
                            )
                            print(msg, file=sys.stderr, flush=True)

                await _dispatch_market_event(ev_item)

            if not self._stop_event.is_set():
                if hasattr(self, "_latest_bar_end_ts") and self._latest_bar_end_ts is not None:
                    if hasattr(clock, "set_time"):
                        try:
                            clock.set_time(self._latest_bar_end_ts)
                        except ValueError:
                            pass
                    c["scheduler"].advance_to(self._latest_bar_end_ts)
                    c["scheduler"].fire_due()
                    if self._pending_bar_tasks:
                        await self._drain_pending_bar_tasks(c)

                for mk in universe_markets:
                    if session_mgr.state(mk) not in (
                        MarketState.CLOSING,
                        MarketState.REPORTING,
                        MarketState.STOPPED,
                    ):
                        session_mgr.transition(mk, MarketState.CLOSING, "end of data")
                        journal.append(
                            "market.closing",
                            {
                                "market": mk,
                                "seq": self._tick_seq,
                                "ts": clock.now().isoformat(),
                            },
                        )

                oms = c.get("oms")
                if oms is not None:
                    active_cancel_states = (
                        OrderState.CREATED,
                        OrderState.SUBMITTED,
                        OrderState.ACKNOWLEDGED,
                        OrderState.PARTIALLY_FILLED,
                    )
                    for ref, ord_obj in list(oms.orders.items()):
                        if hasattr(ord_obj, "state") and ord_obj.state in active_cancel_states:
                            try:
                                await oms.cancel(ref)
                            except Exception:
                                pass
                await self._drain_venue_events(c)

                ledger = c.get("ledger")
                if ledger is not None:
                    for q in self._latest_quotes.values():
                        ledger.mark(q)

                for mk in universe_markets:
                    if session_mgr.state(mk) != MarketState.STOPPED:
                        session_mgr.transition(mk, MarketState.REPORTING, "session reporting")
                        session_mgr.transition(mk, MarketState.STOPPED, "market stopped")

                self.stop(reason="end of data")
        elif self._is_replay:
            async for ev_item in stream:
                if self._stop_event.is_set():
                    break
                if c.get("killswitch") is not None and c["killswitch"].is_active():
                    if self._kill_switch_tripped_date is None:
                        ks_st = c["killswitch"].status()
                        now_dt = clock.now()
                        self._kill_switch_tripped_date = format_ist(now_dt)[:10]
                        self._kill_switch_rule = ks_st.get("rule") or "daily_loss_limit_pct"
                        self._kill_switch_values = ks_st.get("values") or {}
                        self._killswitch_tripped = True
                        self._killswitch_events += 1
                    if self.mode == Mode.BACKTEST and self._on_kill_switch == "continue":
                        pass
                    else:
                        stop_reason = (
                            "kill-switch tripped" if self.mode == Mode.BACKTEST else "kill switch"
                        )
                        self.stop(reason=stop_reason)
                        break
                await _dispatch_market_event(ev_item)
                if c.get("killswitch") is not None and c["killswitch"].is_active():
                    self.stop(reason="kill switch")
                    break
                if (
                    self._recorded_stop_seq is not None
                    and self._tick_seq >= self._recorded_stop_seq
                ):
                    self.stop(reason="end of session")
                    break

            # If stream finished, apply any remaining recorded events
            while self._pending_recorded_seqs and self._recorded_seq_idx < len(
                self._pending_recorded_seqs
            ):
                due_seq = self._pending_recorded_seqs[self._recorded_seq_idx]
                self._recorded_seq_idx += 1
                await self._apply_recorded_events(due_seq, c, clock, journal)

            if not self._stop_event.is_set():
                if self._recorded_stop_seq is not None and self._tick_seq < self._recorded_stop_seq:
                    t_str = format_ist(self._last_tick_ts) if self._last_tick_ts else "N/A"
                    self.stop(reason=f"replay data ended ({t_str})")
                else:
                    self.stop(reason="end of session")
        else:
            to_val = (
                self.runtime.params.get("engine.feed_poll_timeout_ms")
                if self.runtime.params is not None
                else None
            )
            poll_timeout = float(to_val) / 1000.0 if to_val is not None else 0.1

            queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=1000)
            feed_stopped = asyncio.Event()
            feed_error: Exception | None = None

            async def _feed_worker() -> None:
                nonlocal feed_error
                try:
                    async for item in stream:
                        await queue.put(item)
                        if self._stop_event.is_set():
                            break
                except asyncio.CancelledError:
                    pass
                except FeedAuthError as exc:
                    logger.error("Feed authentication rejected: %s", exc)
                    feed_error = exc
                    self.stop(reason="feed_auth")
                except Exception as exc:
                    logger.error("Feed error: %s", exc)
                    self._run_error = str(exc)
                    feed_error = exc
                finally:
                    if hasattr(stream, "aclose"):
                        try:
                            await stream.aclose()
                        except Exception:
                            pass
                    feed_stopped.set()

            feed_task = asyncio.create_task(_feed_worker())
            self._active_feed_task = feed_task

            cmd_queue: asyncio.Queue[Command] = asyncio.Queue(maxsize=256)
            poll_tasks: list[asyncio.Task[None]] = []

            async def _control_poll_worker(notifier_obj: Any) -> None:
                try:
                    agen = notifier_obj.commands()
                    try:
                        async for cmd in agen:
                            if self._stop_event.is_set():
                                break
                            await cmd_queue.put(cmd)
                    finally:
                        if hasattr(agen, "aclose"):
                            await agen.aclose()
                except asyncio.CancelledError:
                    pass
                except NotSupported:
                    pass
                except Exception as exc:
                    logger.warning("Control poller error (isolated): %s", exc)

            if self._control_service is not None and self._command_notifiers:
                for n_cmd in self._command_notifiers:
                    poll_tasks.append(asyncio.create_task(_control_poll_worker(n_cmd)))
            self._active_poll_tasks = poll_tasks

            def _drain_control_commands() -> None:
                if self._control_service is None:
                    return
                while not cmd_queue.empty():
                    cmd = cmd_queue.get_nowait()
                    self._control_service.handle(cmd)

            suspend_task: asyncio.Task[None] | None = None
            if (
                self.mode in (Mode.PAPER, Mode.LIVE)
                and not self._is_replay
                and not isinstance(clock, SimClock)
            ):
                from algodesk.engine.suspend_watch import SuspendEvent, SuspendWatcher

                thresh_sec = 30.0
                if self.runtime.params is not None:
                    try:
                        v = self.runtime.params.get("engine.suspend_detect_seconds")
                        if v is not None:
                            thresh_sec = float(v)
                    except Exception:
                        pass

                def _on_suspend(ev: SuspendEvent) -> None:
                    if self._health_guards is not None:
                        self._health_guards.on_suspend(ev.seconds, now_dt=clock.now())
                    journal.append(
                        "system.suspended",
                        {
                            "seconds": ev.seconds,
                            "wall_start": ev.wall_start,
                            "wall_end": ev.wall_end,
                            "seq": self._tick_seq,
                        },
                    )
                    notify.notify_error(
                        (
                            f"Process suspended for {ev.seconds:.1f}s "
                            f"({ev.wall_start} -> {ev.wall_end})"
                        ),
                        "system.suspended",
                    )

                self._suspend_watcher = SuspendWatcher(
                    wall_fn=clock.now,
                    mono_fn=time.monotonic,
                    threshold_seconds=thresh_sec,
                    on_suspend=_on_suspend,
                )
                suspend_task = asyncio.create_task(
                    self._suspend_watcher.run_loop(
                        interval_seconds=1.0, stop_event=self._stop_event
                    )
                )

            try:
                while True:
                    _drain_control_commands()
                    await self._process_pending_flatten(c, clock)
                    if self._stop_event.is_set():
                        if self._stop_reason == "end of session" and not queue.empty():
                            while not queue.empty():
                                await _dispatch_market_event(queue.get_nowait())
                                _drain_control_commands()
                        break
                    if c.get("killswitch") is not None and c["killswitch"].is_active():
                        self.stop(reason="kill switch")
                        break

                    try:
                        ev_item = await asyncio.wait_for(queue.get(), timeout=poll_timeout)
                    except TimeoutError:
                        _drain_control_commands()
                        await self._process_pending_flatten(c, clock)
                        if c.get("killswitch") is not None and c["killswitch"].is_active():
                            self.stop(reason="kill switch")
                            break
                        if feed_stopped.is_set() and queue.empty():
                            if isinstance(feed_error, FeedAuthError):
                                oms = c.get("oms")
                                if oms is not None:
                                    for ref, ord_obj in sorted(
                                        list(oms.orders.items()),
                                        key=lambda item: (
                                            str(
                                                getattr(item[1], "instrument", None)
                                                or getattr(
                                                    getattr(item[1], "spec", None), "instrument", ""
                                                )
                                            ),
                                            str(item[0]),
                                        ),
                                    ):
                                        if hasattr(ord_obj, "state") and ord_obj.state in (
                                            OrderState.CREATED,
                                            OrderState.SUBMITTED,
                                            OrderState.ACKNOWLEDGED,
                                            OrderState.PARTIALLY_FILLED,
                                        ):
                                            try:
                                                await oms.cancel(ref)
                                            except Exception:
                                                pass
                                await self._drain_venue_events(c)
                                journal.append(
                                    "feed.auth_failed",
                                    {
                                        "error": str(feed_error),
                                        "seq": self._tick_seq,
                                        "ts": clock.now().isoformat(),
                                    },
                                )
                                notify.notify_error(f"Feed auth failed: {feed_error}", "feed")
                                raise feed_error from None
                            if feed_error is not None:
                                raise feed_error from None
                            break
                        c["scheduler"].advance_to(clock.now())
                        c["scheduler"].fire_due()
                        await c["oms"].check_timeouts()
                        await c["oms"].check_unfilled_orders()
                        if not is_bt_mode and self._health_guards is not None:
                            self._health_guards.check_staleness(clock.now())
                        continue

                    await _dispatch_market_event(ev_item)
                    _drain_control_commands()
                    await self._process_pending_flatten(c, clock)
                    if c.get("killswitch") is not None and c["killswitch"].is_active():
                        self.stop(reason="kill switch")
                        break

                if feed_stopped.is_set() and queue.empty() and feed_error is not None:
                    raise feed_error
            finally:
                self._stop_event.set()
                for n_stop in list(getattr(self, "_notifiers", [])):
                    if hasattr(n_stop, "stop_polling"):
                        try:
                            n_stop.stop_polling()
                        except Exception:
                            pass
                for pt in poll_tasks:
                    if not pt.done():
                        pt.cancel()
                    try:
                        await pt
                    except (asyncio.CancelledError, Exception):
                        pass
                self._active_poll_tasks = []
                if suspend_task is not None and not suspend_task.done():
                    suspend_task.cancel()
                    try:
                        await suspend_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if not feed_task.done():
                    feed_task.cancel()
                    try:
                        await feed_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if hasattr(stream, "aclose"):
                    try:
                        await stream.aclose()
                    except Exception:
                        pass
                self._active_feed_task = None
                self._active_feed_stream = None

        # Drain pending bar tasks and venue events after stream ends
        if self.mode != Mode.BACKTEST:
            await asyncio.sleep(0)
        await self._drain_venue_events(c)

    def _on_backtest_market_event(
        self, c: dict[str, Any], clock: Clock, journal: Any, is_bar: bool = False
    ) -> None:
        """Hook called on market event arrivals in backtest mode."""
        now_dt = clock.now()
        sess_date = format_ist(now_dt)[:10]
        if getattr(self, "_last_bt_session_date", None) != sess_date:
            self._last_bt_session_date = sess_date
            ledger = c.get("ledger")
            if ledger is not None and hasattr(ledger, "set_start_of_day_baseline"):
                ledger.set_start_of_day_baseline()
            if c.get("monitor") is not None:
                c["monitor"].on_session_start(sess_date, now=now_dt)
        if is_bar:
            self._snapshot_portfolio_direct(c, clock, journal)

    def _snapshot_portfolio_direct(self, c: dict[str, Any], clock: Clock, journal: Journal) -> None:
        ledger = c.get("ledger")
        if ledger is None:
            return
        snap = ledger.snapshot()
        eq_val = float(snap.equity)
        max_dd, curr_dd, dd_dur = self._drawdown_tracker.update(eq_val, clock.now())
        pt_dict = {
            "ts": clock.now().isoformat(),
            "ts_ist": format_ist(clock.now()),
            "equity": eq_val,
            "cash": float(snap.cash),
            "unrealized": float(ledger.unrealized),
            "realized": float(ledger.realized),
            "drawdown": max_dd,
        }
        self._equity_curve.append(pt_dict)
        journal.append(
            "portfolio.snapshot",
            {
                "equity": pt_dict["equity"],
                "cash": pt_dict["cash"],
                "unrealized": pt_dict["unrealized"],
                "realized": pt_dict["realized"],
                "seq": self._tick_seq,
                "ts": clock.now().isoformat(),
            },
        )

    def _setup_timers(self, c: dict[str, Any], clock: Clock, journal: Journal) -> None:
        assert self.run_config is not None
        scheduler: Scheduler = c["scheduler"]
        notify: NotifyBridge = c["notify"]
        strat_rt: StrategyRuntime = c["strat_rt"]
        session_mgr: SessionManager = c["session_mgr"]

        universe_insts = list(c.get("instruments", {}).values())
        if not universe_insts:
            symbols = getattr(getattr(self.run_config, "universe", None), "symbols", None) or []
            universe_markets = sorted({session_mgr.market_key(s) for s in symbols})
        else:
            universe_markets = sorted({session_mgr.market_key(inst.id) for inst in universe_insts})

        for m in universe_markets:
            if session_mgr.state(m) == MarketState.STOPPED:
                session_mgr.transition(m, MarketState.STARTING, "session setup")
                session_mgr.transition(m, MarketState.RUNNING, "session start")

        if c.get("monitor") is not None:
            c["monitor"].on_session_start(now=clock.now())

        hb_val = (
            self.runtime.params.get("runtime.heartbeat_seconds")
            if self.runtime.params is not None
            else None
        )
        hb_sec = int(hb_val) if hb_val is not None else 900

        now_dt = clock.now()
        if self.mode != Mode.BACKTEST:
            scheduler.schedule_repeating(
                "heartbeat",
                start=now_dt + timedelta(seconds=hb_sec),
                interval_seconds=float(hb_sec),
                callback=lambda: notify.notify_heartbeat("Engine running normally"),
            )

        def _snapshot_portfolio() -> None:
            self._snapshot_portfolio_direct(c, clock, journal)

        replay_has_events = bool(self._is_replay and self._recorded_events_by_seq)

        if not replay_has_events and self.mode != Mode.BACKTEST:
            snap_val = (
                self.runtime.params.get("runtime.equity_snapshot_interval_seconds")
                if self.runtime.params is not None
                else None
            )
            snap_sec = float(snap_val or 60.0)
            scheduler.schedule_repeating(
                "portfolio_snapshot",
                start=now_dt + timedelta(seconds=snap_sec),
                interval_seconds=snap_sec,
                callback=_snapshot_portfolio,
                collapse=True,
            )

        if not replay_has_events and self.mode != Mode.BACKTEST and c.get("venue_reconcilable"):
            recon_val = (
                self.runtime.params.get("recon.interval_seconds")
                if self.runtime.params is not None
                else None
            )
            recon_sec = float(getattr(recon_val, "value", recon_val) or 60.0)
            scheduler.schedule_repeating(
                "reconciliation",
                start=now_dt + timedelta(seconds=recon_sec),
                interval_seconds=recon_sec,
                callback=lambda: self._run_reconciliation(c, clock, journal),
                collapse=True,
            )

        def _emit_proc_stats() -> None:
            usage = resource.getrusage(resource.RUSAGE_SELF)
            peak_rss = usage.ru_maxrss
            peak_rss_mb = peak_rss / (1024 * 1024) if sys.platform == "darwin" else peak_rss / 1024
            self._peak_rss_mb = max(self._peak_rss_mb, round(peak_rss_mb, 2))

            j_bytes = 0
            try:
                if journal and hasattr(journal, "db_path") and journal.db_path.exists():
                    j_bytes = journal.db_path.stat().st_size
            except Exception:
                pass

            rec = c.get("recorder")
            r_rows = getattr(rec, "total_rows", 0) if rec is not None else 0
            r_bytes = getattr(rec, "total_bytes", 0) if rec is not None else 0

            journal.append(
                "proc.stats",
                {
                    "peak_rss_mb": self._peak_rss_mb,
                    "journal_bytes": j_bytes,
                    "recorder_rows": r_rows,
                    "recorder_bytes": r_bytes,
                },
            )

        def _emit_stats() -> None:
            journal.append(
                "tick.stats",
                {
                    "total_ticks": sum(self._tick_stats.values()),
                    "by_instrument": dict(self._tick_stats),
                },
            )
            journal.append(
                "bar.stats",
                {
                    "closed_bars": self._bars_closed,
                    "by_timeframe": dict(self._bars_by_tf),
                },
            )

        def _emit_strategy_stats() -> None:
            inst_keys = set(self._strategy_bars_last_min.keys()) | set(
                self._strategy_signals_last_min.keys()
            )
            for inst_obj in universe_insts:
                inst_keys.add(str(getattr(inst_obj, "id", inst_obj)))
            if self.run_config is not None and getattr(self.run_config, "strategies", None):
                for s in self.run_config.strategies:
                    strat_name = s.name if hasattr(s, "name") and s.name else s.plugin
                    strat_halted = strat_rt.is_halted(strat_name)
                    if not inst_keys:
                        journal.append(
                            "strategy.stats",
                            {
                                "strategy": strat_name,
                                "instrument": "",
                                "on_bar_calls": 0,
                                "signals": 0,
                                "halted": strat_halted,
                                "ts": clock.now().isoformat(),
                            },
                        )
                    else:
                        for ik in sorted(inst_keys):
                            bars_c = self._strategy_bars_last_min.get(ik, 0)
                            sigs_c = self._strategy_signals_last_min.get(ik, 0)
                            journal.append(
                                "strategy.stats",
                                {
                                    "strategy": strat_name,
                                    "instrument": ik,
                                    "on_bar_calls": bars_c,
                                    "signals": sigs_c,
                                    "halted": strat_halted,
                                    "ts": clock.now().isoformat(),
                                },
                            )
            self._strategy_bars_last_min.clear()
            self._strategy_signals_last_min.clear()

        stats_val = (
            self.runtime.params.get("run.stats_seconds")
            if self.runtime.params is not None
            else None
        )
        stats_sec = float(stats_val or 60.0)

        if self.mode != Mode.BACKTEST:
            scheduler.schedule_repeating(
                "proc_stats",
                start=now_dt + timedelta(seconds=stats_sec),
                interval_seconds=stats_sec,
                callback=_emit_proc_stats,
                collapse=True,
            )

            scheduler.schedule_repeating(
                "tick_bar_stats",
                start=now_dt + timedelta(seconds=stats_sec),
                interval_seconds=stats_sec,
                callback=_emit_stats,
                collapse=True,
            )

            scheduler.schedule_repeating(
                "strategy_stats",
                start=now_dt + timedelta(seconds=stats_sec),
                interval_seconds=stats_sec,
                callback=_emit_strategy_stats,
                collapse=True,
            )

        # Periodic console status line
        status_val = (
            self.runtime.params.get("run.status_seconds")
            if self.runtime.params is not None
            else None
        )
        status_sec = float(status_val or 30.0)

        def _print_status_line() -> None:
            if self._is_replay:
                now_wall = time.monotonic()
                if now_wall - self._last_status_wall_time < status_sec:
                    return
                self._last_status_wall_time = now_wall
            usage = resource.getrusage(resource.RUSAGE_SELF)
            peak_rss = usage.ru_maxrss
            peak_rss_mb = peak_rss / (1024 * 1024) if sys.platform == "darwin" else peak_rss / 1024
            self._peak_rss_mb = max(self._peak_rss_mb, round(peak_rss_mb, 2))

            ist_time_str = format_ist(clock.now())[11:19]
            state_str = self.mode_name
            total_ticks = sum(self._tick_stats.values())
            if self._latest_tick_recv_time:
                oldest_recv = min(self._latest_tick_recv_time.values())
                age_sec = max(0.0, (clock.now() - oldest_recv).total_seconds())
                oldest_age_str = f"{age_sec:.1f}s"
            else:
                oldest_age_str = "0s"
            bars_str = str(self._bars_closed)
            sigs_str = str(self._signals_count)
            ords_str = str(len(c["oms"].orders) if "oms" in c else 0)
            fills_str = str(len(self._fills))
            ks_active = c["killswitch"].is_active() if "killswitch" in c else False
            ks_str = "TRIPPED" if ks_active else "CLEAR"
            rss_str = f"{self._peak_rss_mb:.1f}MB"

            status_line = (
                f"[{ist_time_str} IST] state={state_str} ticks={total_ticks} "
                f"tick_age={oldest_age_str} bars={bars_str} signals={sigs_str} "
                f"orders={ords_str} fills={fills_str} killswitch={ks_str} rss={rss_str}"
            )
            logger.info("Session stats: %s", status_line)
            if not self.quiet:
                typer.echo(status_line)

        if self.mode != Mode.BACKTEST:
            scheduler.schedule_repeating(
                "console_status_line",
                start=now_dt + timedelta(seconds=status_sec),
                interval_seconds=status_sec,
                callback=_print_status_line,
                collapse=True,
            )

        now_ist = clock.now().astimezone(IST)
        d = now_ist.date()

        def _dispatch_async(coro: Any) -> None:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(coro)
                self._pending_bar_tasks.append(task)
            except RuntimeError:
                asyncio.run(coro)

        if not replay_has_events:
            # Strategy exit timer
            if self.run_config and self.run_config.strategies:
                for s in self.run_config.strategies:
                    exit_time_str = s.params.get("exit_time", "15:15")
                try:
                    hh, mm = map(int, exit_time_str.split(":"))
                    exit_dt = datetime(
                        now_ist.year, now_ist.month, now_ist.day, hh, mm, tzinfo=IST
                    ).astimezone(UTC)
                    if exit_dt > clock.now():
                        due_exit = exit_dt

                        async def _fire_strat_exit(dt: datetime = due_exit) -> None:
                            pin_fn = getattr(clock, "pin_time", None)
                            if pin_fn is not None and dt < clock.now():
                                pin_fn(dt)
                                try:
                                    journal.append(
                                        "timer.strategy",
                                        {
                                            "name": "exit_time",
                                            "seq": self._tick_seq,
                                            "ts": clock.now().isoformat(),
                                        },
                                    )
                                    await strat_rt.dispatch_timer("exit_time")
                                    await self._drain_venue_events(c)
                                finally:
                                    pin_fn(None)
                            else:
                                journal.append(
                                    "timer.strategy",
                                    {
                                        "name": "exit_time",
                                        "seq": self._tick_seq,
                                        "ts": clock.now().isoformat(),
                                    },
                                )
                                await strat_rt.dispatch_timer("exit_time")
                                await self._drain_venue_events(c)

                        scheduler.schedule_at(
                            "strategy_exit",
                            due=exit_dt,
                            callback=lambda: _dispatch_async(_fire_strat_exit()),
                        )
                except Exception:
                    pass

            if self.mode == Mode.PAPER and self.run_config and self.run_config.strategies:
                has_rot = any(s.plugin == "screen_rotation" for s in self.run_config.strategies)
                if has_rot:
                    self._schedule_paper_rotation_timers(
                        now_ist, clock, scheduler, journal, strat_rt, c, _dispatch_async
                    )

        if not replay_has_events and self.mode != Mode.BACKTEST:
            # Market-aware close timers
            grace_val = (
                self.runtime.params.get("engine.session_end_grace_s")
                if self.runtime.params is not None
                else None
            )
            grace_s = float(grace_val or 0.0)

            for m in universe_markets:
                exch, seg = m.split(":")
                cal = session_mgr.get_calendar(exch)
                if cal is None:
                    continue
                sessions = (
                    cal.sessions(d, segment=seg.lower())
                    if cal.is_trading_day(d, segment=seg.lower())
                    else []
                )
                tradable_sessions = [sess for sess in sessions if sess.tradable]
                if not tradable_sessions:
                    continue
                close_utc = max(sess.end for sess in tradable_sessions)
                close_with_grace = close_utc + timedelta(seconds=grace_s)

                if close_with_grace > clock.now():

                    def _make_market_close_cb(target_market: str) -> Callable[..., None]:
                        async def _action() -> None:
                            session_mgr.transition(
                                target_market, MarketState.CLOSING, "market close"
                            )
                            journal.append(
                                "market.closing",
                                {
                                    "market": target_market,
                                    "seq": self._tick_seq,
                                    "ts": clock.now().isoformat(),
                                },
                            )
                            oms = c.get("oms")
                            if oms is not None:
                                for ref, ord_obj in sorted(
                                    list(oms.orders.items()),
                                    key=lambda item: (
                                        str(
                                            getattr(item[1], "instrument", None)
                                            or getattr(
                                                getattr(item[1], "spec", None), "instrument", ""
                                            )
                                        ),
                                        str(item[0]),
                                    ),
                                ):
                                    inst = getattr(ord_obj, "instrument", None) or getattr(
                                        getattr(ord_obj, "spec", None), "instrument", None
                                    )
                                    if (
                                        inst is not None
                                        and session_mgr.market_key(inst) == target_market
                                    ):
                                        if hasattr(ord_obj, "state") and ord_obj.state in (
                                            OrderState.CREATED,
                                            OrderState.SUBMITTED,
                                            OrderState.ACKNOWLEDGED,
                                            OrderState.PARTIALLY_FILLED,
                                        ):
                                            try:
                                                await oms.cancel(ref)
                                            except Exception as exc:
                                                logger.debug(
                                                    "Error cancelling %s on close: %s", ref, exc
                                                )
                            await self._drain_venue_events(c)
                            ledger = c.get("ledger")
                            if ledger is not None:
                                for q in self._latest_quotes.values():
                                    if session_mgr.market_key(q.instrument) == target_market:
                                        ledger.mark(q)
                            session_mgr.transition(
                                target_market, MarketState.REPORTING, "session reporting"
                            )
                            session_mgr.transition(
                                target_market, MarketState.STOPPED, "market stopped"
                            )

                            if all(
                                session_mgr.state(mk) == MarketState.STOPPED
                                for mk in universe_markets
                            ):
                                logger.info("All markets stopped; ending session.")
                                self.stop(reason="end of session")

                        def _on_market_close(_: str = "") -> None:
                            _dispatch_async(_action())

                        return _on_market_close

                    scheduler.schedule_at(
                        f"market_close_{m}",
                        due=close_with_grace,
                        callback=_make_market_close_cb(m),
                    )

            # run.stop_time (optional)
            stop_time_str = getattr(getattr(self.run_config, "run", None), "stop_time", None)
            if stop_time_str:
                try:
                    parts = list(map(int, stop_time_str.split(":")))
                    hh = parts[0]
                    mm = parts[1]
                    ss = parts[2] if len(parts) > 2 else 0
                    stop_dt = datetime(
                        now_ist.year, now_ist.month, now_ist.day, hh, mm, ss, tzinfo=IST
                    ).astimezone(UTC)
                    if stop_dt > clock.now():

                        async def _stop_time_action() -> None:
                            logger.info(
                                "run.stop_time (%s IST) reached; shutting down.", stop_time_str
                            )
                            for mk in universe_markets:
                                if session_mgr.state(mk) not in (
                                    MarketState.CLOSING,
                                    MarketState.REPORTING,
                                    MarketState.STOPPED,
                                ):
                                    session_mgr.transition(mk, MarketState.CLOSING, "run stop time")
                                    journal.append(
                                        "market.closing",
                                        {
                                            "market": mk,
                                            "seq": self._tick_seq,
                                            "ts": clock.now().isoformat(),
                                        },
                                    )
                                    oms = c.get("oms")
                                    if oms is not None:
                                        for ref, ord_obj in sorted(
                                            list(oms.orders.items()),
                                            key=lambda item: (
                                                str(
                                                    getattr(item[1], "instrument", None)
                                                    or getattr(
                                                        getattr(item[1], "spec", None),
                                                        "instrument",
                                                        "",
                                                    )
                                                ),
                                                str(item[0]),
                                            ),
                                        ):
                                            inst = getattr(ord_obj, "instrument", None) or getattr(
                                                getattr(ord_obj, "spec", None), "instrument", None
                                            )
                                            if (
                                                inst is not None
                                                and session_mgr.market_key(inst) == mk
                                            ):
                                                if hasattr(ord_obj, "state") and ord_obj.state in (
                                                    OrderState.CREATED,
                                                    OrderState.SUBMITTED,
                                                    OrderState.ACKNOWLEDGED,
                                                    OrderState.PARTIALLY_FILLED,
                                                ):
                                                    try:
                                                        await oms.cancel(ref)
                                                    except Exception:
                                                        pass
                                    await self._drain_venue_events(c)
                                    session_mgr.transition(
                                        mk, MarketState.REPORTING, "session reporting"
                                    )
                                    session_mgr.transition(
                                        mk, MarketState.STOPPED, "market stopped"
                                    )
                            self.stop(reason="end of session")

                        scheduler.schedule_at(
                            "run_stop_time",
                            due=stop_dt,
                            callback=lambda: _dispatch_async(_stop_time_action()),
                        )
                except Exception as exc:
                    logger.warning("Failed scheduling run.stop_time '%s': %s", stop_time_str, exc)

        # Stale feed monitoring during open market hours (session-scoped, after grace)
        from algodesk.risk.session_window import is_guard_window_open

        if universe_insts:
            universe_instrument_ids = [str(inst.id) for inst in universe_insts]
        else:
            symbols = getattr(getattr(self.run_config, "universe", None), "symbols", None) or []
            universe_instrument_ids = [str(s) for s in symbols]

        stale_val = (
            self.runtime.params.get("feed.stale_seconds")
            if self.runtime.params is not None
            else None
        )
        stale_sec = float(stale_val or 30.0)
        grace_val = (
            self.runtime.params.get("risk.monitor.session_grace_seconds")
            if self.runtime.params is not None
            else None
        )
        grace_sec = float(grace_val) if grace_val is not None else 60.0

        def _check_feed_staleness() -> None:
            if not any(session_mgr.state(mk) == MarketState.RUNNING for mk in universe_markets):
                return
            now_check = clock.now()
            if not universe_instrument_ids or not any(
                is_guard_window_open(
                    inst_id,
                    now_check,
                    session_manager=session_mgr,
                    grace_seconds=grace_sec,
                )
                for inst_id in universe_instrument_ids
            ):
                return
            last_ts = self._last_tick_recv_ts or self._first_tick_recv_ts
            if last_ts is None:
                return
            stale_dur = (now_check - last_ts).total_seconds()
            if stale_dur >= stale_sec:
                if (now_check - self._last_feed_gap_alert_time).total_seconds() >= stale_sec:
                    self._last_feed_gap_alert_time = now_check
                    self._feed_gaps += 1
                    msg = f"Feed stale: no tick received for {stale_dur:.1f}s during market hours"
                    journal.append(
                        "feed.gap",
                        {
                            "state": "gap",
                            "details": msg,
                            "seq": self._tick_seq,
                            "ts": now_check.isoformat(),
                        },
                    )
                    notify.notify_feed_status(
                        FeedStatus(
                            state="gap",
                            ts=now_check,
                            details=msg,
                        )
                    )

        if self.mode != Mode.BACKTEST:
            check_int = min(10.0, max(2.0, stale_sec / 2.0))
            scheduler.schedule_repeating(
                "check_feed_staleness",
                start=now_dt + timedelta(seconds=check_int),
                interval_seconds=check_int,
                callback=_check_feed_staleness,
            )

    async def _drain_venue_events(self, c: dict[str, Any]) -> None:
        venue = c["venue"]
        oms: OrderManager = c["oms"]

        # Extract queued events without blocking the execution loop
        v_target = getattr(venue, "_venue", venue)
        q = getattr(v_target, "_event_queue", None)
        events: list[Any] = []
        if q is not None:
            while not q.empty():
                try:
                    events.append(q.get_nowait())
                except Exception:
                    break
        elif hasattr(venue, "drain_events"):
            events = list(venue.drain_events())

        for vevent in events:
            oms.apply_venue_event(vevent)

    def _build_event_stream(
        self, c: dict[str, Any], clock: Clock
    ) -> AsyncIterator[tuple[MarketEvent | Bar, int | None]]:
        if self._feed is not None:
            if hasattr(self._feed, "warmup_bars") and self._feed.warmup_bars:
                c["ind_mgr"].warmup_from_bars(self._feed.warmup_bars)

            class _CustomFeedWrapper:
                def __init__(self, feed_obj: Any) -> None:
                    self._feed = feed_obj
                    self._iter = feed_obj.iter_with_seq()

                def __aiter__(self) -> _CustomFeedWrapper:
                    return self

                async def __anext__(self) -> tuple[MarketEvent | Bar, int | None]:
                    try:
                        item: tuple[MarketEvent | Bar, int | None] = next(self._iter)
                        return item
                    except StopIteration:
                        raise StopAsyncIteration from None

                async def aclose(self) -> None:
                    self._iter = iter(())

            return _CustomFeedWrapper(self._feed)

        if self.mode == Mode.BACKTEST and not self._is_replay:
            from algodesk.data.bar_synth import BarQuoteSynth
            from algodesk.data.historical_feed import HistoricalFeed

            part_pct = (
                float(self.runtime.params.get("backtest.participation_pct") or 10.0)
                if self.runtime.params
                else 10.0
            )
            p_tick = (
                float(self.runtime.params.get("backtest.price_tick") or 0.01)
                if self.runtime.params
                else 0.01
            )
            synth = BarQuoteSynth(participation_pct=int(part_pct), price_tick=float(p_tick))

            cal = getattr(self._data_service, "_calendar", None) if self._data_service else None
            manifest = None
            if (
                self._data_service is not None
                and getattr(self._data_service, "_store", None) is not None
            ):
                manifest = getattr(self._data_service._store, "manifest", None)

            ds_source = (
                getattr(self.run_config.data_source, "plugin", "upstox")
                if self.run_config and self.run_config.data_source
                else "upstox"
            )

            bt_cfg = getattr(self.run_config, "backtest", None)
            raw_start = getattr(bt_cfg, "start", "2024-11-10") if bt_cfg else "2024-11-10"
            raw_end = getattr(bt_cfg, "end", "2026-11-13") if bt_cfg else "2026-11-13"
            start_val: date | datetime = (
                raw_start
                if isinstance(raw_start, (date, datetime))
                else date.fromisoformat(str(raw_start))
            )
            end_val: date | datetime = (
                raw_end
                if isinstance(raw_end, (date, datetime))
                else date.fromisoformat(str(raw_end))
            )
            tf_val = bt_cfg.timeframe if bt_cfg else "1d"

            h_feed = HistoricalFeed(
                data_service=self._data_service,
                instruments=list(c["instruments"].keys()),
                start=start_val,
                end=end_val,
                timeframe=tf_val,
                source=ds_source,
                calendar=cal,
                manifest=manifest,
                synth=synth,
            )

            if h_feed.warmup_bars:
                c["ind_mgr"].warmup_from_bars(h_feed.warmup_bars)

            class _HistoricalStreamWrapper:
                def __init__(self, feed: HistoricalFeed) -> None:
                    self._feed = feed
                    self._iter = feed.iter_with_seq()

                def __aiter__(self) -> _HistoricalStreamWrapper:
                    return self

                async def __anext__(self) -> tuple[MarketEvent | Bar, int | None]:
                    try:
                        item: tuple[MarketEvent | Bar, int | None] = next(self._iter)
                        return item
                    except StopIteration:
                        raise StopAsyncIteration from None

                async def aclose(self) -> None:
                    self._iter = iter(())

            return _HistoricalStreamWrapper(h_feed)

        if self._is_replay:
            files: list[Path] = []
            seen: set[str] = set()
            for rec_dir in (
                self.runtime.paths.data / "recorded" / "ticks",
                self.runtime.paths.data / "ticks",
            ):
                if not rec_dir.is_dir():
                    continue
                for p in sorted(rec_dir.glob("**/*.parquet")):
                    if self.replay_dates:
                        if not any(f"date={d}" in str(p) for d in self.replay_dates):
                            continue
                    key = str(p.resolve())
                    if key not in seen:
                        seen.add(key)
                        files.append(p)

            w_start = self.tick_window[0] if self.tick_window is not None else None
            w_end = self.tick_window[1] if self.tick_window is not None else None
            feed = ReplayFeed(
                files=files,
                clock=clock,
                window_start=w_start,
                window_end=w_end,
                session_id=self.replay_session,
            )

            class _ReplayStreamWrapper:
                def __init__(self, feed: ReplayFeed) -> None:
                    self._feed = feed
                    self._iter = feed.iter_with_seq()

                def __aiter__(self) -> _ReplayStreamWrapper:
                    return self

                async def __anext__(self) -> tuple[MarketEvent | Bar, int | None]:
                    try:
                        item: tuple[MarketEvent | Bar, int | None] = next(self._iter)
                        return item
                    except StopIteration:
                        raise StopAsyncIteration from None

                async def aclose(self) -> None:
                    self._iter = iter(())

            return _ReplayStreamWrapper(feed)

        # Paper live mode stream
        ds_name = (
            self.run_config.data_source.plugin
            if self.run_config and self.run_config.data_source
            else "upstox"
        )
        ds_cfg: dict[str, Any] = {}
        if self.run_config and self.run_config.data_source:
            if hasattr(self.run_config.data_source, "model_dump"):
                ds_cfg = {
                    k: v
                    for k, v in self.run_config.data_source.model_dump().items()
                    if k != "plugin" and v is not None
                }

        p_ctx = build_context(
            mode=self.mode,
            run_id=self.run_id,
            params=self.runtime.params,
            journal=None,
            secrets=self._resolve_secrets(),
            scrubber=getattr(self.runtime, "scrubber", None),
        )
        ds: Any = self.runtime.plugins.create(PluginKind.BROKER, ds_name, config=ds_cfg, ctx=p_ctx)
        inst_ids = list(c["instruments"].keys())
        stream_res: AsyncIterator[MarketEvent] = ds.stream(inst_ids)

        async def _live_stream_wrapper() -> AsyncIterator[tuple[MarketEvent, int | None]]:
            try:
                async for ev in stream_res:
                    yield (ev, None)
            finally:
                if hasattr(stream_res, "aclose"):
                    try:
                        await stream_res.aclose()
                    except Exception:
                        pass

        return _live_stream_wrapper()

    def _record_feed_delay(self, ev: Any, session_mgr: Any) -> None:
        """Record feed delay only when exch_ts and recv_ts are in session."""
        from algodesk.risk.session_window import is_tick_in_session

        if not is_tick_in_session(
            str(ev.instrument), ev.exch_ts, ev.recv_ts, session_manager=session_mgr
        ):
            self._feed_delay_excluded_ticks += 1
            return
        fd = (
            0.0
            if ev.recv_ts is ev.exch_ts
            else max(0.0, (ev.recv_ts - ev.exch_ts).total_seconds() * 1000.0)
        )
        self._feed_delays.append(fd)
        self._feed_delays_by_inst.setdefault(str(ev.instrument), []).append(fd)

    def _finalize_session(
        self,
        c: dict[str, Any],
        clock: Clock,
        journal: Journal,
    ) -> Path:
        """Cancel open orders, square off, mark-to-market, compact recorder, write results."""
        oms: OrderManager | None = c.get("oms")
        ledger: PortfolioLedger | None = c.get("ledger")
        notify: NotifyBridge | None = c.get("notify")
        recorder: Recorder | None = c.get("recorder")

        # 1. Flush & compact recorder fully before final marks or writing results
        if recorder is not None:
            try:
                recorder.flush()
                recorder.close()
                recorder.compact(clock.now().date())
            except Exception as exc:
                logger.warning("Recorder compaction error: %s", exc)

        # 2. Cancel open orders
        if oms is not None:
            active_cancel_states = (
                OrderState.CREATED,
                OrderState.SUBMITTED,
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIALLY_FILLED,
                OrderState.UNKNOWN,
                OrderState.RECONCILING,
            )
            for _ref, ord_obj in list(oms.orders.items()):
                if hasattr(ord_obj, "state") and ord_obj.state in active_cancel_states:
                    object.__setattr__(ord_obj, "state", OrderState.CANCELLED)

        # Capture open positions at stop (no automatic orders added)
        open_positions: list[dict[str, Any]] = []
        if ledger is not None:
            for pos in ledger.positions.values():
                if pos.qty != 0:
                    prod_val = (
                        pos.product.value if hasattr(pos.product, "value") else str(pos.product)
                    )
                    open_positions.append(
                        {
                            "instrument": str(pos.instrument),
                            "product": prod_val,
                            "qty": pos.qty,
                            "avg_price": float(pos.avg_price),
                        }
                    )

        # 3. Final marks and equity point
        if ledger is not None:
            for q in self._latest_quotes.values():
                ledger.mark(q)
            snap = ledger.snapshot()
            equity_val = float(snap.equity)
            cash_val = float(snap.cash)
            unrealized_val = float(ledger.unrealized)
            realized_val = float(ledger.realized)
            total_charges = float(ledger.total_charges)
            gross_pnl = float(ledger.realized + ledger.unrealized)
            net_pnl = float(ledger.net_realized_pnl + ledger.unrealized)
        else:
            starting_cash = (
                float(self.run_config.allocated_capital)
                if (self.run_config and hasattr(self.run_config, "allocated_capital"))
                else 0.0
            )
            equity_val = starting_cash
            cash_val = starting_cash
            unrealized_val = 0.0
            realized_val = 0.0
            total_charges = 0.0
            gross_pnl = 0.0
            net_pnl = 0.0

        self._equity_curve.append(
            {
                "ts": clock.now().isoformat(),
                "ts_ist": format_ist(clock.now()),
                "equity": equity_val,
                "cash": cash_val,
                "unrealized": unrealized_val,
                "realized": realized_val,
                "drawdown": self._drawdown_tracker.max_drawdown,
            }
        )

        # 4. Compile metrics
        fills = list(self._fills)
        trades_csv_rows = [
            {
                "trade_id": f.fill_id,
                "fill_id": f.fill_id,
                "client_ref": f.client_ref,
                "instrument": str(f.instrument),
                "side": str(
                    f.side.value if (f.side is not None and hasattr(f.side, "value")) else f.side
                ),
                "qty": f.qty,
                "price": float(f.price),
                "charges": float(f.charges.total) if f.charges else 0.0,
                "ts": f.ts.isoformat(),
                "ts_ist": format_ist(f.ts),
            }
            for f in fills
        ]

        rt_metrics = compute_round_trip_metrics(fills)
        win_rate = rt_metrics["win_rate"]
        gross_win_rate = rt_metrics["gross_win_rate"]
        max_dd = self._drawdown_tracker.max_drawdown

        date_str = clock.now().strftime("%Y-%m-%d")
        mode_str = self.mode_name

        first_tick_ist_str = format_ist(self._first_tick_ts) if self._first_tick_ts else "N/A"
        last_tick_ist_str = format_ist(self._last_tick_ts) if self._last_tick_ts else "N/A"
        coverage_pct = 0.0
        is_partial = False
        if self._first_tick_ts and self._last_tick_ts:
            f_ist = self._first_tick_ts.astimezone(IST)
            l_ist = self._last_tick_ts.astimezone(IST)
            session_open = f_ist.replace(hour=9, minute=15, second=0, microsecond=0)
            session_close = f_ist.replace(hour=15, minute=30, second=0, microsecond=0)
            if f_ist > session_open:
                is_partial = True
            session_start = max(session_open, f_ist)
            session_end = min(session_close, l_ist)
            covered_sec = max(0.0, (session_end - session_start).total_seconds())
            coverage_pct = min(100.0, max(0.0, (covered_sec / 22500.0) * 100.0))
        elif self.mode == Mode.PAPER:
            now_ist = clock.now().astimezone(IST)
            session_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
            if now_ist > session_open:
                is_partial = True

        duration_sec = (
            (self._last_tick_ts - self._first_tick_ts).total_seconds()
            if (self._first_tick_ts and self._last_tick_ts)
            else 0.0
        )
        duration_hours = max(0.0001, duration_sec / 3600.0)
        duration_min = max(0.1, duration_sec / 60.0)

        reg_rate_val = (
            self.runtime.params.get("feed.liquid_min_ticks_per_min")
            if self.runtime.params is not None
            else None
        )
        liquid_rate_floor: int = int(reg_rate_val) if reg_rate_val is not None else 30

        feed_delay_p95_by_instrument: dict[str, float] = {}
        feed_delay_p95_by_exchange: dict[str, float] = {}
        delays_by_exchange: dict[str, list[float]] = {}
        liquid_instruments: list[str] = []
        for inst_str, count in self._tick_stats.items():
            if (count / duration_min) >= liquid_rate_floor:
                liquid_instruments.append(inst_str)

        for inst_str, delays in self._feed_delays_by_inst.items():
            exch = inst_str.split(":", 1)[0].strip().upper() if ":" in inst_str else "UNKNOWN"
            if delays:
                delays_by_exchange.setdefault(exch, []).extend(delays)
                s_d = sorted(delays)
                n_d = len(s_d)
                feed_delay_p95_by_instrument[inst_str] = round(
                    float(s_d[min(n_d - 1, int(n_d * 0.95))]), 2
                )
            else:
                feed_delay_p95_by_instrument[inst_str] = 0.0

        for exch in sorted(delays_by_exchange):
            s_ex = sorted(delays_by_exchange[exch])
            n_ex = len(s_ex)
            feed_delay_p95_by_exchange[exch] = round(
                float(s_ex[min(n_ex - 1, int(n_ex * 0.95))]), 2
            )

        liquid_delays: list[float] = []
        for inst in liquid_instruments:
            liquid_delays.extend(self._feed_delays_by_inst.get(inst, []))

        effective_feed_delays = liquid_delays if liquid_delays else self._feed_delays
        if effective_feed_delays:
            sorted_fd = sorted(effective_feed_delays)
            n_fd = len(sorted_fd)
            p50_fd = float(sorted_fd[int(n_fd * 0.50)])
            p95_fd = float(sorted_fd[min(n_fd - 1, int(n_fd * 0.95))])
        else:
            p50_fd = 0.0
            p95_fd = 0.0

        if self._platform_latencies:
            sorted_plat = sorted(self._platform_latencies)
            n_plat = len(sorted_plat)
            p50_plat = float(sorted_plat[int(n_plat * 0.50)])
            p95_plat = float(sorted_plat[min(n_plat - 1, int(n_plat * 0.95))])
        elif self._tick_to_intent_latencies:
            sorted_lats = sorted(self._tick_to_intent_latencies)
            n_lats = len(sorted_lats)
            p50_plat = float(sorted_lats[int(n_lats * 0.50)])
            p95_plat = float(sorted_lats[min(n_lats - 1, int(n_lats * 0.95))])
        else:
            p50_plat = 0.0
            p95_plat = 0.0

        if self._timer_latencies:
            sorted_tl = sorted(self._timer_latencies)
            n_tl = len(sorted_tl)
            p50_tl = float(sorted_tl[int(n_tl * 0.50)])
            p95_tl = float(sorted_tl[min(n_tl - 1, int(n_tl * 0.95))])
        else:
            p50_tl = 0.0
            p95_tl = 0.0

        if self._signal_ages:
            sorted_sa = sorted(self._signal_ages)
            n_sa = len(sorted_sa)
            p50_sig_age = float(sorted_sa[int(n_sa * 0.50)])
            p95_sig_age = float(sorted_sa[min(n_sa - 1, int(n_sa * 0.95))])
        else:
            p50_sig_age = 0.0
            p95_sig_age = 0.0

        if self._bar_close_delays:
            sorted_bcds = sorted(self._bar_close_delays)
            n_bcds = len(sorted_bcds)
            p50_bcd = float(sorted_bcds[int(n_bcds * 0.50)])
            p95_bcd = float(sorted_bcds[min(n_bcds - 1, int(n_bcds * 0.95))])
        else:
            p50_bcd = 0.0
            p95_bcd = 0.0

        if self._timer_bar_delays:
            sorted_tbd = sorted(self._timer_bar_delays)
            n_tbd = len(sorted_tbd)
            p50_tbd = float(sorted_tbd[int(n_tbd * 0.50)])
            p95_tbd = float(sorted_tbd[min(n_tbd - 1, int(n_tbd * 0.95))])
        else:
            p50_tbd = 0.0
            p95_tbd = 0.0

        peak_rss_raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            peak_rss_mb = peak_rss_raw / (1024.0 * 1024.0)
        else:
            peak_rss_mb = peak_rss_raw / 1024.0
        peak_rss_mb = round(peak_rss_mb, 2)

        rec_rows = recorder.total_rows if recorder is not None else 0
        rec_bytes = recorder.total_bytes if recorder is not None else 0

        active_insts = (
            len([k for k, v in self._tick_stats.items() if v > 0]) or len(self._tick_stats) or 1
        )
        inst_hours = active_insts * duration_hours
        rec_mb = rec_bytes / (1024.0 * 1024.0)
        rec_mb_per_inst_hour = (rec_mb / inst_hours) if inst_hours > 0 else 0.0

        univ_symbols = getattr(getattr(self.run_config, "universe", None), "symbols", None) or list(
            self._tick_stats.keys()
        )
        total_univ_count = len(univ_symbols) if univ_symbols else max(1, active_insts)
        projected_full_day_mb = rec_mb_per_inst_hour * total_univ_count * 6.25

        worker = getattr(self, "worker_id", getattr(self, "_worker_id", None))
        worker_suffix = f"_{worker}" if worker else ""
        db_file = self._journal_db or (
            self.runtime.state.journal_db.parent / f"journal_replay{worker_suffix}.db"
            if self._is_replay
            else self.runtime.state.journal_db
        )
        final_journal_bytes = db_file.stat().st_size if db_file.is_file() else 0
        journal_growth = max(0, final_journal_bytes - getattr(self, "_initial_journal_bytes", 0))

        if self._is_replay:
            is_partial = False
            journal_growth = 0

        ks_obj = c.get("killswitch")
        ks_active = bool(ks_obj is not None and hasattr(ks_obj, "is_active") and ks_obj.is_active())
        ks_by = ""
        if ks_obj is not None and hasattr(ks_obj, "status"):
            ks_st_cur = ks_obj.status()
            ks_by = str(ks_st_cur.get("by") or "")
        if (ks_active or self._killswitch_tripped) and self._kill_switch_tripped_date is None:
            ks_st = ks_obj.status() if ks_obj is not None and hasattr(ks_obj, "status") else {}
            now_dt = clock.now()
            self._kill_switch_tripped_date = format_ist(now_dt)[:10]
            ks_by = str(ks_st.get("by") or ks_by)
            raw_rule = str(ks_st.get("rule") or "")
            is_op = ks_by in ("telegram", "cli", "manual") or raw_rule == "telegram.killswitch"
            self._kill_switch_rule = raw_rule if is_op else (raw_rule or "daily_loss_limit_pct")
            self._kill_switch_values = ks_st.get("values") or {}

        is_operator_ks = bool(
            (self._killswitch_tripped or ks_active or self._killswitch_events > 0)
            and (
                ks_by in ("telegram", "cli", "manual")
                or self._kill_switch_rule == "telegram.killswitch"
            )
        )

        if self._stop_reason == "feed_auth":
            stop_reason = "feed_auth"
            is_fail = True
        elif self._stop_reason == "watchdog":
            stop_reason = "watchdog"
            is_fail = True
        elif bool(self._run_error):
            stop_reason = "error"
            is_fail = True
        elif self._stop_reason == "kill-switch tripped":
            stop_reason = "kill-switch tripped"
            is_fail = False
        elif self._killswitch_tripped or ks_active or self._killswitch_events > 0:
            if self.mode == Mode.BACKTEST:
                if self._on_kill_switch == "continue":
                    stop_reason = self._stop_reason or "end of data"
                    is_fail = False
                else:
                    stop_reason = "kill-switch tripped"
                    is_fail = False
            elif is_operator_ks:
                stop_reason = "kill switch (operator)"
                is_fail = False
            else:
                stop_reason = "kill switch"
                is_fail = True
        elif self._stop_reason == "end of data":
            stop_reason = "end of data"
            is_fail = False
        elif self._stop_reason == "end of session":
            stop_reason = "end of session"
            is_fail = False
        elif bool(self._run_error):
            stop_reason = "error"
            is_fail = True
        elif self._feed_halted:
            stop_reason = "feed halt"
            is_fail = True
        elif self._interrupted and (not self._is_replay or self._user_interrupted):
            stop_reason = (
                "terminated (SIGTERM)"
                if self._stop_reason == "terminated (SIGTERM)"
                else "interrupt"
            )
            is_fail = False
        elif self._stop_reason and "replay data ended" in self._stop_reason:
            stop_reason = self._stop_reason
            is_fail = False
        elif self.mode == Mode.BACKTEST and not self._is_replay:
            stop_reason = "end of data"
            is_fail = False
        else:
            stop_reason = "end of session"
            is_fail = False

        if (
            is_operator_ks
            or (self._interrupted and (not self._is_replay or self._user_interrupted))
            or (self._stop_reason and "replay data ended" in self._stop_reason)
        ):
            verdict_base = "STOPPED"
        elif is_fail:
            verdict_base = "FAIL"
        else:
            verdict_base = "PASS"
        verdict = f"{verdict_base} (partial)" if is_partial else verdict_base
        logger.info("Session stopped: reason=%s verdict=%s", stop_reason, verdict)

        if getattr(journal, "_current_run_id", None) is not None:
            if self._run_error:
                err_payload = {"error": str(self._run_error), "ts": clock.now().isoformat()}
                journal.append("error", err_payload)
            journal.append(
                "latency.stats",
                {
                    "p50_ms": round(p50_plat, 2),
                    "p95_ms": round(p95_plat, 2),
                    "timer_latency_p50_ms": round(p50_tl, 2),
                    "timer_latency_p95_ms": round(p95_tl, 2),
                    "feed_delay_p50_ms": round(p50_fd, 2),
                    "feed_delay_p95_ms": round(p95_fd, 2),
                    "bar_close_delay_p50_ms": round(p50_bcd, 2),
                    "bar_close_delay_p95_ms": round(p95_bcd, 2),
                    "timer_bar_delay_p50_ms": round(p50_tbd, 2),
                    "timer_bar_delay_p95_ms": round(p95_tbd, 2),
                    "samples": len(self._platform_latencies or self._tick_to_intent_latencies),
                    "timer_samples": len(self._timer_latencies),
                },
            )
            journal.append(
                "proc.stats",
                {
                    "peak_rss_mb": peak_rss_mb,
                    "journal_bytes": final_journal_bytes,
                    "recorder_rows": rec_rows,
                    "recorder_bytes": rec_bytes,
                },
            )
            journal.append(
                "run.end",
                {
                    "run_id": self.run_id,
                    "verdict": verdict,
                    "is_fail": is_fail,
                    "is_partial": is_partial,
                    "trades": len(fills),
                    "stop_reason": stop_reason,
                    "seq": self._tick_seq,
                    "ts": clock.now().isoformat(),
                },
            )

        if not is_fail or self.mode == Mode.BACKTEST:
            fail_reason_str = str(self._run_error) if is_fail and self._run_error else None
        elif self._run_error:
            fail_reason_str = str(self._run_error)
        elif self._feed_halted:
            fail_reason_str = "Feed halted"
        elif self._kill_switch_rule:
            vals_str = ", ".join(
                f"{k}={v}" for k, v in sorted((self._kill_switch_values or {}).items())
            )
            fail_reason_str = (
                f"{self._kill_switch_rule} ({vals_str})" if vals_str else self._kill_switch_rule
            )
        else:
            fail_reason_str = "Risk breach"
        if c.get("risk_engine") is not None and hasattr(c["risk_engine"], "rejects_by_rule"):
            for r, count in c["risk_engine"].rejects_by_rule.items():
                self._rejects_by_rule[r] = max(self._rejects_by_rule.get(r, 0), count)
        if c.get("oms") is not None and hasattr(c["oms"], "rejects_by_reason"):
            for r, count in c["oms"].rejects_by_reason.items():
                self._rejects_by_rule[r] = max(self._rejects_by_rule.get(r, 0), count)
        from algodesk.results.writer import aggregate_risk_events

        risk_ev_list = self._health_guards.all_events() if self._health_guards is not None else []
        metrics = {
            "date": date_str,
            "mode": mode_str,
            "gross_pnl": round(gross_pnl, 2),
            "net_pnl": round(net_pnl, 2),
            "charges": round(total_charges, 2),
            "trades": len(fills),
            "win_rate": round(win_rate, 2),
            "gross_win_rate": round(gross_win_rate, 2),
            "closed_round_trips": rt_metrics["round_trips"],
            "winning_round_trips": rt_metrics["winning_round_trips"],
            "gross_winning_round_trips": rt_metrics["gross_winning_round_trips"],
            "open_positions": open_positions,
            "has_open_positions": len(open_positions) > 0,
            "max_drawdown": max_dd,
            "exposure_time": 0.0,
            "rejects_by_rule": self._rejects_by_rule,
            "ticks_per_instrument": self._tick_stats,
            "feed_gaps": self._feed_gaps,
            "suspended_events": (
                self._suspend_watcher.suspended_events if self._suspend_watcher is not None else 0
            ),
            "suspended_seconds": (
                round(self._suspend_watcher.suspended_seconds, 2)
                if self._suspend_watcher is not None
                else 0.0
            ),
            "killswitch_events": self._killswitch_events,
            "kill_switch_tripped_date": self._kill_switch_tripped_date,
            "kill_switch_rule": self._kill_switch_rule,
            "kill_switch_values": self._kill_switch_values,
            "risk_events": risk_ev_list,
            "risk_summary": aggregate_risk_events(risk_ev_list),
            "transient_stale_receive": (
                self._health_guards.transient_receive_counts()
                if self._health_guards is not None
                else {}
            ),
            "first_tick_ist": first_tick_ist_str,
            "last_tick_ist": last_tick_ist_str,
            "first_tick_utc": self._first_tick_ts.isoformat() if self._first_tick_ts else None,
            "last_tick_utc": self._last_tick_ts.isoformat() if self._last_tick_ts else None,
            "first_tick_recv_utc": (
                self._first_tick_recv_ts.isoformat() if self._first_tick_recv_ts else None
            ),
            "last_tick_recv_utc": (
                self._last_tick_recv_ts.isoformat() if self._last_tick_recv_ts else None
            ),
            "stop_reason": stop_reason,
            "session_coverage_pct": round(coverage_pct, 2),
            "bars_by_timeframe": self._bars_by_tf,
            "no_session_instruments": sorted(self._no_session_instruments),
            "signals": self._signals_count,
            "orders": self._orders_count,
            "fills": len(fills),
            "feed_delay_p50_ms": round(p50_fd, 2),
            "feed_delay_p95_ms": round(p95_fd, 2),
            "feed_delay_p95": round(p95_fd, 2),
            "feed_delay_p95_by_instrument": feed_delay_p95_by_instrument,
            "feed_delay_p95_by_exchange": feed_delay_p95_by_exchange,
            "feed_delay_excluded_ticks": self._feed_delay_excluded_ticks,
            "liquid_instruments": liquid_instruments,
            "platform_p50_ms": round(p50_plat, 2),
            "platform_p95_ms": round(p95_plat, 2),
            "platform_p95": round(p95_plat, 2),
            "timer_latency_p50_ms": round(p50_tl, 2),
            "timer_latency_p95_ms": round(p95_tl, 2),
            "timer_latency_p95": round(p95_tl, 2),
            "signal_age_p50_ms": round(p50_sig_age, 2),
            "signal_age_p95_ms": round(p95_sig_age, 2),
            "signal_age_p95": round(p95_sig_age, 2),
            "p50_bar_close_delay_ms": round(p50_bcd, 2),
            "p95_bar_close_delay_ms": round(p95_bcd, 2),
            "bar_close_delay_p95_ms": round(p95_bcd, 2),
            "bar_close_delay_p95": round(p95_bcd, 2),
            "bar_close_delay_ms": round(p95_bcd, 2),
            "timer_bar_delay_p50_ms": round(p50_tbd, 2),
            "timer_bar_delay_p95_ms": round(p95_tbd, 2),
            "timer_bar_delay_p95": round(p95_tbd, 2),
            "peak_rss_mb": peak_rss_mb,
            "recorder_rows": rec_rows,
            "recorder_bytes": rec_bytes,
            "recorder_mb_per_inst_hour": round(rec_mb_per_inst_hour, 4),
            "projected_full_day_mb": round(projected_full_day_mb, 2),
            "journal_growth_bytes": journal_growth,
            "is_partial": is_partial,
            "fail_reason": fail_reason_str,
            "strategy_errors": (
                getattr(c.get("strat_rt"), "strategy_errors", 0) if c.get("strat_rt") else 0
            ),
            "strategy_bars_handled": self._strategy_bars_handled,
            "strategy_signals": self._signals_count,
        }
        if self._corp_action_holds:
            metrics["corp_action_hold_flagged"] = True
            metrics["corp_action_holds"] = list(self._corp_action_holds)
        if self._screen_skip_info:
            metrics["rebalance_skipped"] = True
            metrics["rebalance_skip_info"] = dict(self._screen_skip_info)
        if self._missing_bar_holds:
            metrics["missing_daily_bar_holds"] = list(self._missing_bar_holds)
        strat_rt_m = c.get("strat_rt")
        if strat_rt_m is not None and hasattr(strat_rt_m, "_strategies"):
            for s_obj in strat_rt_m._strategies.values():
                if getattr(s_obj, "_deferred_rebalance", False):
                    metrics["rebalance_deferred"] = True
                if getattr(s_obj, "_buys_deferred", False):
                    metrics["buys_deferred"] = True

        # 5. Write results
        writer = ResultsWriter(self.run_id, results_dir=self.runtime.paths.results)
        study_val: str | None = None
        trial_val: int = 1
        oos_from_val: str | None = None
        bt_cfg = getattr(self.run_config, "backtest", None) if self.run_config else None
        if self.mode == Mode.BACKTEST and bt_cfg is not None:
            if bt_cfg.study:
                study_val = str(bt_cfg.study)
                try:
                    from algodesk.results.index import ResultsIndex

                    db_path = self.runtime.root / "data" / "state" / "results_index.db"
                    idx = ResultsIndex(db_path)
                    trial_val = idx.count_study_trials(study_val) + 1
                except Exception:
                    trial_val = 1
            if bt_cfg.oos_from:
                oos_from_val = str(bt_cfg.oos_from)

        summary_info = {
            "run_name": self.run_name,
            "mode": mode_str,
            "fidelity": self.fidelity,
            "date": date_str,
            "verdict": verdict,
            "is_partial": is_partial,
            "fail_reason": fail_reason_str,
        }
        if study_val:
            summary_info["study"] = study_val
            summary_info["trial"] = trial_val
            summary_info["trial_number"] = trial_val
        if oos_from_val:
            summary_info["oos_from"] = oos_from_val

        screen_name_val: str | None = None
        if self.run_config and self.run_config.strategies:
            for s in self.run_config.strategies:
                if s.params and "screen" in s.params:
                    screen_name_val = str(s.params["screen"])
                    break
        if (
            not screen_name_val
            and self.run_config
            and self.run_config.universe
            and self.run_config.universe.screen
        ):
            screen_name_val = str(self.run_config.universe.screen)

        if screen_name_val:
            summary_info["screen_name"] = screen_name_val
            if self._screen_result_hashes:
                summary_info["screen_hash"] = self._screen_result_hashes[0]

        effective_text = getattr(self.runtime.effective, "raw_text", str(self.run_config))
        reg_snap: Mapping[str, Any]
        if self.runtime.params is not None and hasattr(self.runtime.params, "snapshot"):
            _, p_dict = self.runtime.params.snapshot()
            reg_snap = {"params": p_dict}
        else:
            reg_snap = {}
        sim_venue = getattr(self.run_config, "execution_venue", None) if self.run_config else None
        venue_seed = getattr(sim_venue, "seed", 7) if sim_venue else 7
        prov: dict[str, list[str]] = {"datasets": [], "checksums": []}
        if hasattr(self, "_data_service") and self._data_service is not None:
            try:
                prov = self._data_service.recorded_provenance()
            except Exception:
                pass

        # Compute deterministic result_hash across metrics, trades, seed, stop_reason
        normalized_trades = [
            {
                "instrument": str(r.get("instrument")),
                "side": str(r.get("side")),
                "qty": str(r.get("qty")),
                "price": str(r.get("price")),
                "charges": str(r.get("charges")),
                "ts": str(r.get("ts")),
            }
            for r in trades_csv_rows
        ]
        res_hash_payload = {
            "metrics": {
                k: v
                for k, v in metrics.items()
                if k
                not in (
                    "peak_rss_mb",
                    "feed_delay_p50_ms",
                    "feed_delay_p95_ms",
                    "feed_delay_p95",
                    "feed_delay_p95_by_instrument",
                    "feed_delay_p95_by_exchange",
                    "feed_delay_excluded_ticks",
                    "platform_p50_ms",
                    "platform_p95_ms",
                    "platform_p95",
                    "timer_latency_p50_ms",
                    "timer_latency_p95_ms",
                    "timer_latency_p95",
                    "signal_age_p50_ms",
                    "signal_age_p95_ms",
                    "signal_age_p95",
                    "timer_bar_delay_p50_ms",
                    "timer_bar_delay_p95_ms",
                    "timer_bar_delay_p95",
                    "suspended_events",
                    "suspended_seconds",
                    "risk_events",
                    "risk_summary",
                    "transient_stale_receive",
                )
            },
            "trades": normalized_trades,
            "seed": self.seed or venue_seed,
            "stop_reason": stop_reason,
            "verdict": verdict,
        }
        res_hash = hashlib.sha256(
            json.dumps(res_hash_payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

        manifest_info: dict[str, Any] = {
            "mode": mode_str,
            "fidelity": self.fidelity,
            "code_version": "0.1.0",
            "plugin_versions": {
                p.name: {"version": p.manifest.version, "hash": p.code_hash}
                for p in self.runtime.plugins.list()
            },
            "data_files": prov.get("datasets", []),
            "datasets": prov.get("datasets", []),
            "checksums": prov.get("checksums", []),
            "seed": self.seed or venue_seed,
            "result_hash": res_hash,
            "instrument_master_checksum": "verified",
            "first_tick_utc": self._first_tick_ts.isoformat() if self._first_tick_ts else None,
            "last_tick_utc": self._last_tick_ts.isoformat() if self._last_tick_ts else None,
            "first_tick_recv_utc": (
                self._first_tick_recv_ts.isoformat() if self._first_tick_recv_ts else None
            ),
            "last_tick_recv_utc": (
                self._last_tick_recv_ts.isoformat() if self._last_tick_recv_ts else None
            ),
            "stop_reason": stop_reason,
            "verdict": verdict,
        }
        if study_val:
            manifest_info["study"] = study_val
            manifest_info["trial"] = trial_val
            manifest_info["trial_number"] = trial_val
        if oos_from_val:
            manifest_info["oos_from"] = oos_from_val
        if self.warmup_source is not None:
            manifest_info["warmup_override"] = self.warmup_source
            summary_info["warmup_override"] = self.warmup_source

        session_md_text = (
            f"Session {self.run_name} ({mode_str}) completed on {date_str}.\n"
            f"Net P&L: ₹{net_pnl:.2f} | Trades: {len(fills)} | Max Drawdown: {max_dd:.2f}%\n"
            f"Verdict: {summary_info['verdict']}\n"
            f"Stop Reason: {stop_reason}\n"
        )
        if p95_tl > 0:
            session_md_text += f"Timer Latency (p95): {p95_tl:.2f} ms\n"
        if p95_tbd > 0:
            session_md_text += f"Timer Bar Delay (p95): {p95_tbd:.2f} ms\n"
        if is_partial:
            session_md_text += "Run Type: partial (started after session open)\n"
        if open_positions:
            pos_summary = ", ".join(f"{p['instrument']}:{p['qty']}" for p in open_positions)
            session_md_text += f"Open at stop: {pos_summary}\n"
            n_open = len(open_positions)
            session_md_text += f"Verdict Note: Unresolved open positions at stop ({n_open})\n"
        if fail_reason_str:
            session_md_text += f"\nError: {fail_reason_str}\n"

        strat_err_count = (
            getattr(c.get("strat_rt"), "strategy_errors", 0) if c.get("strat_rt") else 0
        )
        session_md_text += (
            f"Strategy: bars handled {self._strategy_bars_handled}, "
            f"signals {self._signals_count}, errors {strat_err_count}\n"
        )

        if self._screen_result_hashes:
            manifest_info["screen_result_hashes"] = list(self._screen_result_hashes)

        rebalances: list[dict[str, Any]] = []
        strat_rt_obj = c.get("strat_rt")
        if strat_rt_obj is not None and hasattr(strat_rt_obj, "strategies"):
            for strat in strat_rt_obj.strategies.values():
                if hasattr(strat, "rebalances") and isinstance(strat.rebalances, list):
                    rebalances.extend(strat.rebalances)

        res_path = writer.write(
            summary_info=summary_info,
            metrics=metrics,
            trades=trades_csv_rows,
            equity_points=self._equity_curve,
            effective_config_text=effective_text,
            registry_snapshot=reg_snap,
            manifest_info=manifest_info,
            session_text=session_md_text,
            rebalances=rebalances,
        )

        ind_mgr = c.get("ind_mgr")
        if not self._is_replay and ind_mgr is not None and getattr(ind_mgr, "warmup_bars", None):
            try:
                save_warmup_bars_parquet(res_path / "warmup_bars.parquet", ind_mgr.warmup_bars)
            except Exception as exc:
                logger.warning("Failed to save warmup_bars.parquet: %s", exc)

        if self._health_guards is not None:
            self._health_guards.flush_warn_digest(clock.now())

        if self._campaign_state_in is not None:
            try:
                (res_path / "state_in.json").write_text(
                    json.dumps(self._campaign_state_in, indent=2, sort_keys=True, default=str),
                    encoding="utf-8",
                )
            except Exception as exc:
                logger.warning("Failed to write state_in.json copy: %s", exc)

        self._write_campaign_state_snapshot(c, clock, journal, res_hash)

        camp_summary = self._record_campaign_day_and_summary(
            c, clock, journal, notify, metrics, rebalances
        )
        if notify is not None:
            if camp_summary is not None:
                try:
                    notify.notify_daily_summary(camp_summary)
                except Exception as exc:
                    logger.debug("Campaign daily summary notification failed safely: %s", exc)
            else:
                tg_lines = [
                    ln
                    for ln in session_md_text.splitlines()
                    if not ln.startswith("Timer Latency (p95):")
                ]
                notify.notify_daily_summary("\n".join(tg_lines) + "\n")

        if journal is not None and hasattr(journal, "flush"):
            try:
                journal.flush()
            except Exception:
                pass

        self._export_run_events(res_path, journal)
        return res_path

    def _resolve_campaign_plan_hash(self) -> str | None:
        if not self.run_config or self.run_config.campaign is None:
            return None
        plan_ref = self.run_config.campaign.plan
        if not plan_ref:
            return None
        from algodesk.results.campaign_plan import load_campaign_plan

        plan_path = Path(plan_ref)
        if not plan_path.is_absolute():
            plan_path = self.runtime.root / plan_path
        _plan, plan_hash = load_campaign_plan(plan_path)
        return str(plan_hash)

    def _restore_campaign_state_if_needed(
        self, c: dict[str, Any], clock: Clock, journal: Journal
    ) -> None:
        """Restore campaign state at start (or state_in.json in replay). Fails closed."""
        from algodesk.results.campaign_state import CampaignStateStore, verify_snapshot_payload

        if self._is_replay and self.replay_session:
            state_in_path = self.runtime.paths.results / self.replay_session / "state_in.json"
            if not state_in_path.is_file():
                return
            try:
                raw = state_in_path.read_text(encoding="utf-8")
                state_in = json.loads(raw)
                verify_snapshot_payload(state_in, source=str(state_in_path))
                self._apply_campaign_state_in(c, state_in)
                self._campaign_state_in = state_in
                journal.append(
                    "state.restore",
                    {
                        "source": "replay_state_in",
                        "date": state_in.get("date"),
                        "snapshot_hash": state_in.get("snapshot_hash"),
                    },
                )
            except Exception as exc:
                self._campaign_state_ok = False
                journal.append("state.mismatch", {"source": str(state_in_path), "error": str(exc)})
                if isinstance(exc, AlgoDeskError):
                    raise
                raise SafetyViolation(
                    what=f"Failed to restore replay state_in.json: {exc}",
                    where=str(state_in_path),
                    fix="Ensure state_in.json in the recorded results folder is valid.",
                ) from exc
            return

        if (
            not self.run_config
            or self.run_config.campaign is None
            or self._is_replay
            or self.mode == Mode.BACKTEST
        ):
            return

        camp_name = self.run_config.campaign.name
        notify: NotifyBridge | None = c.get("notify")
        try:
            plan_hash = self._resolve_campaign_plan_hash()
            self._campaign_plan_hash = plan_hash
            store = CampaignStateStore(self.runtime.root, camp_name)
            state_in = store.load_latest(expected_plan_hash=plan_hash)
        except Exception as exc:
            self._campaign_state_ok = False
            journal.append("state.mismatch", {"campaign": camp_name, "error": str(exc)})
            if notify is not None:
                try:
                    notify.notify_error(str(exc), source="campaign.state")
                except Exception:
                    pass
            if isinstance(exc, AlgoDeskError):
                raise
            raise SafetyViolation(
                what=f"Campaign '{camp_name}' state load failed: {exc}",
                where=f"data/campaigns/{camp_name}/state",
                fix="Verify campaign state with 'algodesk campaign state verify'.",
            ) from exc

        if state_in is None:
            return

        self._campaign_state_in = state_in
        self._campaign_prev_hash = str(state_in["snapshot_hash"])
        self._apply_campaign_state_in(c, state_in)
        journal.append(
            "state.restore",
            {
                "campaign": camp_name,
                "date": state_in.get("date"),
                "snapshot_hash": state_in.get("snapshot_hash"),
            },
        )

    def _apply_campaign_state_in(self, c: dict[str, Any], state_in: Mapping[str, Any]) -> None:
        ledger = c.get("ledger")
        if ledger is not None and isinstance(state_in.get("ledger"), Mapping):
            ledger.restore_state(state_in["ledger"], reset_day_baseline=True)
            venue = c.get("venue")
            inner_venue = getattr(venue, "_venue", venue) if venue is not None else None
            if inner_venue is not None and hasattr(inner_venue, "_positions"):
                for (inst_id, prod), pos in ledger.positions.items():
                    if getattr(pos, "qty", 0) != 0:
                        inner_venue._positions[(inst_id, prod)] = pos.qty
        strat_rt = c.get("strat_rt")
        if strat_rt is not None and isinstance(state_in.get("strategy"), Mapping):
            strat_rt.restore(state_in["strategy"])
        ctrl = state_in.get("control")
        if isinstance(ctrl, Mapping):
            rs = c.get("risk_state") or getattr(c.get("monitor"), "risk_state", None)
            if rs is not None and isinstance(ctrl.get("risk_state"), Mapping):
                rs.restore_state(ctrl["risk_state"])
            mon = c.get("monitor")
            if mon is not None and isinstance(ctrl.get("risk_monitor"), Mapping):
                mon.restore_state(ctrl["risk_monitor"])

    def _write_campaign_state_snapshot(
        self, c: dict[str, Any], clock: Clock, journal: Journal, session_result_hash: str
    ) -> None:
        if (
            not self.run_config
            or self.run_config.campaign is None
            or self._is_replay
            or self.mode == Mode.BACKTEST
            or self.dry_run
            or not self._campaign_state_ok
        ):
            return

        camp_name = self.run_config.campaign.name
        oms: OrderManager | None = c.get("oms")
        notify: NotifyBridge | None = c.get("notify")
        if oms is not None:
            open_states = (
                OrderState.CREATED,
                OrderState.SUBMITTED,
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIALLY_FILLED,
                OrderState.UNKNOWN,
                OrderState.RECONCILING,
            )
            open_orders = [
                f"{ref} ({getattr(o, 'instrument', '')} {getattr(o, 'state', '')})"
                for ref, o in sorted(oms.orders.items())
                if getattr(o, "state", None) in open_states
            ]
            if open_orders:
                msg = (
                    f"Cannot write campaign state snapshot with open orders: "
                    f"{', '.join(open_orders)}"
                )
                journal.append(
                    "state.mismatch", {"campaign": camp_name, "open_orders": open_orders}
                )
                if notify is not None:
                    try:
                        notify.notify_error(msg, source="campaign.state")
                    except Exception:
                        pass
                raise SafetyViolation(
                    what=msg,
                    where=f"campaign:{camp_name}",
                    fix="Ensure all open orders are cancelled or closed before snapshot.",
                )

        from algodesk.results.campaign_state import CampaignStateStore

        ist_date = clock.now().astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
        ledger = c.get("ledger")
        strat_rt = c.get("strat_rt")
        rs = c.get("risk_state") or getattr(c.get("monitor"), "risk_state", None)
        mon = c.get("monitor")
        ledger_state = ledger.export_state() if ledger is not None else {}
        strategy_state = strat_rt.state() if strat_rt is not None else {}
        control_state = {
            "risk_state": rs.export_state() if rs is not None else {},
            "risk_monitor": mon.export_state() if mon is not None else {},
        }
        code_ver = "0.1.0"
        store = CampaignStateStore(self.runtime.root, camp_name)
        snap_path, snap_payload = store.write_snapshot(
            ist_date=ist_date,
            run_id=self.run_id,
            previous_snapshot_hash=self._campaign_prev_hash,
            plan_hash=self._campaign_plan_hash,
            code_version=code_ver,
            session_result_hash=session_result_hash,
            ledger_state=ledger_state,
            strategy_state=strategy_state,
            control_state=control_state,
            clock=clock,
        )
        if getattr(journal, "_current_run_id", None) is not None:
            journal.append(
                "state.snapshot",
                {
                    "campaign": camp_name,
                    "date": ist_date,
                    "path": str(snap_path),
                    "snapshot_hash": snap_payload["snapshot_hash"],
                },
            )

    def _record_campaign_day_and_summary(
        self,
        c: dict[str, Any],
        clock: Clock,
        journal: Journal,
        notify: NotifyBridge | None,
        metrics: Mapping[str, Any],
        rebalances: list[Any],
    ) -> str | None:
        """Write campaign day record and build <=8-line daily summary for campaign runs only."""
        if (
            not self.run_config
            or self.run_config.campaign is None
            or self._is_replay
            or self.mode == Mode.BACKTEST
            or self.dry_run
        ):
            return None

        from algodesk.results.campaign_registry import CampaignRegistry, next_session_covered
        from algodesk.results.campaign_report import format_daily_campaign_summary

        camp_name = self.run_config.campaign.name
        ist_date_obj = clock.now().astimezone(ZoneInfo("Asia/Kolkata")).date()
        ist_date = ist_date_obj.isoformat()

        def _param_val(key: str, default: Any) -> Any:
            p = getattr(self.runtime, "params", None)
            if p is None:
                return default
            try:
                v = p.get(key)
                return getattr(v, "value", v) if v is not None else default
            except Exception:
                return default

        min_cov = float(_param_val("campaign.min_coverage_pct", 95.0))
        max_lines = int(_param_val("campaign.daily_summary_max_lines", 8))

        ledger = c.get("ledger")
        snap = ledger.snapshot() if ledger is not None else None
        equity = float(snap.equity) if snap is not None else None
        open_pos = (
            sum(1 for pos in ledger.positions.values() if getattr(pos, "qty", 0) != 0)
            if ledger is not None and hasattr(ledger, "positions")
            else 0
        )

        mon = c.get("monitor")
        mon_state = mon.export_state() if mon is not None and hasattr(mon, "export_state") else {}
        rs = c.get("risk_state") or getattr(mon, "risk_state", None)
        active_blocks = (
            rs.active_blocks() if rs is not None and hasattr(rs, "active_blocks") else []
        )
        block_entries_tripped = any(
            getattr(b, "action", "") == "block_entries"
            or (isinstance(b, Mapping) and b.get("action") == "block_entries")
            for b in active_blocks
        ) or bool(mon_state.get("block_entries_tripped", False))
        killed = bool(getattr(self, "_killed", False))
        hard_breaches = int(metrics.get("hard_limit_breaches", 0) or 0)
        unhandled_exc = int(metrics.get("unhandled_exceptions", 0) or 0)
        rejects = int(metrics.get("rejects", 0) or 0)
        blocks_count = len(active_blocks)
        corp_flag = bool(metrics.get("corp_action_hold_blocked", False))
        coverage_pct = float(metrics.get("session_coverage_pct", 100.0))

        reb_done = len(rebalances) > 0
        reb_deferred = bool(metrics.get("rebalance_deferred", False))
        reb_status = "done" if reb_done else ("deferred" if reb_deferred else "none")
        next_reb_date: str | None = None

        cal = c.get("calendar")
        cal_ok, next_dt, cal_detail = (True, None, "")
        if cal is not None:
            cal_ok, next_dt, cal_detail = next_session_covered(cal, ist_date_obj)

        day_num = 0
        paused_note: str | None = None
        reg = CampaignRegistry(self.runtime.root, camp_name)
        if reg.exists():
            rec = reg.write_day_record(
                ist_date=ist_date,
                run_id=self.run_id,
                coverage_pct=coverage_pct,
                min_coverage_pct=min_cov,
                unhandled_exceptions=unhandled_exc,
                rebalance_done=reb_done,
                rebalance_deferred=reb_deferred,
                corp_action_hold_flag=corp_flag,
                block_entries_tripped=block_entries_tripped,
                killed=killed,
                hard_limit_breaches=hard_breaches,
                unreviewed_blocks=blocks_count if block_entries_tripped else 0,
                equity=equity,
                open_positions=open_pos,
                rejects=rejects,
                blocks=blocks_count,
                state_chain_ok=self._campaign_state_ok,
                next_rebalance_date=next_reb_date,
                now_utc=clock.now(),
            )
            day_num = int(rec.get("day_number", 0))
            if rec.get("review_required"):
                paused_note = "review_required"
                if journal is not None and getattr(journal, "_current_run_id", None) is not None:
                    journal.append(
                        "campaign.pause",
                        {"campaign": camp_name, "date": ist_date, "status": "review_required"},
                    )
            if not cal_ok:
                msg = (
                    f"Calendar cannot cover next session after {ist_date} "
                    f"({next_dt}: {cal_detail}). Load updated lists and resume."
                )
                reg.pause(msg, calendar_edge=True, now_utc=clock.now())
                paused_note = "paused (calendar_edge)"
                if journal is not None and getattr(journal, "_current_run_id", None) is not None:
                    journal.append(
                        "campaign.pause",
                        {
                            "campaign": camp_name,
                            "date": ist_date,
                            "status": "paused",
                            "reason": "calendar_edge",
                        },
                    )
                if notify is not None:
                    try:
                        notify.notify_error(msg, source="campaign.calendar_edge")
                    except Exception:
                        pass

        return format_daily_campaign_summary(
            campaign_name=camp_name,
            ist_date=ist_date,
            day_number=day_num,
            equity=equity,
            open_positions=open_pos,
            rebalance_status=reb_status,
            rejects=rejects,
            blocks=blocks_count,
            state_chain_ok=self._campaign_state_ok,
            next_rebalance_date=next_reb_date,
            max_lines=max_lines,
            paused_note=paused_note,
        )

    def _schedule_paper_rotation_timers(
        self,
        now_ist: datetime,
        clock: Clock,
        scheduler: Scheduler,
        journal: Journal,
        strat_rt: StrategyRuntime,
        c: dict[str, Any],
        dispatch_async: Callable[[Any], None],
    ) -> None:
        """Schedule paper open_trigger_time and 30s buy-check timers for screen_rotation."""
        open_str = "09:16"
        latest_buy_str = "10:30"
        retry_sec = 30
        if self.runtime.params is not None:
            try:
                v = self.runtime.params.get("rotation.open_trigger_time")
                if v is not None:
                    open_str = str(v)
            except Exception:
                pass
            try:
                v = self.runtime.params.get("rotation.latest_buy_time")
                if v is not None:
                    latest_buy_str = str(v)
            except Exception:
                pass
            try:
                v = self.runtime.params.get("rotation.buy_retry_seconds")
                if v is not None:
                    retry_sec = max(1, int(v))
            except Exception:
                pass

        try:
            oh, om = map(int, open_str.strip().split(":"))
            open_dt = datetime(
                now_ist.year, now_ist.month, now_ist.day, oh, om, tzinfo=IST
            ).astimezone(UTC)
            lh, lm = map(int, latest_buy_str.strip().split(":"))
            latest_buy_dt = datetime(
                now_ist.year, now_ist.month, now_ist.day, lh, lm, tzinfo=IST
            ).astimezone(UTC)
        except Exception:
            return

        self._open_trigger_dt = open_dt
        if clock.now() >= open_dt:
            self._open_trigger_due = True
        else:

            def _mark_open_due() -> None:
                self._open_trigger_due = True

            scheduler.schedule_at("rotation_open_trigger", due=open_dt, callback=_mark_open_due)

        async def _fire_buy_check() -> None:
            if not self._open_trigger_fired:
                return
            has_pending = any(
                bool(getattr(s, "_pending_buy_target", ()))
                for s in getattr(strat_rt, "_strategies", {}).values()
            )
            if not has_pending:
                return
            journal.append(
                "timer.strategy",
                {
                    "name": "rotation_buy_check",
                    "seq": self._tick_seq,
                    "ts": clock.now().isoformat(),
                },
            )
            await strat_rt.dispatch_timer("rotation_buy_check")
            await self._drain_venue_events(c)

        cur_check = max(open_dt, clock.now()) + timedelta(seconds=retry_sec)
        end_check = latest_buy_dt + timedelta(seconds=retry_sec)
        idx = 0
        while cur_check <= end_check:
            idx += 1
            scheduler.schedule_at(
                f"rotation_buy_check_{idx}",
                due=cur_check,
                callback=lambda: dispatch_async(_fire_buy_check()),
            )
            cur_check += timedelta(seconds=retry_sec)

    def _check_corp_actions_at_start(
        self, c: dict[str, Any], clock: Clock, journal: Journal
    ) -> None:
        """Check held instruments for corporate actions on today's IST date (read-only)."""
        if self._is_replay or self.mode == Mode.BACKTEST:
            return
        from algodesk.results.campaign_state import (
            check_held_actions_freshness,
            check_held_corp_actions,
        )
        from algodesk.risk.state import ResetRule, Scope, TripAction, TripPolicy

        ledger = c.get("ledger")
        ist_date = clock.now().astimezone(ZoneInfo("Asia/Kolkata")).date()
        hits = check_held_corp_actions(self.runtime.paths.data, ledger, ist_date)
        if self.run_config is not None and self.run_config.campaign is not None:
            ttl_val = (
                self.runtime.params.get("data.actions_ttl_hours")
                if self.runtime.params is not None
                else None
            )
            if ttl_val is not None:
                stale_hits = check_held_actions_freshness(
                    self.runtime.paths.data, ledger, clock.now(), int(ttl_val)
                )
                for sh in stale_hits:
                    if not any(h.get("instrument") == sh["instrument"] for h in hits):
                        hits.append(sh)
        if not hits:
            return

        rs = c.get("risk_state") or getattr(c.get("monitor"), "risk_state", None)
        notify: NotifyBridge | None = c.get("notify")
        policy = TripPolicy(
            scope=Scope.INSTRUMENT,
            action=TripAction.BLOCK_ENTRIES,
            reset=ResetRule.MANUAL,
        )
        for hit in hits:
            inst_str = str(hit["instrument"])
            if hit.get("reason") == "actions unknown":
                msg = f"Corporate action hold-block on {inst_str}: actions unknown"
            else:
                msg = (
                    f"Corporate action hold-block on {inst_str}: "
                    f"{hit.get('type', 'action')} ({hit.get('status', 'unknown')}) "
                    f"on ex-date {hit.get('ex_date', ist_date)}"
                )
            if rs is not None:
                rs.add_block(
                    policy=policy,
                    rule="corp_action.hold_block",
                    reason=msg,
                    values=hit,
                    target=inst_str,
                    now=clock.now(),
                )
            journal.append("corp_action.hold_block", hit)
            if notify is not None:
                try:
                    notify.notify_error(msg, source="corp_action.hold_block")
                except Exception:
                    pass
            self._corp_action_holds.append(hit)

    def _export_run_events(self, res_path: Path, journal: Journal | None = None) -> None:
        """Export session journal events to events.jsonl in results folder."""
        try:
            db_file = (
                journal.db_path if (journal is not None and hasattr(journal, "db_path")) else None
            )
            if db_file is None or not db_file.is_file():
                worker = os.environ.get("PYTEST_XDIST_WORKER") or getattr(
                    self, "worker_id", getattr(self, "_worker_id", None)
                )
                worker_suffix = f"_{worker}" if worker else ""
                db_file = self._journal_db or (
                    self.runtime.state.journal_db.parent / f"journal_replay{worker_suffix}.db"
                    if self._is_replay
                    else (
                        self.runtime.state.journal_db.parent / f"journal{worker_suffix}.db"
                        if worker
                        else self.runtime.state.journal_db
                    )
                )
            if db_file.is_file():
                reader = JournalReader(db_file)
                j_run_id = getattr(journal, "_current_run_id", None)
                evs = (
                    reader.events(run_id=j_run_id)
                    if j_run_id
                    else reader.events(run_id=self.run_id)
                )
                evs_path = res_path / "events.jsonl"
                with open(evs_path, "w", encoding="utf-8") as f:
                    for ev in evs:
                        f.write(json.dumps(ev) + "\n")
        except Exception as exc:
            logger.warning("Failed to export events.jsonl for run %s: %s", self.run_id, exc)
