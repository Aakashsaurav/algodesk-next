"""Plugin-level tests for venues/zerodha (fake HTTP transport, no network)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from algodesk.api import (
    InstrumentId,
    Mode,
    OrderSpec,
    OrderType,
    PluginContext,
    PluginKind,
    Product,
    Side,
    Validity,
)
from algodesk.api.manifest import PluginManifest
from algodesk.api.translator import WireRequest


def _load_venue_module(submodule: str) -> Any:
    plugin_dir = Path(__file__).resolve().parents[1]
    pkg_name = "_test_zerodha_venue_pkg"
    if pkg_name not in sys.modules:
        pkg_spec = importlib.util.spec_from_file_location(
            pkg_name,
            str(plugin_dir / "__init__.py"),
            submodule_search_locations=[str(plugin_dir)],
        )
        assert pkg_spec is not None and pkg_spec.loader is not None
        pkg_mod = importlib.util.module_from_spec(pkg_spec)
        pkg_mod.__path__ = [str(plugin_dir)]
        sys.modules[pkg_name] = pkg_mod
        pkg_spec.loader.exec_module(pkg_mod)

    full_name = f"{pkg_name}.{submodule}"
    if full_name not in sys.modules:
        sub_spec = importlib.util.spec_from_file_location(
            full_name, str(plugin_dir / f"{submodule}.py")
        )
        assert sub_spec is not None and sub_spec.loader is not None
        sub_mod = importlib.util.module_from_spec(sub_spec)
        sys.modules[full_name] = sub_mod
        sub_spec.loader.exec_module(sub_mod)
    return sys.modules[full_name]


next_0600_ist = _load_venue_module("auth").next_0600_ist
validate_redirect_uri = _load_venue_module("config_schema").validate_redirect_uri
ZerodhaVenuePlugin = _load_venue_module("plugin").ZerodhaVenuePlugin
DailyOrderCounter = _load_venue_module("transport").DailyOrderCounter


class _FakeSecrets:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self._data = dict(data or {})

    def get(self, name: str) -> str:
        if name not in self._data:
            raise KeyError(name)
        return self._data[name]

    def set(self, name: str, value: str) -> None:
        self._data[name] = value

    def names(self) -> list[str]:
        return list(self._data.keys())


class _FakeParams:
    def __init__(self, overrides: dict[str, Any] | None = None) -> None:
        self._vals: dict[str, Any] = {
            "zerodha.token_storage": "none",
            "zerodha.redirect_uri": "http://127.0.0.1:5010/",
            "zerodha.login_timeout_s": 5,
            "zerodha.orders_per_second": 8,
            "zerodha.orders_per_minute": 300,
            "zerodha.orders_per_day": 4000,
            "zerodha.other_per_second": 8,
            "zerodha.modifications_per_order": 20,
            "zerodha.request_timeout_s": 5.0,
            "zerodha.market_protection": -1,
            "zerodha.mcx_ioc_allowed": False,
            "venue.poll_interval_s": 1.0,
            "venue.poll_max_interval_s": 5.0,
            "venue.resolve_attempts": 3,
            "venue.resolve_interval_s": 0.01,
        }
        if overrides:
            self._vals.update(overrides)

    def get(self, name: str, scope: str | None = None) -> Any:
        _ = scope
        return self._vals.get(name)


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: Mapping[str, object], *, durable: bool = False) -> int:
        _ = durable
        self.events.append((kind, dict(payload)))
        return len(self.events)


def _make_manifest() -> PluginManifest:
    return PluginManifest(
        name="zerodha",
        kind=PluginKind.VENUE,
        version="0.1.0",
        api_version=1,
        entry="plugin:ZerodhaVenuePlugin",
        capabilities={"live_trading": True},
        modes_allowed=[Mode.LIVE],
        order_capable=True,
        requires={"translator": "zerodha", "packages": ["httpx", "pydantic"]},
    )


class _FakeTranslator:
    def build(
        self,
        spec: OrderSpec,
        client_ref: str,
        instrument: Any,
        *,
        tag_map: Any = None,
    ) -> WireRequest:
        _ = (spec, instrument)
        tag = f"A0000000001{client_ref.replace('-', '')}"[:20]
        if tag_map is not None:
            tag_map.register(client_ref, tag)
        return WireRequest(
            method="POST", path="/orders/regular", form={"variety": "regular", "tag": tag}
        )


def _make_translator(_ctx: PluginContext) -> Any:
    return _FakeTranslator()


def test_plugin_place_modify_cancel_roundtrip(tmp_path: Path) -> None:

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.headers.get("X-Kite-Version") == "3"
        assert request.headers.get("Authorization") == "token test_key:test_tok"
        if request.method == "POST" and request.url.path == "/orders/regular":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "201"}})
        if request.method == "PUT" and request.url.path == "/orders/regular/201":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "201"}})
        if request.method == "DELETE" and request.url.path == "/orders/regular/201":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "201"}})
        return httpx.Response(404, json={"status": "error", "message": "not found"})

    secrets = _FakeSecrets({"zerodha_api_key": "test_key", "zerodha_access_token": "test_tok"})
    journal = _FakeJournal()
    base_ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="r1",
        params=_FakeParams(),
        journal=journal,
        secrets=secrets,
        state_dir=tmp_path,
        http_transport=httpx.MockTransport(handler),
    )
    translator = _make_translator(base_ctx)
    ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="r1",
        params=base_ctx.params,
        journal=journal,
        secrets=secrets,
        translator=translator,
        state_dir=tmp_path,
        http_transport=base_ctx.http_transport,
    )
    venue = ZerodhaVenuePlugin(_make_manifest(), {}, ctx)
    inst = InstrumentId("NSE:EQ:INFY")
    spec = OrderSpec(
        instrument=inst,
        side=Side.BUY,
        qty=1,
        type=OrderType.LIMIT,
        price=Decimal("1500.00"),
        product=Product.CNC,
        validity=Validity.DAY,
    )
    ack = asyncio.run(venue.place(spec, "1-1"))
    assert ack.accepted is True
    assert ack.venue_ref == "201"

    mod_ack = asyncio.run(venue.modify("1-1", price=Decimal("1505.00")))
    assert mod_ack.accepted is True

    can_ack = asyncio.run(venue.cancel("1-1"))
    assert can_ack.accepted is True
    assert calls == [
        ("POST", "/orders/regular"),
        ("PUT", "/orders/regular/201"),
        ("DELETE", "/orders/regular/201"),
    ]


def test_plugin_rejects_bad_redirect_uri() -> None:
    from algodesk.api.errors import ConfigError

    for bad in (
        "http://127.0.0.1:80/",
        "https://127.0.0.1:5010/",
        "http://localhost:5010/",
        "http://127.0.0.1/",
    ):
        try:
            validate_redirect_uri(bad)
            raise AssertionError(f"Expected ConfigError for {bad}")
        except ConfigError:
            pass
    assert validate_redirect_uri("http://127.0.0.1:5010/") == ("127.0.0.1", 5010, "/")


def test_plugin_daily_counter_corrupt_file_reads_exhausted(tmp_path: Path) -> None:
    p = tmp_path / "zerodha_orders_today.json"
    p.write_text("{corrupt json", encoding="utf-8")
    counter = DailyOrderCounter(path=p)
    ok, _, reason = counter.check_and_increment(4000)
    assert ok is False
    assert "corrupt" in reason.lower()


def test_plugin_next_0600_ist() -> None:
    # 2026-12-07 05:00 IST -> 2026-12-07 06:00 IST
    t1 = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)  # 05:00 IST on Dec 7
    exp1 = next_0600_ist(t1)
    assert exp1 == datetime(2026, 12, 7, 0, 30, tzinfo=UTC)

    # 2026-12-07 09:00 IST -> 2026-12-08 06:00 IST
    t2 = datetime(2026, 12, 7, 3, 30, tzinfo=UTC)  # 09:00 IST on Dec 7
    exp2 = next_0600_ist(t2)
    assert exp2 == datetime(2026, 12, 8, 0, 30, tzinfo=UTC)
