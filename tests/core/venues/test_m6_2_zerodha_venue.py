"""Comprehensive M6-2 tests for venues/zerodha, login, limits, polling, resolver, and gating."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from plugins.venues.zerodha.auth import (
    ZerodhaAuthFlow,
    compute_checksum,
    next_0600_ist,
    parse_manual_token_input,
)
from plugins.venues.zerodha.config_schema import ZerodhaVenueConfig, validate_redirect_uri
from plugins.venues.zerodha.plugin import ZerodhaVenuePlugin
from plugins.venues.zerodha.poller import OrderUpdateSource
from plugins.venues.zerodha.transport import DailyOrderCounter, KiteTransport, LocalLimitExceeded
from typer.testing import CliRunner

from algodesk.api import (
    AlgoDeskError,
    ConfigError,
    InstrumentId,
    Mode,
    OrderSpec,
    OrderState,
    OrderType,
    PluginContext,
    PluginKind,
    Product,
    SafetyViolation,
    Side,
    Validity,
)
from algodesk.api.manifest import PluginManifest
from algodesk.api.protocols import SystemClock
from algodesk.api.translator import (
    AuthorisationRequired,
    GeneralError,
    HoldingError,
    InputError,
    MarginError,
    NetworkError,
    OrderError,
    RateLimited,
    TokenError,
)
from algodesk.cli.app import app
from algodesk.data.limiter import RateLimiter
from algodesk.fees.engine import FeeEngine
from algodesk.journal.kinds import REGISTERED_EVENT_KINDS
from algodesk.journal.writer import Journal, JournalSettings
from algodesk.oms.manager import OrderManager
from algodesk.ops.checks import (
    _check_paper_credentials,
    _check_zerodha_redirect,
    _check_zerodha_token,
    build_run_checks,
)
from algodesk.ops.context import Scrubber
from algodesk.ops.runtime import open_runtime
from algodesk.params.defaults import load_defaults
from algodesk.params.registry import ParamRegistry
from algodesk.registry import PluginRegistry
from algodesk.risk.state import RiskState

REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeSecrets:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self._data = dict(data or {})

    def get(self, name: str) -> str:
        if name not in self._data:
            raise ConfigError(
                what=f"Missing secret '{name}'", where="FakeSecrets", fix="Set secret"
            )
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

    def append(self, kind: str, payload: dict[str, Any], *, durable: bool = False) -> int:
        _ = durable
        self.events.append((kind, dict(payload)))
        return len(self.events)


def _make_venue_manifest() -> PluginManifest:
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


def _make_translator(ctx: PluginContext) -> Any:
    from plugins.translators.zerodha.plugin import ZerodhaTranslator

    m = PluginManifest(
        name="zerodha",
        kind=PluginKind.TRANSLATOR,
        version="0.1.0",
        api_version=1,
        entry="plugin:ZerodhaTranslator",
        capabilities={"market_orders": True, "limit_orders": True},
        modes_allowed=[Mode.RESEARCH, Mode.BACKTEST, Mode.PAPER, Mode.LIVE],
        order_capable=False,
    )
    return ZerodhaTranslator(m, {}, ctx)


def _make_venue(
    tmp_path: Path,
    handler: Any,
    *,
    param_overrides: dict[str, Any] | None = None,
    secret_overrides: dict[str, str] | None = None,
    on_auth_lost: Any = None,
    on_alert: Any = None,
    scrubber: Scrubber | None = None,
    now_fn: Any = None,
) -> tuple[ZerodhaVenuePlugin, _FakeJournal, _FakeSecrets]:
    secs = {
        "zerodha_api_key": "k_test_123",
        "zerodha_api_secret": "sec_test_999",
        "zerodha_access_token": "tok_test_abc",
    }
    if secret_overrides:
        secs.update(secret_overrides)
    secrets = _FakeSecrets(secs)
    journal = _FakeJournal()
    params = _FakeParams(param_overrides)
    transport = httpx.MockTransport(handler)
    base_ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="100",
        params=params,
        journal=journal,
        secrets=secrets,
        scrubber=scrubber,
        state_dir=tmp_path,
        http_transport=transport,
    )
    translator = _make_translator(base_ctx)
    ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="100",
        params=params,
        journal=journal,
        secrets=secrets,
        scrubber=scrubber,
        translator=translator,
        rate_limiter=RateLimiter(params=params, journal=journal),
        state_dir=tmp_path,
        http_transport=transport,
        on_auth_lost=on_auth_lost,
        on_alert=on_alert,
    )

    async def _no_sleep(_: float) -> None:
        return None

    venue = ZerodhaVenuePlugin(_make_venue_manifest(), {}, ctx, now_fn=now_fn, sleep_fn=_no_sleep)
    return venue, journal, secrets


def _sample_spec(qty: int = 1, price: str = "1500.00") -> OrderSpec:
    return OrderSpec(
        instrument=InstrumentId("NSE:EQ:INFY"),
        side=Side.BUY,
        qty=qty,
        type=OrderType.LIMIT,
        price=Decimal(price),
        product=Product.CNC,
        validity=Validity.DAY,
    )


# ---------------------------------------------------------------------------
# CP1: Redirect URI validation, checksum, manual parsing, 06:00 IST expiry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("http://127.0.0.1:5010/", ("127.0.0.1", 5010, "/")),
        ("http://127.0.0.1:5011/callback", ("127.0.0.1", 5011, "/callback")),
        ("http://127.0.0.1:8080", ("127.0.0.1", 8080, "/")),
    ],
)
def test_redirect_uri_valid(uri: str, expected: tuple[str, int, str]) -> None:
    assert validate_redirect_uri(uri) == expected


@pytest.mark.parametrize(
    "bad_uri",
    [
        "",
        "https://127.0.0.1:5010/",
        "http://localhost:5010/",
        "http://0.0.0.0:5010/",
        "http://127.0.0.1/",
        "http://127.0.0.1:80/",
        "http://127.0.0.1:80/cb",
        "ftp://127.0.0.1:5010/",
    ],
)
def test_redirect_uri_invalid_raises(bad_uri: str) -> None:
    with pytest.raises(ConfigError):
        validate_redirect_uri(bad_uri)


def test_config_schema_validates_redirect_uri() -> None:
    cfg = ZerodhaVenueConfig()
    assert cfg.redirect_uri == "http://127.0.0.1:5010/"
    with pytest.raises((ConfigError, ValueError)):
        ZerodhaVenueConfig(redirect_uri="http://127.0.0.1:80/")


def test_compute_checksum_sha256() -> None:
    import hashlib

    expected = hashlib.sha256(b"key123req456sec789").hexdigest()
    assert compute_checksum("key123", "req456", "sec789") == expected


@pytest.mark.parametrize(
    ("raw", "state", "expected"),
    [
        ("bare_req_tok_1", None, "bare_req_tok_1"),
        (
            "http://127.0.0.1:5010/?status=success&request_token=rt_abc&state=st1",
            "st1",
            "rt_abc",
        ),
        ("?request_token=rt_xyz&status=success", None, "rt_xyz"),
    ],
)
def test_parse_manual_token_input_valid(raw: str, state: str | None, expected: str) -> None:
    assert parse_manual_token_input(raw, expected_state=state) == expected


@pytest.mark.parametrize(
    ("raw", "state"),
    [
        ("", None),
        ("   ", None),
        ("http://127.0.0.1:5010/?status=failed&request_token=rt1", None),
        ("http://127.0.0.1:5010/?status=success&request_token=rt1&state=wrong", "expected"),
        ("http://127.0.0.1:5010/?status=success", None),
    ],
)
def test_parse_manual_token_input_invalid(raw: str, state: str | None) -> None:
    with pytest.raises(AlgoDeskError):
        parse_manual_token_input(raw, expected_state=state)


@pytest.mark.parametrize(
    ("now_utc", "expected_utc"),
    [
        (datetime(2026, 12, 7, 0, 0, tzinfo=UTC), datetime(2026, 12, 7, 0, 30, tzinfo=UTC)),
        (datetime(2026, 12, 7, 0, 29, tzinfo=UTC), datetime(2026, 12, 7, 0, 30, tzinfo=UTC)),
        (datetime(2026, 12, 7, 0, 30, tzinfo=UTC), datetime(2026, 12, 8, 0, 30, tzinfo=UTC)),
        (datetime(2026, 12, 7, 10, 0, tzinfo=UTC), datetime(2026, 12, 8, 0, 30, tzinfo=UTC)),
    ],
)
def test_next_0600_ist_boundaries(now_utc: datetime, expected_utc: datetime) -> None:
    assert next_0600_ist(now_utc) == expected_utc


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_login_begin_auto_fake_browser_and_callback() -> None:
    port = _find_free_port()
    secrets = _FakeSecrets({"zerodha_api_key": "k1", "zerodha_api_secret": "s1"})
    params = _FakeParams(
        {
            "zerodha.redirect_uri": f"http://127.0.0.1:{port}/",
            "zerodha.token_storage": "day",
            "zerodha.login_timeout_s": 5,
        }
    )
    ctx = PluginContext(
        mode=Mode.RESEARCH, run_id="l1", params=params, journal=_FakeJournal(), secrets=secrets
    )
    captured_html: list[str] = []
    threads: list[threading.Thread] = []

    def exchange_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/session/token"
        assert request.headers.get("X-Kite-Version") == "3"
        body = urllib.parse.parse_qs(request.content.decode())
        assert body["api_key"] == ["k1"]
        assert body["request_token"] == ["req_tok_99"]
        assert body["checksum"] == [compute_checksum("k1", "req_tok_99", "s1")]
        return httpx.Response(
            200, json={"status": "success", "data": {"access_token": "acc_99", "user_id": "ZR001"}}
        )

    def fake_browser(url: str) -> bool:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        assert qs["v"] == ["3"]
        assert qs["api_key"] == ["k1"]
        rp = urllib.parse.parse_qs(qs["redirect_params"][0])
        state = rp["state"][0]

        def _hit() -> None:
            time.sleep(0.05)
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                req = (
                    f"GET /?status=success&request_token=req_tok_99&state={state} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
                )
                sock.sendall(req.encode())
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                captured_html.append(b"".join(chunks).decode(errors="ignore"))

        t = threading.Thread(target=_hit, daemon=True)
        threads.append(t)
        t.start()
        return True

    flow = ZerodhaAuthFlow(
        ZerodhaVenueConfig(),
        ctx,
        http_transport=httpx.MockTransport(exchange_handler),
        browser_opener=fake_browser,
    )
    sess = flow.begin_auto(store=True)
    for t in threads:
        t.join(timeout=2)
    assert sess.token == "acc_99"
    assert sess.user_id == "ZR001"
    assert secrets.get("zerodha_access_token") == "acc_99"
    assert "You can close this tab" in captured_html[0]


def test_login_begin_auto_wrong_state_rejected() -> None:
    port = _find_free_port()
    secrets = _FakeSecrets({"zerodha_api_key": "k1", "zerodha_api_secret": "s1"})
    params = _FakeParams(
        {"zerodha.redirect_uri": f"http://127.0.0.1:{port}/", "zerodha.login_timeout_s": 5}
    )
    ctx = PluginContext(
        mode=Mode.RESEARCH, run_id="l2", params=params, journal=_FakeJournal(), secrets=secrets
    )

    def fake_browser(_url: str) -> bool:
        def _hit() -> None:
            time.sleep(0.05)
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                sock.sendall(
                    b"GET /?status=success&request_token=rt1&state=WRONG "
                    b"HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
                )
                sock.recv(1024)

        threading.Thread(target=_hit, daemon=True).start()
        return True

    flow = ZerodhaAuthFlow(ZerodhaVenueConfig(), ctx, browser_opener=fake_browser)
    with pytest.raises(AlgoDeskError, match="state"):
        flow.begin_auto(store=False)


def test_login_begin_auto_port_busy_and_no_browser_fallback() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = int(busy.getsockname()[1])
        secrets = _FakeSecrets({"zerodha_api_key": "k1", "zerodha_api_secret": "s1"})
        params = _FakeParams({"zerodha.redirect_uri": f"http://127.0.0.1:{port}/"})
        ctx = PluginContext(
            mode=Mode.RESEARCH, run_id="l3", params=params, journal=_FakeJournal(), secrets=secrets
        )
        flow = ZerodhaAuthFlow(ZerodhaVenueConfig(), ctx, browser_opener=lambda _: True)
        with pytest.raises(AlgoDeskError, match="Cannot bind loopback server"):
            flow.begin_auto(store=False)

    free_port = _find_free_port()
    params2 = _FakeParams({"zerodha.redirect_uri": f"http://127.0.0.1:{free_port}/"})
    ctx2 = PluginContext(
        mode=Mode.RESEARCH, run_id="l4", params=params2, journal=_FakeJournal(), secrets=secrets
    )
    flow2 = ZerodhaAuthFlow(ZerodhaVenueConfig(), ctx2, browser_opener=lambda _: False)
    with pytest.raises(AlgoDeskError, match="No browser"):
        flow2.begin_auto(store=False)


def test_login_check_only_stores_nothing_and_optional_revoke() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/session/token" and request.method == "POST":
            return httpx.Response(
                200,
                json={"status": "success", "data": {"access_token": "temp_tok", "user_id": "U1"}},
            )
        if request.url.path == "/user/profile":
            return httpx.Response(
                200, json={"status": "success", "data": {"user_id": "U1", "user_name": "Test"}}
            )
        if request.url.path == "/user/margins":
            return httpx.Response(
                200, json={"status": "success", "data": {"equity": {"net": 1000}}}
            )
        if request.url.path == "/session/token" and request.method == "DELETE":
            return httpx.Response(200, json={"status": "success", "data": True})
        return httpx.Response(404)

    secrets = _FakeSecrets({"zerodha_api_key": "k1", "zerodha_api_secret": "s1"})
    ctx = PluginContext(
        mode=Mode.RESEARCH,
        run_id="l5",
        params=_FakeParams(),
        journal=_FakeJournal(),
        secrets=secrets,
    )
    flow = ZerodhaAuthFlow(ZerodhaVenueConfig(), ctx, http_transport=httpx.MockTransport(handler))
    sess = flow.complete("rt_check", store=False)
    rep1 = flow.check_only_verify(sess, revoke=False)
    assert rep1.revoked is False
    assert "zerodha_access_token" not in secrets.names()
    assert ("DELETE", "/session/token") not in calls

    rep2 = flow.check_only_verify(sess, revoke=True)
    assert rep2.revoked is True
    assert ("DELETE", "/session/token") in calls


def test_token_reuse_across_restart_and_start_validation(tmp_path: Path) -> None:
    exp = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
    profile_calls: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/profile":
            profile_calls.append("GET")
            return httpx.Response(200, json={"status": "success", "data": {"user_id": "U1"}})
        return httpx.Response(200, json={"status": "success", "data": {}})

    venue, _, _ = _make_venue(
        tmp_path,
        ok_handler,
        param_overrides={"zerodha.token_storage": "day"},
        secret_overrides={"zerodha_access_token_expires": exp},
    )
    assert profile_calls == ["GET"]
    assert venue is not None

    def expired_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/profile":
            return httpx.Response(
                403,
                json={
                    "status": "error",
                    "error_type": "TokenException",
                    "message": "Invalid token",
                },
            )
        return httpx.Response(200)

    with pytest.raises(AlgoDeskError, match="algodesk login zerodha"):
        _make_venue(
            tmp_path,
            expired_handler,
            param_overrides={"zerodha.token_storage": "day"},
            secret_overrides={"zerodha_access_token_expires": exp},
        )


class _RuntimeProxy:
    def __init__(self, rt: Any, *, params: Any = None, secrets: Any = None) -> None:
        self._rt = rt
        self.params = params if params is not None else rt.params
        self.secrets = secrets

    def __getattr__(self, name: str) -> Any:
        return getattr(self._rt, name)


def test_cli_login_zerodha_day_reuse_force_and_status(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    sec = _FakeSecrets(
        {
            "zerodha_api_key": "k1",
            "zerodha_api_secret": "s1",
            "zerodha_access_token": "tok_secret_value_should_not_print",
            "zerodha_access_token_expires": (datetime.now(UTC) + timedelta(hours=5)).isoformat(),
        }
    )

    p_reg = ParamRegistry(
        tmp_project / "data" / "state" / "p_test.db", mode=Mode.RESEARCH, armed=lambda: False
    )
    for s in load_defaults(REPO_ROOT / "config" / "params"):
        p_reg.register(s)
    p_reg.set("zerodha.token_storage", "day", reason="test day reuse", by="test")

    with open_runtime(tmp_project, ensure=False) as rt_orig:
        rt = _RuntimeProxy(rt_orig, params=p_reg, secrets=sec)
        monkeypatch.setattr("algodesk.cli.login_feed._open_rt", lambda *_a, **_kw: _CtxMgr(rt))
        monkeypatch.setattr(
            "algodesk.cli.login_feed._resolve_secrets_provider", lambda *_a, **_kw: sec
        )

        runner = CliRunner()
        res_reuse = runner.invoke(app, ["login", "zerodha"])
        assert res_reuse.exit_code == 0
        assert "Already logged in until" in res_reuse.output
        assert "tok_secret_value_should_not_print" not in res_reuse.output

        res_status = runner.invoke(app, ["login", "status"])
        assert res_status.exit_code == 0
        assert "zerodha" in res_status.output
        assert "upstox" in res_status.output
        assert "tok_secret_value_should_not_print" not in res_status.output


class _CtxMgr:
    def __init__(self, obj: Any) -> None:
        self._obj = obj

    def __enter__(self) -> Any:
        return self._obj

    def __exit__(self, *args: Any) -> None:
        return None


def test_doctor_zerodha_token_and_redirect_and_paper_creds(tmp_project: Path) -> None:
    p_reg = ParamRegistry(
        tmp_project / "data" / "state" / "p_doc1.db", mode=Mode.RESEARCH, armed=lambda: False
    )
    for s in load_defaults(REPO_ROOT / "config" / "params"):
        p_reg.register(s)

    with open_runtime(tmp_project, ensure=False) as rt_orig:
        # 1. Missing token in non-live -> WARNING; in live -> CRITICAL
        rt = _RuntimeProxy(rt_orig, params=p_reg, secrets=_FakeSecrets({}))
        res_miss_paper = _check_zerodha_token(rt, run_mode="paper")
        assert not res_miss_paper.ok and res_miss_paper.severity.value == "warning"
        res_miss_live = _check_zerodha_token(rt, run_mode="live")
        assert not res_miss_live.ok and res_miss_live.severity.value == "critical"

        # 2. Token present on non-live with none storage -> CRITICAL; with day -> WARNING
        rt = _RuntimeProxy(
            rt_orig,
            params=p_reg,
            secrets=_FakeSecrets(
                {
                    "zerodha_access_token": "tok1",
                    "zerodha_access_token_expires": (
                        datetime.now(UTC) + timedelta(hours=4)
                    ).isoformat(),
                }
            ),
        )
        res_nonlive_none = _check_zerodha_token(rt, run_mode="paper")
        assert not res_nonlive_none.ok and res_nonlive_none.severity.value == "critical"

        # Paper credentials check fails when token_storage is default none
        res_paper_fail = _check_paper_credentials(rt)
        assert not res_paper_fail.ok and res_paper_fail.severity.value == "critical"

        p_reg.set("zerodha.token_storage", "day", reason="test explicit day", by="test")
        res_nonlive_day = _check_zerodha_token(rt, run_mode="paper")
        assert not res_nonlive_day.ok and res_nonlive_day.severity.value == "warning"
        assert "h left" in res_nonlive_day.message

        res_live_ok = _check_zerodha_token(rt, run_mode="live")
        assert res_live_ok.ok

        # Paper credentials check ignores zerodha_access_token when token_storage=day explicitly set
        res_paper_ok = _check_paper_credentials(rt)
        assert res_paper_ok.ok
        assert "zerodha.token_storage=day explicitly set" in res_paper_ok.message

        # 3. Redirect check: valid & free, busy port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            busy_port = int(s.getsockname()[1])
            p_reg.set(
                "zerodha.redirect_uri",
                f"http://127.0.0.1:{busy_port}/",
                reason="test busy port",
                by="test",
            )
            res_busy = _check_zerodha_redirect(rt)
            assert not res_busy.ok and res_busy.severity.value == "warning"

        free_port = _find_free_port()
        p_reg.set(
            "zerodha.redirect_uri",
            f"http://127.0.0.1:{free_port}/",
            reason="test free port",
            by="test",
        )
        res_free = _check_zerodha_redirect(rt)
        assert res_free.ok

        run_checks = {c.id for c in build_run_checks(rt, "demo_paper_fast")}
        assert "zerodha.token" in run_checks
        assert "zerodha.redirect" in run_checks
        assert "run.safety.no_order_capable_credentials" in run_checks


# ---------------------------------------------------------------------------
# CP2: Transport, error mapping, limits, daily counter, 429 backoff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error_type", "expected_cls"),
    [
        (400, "InputException", InputError),
        (400, "OrderException", OrderError),
        (400, "MarginException", MarginError),
        (400, "HoldingException", HoldingError),
        (403, "TokenException", TokenError),
        (428, "AuthorisationRequired", AuthorisationRequired),
        (429, "RateLimited", RateLimited),
        (502, "NetworkException", NetworkError),
        (503, "NetworkException", NetworkError),
        (504, "NetworkException", NetworkError),
        (500, "GeneralException", GeneralError),
    ],
)
def test_transport_maps_kite_errors(
    tmp_path: Path, status: int, error_type: str, expected_cls: type[Exception]
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, json={"status": "error", "error_type": error_type, "message": "boom"}
        )

    ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="t1",
        params=_FakeParams(),
        journal=_FakeJournal(),
        secrets=_FakeSecrets({"zerodha_api_key": "k", "zerodha_access_token": "t"}),
        state_dir=tmp_path,
    )
    tr = KiteTransport(
        base_url="https://api.kite.trade",
        api_key="k",
        access_token="t",
        translator=_make_translator(ctx),
        ctx=ctx,
        http_transport=httpx.MockTransport(handler),
        state_dir=tmp_path,
    )
    with pytest.raises(expected_cls):
        tr.request("GET", "/orders", is_order=False, is_read=True)


def test_daily_counter_persistence_rollover_and_corrupt(tmp_path: Path) -> None:
    p = tmp_path / "zerodha_orders_today.json"
    day1 = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)
    c1 = DailyOrderCounter(path=p, now_fn=lambda: day1)
    assert c1.check_and_increment(2) == (True, 1, "")
    assert c1.check_and_increment(2) == (True, 2, "")
    ok, _, reason = c1.check_and_increment(2)
    assert ok is False and "2/2" in reason

    # Restart on same day preserves count
    c1_restarted = DailyOrderCounter(path=p, now_fn=lambda: day1)
    assert c1_restarted.read_count() == (2, False)

    # Next IST day resets
    day2 = datetime(2026, 12, 8, 4, 0, tzinfo=UTC)
    c2 = DailyOrderCounter(path=p, now_fn=lambda: day2)
    assert c2.check_and_increment(2) == (True, 1, "")

    # Corrupt file reads as exhausted
    p.write_text("NOT JSON", encoding="utf-8")
    ok_bad, _, reason_bad = c2.check_and_increment(4000)
    assert ok_bad is False and "corrupt" in reason_bad.lower()


def test_rate_limit_local_rejection_sends_no_http(tmp_path: Path) -> None:
    sent = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200, json={"status": "success", "data": {"order_id": f"oid_{sent}"}})

    venue, _, _ = _make_venue(tmp_path, handler, param_overrides={"zerodha.orders_per_second": 2})
    spec = _sample_spec()
    assert asyncio.run(venue.place(spec, "1-1")).accepted is True
    assert asyncio.run(venue.place(spec, "1-2")).accepted is True
    ack3 = asyncio.run(venue.place(spec, "1-3"))
    assert ack3.accepted is False
    assert "orders_per_second" in ack3.reason
    assert sent == 2


def test_429_pauses_workers_with_backoff_and_journals(tmp_path: Path) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, json={"status": "error", "error_type": "RateLimited", "message": "Too many"}
        )

    venue, journal, _ = _make_venue(tmp_path, handler)
    ack = asyncio.run(venue.place(_sample_spec(), "1-1"))
    assert ack.accepted is False
    assert venue._transport._limiter.is_paused("zerodha", "orders") is True
    kinds = [k for k, _ in journal.events]
    assert "data.rate_limit_pause" in kinds
    assert "venue.response" in kinds

    # Subsequent place while paused is rejected locally with no HTTP call
    ack2 = asyncio.run(venue.place(_sample_spec(), "1-2"))
    assert ack2.accepted is False
    assert "paused" in ack2.reason.lower()


# ---------------------------------------------------------------------------
# CP3: Orders (place, modify, cancel, 25th mod refusal, day map persistence)
# ---------------------------------------------------------------------------


def test_orders_place_modify_cancel_and_25th_mod_refusal(tmp_path: Path) -> None:
    requests_seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests_seen.append((req.method, req.url.path))
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "9001"}})

    # Set modifications_per_order=25 (or default 20); test 25th refusal when configured to 24 or 20
    venue, journal, _ = _make_venue(
        tmp_path,
        handler,
        param_overrides={
            "zerodha.modifications_per_order": 24,
            "zerodha.orders_per_second": 100,
            "zerodha.orders_per_minute": 1000,
        },
    )
    ack = asyncio.run(venue.place(_sample_spec(), "1-1"))
    assert ack.accepted is True and ack.venue_ref == "9001"

    for i in range(24):
        m_ack = asyncio.run(venue.modify("1-1", price=Decimal(f"{1501 + i}.00")))
        assert m_ack.accepted is True

    # 25th modification is refused locally with no HTTP request
    before_count = len(requests_seen)
    m25 = asyncio.run(venue.modify("1-1", price=Decimal("1600.00")))
    assert m25.accepted is False
    assert "Modification limit reached" in m25.reason
    assert len(requests_seen) == before_count

    c_ack = asyncio.run(venue.cancel("1-1"))
    assert c_ack.accepted is True
    assert requests_seen[-1] == ("DELETE", "/orders/regular/9001")

    for k in ("venue.request", "venue.response", "venue.resolve", "venue.auth"):
        assert k in REGISTERED_EVENT_KINDS


def test_order_map_persists_across_restart(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "777"}})

    v1, _, _ = _make_venue(tmp_path, handler)
    ack = asyncio.run(v1.place(_sample_spec(), "5-1"))
    assert ack.accepted is True

    v2, _, _ = _make_venue(tmp_path, handler)
    assert v2.order_status("5-1") is not None
    assert v2.order_status("5-1").venue_ref == "777"  # type: ignore[union-attr]
    mod = asyncio.run(v2.modify("5-1", price=Decimal("1510.00")))
    assert mod.accepted is True


# ---------------------------------------------------------------------------
# CP4: Polling instead of WebSocket, adaptive interval, GET /trades dedup
# ---------------------------------------------------------------------------


def test_polling_only_when_open_orders_and_adaptive_interval(tmp_path: Path) -> None:
    poll_paths: list[str] = []
    order_state = {"status": "OPEN", "filled_quantity": 0, "pending_quantity": 10}

    def handler(req: httpx.Request) -> httpx.Response:
        poll_paths.append(req.url.path)
        if req.method == "POST":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "301"}})
        if req.url.path == "/orders":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "order_id": "301",
                            "tag": venue._tag_map.to_tag("2-1"),
                            "status": order_state["status"],
                            "filled_quantity": order_state["filled_quantity"],
                            "pending_quantity": order_state["pending_quantity"],
                            "cancelled_quantity": 0,
                            "average_price": 1500.0,
                            "order_timestamp": "2026-12-07 09:15:00",
                        }
                    ],
                },
            )
        if req.url.path == "/trades":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "trade_id": "tr_1",
                            "order_id": "301",
                            "tag": venue._tag_map.to_tag("2-1"),
                            "quantity": 4,
                            "average_price": 1500.0,
                            "fill_timestamp": "2026-12-07 09:15:05",
                            "transaction_type": "BUY",
                            "product": "CNC",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    venue, _, _ = _make_venue(tmp_path, handler)
    assert isinstance(venue._poller, OrderUpdateSource)

    # No open orders -> no polling
    assert venue.drain_events(force_poll=True) == []
    assert poll_paths == []

    # Place order -> open order exists
    asyncio.run(venue.place(_sample_spec(qty=10), "2-1"))
    poll_paths.clear()

    # First poll: status=OPEN -> ack, snaps interval to 1.0, NO /trades call
    evs1 = venue.drain_events(force_poll=True)
    assert len(evs1) == 1 and evs1[0].state == OrderState.ACKNOWLEDGED
    assert poll_paths == ["/orders"]
    assert venue._poller.current_interval == 1.0

    # Unchanged poll -> interval grows (1.0 -> 2.0 -> 4.0 -> 5.0)
    assert venue.drain_events(force_poll=True) == []
    assert venue._poller.current_interval == 2.0
    assert venue.drain_events(force_poll=True) == []
    assert venue._poller.current_interval == 4.0
    assert venue.drain_events(force_poll=True) == []
    assert venue._poller.current_interval == 5.0

    # Partial fill -> snaps back to 1.0, calls /trades once, emits partial fill
    poll_paths.clear()
    order_state["filled_quantity"] = 4
    order_state["pending_quantity"] = 6
    evs_p = venue.drain_events(force_poll=True)
    assert len(evs_p) == 1 and evs_p[0].kind == "partial"
    assert evs_p[0].gross_fill is not None and evs_p[0].gross_fill.venue_fill_id == "tr_1"
    assert poll_paths == ["/orders", "/trades"]
    assert venue._poller.current_interval == 1.0


def test_trades_applied_twice_deduplicated_and_partial_then_fill(tmp_path: Path) -> None:
    trades_payload: list[dict[str, Any]] = [
        {
            "trade_id": "tr_1",
            "order_id": "401",
            "quantity": 4,
            "average_price": 100.0,
            "fill_timestamp": "2026-12-07 09:15:05",
            "transaction_type": "BUY",
            "product": "CNC",
        }
    ]
    order_payload = {
        "order_id": "401",
        "status": "OPEN",
        "filled_quantity": 4,
        "pending_quantity": 6,
        "cancelled_quantity": 0,
        "average_price": 100.0,
        "order_timestamp": "2026-12-07 09:15:00",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "401"}})
        if req.url.path == "/orders":
            order_payload["tag"] = venue._tag_map.to_tag("3-1")
            return httpx.Response(200, json={"status": "success", "data": [order_payload]})
        if req.url.path == "/trades":
            for t in trades_payload:
                t["tag"] = venue._tag_map.to_tag("3-1")
            return httpx.Response(200, json={"status": "success", "data": trades_payload})
        return httpx.Response(404)

    venue, _, _ = _make_venue(tmp_path, handler)
    asyncio.run(venue.place(_sample_spec(qty=10), "3-1"))
    e1 = venue.drain_events(force_poll=True)
    assert len(e1) == 2 and e1[0].kind == "ack" and e1[1].gross_fill.qty == 4  # type: ignore[union-attr]

    # Second trade completes order; tr_1 is still in /trades response but deduplicated!
    order_payload["status"] = "COMPLETE"
    order_payload["filled_quantity"] = 10
    order_payload["pending_quantity"] = 0
    trades_payload.append(
        {
            "trade_id": "tr_2",
            "order_id": "401",
            "quantity": 6,
            "average_price": 102.0,
            "fill_timestamp": "2026-12-07 09:15:10",
            "transaction_type": "BUY",
            "product": "CNC",
        }
    )
    e2 = venue.drain_events(force_poll=True)
    assert len(e2) == 1
    assert e2[0].gross_fill.venue_fill_id == "tr_2"  # type: ignore[union-attr]
    assert e2[0].gross_fill.qty == 6  # type: ignore[union-attr]
    assert not venue._open_orders


# ---------------------------------------------------------------------------
# CP5: Unknown outcome resolver, 4xx rejections, 403 auth loss + risk block
# ---------------------------------------------------------------------------


def test_timeout_then_found_by_tag(tmp_path: Path) -> None:
    alerts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            raise httpx.ReadTimeout("read timeout")
        if req.url.path == "/orders":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "order_id": "555",
                            "tag": venue._tag_map.to_tag("4-1"),
                            "variety": "regular",
                            "status": "OPEN",
                            "filled_quantity": 0,
                            "pending_quantity": 1,
                            "cancelled_quantity": 0,
                            "average_price": 0,
                            "order_timestamp": "2026-12-07 09:15:00",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    venue, journal, _ = _make_venue(tmp_path, handler, on_alert=alerts.append)
    ack = asyncio.run(venue.place(_sample_spec(), "4-1"))
    assert ack.accepted is True
    assert ack.venue_ref == "555"
    assert any(k == "venue.resolve" and p["outcome"] == "found" for k, p in journal.events)
    assert alerts == []


def test_timeout_then_not_found_rejected_with_alert_no_resend(tmp_path: Path) -> None:
    alerts: list[str] = []
    post_count = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if req.method == "POST":
            post_count += 1
            raise httpx.ReadTimeout("timeout")
        if req.url.path == "/orders":
            return httpx.Response(200, json={"status": "success", "data": []})
        return httpx.Response(404)

    venue, journal, _ = _make_venue(tmp_path, handler, on_alert=alerts.append)
    ack = asyncio.run(venue.place(_sample_spec(), "4-2"))
    assert ack.accepted is False
    assert ack.reason == "not at broker"
    assert post_count == 1  # Never automatically resent!
    assert len(alerts) == 1 and "not at broker" in alerts[0]
    assert any(k == "venue.resolve" and p["outcome"] == "not_found" for k, p in journal.events)


def test_duplicate_tag_raises_value_error(tmp_path: Path) -> None:
    venue, _, _ = _make_venue(
        tmp_path, lambda _r: httpx.Response(200, json={"status": "success", "data": {}})
    )
    venue._tag_map.register("ref-a", "A00000000011")
    with pytest.raises(ValueError, match="Duplicate tag"):
        venue._tag_map.register("ref-b", "A00000000011")


def test_403_mid_session_locks_venue_journals_alerts_and_blocks_entries(tmp_path: Path) -> None:
    alerts: list[str] = []
    rs = RiskState(state_file=tmp_path / "risk_state.json")

    def on_auth_lost(reason: str, _exc: Any = None) -> None:
        from algodesk.risk.state import ResetRule, Scope, TripAction, TripPolicy

        rs.add_block(
            policy=TripPolicy(
                action=TripAction.BLOCK_ENTRIES, scope=Scope.GLOBAL, reset=ResetRule.MANUAL
            ),
            rule="venue.auth_lost",
            reason=reason,
        )

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"status": "error", "error_type": "TokenException", "message": "Session expired"},
        )

    venue, journal, _ = _make_venue(
        tmp_path, handler, on_auth_lost=on_auth_lost, on_alert=alerts.append
    )
    ack1 = asyncio.run(venue.place(_sample_spec(), "6-1"))
    assert ack1.accepted is False
    assert "TokenError" in ack1.reason

    # Subsequent orders refused locally with no HTTP call
    ack2 = asyncio.run(venue.place(_sample_spec(), "6-2"))
    assert ack2.accepted is False and "auth lost" in ack2.reason.lower()

    auth_events = [p for k, p in journal.events if k == "venue.auth"]
    assert len(auth_events) == 1
    assert len(alerts) == 1 and "algodesk login zerodha" in alerts[0]
    blocks = rs.active_blocks()
    assert len(blocks) == 1 and blocks[0].rule == "venue.auth_lost"


# ---------------------------------------------------------------------------
# CP6: Registry gating, scrubber proof, and end-to-end OrderManager integration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [Mode.RESEARCH, Mode.BACKTEST, Mode.PAPER])
def test_registry_refuses_zerodha_venue_outside_live_before_import(
    tmp_path: Path, mode: Mode
) -> None:
    reg = PluginRegistry(REPO_ROOT, REPO_ROOT / "plugins", state_dir=tmp_path)
    ctx = PluginContext(
        mode=mode,
        run_id="g1",
        params=_FakeParams(),
        journal=_FakeJournal(),
        secrets=_FakeSecrets({}),
    )
    with pytest.raises(SafetyViolation, match="order-capable"):
        reg.create(PluginKind.VENUE, "zerodha", config={}, ctx=ctx)


def test_registry_loads_zerodha_venue_in_live_with_conformance_and_translator(
    tmp_path: Path,
) -> None:
    reg = PluginRegistry(REPO_ROOT, REPO_ROOT / "plugins", state_dir=tmp_path)
    reg.record_conformance(PluginKind.TRANSLATOR, "zerodha", "base+plugin-tests")
    reg.record_conformance(PluginKind.VENUE, "zerodha", "base+plugin-tests")

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {}})

    ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="g2",
        params=_FakeParams(),
        journal=_FakeJournal(),
        secrets=_FakeSecrets({"zerodha_api_key": "k", "zerodha_access_token": "t"}),
        http_transport=httpx.MockTransport(handler),
    )
    venue = reg.create(PluginKind.VENUE, "zerodha", config={}, ctx=ctx)
    assert type(venue).__name__ == "ZerodhaVenuePlugin"
    assert venue.ctx is not None and venue.ctx.translator is not None


def test_secrets_absent_from_logs_and_journal(tmp_path: Path) -> None:
    scrubber = Scrubber()
    api_key = "key_sensitive_111"  # fake-secret
    api_secret = "secret_sensitive_222"  # fake-secret
    req_tok = "req_sensitive_333"  # fake-secret
    acc_tok = "acc_sensitive_444"  # fake-secret

    scrubber.register(api_secret)
    scrubber.register(req_tok)
    scrubber.register(acc_tok)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "888"}})

    venue, journal, _ = _make_venue(
        tmp_path,
        handler,
        secret_overrides={
            "zerodha_api_key": api_key,
            "zerodha_api_secret": api_secret,
            "zerodha_access_token": acc_tok,
        },
        scrubber=scrubber,
    )
    asyncio.run(venue.place(_sample_spec(), "7-1"))
    dumped = json.dumps(journal.events)
    assert api_secret not in dumped
    assert req_tok not in dumped
    assert acc_tok not in dumped
    assert api_key not in dumped
    scrubbed = scrubber.scrub(
        f"api_secret={api_secret} request_token={req_tok} access_token={acc_tok}"
    )
    assert api_secret not in scrubbed and req_tok not in scrubbed and acc_tok not in scrubbed


def test_integration_order_manager_places_polls_and_fills_end_to_end(tmp_path: Path) -> None:
    """End-to-end OrderManager + ZerodhaVenuePlugin + FeeEngine + Journal with fake server."""
    tag_holder: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/orders/regular":
            body = urllib.parse.parse_qs(req.content.decode())
            tag_holder["tag"] = body["tag"][0]
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "999"}})
        if req.url.path == "/orders":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "order_id": "999",
                            "tag": tag_holder["tag"],
                            "status": "COMPLETE",
                            "filled_quantity": 10,
                            "pending_quantity": 0,
                            "cancelled_quantity": 0,
                            "average_price": 1500.0,
                            "order_timestamp": "2026-12-07 09:15:00",
                        }
                    ],
                },
            )
        if req.url.path == "/trades":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "trade_id": "tr_999",
                            "order_id": "999",
                            "tag": tag_holder["tag"],
                            "quantity": 10,
                            "average_price": 1500.0,
                            "fill_timestamp": "2026-12-07 09:15:02",
                            "transaction_type": "BUY",
                            "product": "CNC",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    venue, _, _ = _make_venue(tmp_path, handler)
    j_path = tmp_path / "journal.db"
    journal = Journal(
        j_path,
        settings=JournalSettings(
            flush_interval_ms=10,
            max_buffer_events=100,
            backpressure_timeout_ms=1000,
        ),
    )
    journal.start_run("live", "live_e2e_1", "cfg_h", "reg_h")
    clock = SystemClock()
    f_reg = PluginRegistry(REPO_ROOT, REPO_ROOT / "plugins", state_dir=tmp_path / "f_state")
    f_ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="live_e2e_1",
        params=_FakeParams(),
        journal=journal,
        secrets=_FakeSecrets({}),
    )
    f_reg.record_conformance(PluginKind.FEES, "zerodha_nse", "base+plugin-tests")
    sched = f_reg.create(PluginKind.FEES, "zerodha_nse", config={}, ctx=f_ctx).schedule()
    oms = OrderManager(
        bus=None,
        journal=journal,
        clock=clock,
        venue=venue,
        fee_engine=FeeEngine(),
        schedule=sched,
        params=_FakeParams(),
        run_id="live_e2e_1",
    )

    from algodesk.api.trading import PlaceOrder, RiskDecision

    intent = PlaceOrder(
        spec=_sample_spec(qty=10),
        intent_id="int_e2e_1",
    )
    order = asyncio.run(oms.submit(intent, RiskDecision(allow=True, rule="ok")))
    assert order.venue_ref == "999"

    for ev in venue.drain_events(force_poll=True):
        oms.apply_venue_event(ev)

    assert order.state == OrderState.FILLED
    assert order.filled_qty == 10
    assert order.avg_price == Decimal("1500.00")
    journal.end_run("ok")
    journal.close()


# ---------------------------------------------------------------------------
# Additional M6-2 edge cases & CLI/limit/error coverage (>= 90 tests total)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error_type", "message"),
    [
        (400, "InputException", "Invalid price tick"),
        (400, "OrderException", "Order rejected by RMS"),
        (400, "MarginException", "Insufficient funds"),
        (400, "HoldingException", "Insufficient holdings"),
        (428, "AuthorisationRequired", "CDSL TPIN required"),
        (500, "GeneralException", "Internal error"),
    ],
)
def test_place_4xx_and_general_errors_return_rejected_ack(
    tmp_path: Path, status: int, error_type: str, message: str
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, json={"status": "error", "error_type": error_type, "message": message}
        )

    venue, _, _ = _make_venue(tmp_path, handler)
    ack = asyncio.run(venue.place(_sample_spec(), "8-1"))
    assert ack.accepted is False
    assert message in ack.reason


@pytest.mark.parametrize("status", [502, 503, 504])
def test_place_502_503_504_triggers_unknown_resolver(tmp_path: Path, status: int) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(
                status,
                json={"status": "error", "error_type": "NetworkException", "message": "gateway"},
            )
        if req.url.path == "/orders":
            return httpx.Response(200, json={"status": "success", "data": []})
        return httpx.Response(404)

    venue, journal, _ = _make_venue(tmp_path, handler)
    ack = asyncio.run(venue.place(_sample_spec(), "8-2"))
    assert ack.accepted is False
    assert ack.reason == "not at broker"
    assert any(k == "venue.resolve" for k, _ in journal.events)


def test_orders_per_minute_and_other_per_second_local_limits(tmp_path: Path) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "1"}})

    venue, _, _ = _make_venue(
        tmp_path,
        handler,
        param_overrides={
            "zerodha.orders_per_second": 100,
            "zerodha.orders_per_minute": 2,
            "zerodha.other_per_second": 1,
        },
    )
    assert asyncio.run(venue.place(_sample_spec(), "9-1")).accepted is True
    assert asyncio.run(venue.place(_sample_spec(), "9-2")).accepted is True
    ack3 = asyncio.run(venue.place(_sample_spec(), "9-3"))
    assert ack3.accepted is False and "orders_per_minute" in ack3.reason

    # other_per_second = 1
    def ok_margins(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"status": "success", "data": {"equity": {"available": {"cash": 100}}}}
        )

    venue2, _, _ = _make_venue(
        tmp_path / "v2", ok_margins, param_overrides={"zerodha.other_per_second": 1}
    )
    assert venue2.funds().available == Decimal("100")
    with pytest.raises(LocalLimitExceeded, match="other_per_second"):
        venue2.funds()


def test_orders_per_day_local_limit_rejects_without_http(tmp_path: Path) -> None:
    sent = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200, json={"status": "success", "data": {"order_id": f"d_{sent}"}})

    venue, _, _ = _make_venue(tmp_path, handler, param_overrides={"zerodha.orders_per_day": 1})
    assert asyncio.run(venue.place(_sample_spec(), "10-1")).accepted is True
    ack2 = asyncio.run(venue.place(_sample_spec(), "10-2"))
    assert ack2.accepted is False and "Daily order limit" in ack2.reason
    assert sent == 1


def test_modify_and_cancel_403_trigger_auth_lost(tmp_path: Path) -> None:
    mode = {"fail": False}
    alerts: list[str] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        if mode["fail"]:
            return httpx.Response(
                403, json={"status": "error", "error_type": "TokenException", "message": "403"}
            )
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "601"}})

    venue, journal, _ = _make_venue(tmp_path, handler, on_alert=alerts.append)
    assert asyncio.run(venue.place(_sample_spec(), "11-1")).accepted is True
    mode["fail"] = True
    m_ack = asyncio.run(venue.modify("11-1", price=Decimal("1520.00")))
    assert m_ack.accepted is False and "TokenError" in m_ack.reason
    assert len(alerts) == 1
    assert any(k == "venue.auth" for k, _ in journal.events)

    c_ack = asyncio.run(venue.cancel("11-1"))
    assert c_ack.accepted is False and "auth lost" in c_ack.reason.lower()


def test_modify_and_cancel_unknown_order_rejected(tmp_path: Path) -> None:
    venue, _, _ = _make_venue(
        tmp_path, lambda _r: httpx.Response(200, json={"status": "success", "data": {}})
    )
    assert asyncio.run(venue.modify("missing", price=Decimal("100"))).accepted is False
    assert asyncio.run(venue.cancel("missing")).accepted is False


def test_cli_login_zerodha_none_mode_requires_check_only(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    sec = _FakeSecrets({"zerodha_api_key": "k1", "zerodha_api_secret": "s1"})
    p_reg = ParamRegistry(
        tmp_project / "data" / "state" / "p_none.db", mode=Mode.RESEARCH, armed=lambda: False
    )
    for s in load_defaults(REPO_ROOT / "config" / "params"):
        p_reg.register(s)

    with open_runtime(tmp_project, ensure=False) as rt_orig:
        rt = _RuntimeProxy(rt_orig, params=p_reg, secrets=sec)
        monkeypatch.setattr("algodesk.cli.login_feed._open_rt", lambda *_a, **_kw: _CtxMgr(rt))
        monkeypatch.setattr(
            "algodesk.cli.login_feed._resolve_secrets_provider", lambda *_a, **_kw: sec
        )

        runner = CliRunner()
        res = runner.invoke(app, ["login", "zerodha"])
        assert res.exit_code != 0
        assert "check-only" in res.output.lower()


def test_doctor_zerodha_token_expired_and_invalid_redirect(tmp_project: Path) -> None:
    p_reg = ParamRegistry(
        tmp_project / "data" / "state" / "p_doc2.db", mode=Mode.RESEARCH, armed=lambda: False
    )
    for s in load_defaults(REPO_ROOT / "config" / "params"):
        p_reg.register(s)

    with open_runtime(tmp_project, ensure=False) as rt_orig:
        rt = _RuntimeProxy(
            rt_orig,
            params=p_reg,
            secrets=_FakeSecrets(
                {
                    "zerodha_access_token": "tok1",
                    "zerodha_access_token_expires": (
                        datetime.now(UTC) - timedelta(hours=1)
                    ).isoformat(),
                }
            ),
        )
        res_exp = _check_zerodha_token(rt, run_mode="live")
        assert not res_exp.ok and res_exp.severity.value == "critical"

        p_reg.set("zerodha.redirect_uri", "http://127.0.0.1:80/", reason="test port 80", by="test")
        res_bad_redir = _check_zerodha_redirect(rt)
        assert not res_bad_redir.ok and res_bad_redir.severity.value == "critical"


@pytest.mark.parametrize(
    "bad_param",
    [
        ("zerodha.orders_per_second", 0),
        ("zerodha.orders_per_second", 11),
        ("zerodha.orders_per_minute", 401),
        ("zerodha.orders_per_day", 5001),
        ("zerodha.other_per_second", 11),
        ("zerodha.modifications_per_order", 26),
        ("zerodha.token_storage", "forever"),
        ("zerodha.login_timeout_s", 5),
        ("venue.poll_interval_s", 0.01),
        ("venue.resolve_attempts", 0),
    ],
)
def test_zerodha_registry_params_bounds_enforced(
    tmp_path: Path, bad_param: tuple[str, Any]
) -> None:
    p_reg = ParamRegistry(tmp_path / "params.db", mode=Mode.RESEARCH, armed=lambda: False)
    for s in load_defaults(REPO_ROOT / "config" / "params"):
        p_reg.register(s)
    name, val = bad_param
    with pytest.raises(AlgoDeskError):
        p_reg.set(name, val, reason="test bounds", by="test")


def test_poller_async_events_yields_and_stops_when_no_open_orders(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(200, json={"status": "success", "data": {"order_id": "701"}})
        if req.url.path == "/orders":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "order_id": "701",
                            "tag": venue._tag_map.to_tag("12-1"),
                            "status": "CANCELLED",
                            "filled_quantity": 0,
                            "pending_quantity": 0,
                            "cancelled_quantity": 1,
                            "average_price": 0,
                            "order_timestamp": "2026-12-07 09:15:00",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    venue, _, _ = _make_venue(
        tmp_path,
        handler,
        param_overrides={"venue.poll_interval_s": 0.01, "venue.poll_max_interval_s": 0.05},
    )
    asyncio.run(venue.place(_sample_spec(), "12-1"))

    async def _collect() -> list[Any]:
        out = []
        async for ev in venue.events():
            out.append(ev)
        return out

    evs = asyncio.run(_collect())
    assert len(evs) == 1
    assert evs[0].state == OrderState.CANCELLED
    assert not venue._open_orders


def test_zerodha_venue_requires_translator(tmp_path: Path) -> None:
    from algodesk.api.errors import PluginError

    ctx = PluginContext(
        mode=Mode.LIVE,
        run_id="nt1",
        params=_FakeParams(),
        journal=_FakeJournal(),
        secrets=_FakeSecrets({"zerodha_api_key": "k", "zerodha_access_token": "t"}),
        state_dir=tmp_path,
    )
    with pytest.raises(PluginError, match="OrderTranslator"):
        ZerodhaVenuePlugin(_make_venue_manifest(), {}, ctx)


def test_order_status_eod_on_quote_and_positions(tmp_path: Path) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"order_id": "801"}})

    venue, _, _ = _make_venue(tmp_path, handler)
    assert venue.order_status("missing") is None
    asyncio.run(venue.place(_sample_spec(), "13-1"))
    st = venue.order_status("13-1")
    assert st is not None and st.state == OrderState.ACKNOWLEDGED and st.venue_ref == "801"
    venue.on_quote(None)  # type: ignore[arg-type]
    assert venue.positions() == ()
    venue.end_of_day()
    assert not venue._open_orders


def test_cli_login_zerodha_manual_and_check_only(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALGODISK_TEST", "1")
    sec = _FakeSecrets({"zerodha_api_key": "k1", "zerodha_api_secret": "s1"})
    p_reg = ParamRegistry(
        tmp_project / "data" / "state" / "p_man.db", mode=Mode.RESEARCH, armed=lambda: False
    )
    for s in load_defaults(REPO_ROOT / "config" / "params"):
        p_reg.register(s)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/session/token" and req.method == "POST":
            return httpx.Response(
                200, json={"status": "success", "data": {"access_token": "tmp_t", "user_id": "U9"}}
            )
        if req.url.path == "/user/profile":
            return httpx.Response(
                200, json={"status": "success", "data": {"user_id": "U9", "user_name": "N"}}
            )
        if req.url.path == "/user/margins":
            return httpx.Response(200, json={"status": "success", "data": {"equity": {"net": 500}}})
        return httpx.Response(404)

    orig_load = __import__(
        "algodesk.cli.login_feed", fromlist=["_load_zerodha_auth_flow"]
    )._load_zerodha_auth_flow

    def patched_load(rt_arg: Any, p_ctx: Any) -> Any:
        af, parse_fn = orig_load(rt_arg, p_ctx)
        af._transport = httpx.MockTransport(handler)
        return af, parse_fn

    with open_runtime(tmp_project, ensure=False) as rt_orig:
        rt = _RuntimeProxy(rt_orig, params=p_reg, secrets=sec)
        monkeypatch.setattr("algodesk.cli.login_feed._open_rt", lambda *_a, **_kw: _CtxMgr(rt))
        monkeypatch.setattr(
            "algodesk.cli.login_feed._resolve_secrets_provider", lambda *_a, **_kw: sec
        )
        monkeypatch.setattr("algodesk.cli.login_feed._load_zerodha_auth_flow", patched_load)

        runner = CliRunner()
        res = runner.invoke(
            app, ["login", "zerodha", "--manual", "--check-only"], input="bare_rt_123\n"
        )
        assert res.exit_code == 0
        assert "Zerodha check-only OK" in res.output
        assert "zerodha_access_token" not in sec.names()


def test_rate_limiter_keyed_zerodha_orders_and_other(tmp_path: Path) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"order_id": "1", "equity": {"available": {"cash": 10}}},
            },
        )

    venue, _, _ = _make_venue(tmp_path, handler)
    asyncio.run(venue.place(_sample_spec(), "14-1"))
    venue.funds()
    limiter = venue._transport._limiter
    assert ("zerodha", "orders") in limiter._states
    assert ("zerodha", "other") in limiter._states


def test_403_auth_lost_emits_only_one_journal_and_alert(tmp_path: Path) -> None:
    alerts: list[str] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403, json={"status": "error", "error_type": "TokenException", "message": "403"}
        )

    venue, journal, _ = _make_venue(tmp_path, handler, on_alert=alerts.append)
    venue._handle_auth_lost(RuntimeError("first"))
    venue._handle_auth_lost(RuntimeError("second"))
    assert len([k for k, _ in journal.events if k == "venue.auth"]) == 1
    assert len(alerts) == 1


@pytest.mark.parametrize("bad_qty", [0, -5])
def test_place_invalid_qty_raises_translation_error(tmp_path: Path, bad_qty: int) -> None:
    from algodesk.api.translator import TranslationError

    venue, _, _ = _make_venue(tmp_path, lambda _r: httpx.Response(200))
    with pytest.raises((TranslationError, ValueError)):
        spec = OrderSpec(
            instrument=InstrumentId("NSE:EQ:INFY"),
            side=Side.BUY,
            qty=bad_qty,
            type=OrderType.MARKET,
            product=Product.CNC,
            validity=Validity.DAY,
        )
        asyncio.run(venue.place(spec, "15-1"))
