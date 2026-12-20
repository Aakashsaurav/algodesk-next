"""Campaign daily summary, weekly/final report, drift, criteria, and promotion evidence."""

from __future__ import annotations

import csv
import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from algodesk.api.protocols import SystemClock
from algodesk.results.campaign_plan import CampaignPlan
from algodesk.results.lifecycle import EvidenceCheckResult

REQUIRED_REPORT_CAVEATS: tuple[str, ...] = (
    "Paper fills are optimistic.",
    "Current-list survivorship bias applies.",
    "Prices are split-adjusted.",
    "Dividends are not credited.",
    "A handful of rebalances supports no statement about returns.",
)

_FORBIDDEN_SUMMARY_KEYS = frozenset({"secret", "token", "chat_id", "order_id", "api_key"})


def format_daily_campaign_summary(
    *,
    campaign_name: str,
    ist_date: str,
    day_number: int,
    equity: float | None,
    open_positions: int,
    rebalance_status: str,
    rejects: int,
    blocks: int,
    state_chain_ok: bool,
    next_rebalance_date: str | None,
    max_lines: int | None = None,
    paused_note: str | None = None,
) -> str:
    """Format daily Telegram campaign summary (<= max_lines, never secrets/tokens/order IDs)."""
    eq_str = f"₹{equity:,.2f}" if equity is not None and math.isfinite(equity) else "n/a"
    chain_str = "OK" if state_chain_ok else "FAIL"
    next_reb = next_rebalance_date or "n/a"
    lines = [
        f"Campaign {campaign_name} | {ist_date} | Day {day_number}",
        f"Equity: {eq_str} | Open pos: {open_positions}",
        f"Rebalance: {rebalance_status}",
        f"Rejects: {rejects} | Blocks: {blocks}",
        f"State chain: {chain_str}",
        f"Next rebalance: {next_reb}",
    ]
    if paused_note:
        lines.append(f"Status: {paused_note}")
    if max_lines is not None:
        return "\n".join(lines[: max(1, int(max_lines))])
    return "\n".join(lines)


@dataclass(frozen=True)
class CriterionResult:
    """Evaluation result for one campaign promotion criterion."""

    name: str
    value: float | int | None
    threshold: float | int
    operator: str
    passed: bool
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "threshold": self.threshold,
            "operator": self.operator,
            "passed": self.passed,
            "note": self.note,
        }


@dataclass(frozen=True)
class DriftRow:
    """Single decision or round-trip drift comparison row."""

    kind: str
    session_date: str
    instrument: str
    side: str
    paper_price: float | None
    bt_price: float | None
    slippage_bps: float | None
    paper_pnl: float | None
    bt_pnl: float | None
    pnl_diff: float | None
    status: str
    cause: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "session_date": self.session_date,
            "instrument": self.instrument,
            "side": self.side,
            "paper_price": self.paper_price,
            "bt_price": self.bt_price,
            "slippage_bps": self.slippage_bps,
            "paper_pnl": self.paper_pnl,
            "bt_pnl": self.bt_pnl,
            "pnl_diff": self.pnl_diff,
            "status": self.status,
            "cause": self.cause,
        }


@dataclass(frozen=True)
class DriftSummary:
    """Aggregated drift metrics between campaign paper runs and cache-only backtest."""

    rows: tuple[DriftRow, ...]
    signal_agreement_pct: float
    matched_decisions: int
    total_decisions: int
    median_entry_slippage_bps: float | None
    p95_entry_slippage_bps: float | None
    median_exit_slippage_bps: float | None
    p95_exit_slippage_bps: float | None
    missed_trades: int
    extra_trades: int
    unexplained_count: int
    total_paper_pnl: float
    total_bt_pnl: float
    total_pnl_diff: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_agreement_pct": round(self.signal_agreement_pct, 2),
            "matched_decisions": self.matched_decisions,
            "total_decisions": self.total_decisions,
            "median_entry_slippage_bps": self.median_entry_slippage_bps,
            "p95_entry_slippage_bps": self.p95_entry_slippage_bps,
            "median_exit_slippage_bps": self.median_exit_slippage_bps,
            "p95_exit_slippage_bps": self.p95_exit_slippage_bps,
            "missed_trades": self.missed_trades,
            "extra_trades": self.extra_trades,
            "unexplained_count": self.unexplained_count,
            "total_paper_pnl": round(self.total_paper_pnl, 2),
            "total_bt_pnl": round(self.total_bt_pnl, 2),
            "total_pnl_diff": round(self.total_pnl_diff, 2),
        }


@dataclass(frozen=True)
class CriteriaEvaluation:
    """Complete promotion criteria evaluation for a campaign report."""

    sample_ok: bool
    sample_notes: tuple[str, ...]
    criteria: tuple[CriterionResult, ...]
    all_passed: bool

    def failed_names(self) -> list[str]:
        out: list[str] = []
        if not self.sample_ok:
            out.extend(self.sample_notes)
        out.extend(c.name for c in self.criteria if not c.passed)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_ok": self.sample_ok,
            "sample_notes": list(self.sample_notes),
            "all_passed": self.all_passed,
            "criteria": [c.to_dict() for c in self.criteria],
        }


def _adverse_slippage_bps(paper_px: float, bt_px: float, side: str) -> float | None:
    """Signed adverse slippage in bps vs backtest fill (+ means worse for strategy)."""
    if bt_px <= 0.0 or not math.isfinite(paper_px) or not math.isfinite(bt_px):
        return None
    raw_bps = (paper_px - bt_px) / bt_px * 10_000.0
    return round(raw_bps if side.upper() == "BUY" else -raw_bps, 4)


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = (len(s) - 1) * q
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(float(s[lo]), 4)
    return round(float(s[lo] + (s[hi] - s[lo]) * (idx - lo)), 4)


def _infer_cause(
    session_date: str,
    day_by_date: Mapping[str, Mapping[str, Any]],
    start_date: str | None,
) -> str:
    if start_date and session_date < start_date:
        return "late_start"
    rec = day_by_date.get(session_date)
    if rec is None:
        return "missing_data"
    if rec.get("corp_action_hold_flag"):
        return "corporate_action_hold"
    if rec.get("blocks", 0) or rec.get("block_entries_tripped") or rec.get("review_required"):
        return "block"
    min_cov = rec.get("min_coverage_pct")
    if min_cov is not None and float(rec.get("coverage_pct", 100.0)) < float(min_cov):
        return "missing_data"
    return "unexplained"


def _match_decisions(
    paper_decisions: Sequence[Mapping[str, Any]],
    bt_decisions: Sequence[Mapping[str, Any]],
    day_by_date: Mapping[str, Mapping[str, Any]],
    start_date: str | None,
) -> tuple[list[DriftRow], int, int, int]:
    """Match decisions by (session_date, instrument, side)."""
    p_map: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for d in paper_decisions:
        key = (
            str(d.get("session_date", ""))[:10],
            str(d.get("instrument", "")).upper(),
            str(d.get("side", "")).upper(),
        )
        p_map[key] = d
    b_map: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for d in bt_decisions:
        key = (
            str(d.get("session_date", ""))[:10],
            str(d.get("instrument", "")).upper(),
            str(d.get("side", "")).upper(),
        )
        b_map[key] = d

    all_keys = sorted(set(p_map) | set(b_map))
    rows: list[DriftRow] = []
    matched = 0
    unexplained = 0
    for sdate, inst, side in all_keys:
        p = p_map.get((sdate, inst, side))
        b = b_map.get((sdate, inst, side))
        if p is not None and b is not None:
            matched += 1
            rows.append(
                DriftRow(
                    "decision", sdate, inst, side, None, None, None, None, None, None, "matched", ""
                )
            )
        elif b is not None:
            cause = _infer_cause(sdate, day_by_date, start_date)
            if cause == "unexplained":
                unexplained += 1
            rows.append(
                DriftRow(
                    "decision",
                    sdate,
                    inst,
                    side,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "missed",
                    cause,
                )
            )
        else:
            cause = _infer_cause(sdate, day_by_date, start_date)
            if cause == "unexplained":
                unexplained += 1
            rows.append(
                DriftRow(
                    "decision",
                    sdate,
                    inst,
                    side,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "extra",
                    cause,
                )
            )
    return rows, matched, len(all_keys), unexplained


def compute_campaign_drift(
    paper_decisions: Sequence[Mapping[str, Any]],
    paper_trades: Sequence[Mapping[str, Any]],
    bt_decisions: Sequence[Mapping[str, Any]],
    bt_trades: Sequence[Mapping[str, Any]],
    *,
    day_records: Sequence[Mapping[str, Any]] = (),
    start_date: str | None = None,
) -> DriftSummary:
    """Compute decision agreement, adverse slippage bps, missed/extra trades, and P&L diff."""
    day_by_date = {str(r.get("date", ""))[:10]: r for r in day_records if r.get("date")}
    dec_rows, matched_dec, total_dec, unexp_dec = _match_decisions(
        paper_decisions, bt_decisions, day_by_date, start_date
    )

    p_tr: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for t in paper_trades:
        k = (
            str(t.get("session_date", ""))[:10],
            str(t.get("instrument", "")).upper(),
            str(t.get("side", "")).upper(),
        )
        p_tr[k] = t
    b_tr: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for t in bt_trades:
        k = (
            str(t.get("session_date", ""))[:10],
            str(t.get("instrument", "")).upper(),
            str(t.get("side", "")).upper(),
        )
        b_tr[k] = t

    entry_slips: list[float] = []
    exit_slips: list[float] = []
    trade_rows: list[DriftRow] = []
    missed = 0
    extra = 0
    unexp_tr = 0
    total_p_pnl = 0.0
    total_b_pnl = 0.0

    for sdate, inst, side in sorted(set(p_tr) | set(b_tr)):
        pt = p_tr.get((sdate, inst, side))
        bt = b_tr.get((sdate, inst, side))
        if pt is not None and bt is not None:
            p_px = float(pt.get("price", 0.0))
            b_px = float(bt.get("price", 0.0))
            slip = _adverse_slippage_bps(p_px, b_px, side)
            is_exit = bool(pt.get("is_exit") or bt.get("is_exit"))
            if slip is not None:
                (exit_slips if is_exit else entry_slips).append(slip)
            p_pnl = float(pt["net_pnl"]) if pt.get("net_pnl") is not None else None
            b_pnl = float(bt["net_pnl"]) if bt.get("net_pnl") is not None else None
            if p_pnl is not None:
                total_p_pnl += p_pnl
            if b_pnl is not None:
                total_b_pnl += b_pnl
            diff = (p_pnl - b_pnl) if (p_pnl is not None and b_pnl is not None) else None
            trade_rows.append(
                DriftRow(
                    "trade", sdate, inst, side, p_px, b_px, slip, p_pnl, b_pnl, diff, "matched", ""
                )
            )
        elif bt is not None:
            missed += 1
            cause = _infer_cause(sdate, day_by_date, start_date)
            if cause == "unexplained":
                unexp_tr += 1
            b_pnl = float(bt["net_pnl"]) if bt.get("net_pnl") is not None else None
            if b_pnl is not None:
                total_b_pnl += b_pnl
            trade_rows.append(
                DriftRow(
                    "trade",
                    sdate,
                    inst,
                    side,
                    None,
                    float(bt.get("price", 0.0)),
                    None,
                    None,
                    b_pnl,
                    (-b_pnl if b_pnl is not None else None),
                    "missed",
                    cause,
                )
            )
        else:
            assert pt is not None
            extra += 1
            cause = _infer_cause(sdate, day_by_date, start_date)
            if cause == "unexplained":
                unexp_tr += 1
            p_pnl = float(pt["net_pnl"]) if pt.get("net_pnl") is not None else None
            if p_pnl is not None:
                total_p_pnl += p_pnl
            trade_rows.append(
                DriftRow(
                    "trade",
                    sdate,
                    inst,
                    side,
                    float(pt.get("price", 0.0)),
                    None,
                    None,
                    p_pnl,
                    None,
                    p_pnl,
                    "extra",
                    cause,
                )
            )

    agree_pct = (matched_dec / total_dec * 100.0) if total_dec > 0 else 100.0
    med_entry = round(float(statistics.median(entry_slips)), 4) if entry_slips else None
    med_exit = round(float(statistics.median(exit_slips)), 4) if exit_slips else None
    return DriftSummary(
        rows=tuple(dec_rows + trade_rows),
        signal_agreement_pct=agree_pct,
        matched_decisions=matched_dec,
        total_decisions=total_dec,
        median_entry_slippage_bps=med_entry,
        p95_entry_slippage_bps=_percentile(entry_slips, 0.95),
        median_exit_slippage_bps=med_exit,
        p95_exit_slippage_bps=_percentile(exit_slips, 0.95),
        missed_trades=missed,
        extra_trades=extra,
        unexplained_count=unexp_dec + unexp_tr,
        total_paper_pnl=total_p_pnl,
        total_bt_pnl=total_b_pnl,
        total_pnl_diff=total_p_pnl - total_b_pnl,
    )


def evaluate_campaign_criteria(
    plan: CampaignPlan,
    day_records: Sequence[Mapping[str, Any]],
    *,
    replay_results: Sequence[Mapping[str, Any]] = (),
    drift: DriftSummary | None = None,
    trades_count: int = 0,
) -> CriteriaEvaluation:
    """Evaluate sample minimums first, then every criterion in plan.criteria."""
    counted_days = sum(1 for d in day_records if d.get("counted"))
    total_days = len(day_records)
    rebalances_done = sum(1 for d in day_records if d.get("rebalance_done"))

    sample_notes: list[str] = []
    if counted_days < plan.min_sessions:
        sample_notes.append(f"counted_sessions={counted_days} < min_sessions={plan.min_sessions}")
    if trades_count < plan.min_trades:
        if plan.exception and plan.min_rebalances > 0 and rebalances_done >= plan.min_rebalances:
            pass
        elif plan.exception and plan.min_rebalances > 0:
            sample_notes.append(
                f"rebalances={rebalances_done} < min_rebalances={plan.min_rebalances} "
                f"(exception: {plan.exception})"
            )
        else:
            sample_notes.append(f"trades={trades_count} < min_trades={plan.min_trades}")
    sample_ok = len(sample_notes) == 0

    completed_pct = (counted_days / total_days * 100.0) if total_days > 0 else 0.0
    unhandled_exc = sum(int(d.get("unhandled_exceptions", 0)) for d in day_records)
    hard_breaches = sum(int(d.get("hard_limit_breaches", 0)) for d in day_records)
    unreviewed_blk = sum(int(d.get("unreviewed_blocks", 0)) for d in day_records)

    checked_replays = [r for r in replay_results if r.get("checked", True)]
    if checked_replays:
        eq_count = sum(1 for r in checked_replays if r.get("equal"))
        replay_pct: float | None = eq_count / len(checked_replays) * 100.0
        replay_note = f"{eq_count}/{len(checked_replays)} checked"
    else:
        replay_pct = None
        replay_note = "not checked"

    sig_agree: float | None = drift.signal_agreement_pct if drift is not None else None
    med_slip: float | None = drift.median_entry_slippage_bps if drift is not None else None

    c = plan.criteria
    items = (
        CriterionResult(
            "completed_sessions_pct",
            round(completed_pct, 2),
            c.completed_sessions_pct,
            ">=",
            completed_pct >= c.completed_sessions_pct,
            f"{counted_days}/{total_days}",
        ),
        CriterionResult(
            "unhandled_exceptions",
            unhandled_exc,
            c.unhandled_exceptions,
            "<=",
            unhandled_exc <= c.unhandled_exceptions,
        ),
        CriterionResult(
            "replay_equal_pct",
            round(replay_pct, 2) if replay_pct is not None else None,
            c.replay_equal_pct,
            ">=",
            replay_pct is not None and replay_pct >= c.replay_equal_pct,
            replay_note,
        ),
        CriterionResult(
            "signal_agreement_pct",
            round(sig_agree, 2) if sig_agree is not None else None,
            c.signal_agreement_pct,
            ">=",
            sig_agree is not None and sig_agree >= c.signal_agreement_pct,
            "" if sig_agree is not None else "no drift comparison",
        ),
        CriterionResult(
            "median_entry_slippage_bps_max",
            med_slip,
            c.median_entry_slippage_bps_max,
            "<=",
            med_slip is not None and med_slip <= c.median_entry_slippage_bps_max,
            "" if med_slip is not None else "no matched entry trades",
        ),
        CriterionResult(
            "hard_limit_breaches",
            hard_breaches,
            c.hard_limit_breaches,
            "<=",
            hard_breaches <= c.hard_limit_breaches,
        ),
        CriterionResult(
            "unreviewed_blocks",
            unreviewed_blk,
            c.unreviewed_blocks,
            "<=",
            unreviewed_blk <= c.unreviewed_blocks,
        ),
    )
    all_passed = sample_ok and all(item.passed for item in items)
    return CriteriaEvaluation(
        sample_ok=sample_ok,
        sample_notes=tuple(sample_notes),
        criteria=items,
        all_passed=all_passed,
    )


def _filter_days_by_week(
    days: Sequence[Mapping[str, Any]], week: str | None
) -> list[dict[str, Any]]:
    if not week:
        return [dict(d) for d in days]
    out: list[dict[str, Any]] = []
    for d in days:
        ds = str(d.get("date", ""))[:10]
        try:
            iso = date.fromisoformat(ds).isocalendar()
            if f"{iso.year}-W{iso.week:02d}" == week:
                out.append(dict(d))
        except Exception:
            continue
    return out


def _build_summary_md(
    *,
    campaign_name: str,
    period: str,
    evaluation: CriteriaEvaluation,
    drift: DriftSummary | None,
    day_count: int,
    counted_days: int,
) -> str:
    """Build SUMMARY.md strictly <= 150 words including all 5 mandatory caveats."""
    verdict = "PASS" if evaluation.all_passed else "FAIL"
    fails = ", ".join(evaluation.failed_names()) if not evaluation.all_passed else "none"
    slip_txt = (
        f"{drift.median_entry_slippage_bps:.2f} bps"
        if drift and drift.median_entry_slippage_bps is not None
        else "n/a"
    )
    agree_txt = f"{drift.signal_agreement_pct:.1f}%" if drift is not None else "n/a"
    caveats = " ".join(REQUIRED_REPORT_CAVEATS)
    body = (
        f"# Campaign Report: {campaign_name} ({period})\n\n"
        f"Verdict: **{verdict}** | Days: {counted_days}/{day_count} counted | "
        f"Agreement: {agree_txt} | Median entry slippage: {slip_txt}.\n"
        f"Failures: {fails}.\n\n"
        f"Caveats: {caveats}\n"
    )
    words = body.split()
    if len(words) > 150:
        body = " ".join(words[:150]) + "\n"
    return body


def _write_csv(path: Path, fieldnames: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})


def _merge_replay_into_days(
    selected_days: Sequence[Mapping[str, Any]],
    replay_results: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_run: dict[str, Mapping[str, Any]] = {}
    by_date: dict[str, Mapping[str, Any]] = {}
    for r in replay_results:
        if r.get("run_id"):
            by_run[str(r["run_id"])] = r
        if r.get("date"):
            by_date[str(r["date"])[:10]] = r

    merged: list[dict[str, Any]] = []
    for d in selected_days:
        row = dict(d)
        rid = str(row.get("run_id") or "")
        ds = str(row.get("date") or "")[:10]
        rep = by_run.get(rid) or by_date.get(ds)
        if rep is not None:
            checked = bool(rep.get("checked", False))
            row["replay_checked"] = checked
            row["replay_equal"] = rep.get("equal") if checked else ""
            row["replay_diff"] = rep.get("difference") or ""
        else:
            row.setdefault("replay_checked", "")
            row.setdefault("replay_equal", "")
            row.setdefault("replay_diff", "")
        merged.append(row)
    return merged


def generate_campaign_report(
    *,
    results_dir: Path,
    plan: CampaignPlan,
    plan_hash: str,
    day_records: Sequence[Mapping[str, Any]],
    period: str,
    is_final: bool,
    week: str | None = None,
    replay_results: Sequence[Mapping[str, Any]] = (),
    drift: DriftSummary | None = None,
    trades_count: int = 0,
    now_utc: datetime | None = None,
) -> Path:
    """Write results/campaign_<name>_<period>/ with SUMMARY, criteria, days, drift, manifest."""
    selected_days = _filter_days_by_week(day_records, week)
    evaluation = evaluate_campaign_criteria(
        plan,
        selected_days,
        replay_results=replay_results,
        drift=drift,
        trades_count=trades_count,
    )
    out_dir = Path(results_dir) / f"campaign_{plan.name}_{period}"
    out_dir.mkdir(parents=True, exist_ok=True)

    counted_days = sum(1 for d in selected_days if d.get("counted"))
    summary_md = _build_summary_md(
        campaign_name=plan.name,
        period=period,
        evaluation=evaluation,
        drift=drift,
        day_count=len(selected_days),
        counted_days=counted_days,
    )
    (out_dir / "SUMMARY.md").write_text(summary_md, encoding="utf-8")

    criteria_payload: dict[str, Any] = {
        "campaign": plan.name,
        "strategy": plan.strategy,
        "plan_hash": plan_hash,
        "period": period,
        "is_final": bool(is_final),
        "counted_days": counted_days,
        "total_days": len(selected_days),
        "trades_count": int(trades_count),
        "evaluation": evaluation.to_dict(),
        "drift": drift.to_dict() if drift is not None else None,
        "replay_results": [dict(r) for r in replay_results],
        "caveats": list(REQUIRED_REPORT_CAVEATS),
        "generated_at_utc": (now_utc or SystemClock().now()).astimezone(UTC).isoformat(),
    }
    (out_dir / "criteria.json").write_text(
        json.dumps(criteria_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    day_fields = (
        "date",
        "day_number",
        "counted",
        "status",
        "reason",
        "coverage_pct",
        "unhandled_exceptions",
        "rebalance_done",
        "rebalance_deferred",
        "corp_action_hold_flag",
        "review_required",
        "hard_limit_breaches",
        "unreviewed_blocks",
        "equity",
        "open_positions",
        "rejects",
        "blocks",
        "state_chain_ok",
        "next_rebalance_date",
        "replay_checked",
        "replay_equal",
        "replay_diff",
    )
    day_rows = _merge_replay_into_days(selected_days, replay_results)
    _write_csv(out_dir / "days.csv", day_fields, day_rows)

    drift_fields = (
        "kind",
        "session_date",
        "instrument",
        "side",
        "paper_price",
        "bt_price",
        "slippage_bps",
        "paper_pnl",
        "bt_pnl",
        "pnl_diff",
        "status",
        "cause",
    )
    drift_rows = [r.to_dict() for r in drift.rows] if drift is not None else []
    _write_csv(out_dir / "drift.csv", drift_fields, drift_rows)

    manifest: dict[str, Any] = {
        "mode": "campaign_report",
        "campaign": plan.name,
        "strategy": plan.strategy,
        "plan_hash": plan_hash,
        "period": period,
        "is_final": bool(is_final),
        "verdict": "PASS" if evaluation.all_passed else "FAIL",
        "generated_at_utc": criteria_payload["generated_at_utc"],
        "files": ["SUMMARY.md", "criteria.json", "days.csv", "drift.csv", "manifest.json"],
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return out_dir


def evaluate_live_candidate_evidence(
    *,
    results_dir: Path,
    campaign_name: str | None,
    expected_plan_hash: str | None = None,
    accept_failures: str | None = None,
) -> tuple[EvidenceCheckResult, dict[str, Any]]:
    """Verify paper -> live_candidate evidence from a campaign --final report."""
    present: dict[str, Any] = {}
    missing: list[str] = []
    warnings: list[str] = []

    if not campaign_name or not campaign_name.strip():
        missing.append("--campaign <NAME> (requires final campaign report)")
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    clean_name = campaign_name.strip()
    report_dir = Path(results_dir) / f"campaign_{clean_name}_final"
    crit_path = report_dir / "criteria.json"
    if not crit_path.is_file():
        missing.append(
            f"final campaign report not found at {crit_path} "
            f"(run: algodesk campaign report {clean_name} --final)"
        )
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    try:
        data = json.loads(crit_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("criteria.json must be an object")
    except Exception as exc:
        missing.append(f"invalid criteria.json in {report_dir}: {exc}")
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    if not data.get("is_final"):
        missing.append(f"report '{report_dir.name}' is not a --final report")
        return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), {}

    report_hash = str(data.get("plan_hash", ""))
    present["report_dir"] = report_dir.name
    present["plan_hash"] = report_hash
    if expected_plan_hash is not None and report_hash != expected_plan_hash:
        missing.append(
            f"report plan_hash ({report_hash[:12]}) does not match "
            f"campaign plan_hash ({expected_plan_hash[:12]})"
        )

    ev_block = data.get("evaluation") or {}
    failed_items: list[str] = list(ev_block.get("sample_notes") or [])
    for item in ev_block.get("criteria") or []:
        if isinstance(item, Mapping) and not item.get("passed"):
            failed_items.append(
                f"{item.get('name')}={item.get('value')} "
                f"(expected {item.get('operator')} {item.get('threshold')})"
            )

    all_passed = bool(ev_block.get("all_passed")) and not failed_items
    present["all_passed"] = all_passed
    if not all_passed:
        if accept_failures and accept_failures.strip():
            present["accepted_failures"] = list(failed_items)
            present["accept_reason"] = accept_failures.strip()
            warnings.append(f"accepted {len(failed_items)} failed criterion/criteria")
        else:
            missing.extend(failed_items or ["campaign criteria evaluation did not pass"])

    payload: dict[str, Any] = {
        "campaign": clean_name,
        "report_dir": report_dir.name,
        "plan_hash": report_hash,
        "is_final": True,
        "all_passed": all_passed,
        "accepted_failures": list(failed_items) if (not all_passed and accept_failures) else [],
        "accept_reason": accept_failures.strip() if accept_failures else None,
        "implies_live_permission": False,
    }
    return EvidenceCheckResult(present=present, missing=missing, warnings=warnings), payload
