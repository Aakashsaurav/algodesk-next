"""Tests for M7-6 session isolation in data compare."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from algodesk.api.errors import DataError
from algodesk.api.market import Bar, DataSlice, InstrumentId, SeriesKey
from algodesk.data.compare import compare_ticks_with_source
from algodesk.data.layout import instrument_partition_path
from algodesk.engine.bars import BarBuilder

_IST = ZoneInfo("Asia/Kolkata")


class _StubDataService:
    def __init__(self, bars: list[Bar]) -> None:
        self._bars = bars

    def get(self, *, series: SeriesKey, start: datetime, end: datetime, **kwargs: Any) -> DataSlice:
        return DataSlice(key=series, start=start, end=end, bars=tuple(self._bars))


def _write_merged_ticks(
    root: Path,
    inst: str,
    d: date,
    rows: list[dict[str, Any]],
) -> None:
    part = instrument_partition_path(InstrumentId(inst))
    out_dir = root / "data" / "ticks" / part / f"date={d.isoformat()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    tbl = pa.Table.from_pylist(rows)
    pq.write_table(tbl, out_dir / "part-000.parquet")


def _tick_row(ts: datetime, ltp: float, volume: int, session_id: str) -> dict[str, Any]:
    return {
        "kind": "tick",
        "exch_ts": ts,
        "recv_ts": ts,
        "ltp": ltp,
        "ltq": 10,
        "volume": volume,
        "session_id": session_id,
    }


def _setup_two_session_day(root: Path) -> tuple[date, _StubDataService]:
    d = date(2026, 12, 14)
    t1 = datetime(2026, 12, 14, 9, 20, 5, tzinfo=_IST).astimezone(UTC)
    t2 = datetime(2026, 12, 14, 9, 20, 30, tzinfo=_IST).astimezone(UTC)
    rows = [
        _tick_row(t1, 1600.0, 100, "mac_20261214_031905"),
        _tick_row(t2, 1601.0, 150, "mac_20261214_031905"),
        _tick_row(t1 + timedelta(seconds=1), 1600.0, 200, "srv_20261214_031956"),
        _tick_row(t2 + timedelta(seconds=1), 1601.0, 260, "srv_20261214_031956"),
    ]
    _write_merged_ticks(root, "NSE:EQ:HDFCBANK", d, rows)
    bar_start = datetime(2026, 12, 14, 9, 20, 0, tzinfo=_IST).astimezone(UTC)
    src_bar = Bar(
        instrument=InstrumentId("NSE:EQ:HDFCBANK"),
        timeframe="1m",
        start_ts=bar_start,
        end_ts=bar_start + timedelta(minutes=1),
        open=1600.0,
        high=1601.0,
        low=1600.0,
        close=1601.0,
        volume=150,
    )
    return d, _StubDataService([src_bar])


def _builder_factory(on_close: Any) -> BarBuilder:
    return BarBuilder(timeframes=("1m",), fill_empty_bars=False, on_bar_closed=on_close)


def test_data_compare_refuses_merged_sessions_without_session_flag(tmp_path: Path) -> None:
    d, ds = _setup_two_session_day(tmp_path)
    with pytest.raises(DataError) as exc_info:
        compare_ticks_with_source(
            date_val=d,
            symbols=["NSE:EQ:HDFCBANK"],
            source="yfinance",
            runtime=tmp_path,
            data_service=ds,
            builder_factory=_builder_factory,
        )
    msg = str(exc_info.value)
    assert "Multiple session_ids found" in msg
    assert "mac_20261214_031905" in msg
    assert "srv_20261214_031956" in msg
    assert "start:" in msg


def test_data_compare_with_session_isolates_ticks(tmp_path: Path) -> None:
    d, ds = _setup_two_session_day(tmp_path)
    rep = compare_ticks_with_source(
        date_val=d,
        symbols=["NSE:EQ:HDFCBANK"],
        source="yfinance",
        runtime=tmp_path,
        data_service=ds,
        builder_factory=_builder_factory,
        session_id="mac_20261214_031905",
    )
    assert rep.warning is None
    assert len(rep.results) == 1
    # mac_20261214_031905 has volume delta 150 - 100 = 50, matching src_bar.volume=50
    assert rep.results[0].max_volume_diff == 0


def test_data_compare_with_all_sessions_warns_double_count(tmp_path: Path) -> None:
    d, ds = _setup_two_session_day(tmp_path)
    rep = compare_ticks_with_source(
        date_val=d,
        symbols=["NSE:EQ:HDFCBANK"],
        source="yfinance",
        runtime=tmp_path,
        data_service=ds,
        builder_factory=_builder_factory,
        all_sessions=True,
    )
    assert rep.warning is not None
    assert "double-count" in rep.warning
    assert len(rep.results) == 1


def test_data_compare_single_session_works_without_flag(tmp_path: Path) -> None:
    d = date(2026, 12, 14)
    t1 = datetime(2026, 12, 14, 9, 20, 5, tzinfo=_IST).astimezone(UTC)
    t2 = datetime(2026, 12, 14, 9, 20, 30, tzinfo=_IST).astimezone(UTC)
    _write_merged_ticks(
        tmp_path,
        "NSE:EQ:HDFCBANK",
        d,
        [
            _tick_row(t1, 1600.0, 100, "only_session"),
            _tick_row(t2, 1601.0, 150, "only_session"),
        ],
    )
    bar_start = datetime(2026, 12, 14, 9, 20, 0, tzinfo=_IST).astimezone(UTC)
    src_bar = Bar(
        instrument=InstrumentId("NSE:EQ:HDFCBANK"),
        timeframe="1m",
        start_ts=bar_start,
        end_ts=bar_start + timedelta(minutes=1),
        open=1600.0,
        high=1601.0,
        low=1600.0,
        close=1601.0,
        volume=150,
    )
    rep = compare_ticks_with_source(
        date_val=d,
        symbols=["NSE:EQ:HDFCBANK"],
        source="yfinance",
        runtime=tmp_path,
        data_service=_StubDataService([src_bar]),
        builder_factory=_builder_factory,
    )
    assert rep.warning is None
    assert rep.results[0].max_volume_diff == 0


def test_data_compare_cli_all_sessions_prints_warning(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from algodesk.cli import data as data_cli
    from algodesk.cli.app import app

    d, ds = _setup_two_session_day(tmp_project)
    monkeypatch.setattr(data_cli, "_build_data_service", lambda rt, src="yfinance": ds)
    cli_runner = CliRunner()
    res = cli_runner.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "data",
            "compare",
            "--date",
            d.isoformat(),
            "--symbols",
            "NSE:EQ:HDFCBANK",
            "--all-sessions",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "double-count" in res.output


def test_data_compare_unknown_session_id_refuses(tmp_path: Path) -> None:
    d, ds = _setup_two_session_day(tmp_path)
    with pytest.raises(DataError) as exc_info:
        compare_ticks_with_source(
            date_val=d,
            symbols=["NSE:EQ:HDFCBANK"],
            source="yfinance",
            runtime=tmp_path,
            data_service=ds,
            builder_factory=_builder_factory,
            session_id="nonexistent_run",
        )
    assert "nonexistent_run" in str(exc_info.value)
