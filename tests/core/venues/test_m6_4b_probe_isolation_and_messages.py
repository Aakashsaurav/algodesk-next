"""Tests for M6-4b: zerodha probe fix, hard test isolation, and status/check messages."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from algodesk.cli.app import app
from algodesk.data.zerodha_map import is_equity_derived
from algodesk.journal.writer import Journal
from algodesk.ops.checks import format_killswitch_active_message
from algodesk.ops.paths import find_project_root
from algodesk.ops.runtime import open_runtime
from algodesk.params.registry import ParamRegistry
from algodesk.risk.killswitch import KillSwitch
from algodesk.risk.state import RiskState
from tests.conftest import RealRepoAccessError


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeSecrets:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._data = dict(initial or {})

    def get(self, name: str) -> str | None:
        return self._data.get(name)

    def set(self, name: str, value: str) -> None:
        self._data[name] = value

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


def _setup_probe_env(
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    routes: dict[str, tuple[int, Any]] | None = None,
    token_storage: str = "none",
    secrets_data: dict[str, str] | None = None,
    browser_opens: bool = True,
) -> tuple[int, _FakeSecrets, list[threading.Thread]]:
    port = _find_free_port()
    with open_runtime(tmp_project, ensure=True) as rt:
        rt.params.set(
            "zerodha.redirect_uri",
            f"http://127.0.0.1:{port}/",
            scope="global",
            reason="test probe setup",
            by="test",
        )
        rt.params.set(
            "zerodha.token_storage",
            token_storage,
            scope="global",
            reason="test probe setup",
            by="test",
        )
        rt.params.set(
            "zerodha.login_timeout_s",
            10,
            scope="global",
            reason="test probe setup",
            by="test",
        )

    secrets = _FakeSecrets(
        secrets_data or {"zerodha_api_key": "k_test_key", "zerodha_api_secret": "s_test_secret"}
    )
    monkeypatch.setattr(
        "algodesk.cli.zerodha._resolve_secrets_provider", lambda rt, run=None, **_: secrets
    )
    monkeypatch.setattr(
        "algodesk.cli.login_feed._resolve_secrets_provider", lambda rt, run=None, **_: secrets
    )

    threads: list[threading.Thread] = []

    def _fake_browser_open(url: str) -> bool:
        if not browser_opens:
            return False
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        rp = urllib.parse.parse_qs(qs["redirect_params"][0])
        state = rp["state"][0]

        def _hit() -> None:
            time.sleep(0.05)
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                sock.sendall(
                    (
                        f"GET /?status=success&request_token=req_tok_1&state={state} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
                    ).encode()
                )
                while True:
                    try:
                        chunk = sock.recv(4096)
                    except OSError:
                        break
                    if not chunk:
                        break

        t = threading.Thread(target=_hit, daemon=True)
        threads.append(t)
        t.start()
        return True

    monkeypatch.setattr("webbrowser.open", _fake_browser_open)

    default_routes: dict[str, tuple[int, Any]] = {
        "/user/profile": (200, {"status": "success", "data": {"user_id": "ZZ0001"}}),
        "/user/margins": (200, {"status": "success", "data": {}}),
        "/orders": (200, {"status": "success", "data": []}),
        "/trades": (200, {"status": "success", "data": []}),
        "/portfolio/positions": (200, {"status": "success", "data": {"net": [], "day": []}}),
        "/portfolio/holdings": (200, {"status": "success", "data": []}),
        "/instruments": (403, {"status": "error", "message": "Forbidden"}),
    }
    active_routes = routes or default_routes

    def _http_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/session/token":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"access_token": "acc_tok_1", "user_id": "ZZ0001"},
                },
            )
        status, body = active_routes[path]
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    mock_transport = httpx.MockTransport(_http_handler)
    orig_client_init = httpx.Client.__init__

    def _patched_client_init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = mock_transport
        orig_client_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", _patched_client_init)
    return port, secrets, threads


# ---------------------------------------------------------------------------
# CP1: zerodha probe & login zerodha via real Typer app + real auth/client
# ---------------------------------------------------------------------------


def test_zerodha_probe_ephemeral_login_path(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ephemeral login path runs full CLI -> ZerodhaAuthFlow -> KiteTransport -> probe."""
    _, _, threads = _setup_probe_env(tmp_project, monkeypatch)
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "zerodha", "probe"])
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 0, res.output
    assert "Zerodha probe complete:" in res.output
    assert "acc_tok_1" not in res.output
    assert "k_test_key" not in res.output
    assert len(list((tmp_project / "results").glob("probe_*.json"))) == 1


def test_zerodha_probe_stored_token_path(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored-token path (token_storage=day) skips browser and runs probe."""
    future = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
    _, _, threads = _setup_probe_env(
        tmp_project,
        monkeypatch,
        token_storage="day",
        secrets_data={
            "zerodha_api_key": "k_test_key",
            "zerodha_api_secret": "s_test_secret",
            "zerodha_access_token": "stored_acc_tok",
            "zerodha_access_token_expires": future,
        },
        browser_opens=False,
    )
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "zerodha", "probe"])
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 0, res.output
    assert "Opening browser" not in res.output
    assert "Zerodha probe complete:" in res.output


def test_zerodha_probe_empty_account(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty account reports zero counts and reconciler ok=True."""
    _, _, threads = _setup_probe_env(tmp_project, monkeypatch)
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "zerodha", "probe", "--json"])
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["counts"] == {"orders": 0, "trades": 0, "positions": 0, "holdings": 0}
    assert payload["reconciler"]["ok"] is True


def test_zerodha_probe_403_mid_probe_gives_login_instruction(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 403 mid-probe prints clear login instruction via ERROR/WHERE/FIX."""
    routes = {
        "/user/profile": (200, {"status": "success", "data": {"user_id": "ZZ0001"}}),
        "/user/margins": (200, {"status": "success", "data": {}}),
        "/orders": (
            403,
            {"status": "error", "error_type": "TokenException", "message": "Invalid token"},
        ),
    }
    _, _, threads = _setup_probe_env(tmp_project, monkeypatch, routes=routes)
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "zerodha", "probe"])
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 1, res.output
    assert "ERROR:" in res.output
    assert "WHERE:" in res.output
    assert "FIX:" in res.output
    assert "algodesk login zerodha --force" in res.output
    assert "INTERNAL ERROR" not in res.output


def test_zerodha_probe_browser_cannot_open_manual_fallback(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When browser cannot open, probe falls back to manual prompt and succeeds."""
    _, _, threads = _setup_probe_env(tmp_project, monkeypatch, browser_opens=False)
    res = CliRunner().invoke(
        app,
        ["--root", str(tmp_project), "zerodha", "probe"],
        input="req_tok_manual\n",
    )
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 0, res.output
    assert "Falling back to manual flow" in res.output
    assert "Zerodha probe complete:" in res.output


def test_zerodha_probe_malformed_payload_reported_not_crash(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed broker payload is recorded in parse_problems rather than crashing."""
    routes = {
        "/user/profile": (200, {"status": "success", "data": {}}),
        "/user/margins": (200, {"status": "success", "data": "bad_margins"}),
        "/orders": (200, {"status": "success", "data": ["not_a_dict"]}),
        "/trades": (200, {"status": "success", "data": []}),
        "/portfolio/positions": (200, {"status": "success", "data": {"net": "bad"}}),
        "/portfolio/holdings": (200, {"status": "success", "data": []}),
        "/instruments": (403, {"status": "error", "message": "Forbidden"}),
    }
    _, _, threads = _setup_probe_env(tmp_project, monkeypatch, routes=routes)
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "zerodha", "probe", "--json"])
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert len(payload["parse_problems"]) >= 3


def test_zerodha_probe_unexpected_exception_prints_three_line_error(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected exception in zerodha probe prints ERROR/WHERE/FIX, never INTERNAL ERROR."""
    _setup_probe_env(tmp_project, monkeypatch)
    monkeypatch.setattr(
        "algodesk.cli.zerodha.build_zerodha_auth_flow",
        lambda rt, ctx: (_ for _ in ()).throw(RuntimeError("boom_probe")),
    )
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "zerodha", "probe"])
    assert res.exit_code == 1, res.output
    assert "ERROR: RuntimeError: boom_probe" in res.output
    assert "WHERE: cli.zerodha_probe" in res.output
    assert "FIX:" in res.output
    assert "INTERNAL ERROR" not in res.output


def test_login_zerodha_unexpected_exception_prints_three_line_error(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected exception in login zerodha prints ERROR/WHERE/FIX, never INTERNAL ERROR."""
    _setup_probe_env(tmp_project, monkeypatch)
    monkeypatch.setattr(
        "algodesk.cli.login_feed._load_zerodha_auth_flow",
        lambda rt, ctx: (_ for _ in ()).throw(RuntimeError("boom_login")),
    )
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "login", "zerodha", "--check-only"])
    assert res.exit_code == 1, res.output
    assert "ERROR: RuntimeError: boom_login" in res.output
    assert "WHERE: cli.login_zerodha" in res.output
    assert "FIX:" in res.output
    assert "INTERNAL ERROR" not in res.output


def test_login_zerodha_check_only_shared_helper(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """login zerodha --check-only works via shared helper and stores nothing."""
    _, secrets, threads = _setup_probe_env(tmp_project, monkeypatch)
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "login", "zerodha", "--check-only"])
    for t in threads:
        t.join(timeout=2)
    assert res.exit_code == 0, res.output
    assert "Zerodha check-only OK:" in res.output
    assert secrets.get("zerodha_access_token") is None


# ---------------------------------------------------------------------------
# CP2: hard test isolation (RealRepoAccessError at point of access)
# ---------------------------------------------------------------------------


def _real_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _sha256_or_none(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_isolation_arm_real_killswitch_raises_and_preserves_hash() -> None:
    real_ks = _real_repo_root() / "data" / "state" / "killswitch.json"
    before = _sha256_or_none(real_ks)
    with pytest.raises(RealRepoAccessError, match="killswitch.json"):
        ks = KillSwitch(state_file=real_ks)
        ks.trip("prop", by="test")
    assert _sha256_or_none(real_ks) == before


def test_isolation_real_risk_state_raises_and_preserves_hash() -> None:
    real_rs = _real_repo_root() / "data" / "state" / "risk_state.json"
    before = _sha256_or_none(real_rs)
    with pytest.raises(RealRepoAccessError, match="risk_state.json"):
        RiskState(state_file=real_rs)
    assert _sha256_or_none(real_rs) == before


def test_isolation_real_results_dir_raises() -> None:
    real_res = _real_repo_root() / "results" / "m6_4b_forbidden_dir"
    with pytest.raises(RealRepoAccessError, match="results"):
        real_res.mkdir(parents=True, exist_ok=True)
    assert not real_res.exists()


def test_isolation_real_data_state_raises() -> None:
    real_params = _real_repo_root() / "data" / "state" / "params.db"
    real_journal = _real_repo_root() / "data" / "state" / "journal.db"
    with pytest.raises(RealRepoAccessError, match="params.db"):
        ParamRegistry(real_params)
    with pytest.raises(RealRepoAccessError, match="journal.db"):
        Journal(real_journal)


def test_isolation_open_runtime_real_root_raises() -> None:
    with pytest.raises(RealRepoAccessError):
        open_runtime(_real_repo_root())


def test_isolation_find_project_root_real_root_raises() -> None:
    with pytest.raises(RealRepoAccessError):
        find_project_root(_real_repo_root())


def test_isolation_default_session_root_is_not_real_root() -> None:
    root = find_project_root()
    assert root.resolve() != _real_repo_root().resolve()


def test_isolation_tmp_project_still_works(tmp_project: Path) -> None:
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip("unit_test_ok", by="manual")
    assert ks.is_active()
    with open_runtime(tmp_project, ensure=True) as rt:
        assert rt.root.resolve() == tmp_project.resolve()


# ---------------------------------------------------------------------------
# CP3: status line, run/--prepare/doctor risk.killswitch, zerodha-map --check
# ---------------------------------------------------------------------------


def test_status_line_uses_clear_and_tripped_never_armed() -> None:
    runner_src = (_real_repo_root() / "src" / "algodesk" / "engine" / "runner.py").read_text(
        encoding="utf-8"
    )
    assert 'ks_str = "TRIPPED" if ks_active else "CLEAR"' in runner_src
    assert 'else "ARMED"' not in runner_src


def test_doctor_risk_killswitch_clear(tmp_project: Path) -> None:
    res = CliRunner().invoke(
        app, ["--root", str(tmp_project), "doctor", "--only", "risk.killswitch", "--verbose"]
    )
    assert res.exit_code == 0, res.output
    assert "Kill-switch is CLEAR" in res.output


def test_doctor_risk_killswitch_active_normal_reason(tmp_project: Path) -> None:
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip("daily_loss_limit", by="risk_engine")
    res = CliRunner().invoke(
        app, ["--root", str(tmp_project), "doctor", "--only", "risk.killswitch", "--verbose"]
    )
    assert res.exit_code == 2, res.output
    assert "kill-switch is ACTIVE (daily_loss_limit, risk_engine," in res.output
    assert "no orders will be placed" in res.output
    assert "probably a test leftover" not in res.output


def test_doctor_risk_killswitch_active_test_or_prop_leftover(tmp_project: Path) -> None:
    msg = format_killswitch_active_message(
        {"reason": "prop", "by": "test", "ts": "2026-12-07T18:23:54+00:00"}
    )
    assert "kill-switch is ACTIVE (prop, test, 2026-12-07T18:23:54+00:00)" in msg
    assert "no orders will be placed" in msg
    assert "probably a test leftover" in msg


def test_run_prepare_fails_on_active_killswitch(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from algodesk.api.checks import CheckResult

    monkeypatch.setattr(
        "algodesk.ops.checks._check_env_isolated",
        lambda root: CheckResult(ok=True, message="Isolated env (test)"),
    )
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip("prop", by="test")
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "run", "demo_paper", "--prepare"])
    assert res.exit_code == 1, res.output
    assert "CRITICAL: kill-switch is ACTIVE" in res.output
    assert "probably a test leftover" in res.output


def test_run_paper_refuses_active_killswitch_without_allow_killed(tmp_project: Path) -> None:
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip("manual_halt", by="operator")
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "run", "demo_paper"])
    assert res.exit_code == 1, res.output
    assert "ERROR: kill-switch is ACTIVE" in res.output
    assert "--allow-killed" in res.output


def test_run_paper_with_allow_killed_prints_warning_and_proceeds(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip("manual_halt", by="operator")

    async def _fake_run(self: Any) -> Path:
        return tmp_project / "results" / "fake_run"

    monkeypatch.setattr("algodesk.engine.runner.SessionRunner.run", _fake_run)
    res = CliRunner().invoke(
        app, ["--root", str(tmp_project), "run", "demo_paper", "--allow-killed"]
    )
    assert res.exit_code == 0, res.output
    assert "WARNING: kill-switch is ACTIVE" in res.output
    assert "--allow-killed set" in res.output


def test_run_observe_exempt_from_active_killswitch(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ks = KillSwitch(state_file=tmp_project / "data" / "state" / "killswitch.json")
    ks.trip("manual_halt", by="operator")

    async def _fake_run(self: Any) -> Path:
        return tmp_project / "results" / "fake_observe"

    monkeypatch.setattr("algodesk.engine.runner.SessionRunner.run", _fake_run)
    res = CliRunner().invoke(app, ["--root", str(tmp_project), "run", "demo_paper", "--observe"])
    assert res.exit_code == 0, res.output


def test_zerodha_map_check_excludes_equities_and_prints_summary(tmp_project: Path) -> None:
    runs_dir = tmp_project / "config" / "runs"
    for p in runs_dir.glob("*.toml"):
        p.unlink()
    (runs_dir / "test_map.toml").write_text(
        '[run]\nname = "test_map"\nmode = "paper"\nallocated_capital = 100000\n\n'
        "[universe]\nsymbols = [\n"
        '  "NSE:EQ:POWERGRID",\n  "NSE:EQ:RELIANCE",\n  "MCX:FUT:GOLD:2026-12-04",\n]\n\n'
        '[data_source]\nplugin = "sim"\n\n'
        '[execution_venue]\nplugin = "sim"\n\n'
        '[[strategies]]\nplugin = "sma_cross"\nrisk_profile = "conservative"\nparams = {}\n',
        encoding="utf-8",
    )
    (tmp_project / "config" / "instruments").mkdir(parents=True, exist_ok=True)
    (tmp_project / "config" / "instruments" / "zerodha_map.toml").write_text("", encoding="utf-8")

    res = CliRunner().invoke(
        app, ["--root", str(tmp_project), "instruments", "zerodha-map", "--check"]
    )
    assert res.exit_code == 0, res.output
    assert "2 equities derived, 1 need mapping, 0 mapped" in res.output
    assert "MCX:FUT:GOLD:2026-12-04" in res.output
    assert "POWERGRID" not in res.output
    assert "RELIANCE" not in res.output


def test_zerodha_map_check_json_counts(tmp_project: Path) -> None:
    res = CliRunner().invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "instruments",
            "zerodha-map",
            "--check",
            "--run",
            "demo_paper",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert "derived_count" in data
    assert "need_mapping_count" in data
    assert "mapped_count" in data
    for m in data["missing"]:
        assert not is_equity_derived(m)


def test_is_equity_derived_helper() -> None:
    assert is_equity_derived("NSE:EQ:POWERGRID") is True
    assert is_equity_derived("BSE:EQ:TCS") is True
    assert is_equity_derived("NSE:EQUITY:INFY") is True
    assert is_equity_derived("MCX:FUT:GOLD:2026-12-04") is False
    assert is_equity_derived("NSE:FUT:NIFTY:2026-12-31") is False
    assert is_equity_derived("INVALID") is False
