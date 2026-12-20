"""Compare results runs and ordered sequences of journal events.

Compares summary metrics, signals, risk decisions, orders, and fills between
two execution runs to verify determinism and replay accuracy.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from algodesk.api.errors import ConfigError
from algodesk.journal.store import JournalReader


def _load_events_for_run(root: Path, run_id: str, run_dir: Path) -> list[dict[str, Any]]:
    """Load journal events for a given run from events.jsonl or SQLite databases."""
    events_jsonl = run_dir / "events.jsonl"
    if events_jsonl.is_file():
        events: list[dict[str, Any]] = []
        for line in events_jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
        return events

    # Check state journal databases
    state_dir = root / ".algodesk" / "state"
    candidate_dbs = [
        state_dir / "journal_replay.db",
        state_dir / "journal.db",
    ]
    if state_dir.is_dir():
        for p in state_dir.glob("journal*.db"):
            if p not in candidate_dbs:
                candidate_dbs.append(p)

    for db_path in candidate_dbs:
        if db_path.is_file():
            try:
                reader = JournalReader(db_path)
                found = reader.events(run_id=run_id)
                if found:
                    return found
            except Exception:
                continue

    return []


def _extract_sequences(events: Sequence[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Extract ordered sequences of signals, risk decisions, orders, and fills."""
    signals: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []

    for ev in events:
        kind = ev.get("kind")
        payload = ev.get("payload_json", {})
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}

        ev_ts = payload.get("ts") or payload.get("created_ts") or ev.get("ts_utc")

        if kind == "signal":
            signals.append(
                {
                    "strategy": payload.get("strategy"),
                    "instrument": str(payload.get("instrument")),
                    "side": str(payload.get("side")),
                    "qty": int(payload.get("qty", 0)),
                    "intent_id": payload.get("intent_id"),
                    "_ts": ev_ts,
                    "_price": payload.get("price", "N/A"),
                }
            )
        elif kind == "risk.decision":
            decisions.append(
                {
                    "allow": bool(payload.get("allow")),
                    "rule": payload.get("rule"),
                    "reason": payload.get("reason"),
                    "_ts": ev_ts,
                    "_price": "N/A",
                }
            )
        elif kind == "order.created":
            spec = payload.get("spec", {})
            orders.append(
                {
                    "instrument": str(spec.get("instrument")),
                    "side": str(spec.get("side")),
                    "qty": int(spec.get("qty", 0)),
                    "type": str(spec.get("type")),
                    "price": str(spec.get("price")),
                    "product": str(spec.get("product")),
                    "_ts": ev_ts,
                    "_price": spec.get("price"),
                }
            )
        elif kind == "fill":
            fills.append(
                {
                    "instrument": str(payload.get("instrument")),
                    "side": str(payload.get("side")),
                    "qty": int(payload.get("qty", 0)),
                    "price": str(payload.get("price")),
                    "charges_total": str(payload.get("charges_total")),
                    "_ts": ev_ts,
                    "_price": payload.get("price"),
                }
            )

    return {
        "signals": signals,
        "risk_decisions": decisions,
        "orders": orders,
        "fills": fills,
    }


def _compare_metrics(
    m_a: dict[str, Any],
    m_b: dict[str, Any],
) -> str | None:
    """Compare key trading metrics between run A and run B."""
    metric_keys = ["trades", "gross_pnl", "net_pnl", "charges", "win_rate", "max_drawdown"]
    for key in metric_keys:
        if key not in m_a or key not in m_b:
            continue
        val_a = m_a[key]
        val_b = m_b[key]
        if isinstance(val_a, (int, float)) and isinstance(val_b, (int, float)):
            if not math.isclose(float(val_a), float(val_b), abs_tol=1e-5):
                return f"metrics.{key}: {val_a} != {val_b}"
        elif val_a != val_b:
            return f"metrics.{key}: {val_a} != {val_b}"
    return None


def _item_semantic_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Compare items ignoring internal tracking metadata (_ts, _price)."""
    keys = (set(a.keys()) | set(b.keys())) - {"_ts", "_price"}
    for k in keys:
        va, vb = a.get(k), b.get(k)
        if k == "reason" and isinstance(va, str) and isinstance(vb, str):
            norm_a = re.sub(r"Quote age \d+\.\d+s", "Quote age <age>s", va)
            norm_b = re.sub(r"Quote age \d+\.\d+s", "Quote age <age>s", vb)
            if norm_a != norm_b:
                return False
            continue
        if k == "intent_id" and isinstance(va, str) and isinstance(vb, str):
            norm_a = re.sub(r"^(timer_exit_.*_\d+)\.\d+$", r"\1", va)
            norm_b = re.sub(r"^(timer_exit_.*_\d+)\.\d+$", r"\1", vb)
            if norm_a != norm_b:
                return False
            continue
        if va != vb:
            return False
    return True


def _format_item_diff(
    name: str,
    idx: int,
    item_a: dict[str, Any] | None,
    item_b: dict[str, Any] | None,
) -> str:
    if item_a is None and item_b is not None:
        p_b = item_b.get("_price")
        ts_b = item_b.get("_ts")
        return f"{name}[{idx}]: A [missing] != B [ts={ts_b}, price={p_b}]"
    if item_a is not None and item_b is None:
        p_a = item_a.get("_price")
        ts_a = item_a.get("_ts")
        return f"{name}[{idx}]: A [ts={ts_a}, price={p_a}] != B [missing]"
    assert item_a is not None and item_b is not None
    ts_a = item_a.get("_ts")
    ts_b = item_b.get("_ts")
    price_a = item_a.get("_price")
    price_b = item_b.get("_price")
    inst_a = item_a.get("instrument", "")
    inst_b = item_b.get("instrument", "")
    side_a = item_a.get("side", "")
    side_b = item_b.get("side", "")
    return (
        f"{name}[{idx}]: A [ts={ts_a}, price={price_a}, inst={inst_a}, side={side_a}] "
        f"!= B [ts={ts_b}, price={price_b}, inst={inst_b}, side={side_b}]"
    )


def _collect_sequence_diffs(
    name: str,
    seq_a: list[dict[str, Any]],
    seq_b: list[dict[str, Any]],
    diff_count: int = 1,
) -> list[str]:
    """Collect up to diff_count differences for a sequence."""
    diffs: list[str] = []
    common_len = min(len(seq_a), len(seq_b))
    for idx in range(common_len):
        if not _item_semantic_equal(seq_a[idx], seq_b[idx]):
            diffs.append(_format_item_diff(name, idx, seq_a[idx], seq_b[idx]))
            if len(diffs) >= diff_count:
                return diffs
    if len(seq_a) != len(seq_b):
        for idx in range(common_len, max(len(seq_a), len(seq_b))):
            item_a = seq_a[idx] if idx < len(seq_a) else None
            item_b = seq_b[idx] if idx < len(seq_b) else None
            diff_str = _format_item_diff(name, idx, item_a, item_b)
            if not diffs and idx == common_len:
                diff_str = f"{name} count ({len(seq_a)} != {len(seq_b)}): {diff_str}"
            diffs.append(diff_str)
            if len(diffs) >= diff_count:
                break
    return diffs


def _compare_sequence_items(
    name: str,
    seq_a: list[dict[str, Any]],
    seq_b: list[dict[str, Any]],
) -> str | None:
    """Compare two ordered event lists and return first difference with timestamps/prices."""
    diffs = _collect_sequence_diffs(name, seq_a, seq_b, diff_count=1)
    if diffs:
        if len(seq_a) != len(seq_b) and min(len(seq_a), len(seq_b)) == 0:
            return f"{name} count ({len(seq_a)} != {len(seq_b)}): {diffs[0]}"
        return diffs[0]
    return None


def _get_configured_plugins(run_dir: Path) -> set[str] | None:
    """Extract plugins configured for a run from manifest.json or config.effective.txt."""
    man_path = run_dir / "manifest.json"
    if man_path.is_file():
        try:
            man = json.loads(man_path.read_text(encoding="utf-8"))
            if "configured_plugins" in man and isinstance(man["configured_plugins"], list):
                return set(man["configured_plugins"])
        except Exception:
            pass

    eff_path = run_dir / "config.effective.txt"
    if eff_path.is_file():
        try:
            content = eff_path.read_text(encoding="utf-8")
            matches = re.findall(r"(?:plugin|schedule|screen)\s*=\s*['\"]([^'\"]+)['\"]", content)
            if matches:
                return set(matches)
        except Exception:
            pass
    return None


def _format_version_differences(dir_a: Path, dir_b: Path) -> list[str]:
    """Compare code and plugin versions between two manifests for configured plugins."""
    diffs: list[str] = []
    man_a_path = dir_a / "manifest.json"
    man_b_path = dir_b / "manifest.json"
    if not man_a_path.is_file() or not man_b_path.is_file():
        return diffs
    try:
        man_a = json.loads(man_a_path.read_text(encoding="utf-8"))
        man_b = json.loads(man_b_path.read_text(encoding="utf-8"))
    except Exception:
        return diffs

    cv_a = man_a.get("code_version")
    cv_b = man_b.get("code_version")
    if cv_a and cv_b and cv_a != cv_b:
        diffs.append(f"code_version: {cv_a} != {cv_b}")

    mode_a = man_a.get("mode") or ("backtest" if "backtest" in dir_a.name else None)
    mode_b = man_b.get("mode") or ("backtest" if "backtest" in dir_b.name else None)
    if mode_a == "backtest" and mode_b == "backtest":
        rh_a = man_a.get("result_hash")
        rh_b = man_b.get("result_hash")
        if rh_a and rh_b and rh_a != rh_b:
            diffs.append(f"result_hash: {rh_a} != {rh_b}")

    pv_a = man_a.get("plugin_versions") or {}
    pv_b = man_b.get("plugin_versions") or {}

    active_a = _get_configured_plugins(dir_a)
    active_b = _get_configured_plugins(dir_b)
    configured_filter: set[str] | None = None
    if active_a is not None or active_b is not None:
        configured_filter = (active_a or set()) | (active_b or set())

    all_plugins = sorted(set(pv_a.keys()) | set(pv_b.keys()))
    for p_name in all_plugins:
        if configured_filter is not None and p_name not in configured_filter:
            continue
        info_a = pv_a.get(p_name, {})
        info_b = pv_b.get(p_name, {})
        va, vb = info_a.get("version"), info_b.get("version")
        ha, hb = info_a.get("hash"), info_b.get("hash")
        if va != vb:
            diffs.append(f"plugin '{p_name}' version: {va} != {vb}")
        elif ha != hb:
            diffs.append(f"plugin '{p_name}' code hash: {ha} != {hb}")

    return diffs


def _is_cotemporal_permutation(
    seqs_a: dict[str, list[dict[str, Any]]],
    seqs_b: dict[str, list[dict[str, Any]]],
    seq_names: tuple[str, ...],
) -> bool:
    """Check if sequence differences are purely intra-timestamp permutations."""

    def key_fn(item: dict[str, Any]) -> tuple[str, str, str, str]:
        ts = str(item.get("_ts") or "")[:19]
        return (
            ts,
            str(item.get("instrument") or ""),
            str(item.get("side") or ""),
            str(item.get("rule") or ""),
        )

    for s_name in seq_names:
        sorted_a = sorted(seqs_a[s_name], key=key_fn)
        sorted_b = sorted(seqs_b[s_name], key=key_fn)
        if _collect_sequence_diffs(s_name, sorted_a, sorted_b, diff_count=1):
            return False
    return True


def _parse_iso_dt(val: Any) -> datetime | None:
    if not val:
        return None
    try:
        from datetime import UTC, datetime

        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except Exception:
        return None


def _resolve_suspension_note_seconds(root: Path, params: Any = None) -> float:
    """Resolve results.suspension_note_seconds from params or project config."""
    if params is not None and hasattr(params, "get"):
        try:
            val = params.get("results.suspension_note_seconds")
            if val is not None:
                return float(getattr(val, "value", val))
        except Exception:
            pass
    params_dir = root / "config" / "params"
    if params_dir.is_dir():
        try:
            from algodesk.params import load_defaults

            for spec in load_defaults(params_dir):
                if spec.name == "results.suspension_note_seconds":
                    return float(spec.default)
        except Exception:
            pass
    return 120.0


def _build_suspension_windows(
    susp_m: Mapping[str, Any],
    susp_events: Sequence[Mapping[str, Any]],
) -> list[tuple[datetime, datetime]]:
    """Build [event_ts - sleep_s, max(block_end, event_ts)] windows from journal and metrics."""
    from datetime import timedelta

    block_windows: list[tuple[datetime, datetime]] = []
    for ev in susp_m.get("risk_events") or []:
        if isinstance(ev, Mapping) and str(ev.get("rule", "")).lower() == "suspension":
            st = _parse_iso_dt(ev.get("start_time"))
            en = _parse_iso_dt(ev.get("end_time") or ev.get("start_time"))
            if st is not None and en is not None:
                vals = ev.get("values")
                sleep_s = (
                    float(vals.get("suspended_seconds") or 0.0)
                    if isinstance(vals, Mapping)
                    else 0.0
                )
                adj_st = st - timedelta(seconds=max(0.0, sleep_s))
                block_windows.append((adj_st, max(en, st)))

    windows: list[tuple[datetime, datetime]] = list(block_windows)
    for ev in susp_events:
        if ev.get("kind") != "system.suspended":
            continue
        payload = ev.get("payload_json", {})
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        ev_dt = _parse_iso_dt(ev.get("ts_utc") or payload.get("wall_end"))
        if ev_dt is None:
            continue
        sleep_s = float(payload.get("seconds") or 0.0)
        win_start = ev_dt - timedelta(seconds=max(0.0, sleep_s))
        win_end = ev_dt
        for b_st, b_en in block_windows:
            if b_st <= ev_dt <= b_en or abs((b_st - win_start).total_seconds()) <= 5.0:
                win_end = max(win_end, b_en)
        windows.append((win_start, win_end))
    return windows


def _suspension_diff_note(
    m_a: Mapping[str, Any],
    m_b: Mapping[str, Any],
    seqs_a: Mapping[str, list[dict[str, Any]]],
    seqs_b: Mapping[str, list[dict[str, Any]]],
    seq_diffs: Mapping[str, list[str]],
    events_a: Sequence[Mapping[str, Any]] = (),
    events_b: Sequence[Mapping[str, Any]] = (),
    grace_seconds: float = 120.0,
) -> str | None:
    """Return an explanatory note when a diff is an order/risk decision/fill near a suspension."""
    from datetime import timedelta

    susp_m: Mapping[str, Any] | None = None
    susp_events: Sequence[Mapping[str, Any]] = ()
    for candidate, evs in ((m_a, events_a), (m_b, events_b)):
        if int(candidate.get("suspended_events", 0) or 0) > 0:
            susp_m = candidate
            susp_events = evs
            break
    if susp_m is None:
        return None

    first_seq: str | None = None
    for s_name in ("signals", "orders", "fills", "risk_decisions"):
        if seq_diffs.get(s_name):
            first_seq = s_name
            break
    if first_seq not in ("orders", "risk_decisions", "fills"):
        return None

    list_a = seqs_a.get(first_seq, [])
    list_b = seqs_b.get(first_seq, [])
    common_len = min(len(list_a), len(list_b))
    diff_ts_raw: Any = None
    for idx in range(common_len):
        if not _item_semantic_equal(list_a[idx], list_b[idx]):
            diff_ts_raw = (
                list_a[idx].get("_ts")
                or list_a[idx].get("ts")
                or list_b[idx].get("_ts")
                or list_b[idx].get("ts")
            )
            break
    if diff_ts_raw is None and len(list_a) != len(list_b):
        if common_len < len(list_a):
            diff_ts_raw = list_a[common_len].get("_ts") or list_a[common_len].get("ts")
        elif common_len < len(list_b):
            diff_ts_raw = list_b[common_len].get("_ts") or list_b[common_len].get("ts")

    susp_windows = _build_suspension_windows(susp_m, susp_events)
    diff_dt = _parse_iso_dt(diff_ts_raw)
    if susp_windows and diff_dt is not None:
        grace = timedelta(seconds=max(0.0, grace_seconds))
        if not any(st <= diff_dt <= en + grace for st, en in susp_windows):
            return None

    susp_ev = int(susp_m.get("suspended_events", 0) or 0)
    susp_sec = susp_m.get("suspended_seconds", 0)
    return (
        f"note: the paper run was suspended ({susp_ev} events, {susp_sec} seconds); "
        "the suspension block is not replayed, so a difference here is expected"
    )


def _attach_version_diffs(dir_a: Path, dir_b: Path, base_msg: str) -> str:
    v_diffs = _format_version_differences(dir_a, dir_b)
    if not v_diffs:
        return base_msg
    return f"{base_msg} | versions: {', '.join(v_diffs)}"


def compare_runs(
    root: Path | str,
    run_a: str,
    run_b: str,
    *,
    params: Any = None,
) -> tuple[bool, str | None]:
    """Compare two execution runs by metrics and ordered journal sequences."""
    r_path = Path(root).resolve()
    dir_a = r_path / "results" / run_a if not Path(run_a).is_dir() else Path(run_a)
    dir_b = r_path / "results" / run_b if not Path(run_b).is_dir() else Path(run_b)

    if not dir_a.is_dir():
        raise ConfigError(
            what=f"Results bundle '{run_a}' not found",
            where=str(dir_a),
            fix="Use 'algodesk results list' to inspect available runs",
        )
    if not dir_b.is_dir():
        raise ConfigError(
            what=f"Results bundle '{run_b}' not found",
            where=str(dir_b),
            fix="Use 'algodesk results list' to inspect available runs",
        )

    # 1. Compare metrics
    m_path_a = dir_a / "metrics.json"
    m_path_b = dir_b / "metrics.json"
    m_a = json.loads(m_path_a.read_text(encoding="utf-8")) if m_path_a.is_file() else {}
    m_b = json.loads(m_path_b.read_text(encoding="utf-8")) if m_path_b.is_file() else {}
    diff_metric = _compare_metrics(m_a, m_b)

    # 2. Extract and compare journal event sequences
    events_a = _load_events_for_run(r_path, run_a, dir_a)
    events_b = _load_events_for_run(r_path, run_b, dir_b)
    seqs_a = _extract_sequences(events_a)
    seqs_b = _extract_sequences(events_b)

    seq_names = ("signals", "risk_decisions", "orders", "fills")
    counts = {s_name: (len(seqs_a[s_name]), len(seqs_b[s_name])) for s_name in seq_names}
    seq_diffs = {
        s_name: _collect_sequence_diffs(s_name, seqs_a[s_name], seqs_b[s_name], diff_count=3)
        for s_name in seq_names
    }

    has_diffs = any(bool(d) for d in seq_diffs.values())
    if has_diffs or diff_metric is not None:
        first_diff: str | None = None
        for s_name in ("signals", "orders", "fills", "risk_decisions"):
            if seq_diffs.get(s_name):
                first_diff = seq_diffs[s_name][0]
                break
        if first_diff is None:
            first_diff = diff_metric or "metrics difference"
        elif diff_metric:
            first_diff = f"{first_diff} ({diff_metric})"

        counts_str = ", ".join(f"{k} (A={v[0]}, B={v[1]})" for k, v in counts.items())
        diff_lines = [first_diff, f"counts: {counts_str}"]
        susp_note = _suspension_diff_note(
            m_a,
            m_b,
            seqs_a,
            seqs_b,
            seq_diffs,
            events_a=events_a,
            events_b=events_b,
            grace_seconds=_resolve_suspension_note_seconds(r_path, params),
        )
        if susp_note is not None:
            diff_lines.append(susp_note)
        if diff_metric is None and all(v[0] == v[1] for v in counts.values()):
            if _is_cotemporal_permutation(seqs_a, seqs_b, seq_names):
                diff_lines.append(
                    "note: Metrics and event contents match 100%, but event sequence "
                    "order differed at identical timestamps. "
                    "Check strategy for non-deterministic iteration (e.g. unordered set/dict)."
                )
        for s_name in seq_names:
            diff_list = seq_diffs.get(s_name, [])
            if diff_list:
                diff_lines.append(f"{s_name} differences (showing first {len(diff_list)}):")
                for d in diff_list:
                    diff_lines.append(f"  {d}")
        detail = "\n".join(diff_lines)
        return False, _attach_version_diffs(dir_a, dir_b, detail)

    v_diffs = _format_version_differences(dir_a, dir_b)
    if v_diffs:
        return False, f"Code or plugin versions differ: {', '.join(v_diffs)}"

    return True, None


def _short_scrub(val: Any, truncate_at: int = 80) -> str:
    """Scrub secrets from a value and truncate to at most `truncate_at` characters."""
    from algodesk.api.scrub import Scrubber

    txt = Scrubber().scrub(str(val))
    if len(txt) <= truncate_at:
        return txt
    return txt[: max(0, truncate_at - 3)] + "..."


def _split_top_level_items(text: str, sep: str = ",") -> list[str]:
    """Split `text` on `sep` only at bracket/quote depth 0."""
    items: list[str] = []
    depth = 0
    in_quote: str | None = None
    escaped = False
    start = 0
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            part = text[start:idx].strip()
            if part:
                items.append(part)
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        items.append(tail)
    return items


def _flatten_repr_fields(text: str, out: dict[str, str], prefix: str = "") -> None:
    """Extract leaf field=value / 'key': value pairs from a Python dataclass/Pydantic repr."""
    s = text.strip()
    if not s:
        return
    # Top-level space-separated key=value tokens (e.g. RunConfig repr) or comma-separated args
    tokens: list[str] = []
    depth = 0
    in_quote: str | None = None
    escaped = False
    start = 0
    for idx, ch in enumerate(s):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth = max(0, depth - 1)
        elif ch in (",", " ") and depth == 0:
            part = s[start:idx].strip()
            if part:
                tokens.append(part)
            start = idx + 1
    tail = s[start:].strip()
    if tail:
        tokens.append(tail)

    for tok in tokens:
        if "=" in tok and not tok.startswith(("'", '"', "{", "[")):
            k, v = tok.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k.isidentifier():
                _descend_repr_value(k, v, out, prefix)
                continue
        if ":" in tok and tok.lstrip().startswith(("'", '"')):
            k_raw, v = tok.split(":", 1)
            k = k_raw.strip().strip("'\"")
            v = v.strip()
            if k:
                _descend_repr_value(k, v, out, prefix)


def _descend_repr_value(key: str, val: str, out: dict[str, str], prefix: str) -> None:
    full_key = f"{prefix}.{key}" if prefix else key
    # Check for ModelName(...) or {...} or [...]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            out[full_key] = "{}"
            return
        for item in _split_top_level_items(inner):
            if ":" in item:
                dk, dv = item.split(":", 1)
                dk_clean = dk.strip().strip("'\"")
                _descend_repr_value(dk_clean, dv.strip(), out, full_key)
        return
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            out[full_key] = "[]"
            return
        items = _split_top_level_items(inner)
        if any("(" in it and "=" in it for it in items):
            for idx, it in enumerate(items):
                _descend_repr_value(f"{key}[{idx}]", it, out, prefix)
            return
        out[full_key] = val
        return
    # Match ClassName(...) where inner has key=value
    lp = val.find("(")
    if (
        lp > 0
        and val.endswith(")")
        and val[:lp].isidentifier()
        and val[:lp] not in ("Decimal", "datetime", "date")
    ):
        inner = val[lp + 1 : -1].strip()
        if "=" in inner:
            _flatten_repr_fields(inner, out, full_key)
            return
    out[full_key] = val


def _compare_strategy_parameters(p_a: Mapping[str, Any], p_b: Mapping[str, Any]) -> str:
    """Compare strategy_parameters, unpacking RunConfig repr text when present."""
    # Detect single-line RunConfig repr packed under allocated_capital (or similar key)
    is_repr_pack = any(
        isinstance(v, str) and (" run=" in v or "RunMeta(" in v or "StrategyRunConfig(" in v)
        for v in list(p_a.values()) + list(p_b.values())
    )
    if is_repr_pack:
        text_a = " ".join(f"{k}={v}" for k, v in p_a.items())
        text_b = " ".join(f"{k}={v}" for k, v in p_b.items())
        fields_a: dict[str, str] = {}
        fields_b: dict[str, str] = {}
        _flatten_repr_fields(text_a, fields_a)
        _flatten_repr_fields(text_b, fields_b)
        if fields_a and fields_b:
            only_a = sorted(k for k in fields_a if k not in fields_b)
            only_b = sorted(k for k in fields_b if k not in fields_a)
            common_diff = sorted(
                k for k in fields_a if k in fields_b and fields_a[k] != fields_b[k]
            )
            if not common_diff and only_b and not only_a:
                short_names = sorted(k.rsplit(".", 1)[-1] for k in only_b)
                return f"configuration text differs (new fields: {', '.join(short_names)})"
            all_diff = common_diff + only_b + only_a
            if all_diff:
                k0 = all_diff[0]
                short_k0 = k0.rsplit(".", 1)[-1]
                va = _short_scrub(fields_a.get(k0, "<missing>"))
                vb = _short_scrub(fields_b.get(k0, "<missing>"))
                msg = f"parameter: {short_k0} ({va} != {vb})"
                if len(all_diff) > 1:
                    rest = ", ".join(k.rsplit(".", 1)[-1] for k in all_diff[1:])
                    msg += f"; also differs: {rest}"
                return msg

    diff_keys = [k for k in sorted(set(p_a.keys()) | set(p_b.keys())) if p_a.get(k) != p_b.get(k)]
    if not diff_keys:
        return f"parameter: {_short_scrub(p_a)} != {_short_scrub(p_b)}"
    k0 = diff_keys[0]
    va = _short_scrub(p_a.get(k0))
    vb = _short_scrub(p_b.get(k0))
    msg = f"parameter: {k0} ({va} != {vb})"
    if len(diff_keys) > 1:
        msg += f"; also differs: {', '.join(diff_keys[1:])}"
    return msg


def compare_backtest_manifests(
    dir_a: Path,
    dir_b: Path,
) -> tuple[bool, str | None]:
    """Compare backtest result_hash and determine first differing input if unequal."""
    man_a = _read_json_file(dir_a / "manifest.json")
    man_b = _read_json_file(dir_b / "manifest.json")
    h_a = man_a.get("result_hash")
    h_b = man_b.get("result_hash")

    if h_a and h_b and h_a == h_b:
        return True, None

    diffs: list[tuple[str, str]] = []

    cs_a = man_a.get("dataset_checksums") or man_a.get("checksums") or []
    cs_b = man_b.get("dataset_checksums") or man_b.get("checksums") or []
    if cs_a != cs_b:
        diffs.append(
            ("data checksum", f"data checksum: {_short_scrub(cs_a)} != {_short_scrub(cs_b)}")
        )

    fee_a = man_a.get("fee_schedule_hash")
    fee_b = man_b.get("fee_schedule_hash")
    if fee_a != fee_b:
        diffs.append(
            ("fee schedule", f"fee schedule: {_short_scrub(fee_a)} != {_short_scrub(fee_b)}")
        )

    p_a = man_a.get("strategy_parameters") or {}
    p_b = man_b.get("strategy_parameters") or {}
    if p_a != p_b:
        diffs.append(("strategy_parameters", _compare_strategy_parameters(p_a, p_b)))

    seed_a, seed_b = man_a.get("seed"), man_b.get("seed")
    if seed_a != seed_b:
        diffs.append(("seed", f"seed: {_short_scrub(seed_a)} != {_short_scrub(seed_b)}"))

    cv_a, cv_b = man_a.get("code_version"), man_b.get("code_version")
    if cv_a != cv_b:
        diffs.append(
            ("code version", f"code version: {_short_scrub(cv_a)} != {_short_scrub(cv_b)}")
        )

    if diffs:
        first_msg = diffs[0][1]
        if len(diffs) > 1:
            extra_keys = ", ".join(k for k, _ in diffs[1:])
            if "; also differs:" in first_msg:
                first_msg = f"{first_msg}, {extra_keys}"
            else:
                first_msg = f"{first_msg}; also differs: {extra_keys}"
        return False, first_msg

    return False, f"result_hash: {_short_scrub(h_a)} != {_short_scrub(h_b)}"


def format_backtest_compare_table(dir_a: Path, dir_b: Path) -> str:
    """Format side-by-side headline metrics comparison table between two backtest runs."""
    m_a = _read_json_file(dir_a / "metrics.json")
    m_b = _read_json_file(dir_b / "metrics.json")

    metrics_keys: list[tuple[str, Callable[[dict[str, Any]], str]]] = [
        ("Net P&L (₹)", lambda m: f"₹{float(m.get('net_pnl', 0.0)):.2f}"),
        ("Trades", lambda m: str(m.get("trades", 0))),
        ("Win Rate (%)", lambda m: f"{float(m.get('win_rate', 0.0)):.2f}%"),
        ("Max Drawdown (%)", lambda m: f"{float(m.get('max_drawdown', 0.0)):.2f}%"),
        ("CAGR (%)", lambda m: f"{float(m.get('cagr', 0.0)) * 100:.2f}%"),
        ("Sharpe", lambda m: f"{float(m.get('sharpe', 0.0)):.4f}"),
        (
            "Sortino",
            lambda m: (
                "None (no downside periods)"
                if m.get("sortino") is None
                else f"{float(m.get('sortino', 0.0)):.4f}"
            ),
        ),
        ("Profit Factor", lambda m: str(m.get("profit_factor", "None"))),
    ]

    header_a = dir_a.name[:25]
    header_b = dir_b.name[:25]
    lines = [
        f"{'Metric':<22} | {header_a:<25} | {header_b:<25}",
        f"{'-' * 22}-|-{'-' * 25}-|-{'-' * 25}",
    ]
    for label, fmt in metrics_keys:
        val_a = fmt(m_a)
        val_b = fmt(m_b)
        lines.append(f"{label:<22} | {val_a:<25} | {val_b:<25}")

    return "\n".join(lines)


def _read_json_file(path: Path) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            return {}
    return {}
