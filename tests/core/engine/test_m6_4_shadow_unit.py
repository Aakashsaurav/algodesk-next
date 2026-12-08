"""Additional unit and CLI tests for M6-4 (masking, probe CLI, map, reports)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from plugins.venues.zerodha.auth import mask_client_id
from plugins.venues.zerodha.probe import sanitize_shape
from typer.testing import CliRunner

from algodesk.api import (
    Instrument,
    InstrumentId,
    Order,
    OrderSpec,
    OrderState,
    OrderType,
    Product,
    Side,
)
from algodesk.api.errors import DataError
from algodesk.cli.app import app
from algodesk.data.zerodha_map import (
    ZerodhaInstrumentEntry,
    apply_zerodha_map,
    apply_zerodha_map_to_instrument,
    load_zerodha_map,
)
from algodesk.engine.shadow import ShadowRecorder
from algodesk.results.shadow import (
    format_shadow_block,
    format_venue_block,
    summarize_shadow_events,
    summarize_venue_events,
)

# ---------------------------------------------------------------------------
# Masking & CLI login tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("AB1234", "AB****"),
        ("XY99", "XY**"),
        ("A1", "A*"),
        ("A", "A*"),
        ("", "**"),
        (None, "**"),
    ],
)
def test_mask_client_id_variants(raw: str | None, expected: str) -> None:
    assert mask_client_id(raw) == expected


def test_cli_login_zerodha_check_only_masks_client_id(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeAuth:
        def token_storage_mode(self) -> str:
            return "none"

        def begin_auto(self, *, store: bool = False) -> Any:
            _ = store
            return SimpleNamespace(token="TOK_SECRET", user_id="ZZ8877", expires_at=None)

        def check_only_verify(self, session: Any, *, revoke: bool = False) -> Any:
            _ = session, revoke
            return SimpleNamespace(
                user_id="ZZ8877",
                user_name="Secret Name",
                margins_available=True,
                revoked=False,
            )

    monkeypatch.setattr(
        "algodesk.cli.login_feed.build_zerodha_auth_flow",
        lambda rt, ctx: (_FakeAuth(), lambda raw, expected_state=None: "req"),
    )
    cli = CliRunner()
    res = cli.invoke(app, ["--root", str(tmp_project), "login", "zerodha", "--check-only"])
    assert res.exit_code == 0
    assert "ZZ****" in res.output
    assert "ZZ8877" not in res.output
    assert "TOK_SECRET" not in res.output


def test_cli_login_status_masks_zerodha_client_id(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeAuth:
        def is_stored_session_valid_locally(self) -> tuple[bool, Any]:
            return True, SimpleNamespace(
                token="TOK_SECRET",
                user_id="KL4321",
                expires_at=datetime(2026, 12, 9, 0, 30, tzinfo=UTC),
            )

    monkeypatch.setattr(
        "algodesk.cli.login_feed.build_zerodha_auth_flow",
        lambda rt, ctx: (_FakeAuth(), lambda raw, expected_state=None: "req"),
    )
    cli = CliRunner()
    res = cli.invoke(app, ["--root", str(tmp_project), "login", "status"])
    assert res.exit_code == 0
    assert "KL****" in res.output
    assert "KL4321" not in res.output
    assert "TOK_SECRET" not in res.output


def test_cli_zerodha_probe_writes_sanitized_json(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeAuth:
        config = SimpleNamespace(
            base_url="https://api.kite.trade", api_key_ref="secret:kite_api_key"
        )

        def token_storage_mode(self) -> str:
            return "none"

        def begin_auto(self, *, store: bool = False) -> Any:
            _ = store
            return SimpleNamespace(token="TOK_SECRET", user_id="ZZ8877", expires_at=None)

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        routes: dict[str, tuple[int, Any]] = {
            "/user/profile": (200, {"status": "success", "data": {"user_id": "ZZ8877"}}),
            "/user/margins": (200, {"status": "success", "data": {}}),
            "/orders": (200, {"status": "success", "data": []}),
            "/trades": (200, {"status": "success", "data": []}),
            "/portfolio/positions": (200, {"status": "success", "data": {"net": [], "day": []}}),
            "/portfolio/holdings": (200, {"status": "success", "data": []}),
            "/instruments": (403, {"status": "error", "message": "Forbidden"}),
        }
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)

    from plugins.venues.zerodha.probe import run_zerodha_probe
    from plugins.venues.zerodha.transport import KiteTransport

    class _MockKiteTransport(KiteTransport):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["http_transport"] = httpx.MockTransport(_mock_handler)
            super().__init__(**kwargs)

    monkeypatch.setattr(
        "algodesk.cli.zerodha.build_zerodha_auth_flow",
        lambda rt, ctx: (_FakeAuth(), lambda raw, expected_state=None: "req"),
    )
    monkeypatch.setattr(
        "algodesk.cli.zerodha.build_zerodha_probe_client",
        lambda rt, ctx, auth, sess, tr: (
            _MockKiteTransport(
                base_url="https://api.kite.trade",
                api_key="KEY_123",
                access_token=sess.token,
                translator=tr,
                ctx=ctx,
                state_dir=rt.paths.data / "state",
            ),
            run_zerodha_probe,
        ),
    )

    cli = CliRunner()
    res = cli.invoke(app, ["--root", str(tmp_project), "zerodha", "probe"])
    assert res.exit_code == 0
    assert "ZZ8877" not in res.output
    assert "TOK_SECRET" not in res.output
    probe_files = list((tmp_project / "results").glob("probe_*.json"))
    assert len(probe_files) == 1
    content = probe_files[0].read_text(encoding="utf-8")
    assert "ZZ8877" not in content
    data = json.loads(content)
    assert data["shapes"]["/user/profile"] == {"user_id": "str"}
    assert data["reconciler"]["ok"] is True


# ---------------------------------------------------------------------------
# sanitize_shape unit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("inp", "expected"),
    [
        (None, "null"),
        (True, "bool"),
        (42, "int"),
        (3.14, "float"),
        ("secret", "str"),
        ([], []),
        ([1, 2], ["int"]),
        ([{"a": 1}, {"a": 2, "b": "x"}], [{"a": "int", "b": "str"}]),
        ({"nested": {"k": True}}, {"nested": {"k": "bool"}}),
    ],
)
def test_sanitize_shape_cases(inp: Any, expected: Any) -> None:
    assert sanitize_shape(inp) == expected


# ---------------------------------------------------------------------------
# zerodha_map edge cases
# ---------------------------------------------------------------------------


def test_load_zerodha_map_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_zerodha_map(tmp_path / "missing.toml") == {}


def test_load_zerodha_map_malformed_toml_raises(tmp_path: Path) -> None:
    p = tmp_path / "bad.toml"
    p.write_text("not = [valid toml", encoding="utf-8")
    with pytest.raises(DataError, match="Failed to parse"):
        load_zerodha_map(p)


def test_load_zerodha_map_non_table_entry_raises(tmp_path: Path) -> None:
    p = tmp_path / "bad.toml"
    p.write_text('foo = "bar"\n', encoding="utf-8")
    with pytest.raises(DataError, match="expected table"):
        load_zerodha_map(p)


def test_load_zerodha_map_missing_tradingsymbol_raises(tmp_path: Path) -> None:
    p = tmp_path / "bad.toml"
    p.write_text(
        '["NSE:EQ:TCS"]\nexchange = "NSE"\nlot_size = 1\ntick_size = "0.05"\n',
        encoding="utf-8",
    )
    with pytest.raises(DataError, match="missing 'exchange' or 'tradingsymbol'"):
        load_zerodha_map(p)


def test_load_zerodha_map_invalid_lot_or_tick_raises(tmp_path: Path) -> None:
    p = tmp_path / "bad.toml"
    p.write_text(
        '["NSE:EQ:TCS"]\nexchange = "NSE"\ntradingsymbol = "TCS"\n'
        'lot_size = "abc"\ntick_size = "0.05"\n',
        encoding="utf-8",
    )
    with pytest.raises(DataError, match="invalid lot_size or tick_size"):
        load_zerodha_map(p)


def test_apply_zerodha_map_preserves_unmapped_and_empty() -> None:
    inst = Instrument(
        id=InstrumentId("NSE:EQ:TCS"),
        exchange="NSE",
        segment="EQ",
        symbol="TCS",
    )
    assert apply_zerodha_map([inst], {}) == [inst]
    assert apply_zerodha_map_to_instrument(inst, {}) == inst
    other_map = {
        "NSE:EQ:INFY": ZerodhaInstrumentEntry("NSE:EQ:INFY", "NSE", "INFY", 1, Decimal("0.05"))
    }
    assert apply_zerodha_map_to_instrument(inst, other_map) == inst


# ---------------------------------------------------------------------------
# Shadow & Venue report edge cases
# ---------------------------------------------------------------------------


def test_summarize_shadow_events_empty_and_window_roll() -> None:
    empty = summarize_shadow_events([])
    assert empty["has_shadow"] is False
    assert format_shadow_block(empty) == []

    t0 = datetime(2026, 12, 8, 4, 0, tzinfo=UTC)
    events = [
        {
            "kind": "shadow.request",
            "payload_json": json.dumps(
                {
                    "order_type": "MARKET",
                    "product": "MIS",
                    "tag": "T1",
                    "ts": (t0 + timedelta(seconds=s)).isoformat(),
                }
            ),
        }
        for s in (0, 10, 70, 80, 90)
    ]
    res = summarize_shadow_events(events)
    assert res["peak_orders_per_min"] == 3
    assert res["orders_per_day_max"] == 5


def test_format_shadow_block_truncates_long_lists() -> None:
    s = {
        "has_shadow": True,
        "requests_total": 10,
        "cancels_total": 1,
        "invalid_total": 7,
        "sim_accepted_zerodha_rejected": 7,
        "by_type_product": {"MARKET/MIS": 10},
        "invalid_by_reason": {f"r{i}": 1 for i in range(6)},
        "peak_orders_per_min": 5,
        "orders_per_day_max": 11,
        "internal_per_min": 300,
        "zerodha_per_min": 400,
        "internal_per_day": 4000,
        "zerodha_per_day": 5000,
        "max_tag_len": 15,
        "unmapped_instruments": [f"MCX:FUT:G{i}" for i in range(7)],
    }
    lines = format_shadow_block(s)
    assert len(lines) <= 12
    assert "+2 more" in "\n".join(lines)


def test_format_venue_block_truncates_many_rejects() -> None:
    events = [
        {"kind": "venue.request", "payload_json": {}},
        *[
            {"kind": "order.event", "payload_json": {"kind": "reject", "reason": f"rej_{i}"}}
            for i in range(7)
        ],
    ]
    vs = summarize_venue_events(events)
    lines = format_venue_block(vs)
    assert "+2 more" in "\n".join(lines)


# ---------------------------------------------------------------------------
# ShadowRecorder fallback & exception isolation
# ---------------------------------------------------------------------------


def test_shadow_recorder_unknown_instrument_and_exception_isolation() -> None:
    class _MemJ:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []

        def append(self, kind: str, payload: dict[str, Any]) -> None:
            self.events.append({"kind": kind, "payload": payload})

    class _ExplodingTranslator:
        def build(self, *args: Any, **kwargs: Any) -> Any:
            _ = args, kwargs
            raise RuntimeError("boom")

    j = _MemJ()
    ts = datetime(2026, 12, 8, 4, 0, tzinfo=UTC)
    clock = SimpleNamespace(now=lambda: ts)
    rec = ShadowRecorder(
        translator=_ExplodingTranslator(),  # type: ignore[arg-type]
        journal=j,
        clock=clock,  # type: ignore[arg-type]
        instruments={},
    )
    order = Order(
        client_ref="r1-1",
        spec=OrderSpec(
            instrument=InstrumentId("NSE:EQ:RELIANCE"),
            side=Side.BUY,
            qty=1,
            type=OrderType.MARKET,
            product=Product.MIS,
        ),
        state=OrderState.SUBMITTED,
        created_ts=ts,
        venue_ref="V123",
    )
    rec.on_order_created(order)
    assert j.events[0]["kind"] == "shadow.invalid"
    assert "RuntimeError: boom" in j.events[0]["payload"]["problems"][0]

    rec.on_order_cancel(order)
    assert j.events[1]["kind"] == "shadow.cancel"
    assert j.events[1]["payload"]["path"] == "/orders/regular/V123"
