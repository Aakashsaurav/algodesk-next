"""Results writer generating session artifacts, metrics, and summary documents."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from algodesk.logs.formatting import format_ist
from algodesk.results.metrics import (
    compute_cagr,
    compute_daily_returns,
    compute_drawdown_metrics,
    compute_exposure_and_turnover,
    compute_round_trip_performance,
    compute_sharpe,
    compute_sortino,
    compute_total_return,
    compute_volatility,
)
from algodesk.results.roundtrips import RoundTrip, compute_round_trip_metrics

logger = logging.getLogger("algodesk.results.writer")


def compute_max_drawdown(equity_curve: Sequence[float]) -> float:
    """Calculate maximum peak-to-trough percentage drawdown from equity series."""
    dd, _ = compute_drawdown_metrics(equity_curve)
    return dd


def aggregate_risk_events(risk_events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate guard events per rule with counts, instruments, durations, and time span."""
    grouped: dict[str, dict[str, Any]] = {}
    for ev in risk_events:
        rule = str(ev.get("rule") or "unknown")
        target = str(ev.get("target") or "")
        action = str(ev.get("action") or "")
        start_t = str(ev.get("start_time") or "")
        end_t = str(ev.get("end_time") or start_t)
        dur = ev.get("duration_s")
        dur_f = float(dur) if dur is not None else 0.0

        bucket = grouped.get(rule)
        if bucket is None:
            bucket = {
                "rule": rule,
                "action": action,
                "events": 0,
                "instruments": set(),
                "total_duration_s": 0.0,
                "max_duration_s": 0.0,
                "first_time": start_t,
                "last_time": end_t,
            }
            grouped[rule] = bucket
        bucket["events"] += 1
        if target:
            bucket["instruments"].add(target)
        bucket["total_duration_s"] += dur_f
        if dur_f > bucket["max_duration_s"]:
            bucket["max_duration_s"] = dur_f
        if start_t and (not bucket["first_time"] or start_t < bucket["first_time"]):
            bucket["first_time"] = start_t
        if end_t and (not bucket["last_time"] or end_t > bucket["last_time"]):
            bucket["last_time"] = end_t

    rows: list[dict[str, Any]] = []
    for bucket in grouped.values():
        insts = sorted(bucket["instruments"])
        rows.append(
            {
                "rule": bucket["rule"],
                "action": bucket["action"],
                "events": bucket["events"],
                "instruments_affected": len(insts),
                "instruments": insts,
                "total_duration_s": round(bucket["total_duration_s"], 3),
                "max_duration_s": round(bucket["max_duration_s"], 3),
                "first_time": bucket["first_time"],
                "last_time": bucket["last_time"],
            }
        )
    rows.sort(key=lambda r: (-int(r["events"]), str(r["rule"])))
    return rows


class ResultsWriter:
    """Writes run artifacts to results/<run_id>/ directory conforming to ADR-031 and ADR-082."""

    def __init__(
        self,
        run_id: str,
        results_dir: Path | str = "results",
        params: Any | None = None,
    ) -> None:
        self.run_id = run_id
        self.results_dir = Path(results_dir)
        self.run_dir = self.results_dir / run_id
        self.params = params

    def write(
        self,
        summary_info: Mapping[str, Any],
        metrics: Mapping[str, Any],
        trades: Sequence[Mapping[str, Any]],
        equity_points: Sequence[Mapping[str, Any]],
        effective_config_text: str,
        registry_snapshot: Mapping[str, Any],
        manifest_info: Mapping[str, Any],
        session_text: str | None = None,
        orders: Sequence[Mapping[str, Any]] | None = None,
        rebalances: Sequence[Mapping[str, Any]] | None = None,
    ) -> Path:
        """Write all session artifacts. Writing succeeds even if partial failures occur."""
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.error("Failed to create results directory %s: %s", self.run_dir, exc)
            return self.run_dir

        mode = str(summary_info.get("mode") or manifest_info.get("mode", "paper")).lower()
        is_backtest = mode == "backtest"

        self._effective_config_text = effective_config_text
        # 1. Round trips and daily equity
        round_trips: list[RoundTrip] = []
        if trades:
            rt_res = compute_round_trip_metrics(trades)
            round_trips = rt_res.get("round_trip_details", [])

        if is_backtest:
            self._write_round_trips_csv(round_trips)
            self._write_equity_daily_csv(equity_points)
            self._write_orders_csv(orders, trades)
            self._write_rebalances_csv(rebalances or ())

        # 2. Enrich metrics and normalize session tick window fields
        enriched_metrics = dict(metrics)
        summary_dict = dict(summary_info)
        manifest_dict = dict(manifest_info)
        session_text_out = session_text
        if mode not in ("backtest", "replay"):
            enriched_metrics, summary_dict, manifest_dict, session_text_out = (
                self._normalize_session_report_fields(
                    enriched_metrics,
                    summary_dict,
                    manifest_dict,
                    session_text_out,
                )
            )
        mcx_trades = [
            t
            for t in trades
            if isinstance(t, Mapping) and str(t.get("instrument", "")).startswith("MCX")
        ]
        mcx_unmodelled = (
            any(float(t.get("charges", 0.0)) == 0.0 for t in mcx_trades) if mcx_trades else False
        )
        if mcx_unmodelled:
            enriched_metrics["assumptions"] = "MCX charges not modelled"

        if is_backtest:
            enriched_metrics = self._enrich_backtest_metrics(
                metrics=enriched_metrics,
                trades=trades,
                round_trips=round_trips,
                equity_points=equity_points,
                summary_info=summary_dict,
                registry_snapshot=registry_snapshot,
            )
            if mcx_unmodelled:
                enriched_metrics["assumptions"] = "MCX charges not modelled"

        # 3. Read readiness.json if present
        readiness_data = self._read_readiness_json()

        # 4. Manifest and Result Hash
        self._last_manifest = manifest_dict
        if is_backtest:
            self._update_backtest_manifest(
                manifest=manifest_dict,
                metrics=enriched_metrics,
                trades=trades,
                effective_config_text=effective_config_text,
                registry_snapshot=registry_snapshot,
                readiness_data=readiness_data,
            )

        # 5. Write artifacts
        self._write_summary(summary_dict, enriched_metrics, readiness_data, registry_snapshot)
        self._write_metrics(enriched_metrics)
        self._write_trades_csv(trades)
        self._write_equity_csv(equity_points)
        self._write_text_file("config.effective.txt", effective_config_text)
        self._write_json_file("registry.snapshot.json", registry_snapshot)
        self._write_json_file("manifest.json", manifest_dict)
        self._write_session_md(session_text_out, summary_dict, enriched_metrics)

        try:
            from algodesk.results.index import index_finalized_run

            index_finalized_run(self.run_dir)
        except Exception as exc:
            logger.warning("Failed to update results index for %s: %s", self.run_id, exc)

        return self.run_dir

    def _resolve_run_start_utc(
        self,
        metrics: Mapping[str, Any],
        summary_info: Mapping[str, Any],
    ) -> datetime | None:
        """Resolve run start UTC from metrics, journal.db, or run_id."""
        import re

        for raw in (metrics.get("run_start_utc"), summary_info.get("run_start_utc")):
            if raw:
                dt = self._parse_ts(raw)
                if dt is not None:
                    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

        root = self.results_dir.parent
        for db_name in ("journal.db", "journal_replay.db"):
            db_path = root / "data" / "state" / db_name
            if db_path.is_file():
                try:
                    from algodesk.journal.store import JournalReader

                    with JournalReader(db_path) as reader:
                        for r in reader.runs():
                            if str(r.get("run_id")) == self.run_id and r.get("started_utc"):
                                dt = self._parse_ts(r["started_utc"])
                                if dt is not None:
                                    return (
                                        dt.replace(tzinfo=UTC)
                                        if dt.tzinfo is None
                                        else dt.astimezone(UTC)
                                    )
                except Exception:
                    pass

        m_match = re.search(r"(\d{8}_\d{6})", self.run_id)
        if m_match:
            try:
                return datetime.strptime(m_match.group(1), "%Y%m%d_%H%M%S").replace(tzinfo=UTC)
            except ValueError:
                pass

        for raw in (metrics.get("first_tick_recv_utc"), metrics.get("first_tick_utc")):
            if raw:
                dt = self._parse_ts(raw)
                if dt is not None:
                    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        return None

    def _market_window_for_instrument(
        self,
        instrument: str,
        run_date_ist: Any,
        ist_tz: Any,
    ) -> tuple[datetime, datetime]:
        """Return (open_utc, close_utc) on run_date_ist for an instrument's exchange."""
        exch = instrument.split(":", 1)[0].upper() if ":" in instrument else "NSE"
        y, m, d = run_date_ist.year, run_date_ist.month, run_date_ist.day
        if exch == "MCX":
            o_dt = datetime(y, m, d, 9, 0, tzinfo=ist_tz)
            c_dt = datetime(y, m, d, 23, 30, tzinfo=ist_tz)
        else:
            o_dt = datetime(y, m, d, 9, 15, tzinfo=ist_tz)
            c_dt = datetime(y, m, d, 15, 30, tzinfo=ist_tz)
        return o_dt.astimezone(UTC), c_dt.astimezone(UTC)

    def _collect_filtered_session_ticks(
        self,
        manifest_dict: Mapping[str, Any],
        run_start_utc: datetime,
    ) -> tuple[list[datetime], list[tuple[datetime, datetime]], bool]:
        """Read recorded dataset ticks >= run_start_utc and inside market session windows."""
        from zoneinfo import ZoneInfo

        datasets = manifest_dict.get("datasets") or []
        if not isinstance(datasets, list) or not datasets:
            return [], [], False

        ist_tz = ZoneInfo("Asia/Kolkata")
        run_date_ist = run_start_utc.astimezone(ist_tz).date()
        root = self.results_dir.parent

        try:
            import pyarrow.parquet as pq
        except Exception:
            return [], [], False

        valid_exch_ts: list[datetime] = []
        windows: list[tuple[datetime, datetime]] = []
        read_any = False
        for ds in datasets:
            ds_path = Path(str(ds))
            if not ds_path.is_absolute():
                ds_path = root / ds_path
            if not ds_path.is_file():
                continue
            try:
                schema_names = set(pq.read_schema(ds_path).names)
                cols = [
                    c
                    for c in ("exch_ts", "recv_ts", "instrument", "session_id")
                    if c in schema_names
                ]
                if "exch_ts" not in cols:
                    continue
                read_any = True
                tbl = pq.read_table(ds_path, columns=cols)
                data = tbl.to_pydict()
                exch_list = data.get("exch_ts", [])
                recv_list = data.get("recv_ts")
                inst_list = data.get("instrument")
                sess_list = data.get("session_id")
                for idx, raw_exch in enumerate(exch_list):
                    if sess_list is not None and sess_list[idx] not in (None, self.run_id):
                        continue
                    exch_dt = self._parse_ts(raw_exch)
                    if exch_dt is None:
                        continue
                    exch_utc = (
                        exch_dt.replace(tzinfo=UTC)
                        if exch_dt.tzinfo is None
                        else exch_dt.astimezone(UTC)
                    )
                    recv_dt = self._parse_ts(recv_list[idx]) if recv_list is not None else exch_utc
                    recv_utc = (
                        recv_dt.replace(tzinfo=UTC)
                        if (recv_dt is not None and recv_dt.tzinfo is None)
                        else (recv_dt.astimezone(UTC) if recv_dt is not None else exch_utc)
                    )
                    if recv_utc < run_start_utc:
                        continue
                    inst = str(inst_list[idx]) if inst_list is not None else "NSE"
                    win_start, win_end = self._market_window_for_instrument(
                        inst, run_date_ist, ist_tz
                    )
                    if win_start <= exch_utc <= win_end and win_start <= recv_utc <= win_end:
                        valid_exch_ts.append(exch_utc)
                        windows.append((win_start, win_end))
            except Exception:
                continue
        return valid_exch_ts, windows, read_any

    def _normalize_session_report_fields(
        self,
        metrics: dict[str, Any],
        summary_info: dict[str, Any],
        manifest_dict: dict[str, Any],
        session_text: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str | None]:
        """Recompute first/last tick, coverage, and run type from in-session ticks >= run_start."""
        from zoneinfo import ZoneInfo

        run_start_utc = self._resolve_run_start_utc(metrics, summary_info)
        if run_start_utc is None:
            return metrics, summary_info, manifest_dict, session_text

        if "run_start_utc" not in metrics or metrics["run_start_utc"] is None:
            metrics["run_start_utc"] = run_start_utc.isoformat()

        valid_ticks, windows, read_any = self._collect_filtered_session_ticks(
            manifest_dict, run_start_utc
        )
        if not valid_ticks:
            if read_any or not metrics.get("first_tick_utc"):
                metrics["first_tick_utc"] = None
                metrics["last_tick_utc"] = None
                metrics["first_tick_ist"] = "N/A"
                metrics["last_tick_ist"] = "N/A"
                manifest_dict["first_tick_utc"] = None
                manifest_dict["last_tick_utc"] = None
                metrics["session_coverage_pct"] = None
            return metrics, summary_info, manifest_dict, session_text

        ist_tz = ZoneInfo("Asia/Kolkata")
        first_ts = min(valid_ticks)
        last_ts = max(valid_ticks)
        first_ist_str = format_ist(first_ts)
        last_ist_str = format_ist(last_ts)

        metrics["first_tick_utc"] = first_ts.isoformat()
        metrics["last_tick_utc"] = last_ts.isoformat()
        metrics["first_tick_ist"] = first_ist_str
        metrics["last_tick_ist"] = last_ist_str
        manifest_dict["first_tick_utc"] = first_ts.isoformat()
        manifest_dict["last_tick_utc"] = last_ts.isoformat()

        run_start_ist = run_start_utc.astimezone(ist_tz)
        f_ist = first_ts.astimezone(ist_tz)
        l_ist = last_ts.astimezone(ist_tz)
        session_open = min(w[0] for w in windows).astimezone(ist_tz)
        session_close = max(w[1] for w in windows).astimezone(ist_tz)
        total_sec = max(1.0, (session_close - session_open).total_seconds())

        is_partial = run_start_ist > session_open
        cov_end = min(session_close, l_ist)
        cov_start = max(session_open, f_ist)
        covered_sec = max(0.0, (cov_end - cov_start).total_seconds())
        coverage_pct = min(100.0, max(0.0, (covered_sec / total_sec) * 100.0))

        metrics["session_coverage_pct"] = round(coverage_pct, 2)
        metrics["is_partial"] = is_partial
        summary_info["is_partial"] = is_partial

        if not is_partial:
            for d in (metrics, summary_info, manifest_dict):
                v = d.get("verdict")
                if isinstance(v, str) and v.endswith(" (partial)"):
                    d["verdict"] = v[: -len(" (partial)")]
            if session_text:
                session_text = session_text.replace(" (partial)", "").replace(
                    "Run Type: partial (started after session open)\n", ""
                )

        return metrics, summary_info, manifest_dict, session_text

    def _read_readiness_json(self) -> dict[str, Any] | None:
        """Read readiness.json from run directory if present."""
        r_file = self.run_dir / "readiness.json"
        if r_file.is_file():
            try:
                data = json.loads(r_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                logger.debug("Could not read readiness.json: %s", exc)
        return None

    def _enrich_backtest_metrics(
        self,
        metrics: dict[str, Any],
        trades: Sequence[Mapping[str, Any]],
        round_trips: Sequence[RoundTrip],
        equity_points: Sequence[Mapping[str, Any]],
        summary_info: Mapping[str, Any],
        registry_snapshot: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Compute comprehensive backtest performance statistics conforming to CP1."""
        res = dict(metrics)
        res["metrics_version"] = 1

        reg_params = registry_snapshot.get("params", {})
        trading_days = int(self._get_param(reg_params, "report.trading_days_per_year", 252))
        rf_pct = float(self._get_param(reg_params, "report.risk_free_rate_pct", 0.0))

        daily_pts = self._extract_daily_equity_points(equity_points)
        daily_equities = [Decimal(str(pt.get("equity", 0.0))) for pt in daily_pts]
        timestamps = [self._parse_ts(pt.get("ts")) for pt in daily_pts]
        start_eq = daily_equities[0] if daily_equities else Decimal("0.00")
        end_eq = daily_equities[-1] if daily_equities else start_eq

        self._calc_returns_and_ratios(
            res, daily_equities, timestamps, start_eq, end_eq, trading_days, rf_pct
        )

        rt_perf = compute_round_trip_performance(round_trips)
        res["win_rate"] = rt_perf["win_rate"]
        res["expectancy"] = float(rt_perf["expectancy"])
        res["profit_factor"] = rt_perf["profit_factor"]
        res["closed_round_trips"] = rt_perf["closed_round_trips"]

        self._calc_exposure_and_turnover(res, daily_pts, trades, start_eq, trading_days)

        oos_from_str = summary_info.get("oos_from") or metrics.get("oos_from")
        if oos_from_str:
            if trades or daily_pts:
                self._apply_oos_split(
                    res, str(oos_from_str), trades, daily_pts, trading_days, rf_pct
                )
            elif "out_of_sample" in metrics:
                res["oos_from"] = str(oos_from_str)
                res["out_of_sample"] = dict(metrics["out_of_sample"])
                if "in_sample" in metrics:
                    res["in_sample"] = dict(metrics["in_sample"])
            else:
                self._apply_oos_split(
                    res, str(oos_from_str), trades, daily_pts, trading_days, rf_pct
                )

        study_name = summary_info.get("study") or metrics.get("study")
        if study_name:
            res["study"] = str(study_name)
            t_num = int(
                summary_info.get("trial_number")
                or summary_info.get("trial")
                or metrics.get("trial_number")
                or metrics.get("trial")
                or 1
            )
            res["trial"] = t_num
            res["trial_number"] = t_num

        return res

    def _calc_returns_and_ratios(
        self,
        res: dict[str, Any],
        daily_equities: Sequence[Decimal],
        timestamps: Sequence[datetime | None],
        start_eq: Decimal,
        end_eq: Decimal,
        trading_days: int,
        rf_pct: float,
    ) -> None:
        """Compute return, cagr, volatility, sharpe, sortino, and max drawdown."""
        d_returns = compute_daily_returns(daily_equities)
        cal_days = 0.0
        if len(timestamps) >= 2 and timestamps[0] and timestamps[-1]:
            cal_days = max(1.0, (timestamps[-1].date() - timestamps[0].date()).days)

        res["total_return"] = compute_total_return(start_eq, end_eq)
        res["cagr"] = compute_cagr(start_eq, end_eq, calendar_days=cal_days)
        res["volatility"] = compute_volatility(d_returns, trading_days_per_year=trading_days)
        res["sharpe"] = compute_sharpe(
            d_returns, risk_free_rate_pct=rf_pct, trading_days_per_year=trading_days
        )
        res["sortino"] = compute_sortino(
            d_returns, risk_free_rate_pct=rf_pct, trading_days_per_year=trading_days
        )

        valid_ts = [t for t in timestamps if t is not None]
        max_dd, longest_dd_days = compute_drawdown_metrics(
            daily_equities, timestamps=valid_ts if len(valid_ts) == len(daily_equities) else None
        )
        res["max_drawdown"] = max_dd
        res["longest_drawdown_days"] = longest_dd_days

    def _calc_exposure_and_turnover(
        self,
        res: dict[str, Any],
        daily_pts: Sequence[Mapping[str, Any]],
        trades: Sequence[Mapping[str, Any]],
        start_eq: Decimal,
        trading_days: int,
    ) -> None:
        """Compute exposure, turnover, and annualized turnover."""
        session_positions = [abs(float(pt.get("unrealized", 0.0))) > 1e-4 for pt in daily_pts]
        total_traded_val = sum(
            Decimal(str(tr.get("price", 0.0))) * Decimal(str(tr.get("qty", 0))) for tr in trades
        )
        exp, ann_turn = compute_exposure_and_turnover(
            session_has_position=session_positions,
            total_traded_value=total_traded_val,
            start_equity=start_eq,
            trading_days_per_year=trading_days,
        )
        res["exposure"] = exp
        res["annualized_turnover"] = ann_turn
        res["turnover"] = round(float(total_traded_val / start_eq) if start_eq > 0 else 0.0, 4)

    def _apply_oos_split(
        self,
        res: dict[str, Any],
        oos_from_str: str,
        trades: Sequence[Mapping[str, Any]],
        daily_pts: Sequence[Mapping[str, Any]],
        trading_days: int,
        rf_pct: float,
    ) -> None:
        """Partition performance into in_sample and out_of_sample metrics."""
        res["oos_from"] = oos_from_str
        is_trades = [
            tr for tr in trades if str(tr.get("ts_ist", tr.get("ts", "")))[:10] < oos_from_str
        ]
        oos_trades = [
            tr for tr in trades if str(tr.get("ts_ist", tr.get("ts", "")))[:10] >= oos_from_str
        ]

        is_pts = [p for p in daily_pts if str(p.get("ts_ist", p.get("ts", "")))[:10] < oos_from_str]
        oos_pts = [
            p for p in daily_pts if str(p.get("ts_ist", p.get("ts", "")))[:10] >= oos_from_str
        ]

        res["in_sample"] = self._compute_sub_metrics(is_trades, is_pts, trading_days, rf_pct)
        res["out_of_sample"] = self._compute_sub_metrics(oos_trades, oos_pts, trading_days, rf_pct)

    def _compute_sub_metrics(
        self,
        trades: Sequence[Mapping[str, Any]],
        pts: Sequence[Mapping[str, Any]],
        trading_days: int,
        rf_pct: float,
    ) -> dict[str, Any]:
        """Compute subset metrics for split period."""
        equities = [Decimal(str(p.get("equity", 0.0))) for p in pts]
        rts = compute_round_trip_metrics(trades).get("round_trip_details", []) if trades else []
        rt_perf = compute_round_trip_performance(rts)
        returns = compute_daily_returns(equities)
        s_eq = equities[0] if equities else Decimal("0.00")
        e_eq = equities[-1] if equities else s_eq
        net_pnl = float(e_eq - s_eq)
        max_dd, _ = compute_drawdown_metrics(equities)

        return {
            "net_pnl": round(net_pnl, 2),
            "trades": len(trades),
            "closed_round_trips": rt_perf["closed_round_trips"],
            "win_rate": rt_perf["win_rate"],
            "profit_factor": rt_perf["profit_factor"],
            "max_drawdown": max_dd,
            "sharpe": compute_sharpe(
                returns, risk_free_rate_pct=rf_pct, trading_days_per_year=trading_days
            ),
        }

    def _update_backtest_manifest(
        self,
        manifest: dict[str, Any],
        metrics: dict[str, Any],
        trades: Sequence[Mapping[str, Any]],
        effective_config_text: str,
        registry_snapshot: Mapping[str, Any],
        readiness_data: dict[str, Any] | None,
    ) -> None:
        """Compute result_hash covering all 8 components defined in FR-BKT-6 and ADR-082."""
        u_hash = ""
        if readiness_data and "universe" in readiness_data:
            u_hash = str(readiness_data["universe"].get("hash", ""))
        manifest["universe_hash"] = u_hash
        manifest.setdefault("fidelity", "bar")

        data_checksums = manifest.get("checksums") or manifest.get("data_files") or []
        manifest["dataset_checksums"] = data_checksums

        action_hash = manifest.get("action_hash", "none")
        manifest["action_hash"] = action_hash

        pv = manifest.get("plugin_versions", {})
        fee_hash = pv.get("fees", {}).get("hash", "default")
        manifest["fee_schedule_hash"] = fee_hash

        strat_hash = pv.get("strategy", {}).get("hash", "strategy_0")
        manifest["strategy_file_hash"] = strat_hash

        strat_params: dict[str, Any] = {}
        for line in effective_config_text.splitlines():
            if "=" in line and not line.startswith("[") and not line.startswith("#"):
                k, v = line.split("=", 1)
                strat_params[k.strip()] = v.strip()
        manifest["strategy_parameters"] = strat_params

        reg_hash = str(registry_snapshot.get("hash", "core"))
        manifest["registry_snapshot_hash"] = reg_hash

        reg_params = registry_snapshot.get("params", {})
        manifest["model_settings"] = {
            "slippage_bps": self._get_param(reg_params, "backtest.slippage_bps", 5),
            "delay_bars": self._get_param(reg_params, "backtest.delay_bars", 1),
            "participation_pct": self._get_param(reg_params, "backtest.participation_pct", 10),
            "price_tick": self._get_param(reg_params, "backtest.price_tick", 0.01),
        }

        screen_hashes = list(manifest.get("screen_result_hashes") or [])
        manifest["screen_result_hashes"] = screen_hashes

        # Canonical result_hash payload
        payload = {
            "universe_hash": manifest["universe_hash"],
            "dataset_checksums": manifest["dataset_checksums"],
            "action_hash": manifest["action_hash"],
            "fee_schedule_hash": manifest["fee_schedule_hash"],
            "strategy_file_hash": manifest["strategy_file_hash"],
            "strategy_parameters": manifest["strategy_parameters"],
            "registry_snapshot_hash": manifest["registry_snapshot_hash"],
            "model_settings": manifest["model_settings"],
            "screen_result_hashes": manifest["screen_result_hashes"],
            "seed": manifest.get("seed"),
            "code_version": manifest.get("code_version", "0.1.0"),
        }
        res_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        manifest["result_hash"] = res_hash

    def _write_summary(
        self,
        summary_info: Mapping[str, Any],
        metrics: Mapping[str, Any],
        readiness_data: dict[str, Any] | None = None,
        registry_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        """Generate SUMMARY.md keeping strictly within the 150-word budget."""
        run_name = summary_info.get("run_name", self.run_id)
        mode = summary_info.get("mode", "paper")
        is_backtest = str(mode).lower() == "backtest"

        trade_count = int(metrics.get("trades", 0))
        net_pnl = float(metrics.get("net_pnl", 0.0))
        gross_pnl = float(metrics.get("gross_pnl", 0.0))
        charges = float(metrics.get("charges", 0.0))
        win_rate = float(metrics.get("win_rate", 0.0))
        max_dd = float(metrics.get("max_drawdown", 0.0))
        verdict = summary_info.get("verdict", "PASS")
        fail_reason = summary_info.get("fail_reason")
        fail_clause = f"Reason: {fail_reason}. " if fail_reason else ""
        start_ist = summary_info.get("start_ist") or metrics.get("first_tick_ist")
        start_clause = f"Start: {start_ist}. " if start_ist and start_ist != "N/A" else ""
        closed_rt = int(metrics.get("closed_round_trips", 0))

        open_positions = metrics.get("open_positions", [])
        open_clause = ""
        open_note = ""
        if open_positions:
            pos_summary = ", ".join(f"{p['instrument']} (qty={p['qty']})" for p in open_positions)
            open_note = f"Unresolved open positions at stop: {pos_summary}. "
            open_clause = f"Open at stop: {pos_summary}. "

        lead_parts: list[str] = []
        if is_backtest and "out_of_sample" in metrics:
            oos = metrics["out_of_sample"]
            oos_date = metrics.get("oos_from", "N/A")
            if "max_drawdown" in oos and "trades" in oos:
                lead_parts.append(
                    f"Out-of-sample (from {oos_date}): Net P&L: ₹{oos.get('net_pnl', 0.0):.2f}, "
                    f"max DD: {oos.get('max_drawdown', 0.0):.2f}%, trades: {oos.get('trades', 0)}."
                )
            else:
                lead_parts.append(
                    f"Out-of-sample (from {oos_date}): Net P&L: ₹{oos.get('net_pnl', 0.0):.2f}, "
                    f"win rate: {oos.get('win_rate', 0.0):.1f}%, "
                    f"Sharpe: {oos.get('sharpe', 0.0):.2f}."
                )

        reg_params = (registry_snapshot or {}).get("params", {})
        trades_floor = reg_params.get("report.min_trades")
        if trades_floor is None and self.params is not None:
            trades_floor = self.params.get("report.min_trades")
        if trades_floor is None:
            trades_floor = 0
        required_trades = int(trades_floor)
        if is_backtest and required_trades > 0 and trade_count < required_trades:
            lead_parts.append("Statistics are not statistically meaningful due to low trade count.")

        date_str = summary_info.get("date", "2026-10-26")
        rejects = metrics.get("rejects_by_rule", {})
        total_rejects = sum(rejects.values()) if isinstance(rejects, Mapping) else 0
        if total_rejects > 0:
            details = ", ".join(f"{k}: {v}" for k, v in sorted(rejects.items()))
            reject_clause = f"Rejections: {total_rejects} ({details}). "
        else:
            reject_clause = "Rejections: 0. "

        risk_events = metrics.get("risk_events") or []
        risk_summary = metrics.get("risk_summary")
        if not risk_summary and risk_events:
            risk_summary = aggregate_risk_events(risk_events)
        ks_rule = metrics.get("kill_switch_rule")
        risk_parts: list[str] = []
        if ks_rule:
            risk_parts.append(f"killswitch:{ks_rule}")
        for row in (risk_summary or [])[:3]:
            risk_parts.append(
                f"{row.get('rule', '')}({row.get('events', 0)}x,"
                f"{row.get('instruments_affected', 0)}i,"
                f"max={float(row.get('max_duration_s', 0.0)):.0f}s)"
            )
        if risk_summary and len(risk_summary) > 3:
            risk_parts.append(f"+{len(risk_summary) - 3} rules")
        risk_clause = f"Risk: {'; '.join(risk_parts)}. " if risk_parts else ""

        main_clause = (
            f"AlgoDesk Next {mode} session '{run_name}' executed on {date_str} IST. {start_clause}"
            f"Net P&L: ₹{net_pnl:.2f} (Gross: ₹{gross_pnl:.2f}, Charges: ₹{charges:.2f}) "
            f"across {closed_rt} closed round trips ({trade_count} trades) with "
            f"{win_rate:.1f}% win rate and max DD of {max_dd:.2f}%. Verdict: {verdict}. "
            f"{fail_clause}{open_clause}{reject_clause}{risk_clause}"
        )

        if is_backtest:
            assumptions = self._build_backtest_assumptions(
                metrics, readiness_data, summary_info=summary_info
            )
            disclaimer = f"Note: {assumptions}\n"
        else:
            machinery_note = (
                " machinery test, no lifecycle claim."
                if self._is_machinery_run(summary_info)
                else ""
            )
            disclaimer = (
                f"Note: {open_note}Simulated paper fills assume zero impact.{machinery_note}\n"
            )

        by_ex = metrics.get("feed_delay_p95_by_exchange")
        fd_clause = ""
        if isinstance(by_ex, Mapping) and by_ex:
            fd_clause = "\n" + "\n".join(
                f"Feed Delay {ex} (p95): {float(by_ex[ex]):.2f} ms" for ex in sorted(by_ex)
            )
        elif int(metrics.get("feed_delay_excluded_ticks", 0) or 0) > 0:
            fd_clause = "\nFeed Delay (p95): n/a"

        lead_str = (" ".join(lead_parts) + " ") if lead_parts else ""
        body = f"{lead_str}{main_clause}{disclaimer}{fd_clause}"

        ks_date = metrics.get("kill_switch_tripped_date")
        ks_header = ""
        if ks_date:
            ks_rule = metrics.get("kill_switch_rule", "daily_loss_limit_pct")
            ks_vals = metrics.get("kill_switch_values", {})
            if isinstance(ks_vals, dict) and "loss" in ks_vals and "limit" in ks_vals:
                loss_str = f"₹{Decimal(str(ks_vals['loss'])):.2f}"
                lim_str = f"₹{Decimal(str(ks_vals['limit'])):.2f}"
                pct_str = f" ({ks_vals['limit_pct']}%)" if "limit_pct" in ks_vals else ""
                vals_str = f"loss={loss_str}, limit={lim_str}{pct_str}"
            elif isinstance(ks_vals, dict):
                vals_str = ", ".join(f"{k}={v}" for k, v in sorted(ks_vals.items()))
            else:
                vals_str = str(ks_vals)
            ks_header = (
                f"KILL-SWITCH tripped on {ks_date}: {ks_rule}, {vals_str}; "
                f"no new entries after this date\n\n"
            )

        full_body = f"{ks_header}{body}"
        # Word limit check (enforce <= 150 words)
        words = full_body.split()
        if len(words) > 150:
            full_body = " ".join(words[:145]) + "...\n"

        content = f"# Run Summary: {self.run_id}\n\n## Summary\n{full_body}"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._write_text_file("SUMMARY.md", content)

    def _resolve_fee_schedule_info(self, summary_info: Mapping[str, Any] | None) -> tuple[str, str]:
        """Resolve fee schedule name and verified_on date for summary assumptions."""
        sch = "zerodha_nse"
        if summary_info and summary_info.get("fee_schedule"):
            sch = str(summary_info["fee_schedule"])
        elif hasattr(self, "_effective_config_text") and self._effective_config_text:
            for line in self._effective_config_text.splitlines():
                if "=" in line and ("schedule" in line or "fees" in line):
                    parts = line.split("=", 1)
                    if parts[0].strip() in ("schedule", "fees.schedule"):
                        sch = parts[1].strip().strip('"').strip("'")
                        break

        verified_on = "2026-11-02"
        candidates = [
            Path("plugins") / "fees" / sch / "schedule.toml",
            self.run_dir.parent.parent / "plugins" / "fees" / sch / "schedule.toml",
        ]
        for p in candidates:
            if p.is_file():
                try:
                    import tomllib

                    data = tomllib.loads(p.read_text(encoding="utf-8"))
                    v_on = data.get("meta", {}).get("verified_on")
                    if v_on:
                        verified_on = str(v_on)
                        break
                except Exception:
                    pass

        return sch, verified_on

    def _build_backtest_assumptions(
        self,
        metrics: Mapping[str, Any],
        readiness_data: dict[str, Any] | None,
        summary_info: Mapping[str, Any] | None = None,
    ) -> str:
        """Construct the standardized assumptions line for backtest summaries."""
        coverage_pct = 100.0
        d_range = "full"
        if readiness_data:
            cov = readiness_data.get("universe", {}).get("coverage_pct")
            if cov is not None:
                coverage_pct = float(cov)
            rng = readiness_data.get("range", {})
            if rng.get("start") and rng.get("end"):
                d_range = f"{rng['start']} to {rng['end']}"

        trial_str = ""
        trial_val = metrics.get("trial_number") or metrics.get("trial")
        if trial_val is None and summary_info:
            trial_val = summary_info.get("trial_number") or summary_info.get("trial")
        if trial_val is not None:
            study_name = (
                metrics.get("study")
                or (summary_info.get("study") if summary_info else None)
                or "default"
            )
            trial_str = f", trial {trial_val} of study {study_name}"

        oos_str = "none"
        if "out_of_sample" in metrics:
            oos_net = metrics["out_of_sample"].get("net_pnl", 0.0)
            oos_str = f"Net ₹{oos_net:.2f}"

        fee_sch, verified_on = self._resolve_fee_schedule_info(summary_info)
        fee_extra = ""
        if metrics.get("assumptions") == "MCX charges not modelled":
            fee_extra = "; MCX charges not modelled"

        fee_clause = (
            f"fee schedule ({fee_sch}, rates verified on {verified_on} applied to all dates; "
            f"effective_from before that is declared, not independently verified{fee_extra})"
        )

        fidelity = (summary_info.get("fidelity") or "bar") if summary_info else "bar"
        if fidelity == "tick":
            fill_model = "tick replay with paper latency, fidelity: tick"
        else:
            fill_model = "bar synth with slippage"

        screen_clause = ""
        screen_name = summary_info.get("screen_name") if summary_info else None
        if (
            not screen_name
            and hasattr(self, "_effective_config_text")
            and self._effective_config_text
        ):
            for line in self._effective_config_text.splitlines():
                if "=" in line and not line.startswith("[") and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    if k.strip() == "screen":
                        screen_name = v.strip().strip('"').strip("'")
                        break
        if screen_name:
            screen_hash = "none"
            if readiness_data and "screen_hash" in readiness_data:
                screen_hash = str(readiness_data["screen_hash"])
            elif summary_info and summary_info.get("screen_hash"):
                screen_hash = str(summary_info["screen_hash"])
            elif (
                hasattr(self, "_last_manifest")
                and self._last_manifest
                and self._last_manifest.get("screen_result_hashes")
            ):
                screen_hash = str(self._last_manifest["screen_result_hashes"][0])
            screen_clause = (
                f", screen {screen_name} ({screen_hash}), current index list used (survivorship)"
            )

        rotation_note = ""
        is_rotation = (
            bool(screen_name)
            or "screen_rotation" in getattr(self, "_effective_config_text", "")
            or "rotation" in str(summary_info.get("run_name", "")).lower()
            if summary_info
            else False
        )
        if is_rotation:
            rotation_note = (
                ", weights not re-balanced between rotations (positions keep their drifted size)"
            )

        surv_note = "survivorship note (point-in-time universe unadjusted)"
        return (
            f"Assumptions: fill model ({fill_model}), price basis (splits), "
            f"dividends not credited, {fee_clause}, data range ({d_range}), "
            f"universe coverage ({coverage_pct:.0f}%){trial_str}, "
            f"out-of-sample ({oos_str}), {surv_note}{screen_clause}{rotation_note}."
        )

    def _write_equity_daily_csv(self, equity_points: Sequence[Mapping[str, Any]]) -> None:
        """Serialize daily mark-to-market equity snapshots to equity_daily.csv."""
        daily_pts = self._extract_daily_equity_points(equity_points)
        fieldnames = [
            "date",
            "equity",
            "cash",
            "unrealized",
            "realized",
            "drawdown",
            "daily_return",
        ]
        file_path = self.run_dir / "equity_daily.csv"
        prev_eq: float | None = None
        try:
            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for pt in daily_pts:
                    eq = float(pt.get("equity", 0.0))
                    d_return = 0.0
                    if prev_eq is not None and prev_eq > 0.0:
                        d_return = round((eq - prev_eq) / prev_eq, 6)
                    prev_eq = eq

                    ts_str = str(pt.get("ts_ist", pt.get("ts", "")))[:10]
                    writer.writerow(
                        {
                            "date": ts_str,
                            "equity": eq,
                            "cash": float(pt.get("cash", 0.0)),
                            "unrealized": float(pt.get("unrealized", 0.0)),
                            "realized": float(pt.get("realized", 0.0)),
                            "drawdown": float(pt.get("drawdown", 0.0)),
                            "daily_return": d_return,
                        }
                    )
        except Exception as exc:
            logger.warning("Failed writing equity_daily.csv: %s", exc)

    def _write_round_trips_csv(self, round_trips: Sequence[RoundTrip]) -> None:
        """Serialize matched round-trip trades to round_trips.csv."""
        fieldnames = [
            "round_trip_id",
            "instrument",
            "entry_date",
            "exit_date",
            "open_side",
            "qty",
            "open_price",
            "close_price",
            "gross_pnl",
            "charges",
            "net_pnl",
        ]
        file_path = self.run_dir / "round_trips.csv"
        try:
            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for idx, rt in enumerate(round_trips, 1):
                    writer.writerow(
                        {
                            "round_trip_id": f"RT-{idx}",
                            "instrument": rt.instrument,
                            "entry_date": rt.entry_date,
                            "exit_date": rt.exit_date,
                            "open_side": rt.open_side,
                            "qty": rt.qty,
                            "open_price": rt.open_price,
                            "close_price": rt.close_price,
                            "gross_pnl": rt.gross_pnl,
                            "charges": rt.charges,
                            "net_pnl": rt.net_pnl,
                        }
                    )
        except Exception as exc:
            logger.warning("Failed writing round_trips.csv: %s", exc)

    def _write_orders_csv(
        self,
        orders: Sequence[Mapping[str, Any]] | None,
        trades: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        """Serialize session orders to orders.csv."""
        fieldnames = [
            "client_ref",
            "venue_ref",
            "instrument",
            "side",
            "order_type",
            "qty",
            "price",
            "trigger_price",
            "product",
            "state",
            "filled_qty",
            "avg_price",
            "created_ts",
            "created_ts_ist",
        ]
        file_path = self.run_dir / "orders.csv"
        try:
            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                ord_list = list(orders) if orders else []
                if not ord_list and trades:
                    ord_list = [
                        {
                            "client_ref": tr.get("client_ref", f"ORD-{idx}"),
                            "venue_ref": tr.get("fill_id", ""),
                            "instrument": tr.get("instrument", ""),
                            "side": tr.get("side", ""),
                            "order_type": "MARKET",
                            "qty": tr.get("qty", 0),
                            "price": tr.get("price", 0.0),
                            "trigger_price": "",
                            "product": "CNC",
                            "state": "FILLED",
                            "filled_qty": tr.get("qty", 0),
                            "avg_price": tr.get("price", 0.0),
                            "created_ts": tr.get("ts", ""),
                            "created_ts_ist": tr.get("ts_ist", ""),
                        }
                        for idx, tr in enumerate(trades, 1)
                    ]
                for ord_obj in ord_list:
                    row = self._format_order_row(ord_obj, fieldnames)
                    writer.writerow(row)
        except Exception as exc:
            logger.warning("Failed writing orders.csv: %s", exc)

    def _write_rebalances_csv(self, rebalances: Sequence[Mapping[str, Any]]) -> None:
        """Serialize portfolio rebalances to rebalances.csv."""
        fieldnames = [
            "rebalance_date",
            "screen_result_hash",
            "selected_symbols",
            "intended_sold",
            "intended_bought",
            "executed_sold",
            "executed_bought",
            "rejected",
        ]
        file_path = self.run_dir / "rebalances.csv"

        def _fmt(val: Any) -> str:
            if isinstance(val, (list, tuple)):
                return ";".join(str(x) for x in val if x)
            return str(val or "")

        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for r in rebalances:
                    writer.writerow(
                        {
                            "rebalance_date": _fmt(r.get("rebalance_date")),
                            "screen_result_hash": _fmt(r.get("screen_result_hash")),
                            "selected_symbols": _fmt(r.get("selected_symbols")),
                            "intended_sold": _fmt(r.get("intended_sold", r.get("sold"))),
                            "intended_bought": _fmt(r.get("intended_bought", r.get("bought"))),
                            "executed_sold": _fmt(r.get("executed_sold")),
                            "executed_bought": _fmt(r.get("executed_bought")),
                            "rejected": _fmt(r.get("rejected")),
                        }
                    )
        except Exception as exc:
            logger.warning("Failed writing rebalances.csv: %s", exc)

    def _format_order_row(
        self,
        ord_obj: Mapping[str, Any] | Any,
        fieldnames: Sequence[str],
    ) -> dict[str, Any]:
        """Normalize an Order dataclass or dict into CSV row."""
        res: dict[str, Any] = {}
        if isinstance(ord_obj, Mapping):
            for k in fieldnames:
                res[k] = ord_obj.get(k, "")
            return res

        obj: Any = ord_obj
        res["client_ref"] = getattr(obj, "client_ref", "")
        res["venue_ref"] = getattr(obj, "venue_ref", "") or ""
        spec = getattr(obj, "spec", None)
        if spec:
            res["instrument"] = str(getattr(spec, "instrument", ""))
            side = getattr(spec, "side", "")
            res["side"] = side.value if hasattr(side, "value") else str(side)
            order_type = getattr(spec, "type", "")
            res["order_type"] = (
                order_type.value if hasattr(order_type, "value") else str(order_type)
            )
            res["qty"] = getattr(spec, "qty", 0)
            price = getattr(spec, "price", None)
            res["price"] = float(price) if price else ""
            trig = getattr(spec, "trigger_price", None)
            res["trigger_price"] = float(trig) if trig else ""
            prod = getattr(spec, "product", "")
            res["product"] = prod.value if hasattr(prod, "value") else str(prod)
        state = getattr(obj, "state", "")
        res["state"] = state.value if hasattr(state, "value") else str(state)
        res["filled_qty"] = getattr(obj, "filled_qty", 0)
        res["avg_price"] = float(getattr(obj, "avg_price", 0))
        cts = getattr(obj, "created_ts", None)
        res["created_ts"] = cts.isoformat() if cts else ""
        res["created_ts_ist"] = format_ist(cts) if cts else ""
        return res

    def _extract_daily_equity_points(
        self,
        equity_points: Sequence[Mapping[str, Any]],
    ) -> list[Mapping[str, Any]]:
        """Filter equity snapshots down to one distinct mark per trading day."""
        by_date: dict[str, Mapping[str, Any]] = {}
        for pt in equity_points:
            ts_str = str(pt.get("ts_ist", pt.get("ts", "")))[:10]
            if ts_str:
                by_date[ts_str] = pt
        return [by_date[d] for d in sorted(by_date.keys())]

    def _get_param(self, reg_params: Mapping[str, Any], name: str, default: Any) -> Any:
        if name in reg_params:
            return reg_params[name]
        if self.params:
            val = self.params.get(name)
            if val is not None:
                return val
        return default

    def _parse_ts(self, ts_val: Any) -> datetime | None:
        if isinstance(ts_val, datetime):
            return ts_val.astimezone(UTC)
        if isinstance(ts_val, str) and ts_val:
            try:
                return datetime.fromisoformat(ts_val.replace("Z", "+00:00")).astimezone(UTC)
            except Exception:
                return None
        return None

    def _write_metrics(self, metrics: Mapping[str, Any]) -> None:
        """Serialize session metrics to metrics.json."""
        default_metrics = {
            "gross_pnl": 0.0,
            "net_pnl": 0.0,
            "charges": 0.0,
            "trades": 0,
            "win_rate": 0.0,
            "gross_win_rate": 0.0,
            "closed_round_trips": 0,
            "open_positions": [],
            "max_drawdown": 0.0,
            "exposure_time": 0.0,
            # pyrefly: ignore[implicit-any-empty-container]
            "rejects_by_rule": {},
            # pyrefly: ignore[implicit-any-empty-container]
            "ticks_per_instrument": {},
            "feed_gaps": 0,
            "killswitch_events": 0,
        }
        merged = {**default_metrics, **metrics}
        self._write_json_file("metrics.json", merged)

    def _write_trades_csv(self, trades: Sequence[Mapping[str, Any]]) -> None:
        """Serialize trade fills to trades.csv."""
        fieldnames = [
            "trade_id",
            "fill_id",
            "client_ref",
            "instrument",
            "side",
            "qty",
            "price",
            "charges",
            "ts",
            "ts_ist",
        ]
        file_path = self.run_dir / "trades.csv"
        try:
            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for tr in trades:
                    row = {k: tr.get(k, "") for k in fieldnames}
                    if not row.get("ts_ist") and row.get("ts"):
                        row["ts_ist"] = format_ist(row["ts"])
                    writer.writerow(row)
        except Exception as exc:
            logger.warning("Failed writing trades.csv: %s", exc)

    def _write_equity_csv(self, equity_points: Sequence[Mapping[str, Any]]) -> None:
        """Serialize equity curve snapshots to equity.csv."""
        fieldnames = ["ts", "equity", "cash", "unrealized", "realized", "drawdown", "ts_ist"]
        file_path = self.run_dir / "equity.csv"
        try:
            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for pt in equity_points:
                    row = {k: pt.get(k, "") for k in fieldnames}
                    if not row.get("ts_ist") and row.get("ts"):
                        row["ts_ist"] = format_ist(row["ts"])
                    writer.writerow(row)
        except Exception as exc:
            logger.warning("Failed writing equity.csv: %s", exc)

    def _is_machinery_run(self, summary_info: Mapping[str, Any] | None) -> bool:
        """Return True if the run config marks any strategy with machinery_test = true."""
        if summary_info and summary_info.get("machinery_test"):
            return True
        cfg_txt = getattr(self, "_effective_config_text", "") or ""
        return bool(re.search(r"machinery_test\s*[:=]\s*true", cfg_txt, re.IGNORECASE))

    def _write_session_md(
        self,
        session_text: str | None,
        summary_info: Mapping[str, Any],
        metrics: Mapping[str, Any],
    ) -> None:
        """Write session summary text for notifications and auditing."""
        if session_text:
            content = session_text
        else:
            run_name = summary_info.get("run_name", self.run_id)
            net_pnl = float(metrics.get("net_pnl", 0.0))
            trades = int(metrics.get("trades", 0))
            max_dd = metrics.get("max_drawdown", 0.0)
            first_tick_ist = metrics.get("first_tick_ist", "N/A")
            content = (
                f"Session {run_name} completed.\n"
                f"Start (IST): {first_tick_ist}\n"
                f"Net P&L: ₹{net_pnl:.2f} | Trades: {trades} | Max DD: {max_dd:.2f}%\n"
                f"Status: {summary_info.get('verdict', 'COMPLETED')}\n"
            )
        if (
            self._is_machinery_run(summary_info)
            and "machinery test, no lifecycle claim" not in content
        ):
            content = content.rstrip("\n") + "\nLifecycle: machinery test, no lifecycle claim\n"
        self._write_text_file("session.md", content)

    def _write_text_file(self, filename: str, content: str) -> None:
        try:
            (self.run_dir / filename).write_text(content, encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed writing %s: %s", filename, exc)

    def _write_json_file(self, filename: str, data: Any) -> None:
        try:
            (self.run_dir / filename).write_text(
                json.dumps(data, indent=2, default=str), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning("Failed writing %s: %s", filename, exc)
