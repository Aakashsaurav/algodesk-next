"""Runner host probe (network, memory, clock, synthetic overhead, feed delay) and compare."""

from __future__ import annotations

import json
import os
import platform
import re
import resource
import socket
import ssl
import struct
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from algodesk.api.errors import ConfigError, DataError
from algodesk.api.market import Quote, Tick
from algodesk.data.replay import ReplayFeed

_MEMINFO_KB_RE = re.compile(r"^(\w+):\s+(\d+)\s+kB", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class HttpSample:
    """Single unauthenticated HTTPS GET timing sample in milliseconds."""

    dns_ms: float
    connect_ms: float
    tls_ms: float
    total_ms: float
    status_code: int = 200
    error: str | None = None


@dataclass(frozen=True, slots=True)
class OverheadResult:
    """Result of an offline synthetic pipeline overhead measurement."""

    measured: bool
    platform_p95_ms: float | None
    bar_close_delay_p95_ms: float | None
    bars: int
    intents: int


HttpProbeFn = Callable[[str], HttpSample]
SntpOffsetFn = Callable[[], float | None]
OverheadFn = Callable[[], OverheadResult]


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Compute nearest-rank percentile for a non-empty sequence."""
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(len(s) * pct)))
    return round(float(s[idx]), 3)


def measure_sntp_offset_ms(
    server: str = "time.google.com", timeout_s: float | None = None
) -> float | None:
    """Measure absolute SNTP clock offset in ms against an NTP server; return None if offline."""
    wait_s = timeout_s if timeout_s is not None else 1.0
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(wait_s)
            pkt = bytearray(48)
            pkt[0] = 0x1B
            t1 = time.time()
            s.sendto(pkt, (server, 123))
            data, _ = s.recvfrom(48)
            t4 = time.time()
        sec, frac = struct.unpack("!II", data[40:48])
        t3 = (sec - 2208988800) + (frac / 4294967296.0)
        sec_r, frac_r = struct.unpack("!II", data[32:40])
        t2 = (sec_r - 2208988800) + (frac_r / 4294967296.0)
        return float(round(abs(((t2 - t1) + (t3 - t4)) / 2.0) * 1000.0, 2))
    except Exception:
        return None


def probe_https_get(host: str, timeout_s: float | None = None) -> HttpSample:
    """Perform one unauthenticated HTTPS GET / timing DNS, TCP connect, TLS, and total ms."""
    wait_s = timeout_s if timeout_s is not None else 5.0
    t_start = time.perf_counter()
    try:
        t0 = time.perf_counter()
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        dns_ms = (time.perf_counter() - t0) * 1000.0
        if not infos:
            return HttpSample(0.0, 0.0, 0.0, 0.0, status_code=0, error="DNS resolution empty")
        family, socktype, proto, _, sockaddr = infos[0]

        t1 = time.perf_counter()
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(wait_s)
        sock.connect(sockaddr)
        connect_ms = (time.perf_counter() - t1) * 1000.0

        ctx = ssl.create_default_context()
        t2 = time.perf_counter()
        with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
            tls_ms = (time.perf_counter() - t2) * 1000.0
            req = f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
            tls_sock.sendall(req)
            resp = tls_sock.recv(256)
        total_ms = (time.perf_counter() - t_start) * 1000.0
        status_code = 0
        first_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        parts = first_line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            status_code = int(parts[1])
        return HttpSample(
            dns_ms=round(dns_ms, 3),
            connect_ms=round(connect_ms, 3),
            tls_ms=round(tls_ms, 3),
            total_ms=round(total_ms, 3),
            status_code=status_code,
        )
    except Exception as exc:
        total_ms = (time.perf_counter() - t_start) * 1000.0
        return HttpSample(
            dns_ms=0.0,
            connect_ms=0.0,
            tls_ms=0.0,
            total_ms=round(total_ms, 3),
            status_code=0,
            error=str(exc),
        )


def collect_memory_stats() -> dict[str, float | None]:
    """Collect total, available, swap RAM and current process RSS in MB."""
    rss_raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = (
        round(rss_raw / 1024.0, 2)
        if sys.platform.startswith("linux")
        else round(rss_raw / (1024.0 * 1024.0), 2)
    )
    total_mb: float | None = None
    avail_mb: float | None = None
    swap_mb: float | None = None

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        values: dict[str, int] = {}
        for m in _MEMINFO_KB_RE.finditer(meminfo.read_text(encoding="utf-8", errors="replace")):
            values[m.group(1)] = int(m.group(2))
        if "MemTotal" in values:
            total_mb = round(values["MemTotal"] / 1024.0, 2)
        if "MemAvailable" in values:
            avail_mb = round(values["MemAvailable"] / 1024.0, 2)
        if "SwapTotal" in values:
            swap_mb = round(values["SwapTotal"] / 1024.0, 2)
    else:
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            phys_pages = os.sysconf("SC_PHYS_PAGES")
            total_mb = round((page_size * phys_pages) / (1024.0 * 1024.0), 2)
        except (ValueError, OSError):
            pass

    return {
        "total_mb": total_mb,
        "available_mb": avail_mb,
        "swap_total_mb": swap_mb,
        "probe_rss_mb": rss_mb,
    }


def normalize_overhead_result(res: OverheadResult | None) -> OverheadResult:
    """Ensure missing/zero-intent/zero-bar overhead measurements map to None, never 0.0."""
    if res is None or not res.measured or res.bars <= 0 or res.intents <= 0:
        return OverheadResult(
            measured=False,
            platform_p95_ms=None,
            bar_close_delay_p95_ms=None,
            bars=res.bars if res is not None else 0,
            intents=res.intents if res is not None else 0,
        )
    plat = (
        res.platform_p95_ms
        if (res.platform_p95_ms is not None and res.platform_p95_ms > 0.0)
        else None
    )
    bcd = (
        res.bar_close_delay_p95_ms
        if (res.bar_close_delay_p95_ms is not None and res.bar_close_delay_p95_ms >= 0.0)
        else None
    )
    if plat is None:
        return OverheadResult(
            measured=False,
            platform_p95_ms=None,
            bar_close_delay_p95_ms=None,
            bars=res.bars,
            intents=res.intents,
        )
    return OverheadResult(
        measured=True,
        platform_p95_ms=round(float(plat), 3),
        bar_close_delay_p95_ms=round(float(bcd), 3) if bcd is not None else None,
        bars=res.bars,
        intents=res.intents,
    )


def measure_session_feed_delay(
    root: Path, data_dir: Path, results_dir: Path, session_id: str
) -> dict[str, dict[str, float]]:
    """Compute feed delay (recv_ts - exch_ts in ms) p50, p95, p99 per exchange for a session."""
    sess_dir = results_dir / session_id
    if not sess_dir.is_dir():
        raise ConfigError(
            what=f"Session directory not found for '{session_id}'",
            where=str(sess_dir),
            fix="Provide a valid recorded session ID under results/",
        )
    m_path = sess_dir / "metrics.json"
    m_data = json.loads(m_path.read_text(encoding="utf-8")) if m_path.is_file() else {}
    sess_date = m_data.get("date")
    w_start: datetime | None = None
    w_end: datetime | None = None
    if m_data.get("first_tick_recv_utc") and m_data.get("last_tick_recv_utc"):
        w_start = datetime.fromisoformat(m_data["first_tick_recv_utc"])
        w_end = datetime.fromisoformat(m_data["last_tick_recv_utc"])
    elif m_data.get("first_tick_utc") and m_data.get("last_tick_utc"):
        w_start = datetime.fromisoformat(m_data["first_tick_utc"])
        w_end = datetime.fromisoformat(m_data["last_tick_utc"])

    files: list[Path] = []
    ticks_dir = data_dir / "ticks"
    if ticks_dir.is_dir():
        for p in sorted(ticks_dir.glob("**/*.parquet")):
            if sess_date and f"date={sess_date}" not in str(p):
                continue
            files.append(p)

    feed = ReplayFeed(files=files, window_start=w_start, window_end=w_end, session_id=session_id)
    by_exch: dict[str, list[float]] = {}
    for ev, _ in feed.iter_with_seq():
        if isinstance(ev, (Tick, Quote)) and ev.exch_ts and ev.recv_ts:
            fd_ms = max(0.0, (ev.recv_ts - ev.exch_ts).total_seconds() * 1000.0)
            exch = str(ev.instrument).split(":", 1)[0].upper()
            by_exch.setdefault(exch, []).append(fd_ms)

    summary: dict[str, dict[str, float]] = {}
    for exch in sorted(by_exch):
        vals = by_exch[exch]
        summary[exch] = {
            "samples": float(len(vals)),
            "p50_ms": percentile(vals, 0.50) or 0.0,
            "p95_ms": percentile(vals, 0.95) or 0.0,
            "p99_ms": percentile(vals, 0.99) or 0.0,
        }
    return summary


def _summarize_host_samples(host: str, samples: Sequence[HttpSample]) -> dict[str, Any]:
    ok = [s for s in samples if s.error is None]
    errors = [s.error for s in samples if s.error is not None]
    return {
        "host": host,
        "samples": len(samples),
        "ok_samples": len(ok),
        "errors": errors[:3],
        "dns_p50_ms": percentile([s.dns_ms for s in ok], 0.50),
        "dns_p95_ms": percentile([s.dns_ms for s in ok], 0.95),
        "dns_max_ms": round(max((s.dns_ms for s in ok), default=0.0), 3) if ok else None,
        "connect_p50_ms": percentile([s.connect_ms for s in ok], 0.50),
        "connect_p95_ms": percentile([s.connect_ms for s in ok], 0.95),
        "connect_max_ms": round(max((s.connect_ms for s in ok), default=0.0), 3) if ok else None,
        "tls_p50_ms": percentile([s.tls_ms for s in ok], 0.50),
        "tls_p95_ms": percentile([s.tls_ms for s in ok], 0.95),
        "tls_max_ms": round(max((s.tls_ms for s in ok), default=0.0), 3) if ok else None,
        "total_p50_ms": percentile([s.total_ms for s in ok], 0.50),
        "total_p95_ms": percentile([s.total_ms for s in ok], 0.95),
        "total_max_ms": round(max((s.total_ms for s in ok), default=0.0), 3) if ok else None,
    }


def run_probe(
    root: Path,
    *,
    data_dir: Path | None = None,
    results_dir: Path | None = None,
    hosts: Sequence[str] = ("api.kite.trade", "api.upstox.com"),
    samples: int = 10,
    session_id: str | None = None,
    json_path: Path | None = None,
    http_probe_fn: HttpProbeFn | None = None,
    sntp_fn: SntpOffsetFn | None = None,
    overhead_fn: OverheadFn | None = None,
) -> tuple[dict[str, Any], Path]:
    """Run hardware, network, clock, optional pipeline overhead, and feed-delay probe."""
    if samples < 1:
        raise DataError(
            what=f"Invalid --samples={samples}; must be >= 1",
            where="ops.runner_probe.run_probe",
            fix="Pass --samples N with N >= 1",
        )
    base_data = data_dir if data_dir is not None else (root / "data")
    base_results = results_dir if results_dir is not None else (root / "results")
    probe_fn = http_probe_fn or probe_https_get
    clock_fn = sntp_fn or measure_sntp_offset_ms

    mem = collect_memory_stats()
    machine = {
        "architecture": platform.machine(),
        "cores": os.cpu_count() or 1,
        "ram_total_mb": mem["total_mb"],
    }

    host_results = [
        _summarize_host_samples(h, [probe_fn(h) for _ in range(samples)]) for h in hosts
    ]
    clock_offset = clock_fn()
    raw_overhead = overhead_fn() if overhead_fn is not None else None
    overhead = normalize_overhead_result(raw_overhead)

    payload: dict[str, Any] = {
        "schema_version": 1,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "disclaimer": "these are read timings, not order timings",
        "machine": machine,
        "memory": mem,
        "clock_offset_ms": clock_offset,
        "platform_overhead_p95_ms": overhead.platform_p95_ms,
        "bar_close_delay_p95_ms": overhead.bar_close_delay_p95_ms,
        "overhead": {
            "requested": overhead_fn is not None,
            "measured": overhead.measured,
            "platform_p95_ms": overhead.platform_p95_ms,
            "bar_close_delay_p95_ms": overhead.bar_close_delay_p95_ms,
            "bars": overhead.bars,
            "intents": overhead.intents,
        },
        "hosts": host_results,
    }
    if session_id is not None:
        payload["session_id"] = session_id
        payload["feed_delay_by_exchange"] = measure_session_feed_delay(
            root, base_data, base_results, session_id
        )

    ts_tag = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    default_out = base_results / f"probe_runner_{ts_tag}.json"
    out_path = json_path if json_path is not None else default_out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload, out_path


def _fmt_val(val: Any) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, float):
        return f"{val:.2f}"
    return str(val)


def _fmt_ratio(a: Any, b: Any) -> str:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > 0:
        return f"{a / b:.2f}x"
    return "n/a"


def format_probe_compare(path_a: Path, path_b: Path) -> str:
    """Format a side-by-side comparison table between two runner probe JSON files."""
    for p in (path_a, path_b):
        if not p.is_file():
            raise ConfigError(
                what=f"Probe JSON file not found: {p}",
                where="ops.runner_probe.format_probe_compare",
                fix="Provide valid paths to two 'algodesk runner probe' JSON files",
            )
    a = json.loads(path_a.read_text(encoding="utf-8"))
    b = json.loads(path_b.read_text(encoding="utf-8"))

    ma = a.get("machine", {})
    mb = b.get("machine", {})
    label_a = f"{ma.get('architecture', '?')} ({_fmt_val(ma.get('ram_total_mb'))} MB)"
    label_b = f"{mb.get('architecture', '?')} ({_fmt_val(mb.get('ram_total_mb'))} MB)"

    lines = [
        f"Runner Probe Compare: A={label_a} vs B={label_b}",
        f"{'Metric':<34} {'A':>12} {'B':>12} {'A/B':>10}",
        "-" * 72,
    ]

    def _add_row(name: str, va: Any, vb: Any) -> None:
        lines.append(f"{name:<34} {_fmt_val(va):>12} {_fmt_val(vb):>12} {_fmt_ratio(va, vb):>10}")

    hosts_a = {h["host"]: h for h in a.get("hosts", [])}
    hosts_b = {h["host"]: h for h in b.get("hosts", [])}
    for host in sorted(set(hosts_a) | set(hosts_b)):
        ha = hosts_a.get(host, {})
        hb = hosts_b.get(host, {})
        for field, suffix in (
            ("connect_p50_ms", "connect p50 ms"),
            ("total_p50_ms", "total p50 ms"),
            ("total_p95_ms", "total p95 ms"),
        ):
            _add_row(f"{host} {suffix}", ha.get(field), hb.get(field))

    _add_row(
        "RAM total MB",
        a.get("memory", {}).get("total_mb"),
        b.get("memory", {}).get("total_mb"),
    )
    _add_row(
        "Probe RSS MB",
        a.get("memory", {}).get("probe_rss_mb"),
        b.get("memory", {}).get("probe_rss_mb"),
    )
    _add_row("Clock offset ms", a.get("clock_offset_ms"), b.get("clock_offset_ms"))
    _add_row(
        "Platform overhead p95 ms",
        a.get("platform_overhead_p95_ms"),
        b.get("platform_overhead_p95_ms"),
    )
    _add_row(
        "Bar-close delay p95 ms",
        a.get("bar_close_delay_p95_ms"),
        b.get("bar_close_delay_p95_ms"),
    )
    lines.append("Note: these are read timings, not order timings.")
    return "\n".join(lines)
