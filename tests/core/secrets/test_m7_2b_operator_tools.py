"""Tests for M7-2b CP3: operator_tool live-store allow-list, journaling, and login status."""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click
import pytest
import typer.main
from typer.testing import CliRunner

from algodesk.api import Mode, SafetyViolation
from algodesk.cli.app import app
from algodesk.ops.context import build_context
from algodesk.ops.runtime import open_runtime

cli_runner = CliRunner()

FAKE_KEY = "fake_op_key_112233"  # fake-secret
FAKE_SEC = "fake_op_sec_445566"  # fake-secret
FAKE_TOK = "fake_op_tok_778899"  # fake-secret


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, dict(payload)))


def _make_file_provider(
    rt: Any,
    *,
    main_path: Path,
    live_path: Path,
    mode: Mode = Mode.RESEARCH,
    journal: _FakeJournal | None = None,
    operator_tool: str | None = None,
    allow_live_secrets: bool = False,
) -> Any:
    ctx = build_context(mode, run_id="test_op", params=rt.params, journal=journal)
    return rt.plugins.create(
        "secrets",
        "file",
        config={
            "path": str(main_path),
            "live_path": str(live_path),
            "operator_tool": operator_tool,
            "allow_live_secrets": allow_live_secrets,
        },
        ctx=ctx,
    )


def test_operator_tool_allows_live_store_outside_live_and_journals_name_only(
    tmp_path: Path,
) -> None:
    main_p = tmp_path / "secrets.toml"
    live_p = tmp_path / "secrets_live.toml"
    with open_runtime(ensure=False) as rt:
        # Populate live store as --store live would
        writer = _make_file_provider(
            rt, main_path=main_p, live_path=live_p, allow_live_secrets=True
        )
        writer.set("zerodha_api_key", FAKE_KEY)
        writer.set("zerodha_api_secret", FAKE_SEC)

        journal = _FakeJournal()
        op_prov = _make_file_provider(
            rt,
            main_path=main_p,
            live_path=live_p,
            mode=Mode.RESEARCH,
            journal=journal,
            operator_tool="zerodha probe",
        )
        assert op_prov.get("zerodha_api_key") == FAKE_KEY
        assert op_prov.get("zerodha_api_secret") == FAKE_SEC

        access_events = [e for e in journal.events if e[0] == "secrets.operator_access"]
        assert len(access_events) == 2
        assert access_events[0][1] == {
            "command": "zerodha probe",
            "name": "zerodha_api_key",
            "op": "get",
        }
        assert access_events[1][1] == {
            "command": "zerodha probe",
            "name": "zerodha_api_secret",
            "op": "get",
        }
        assert FAKE_KEY not in str(journal.events)
        assert FAKE_SEC not in str(journal.events)


def test_trading_and_non_operator_paths_still_refuse_with_exact_message(tmp_path: Path) -> None:
    main_p = tmp_path / "secrets.toml"
    live_p = tmp_path / "secrets_live.toml"
    with open_runtime(ensure=False) as rt:
        writer = _make_file_provider(
            rt, main_path=main_p, live_path=live_p, allow_live_secrets=True
        )
        writer.set("zerodha_api_key", FAKE_KEY)

        journal = _FakeJournal()
        prov = _make_file_provider(
            rt,
            main_path=main_p,
            live_path=live_p,
            mode=Mode.RESEARCH,
            journal=journal,
        )
        with pytest.raises(SafetyViolation) as exc_info:
            prov.get("zerodha_api_key")
        msg = (
            "Order-capable secret 'zerodha_api_key' is restricted to live mode "
            "(blocked in research)"
        )
        assert msg in str(exc_info.value)
        refused = [e for e in journal.events if e[0] == "secrets.refused"]
        assert len(refused) == 1
        assert refused[0][1]["name"] == "zerodha_api_key"


def _iter_click_commands(cmd: click.Command, prefix: str = "") -> list[tuple[str, click.Command]]:
    out: list[tuple[str, click.Command]] = []
    sub_cmds = getattr(cmd, "commands", None)
    if isinstance(sub_cmds, dict) and sub_cmds:
        for name, sub in sub_cmds.items():
            full = f"{prefix} {name}".strip()
            out.extend(_iter_click_commands(sub, full))
    else:
        out.append((prefix, cmd))
    return out


def test_all_registered_cli_commands_only_allow_list_sets_operator_tool() -> None:
    click_root = typer.main.get_command(app)
    all_cmds = _iter_click_commands(click_root)
    assert len(all_cmds) >= 20  # sanity check we enumerated real commands

    allow_listed_cmds = {
        "runner login zerodha",
        "login zerodha",
        "login status",
        "zerodha probe",
        "instruments zerodha-map",
    }
    forbidden_prefixes = (
        "run",
        "replay",
        "backtest",
        "screen",
        "data",
        "plugins",
        "results",
        "session",
        "runner morning",
        "flatten",
    )

    found_operator_cmds: set[str] = set()
    for cmd_name, cmd_obj in all_cmds:
        cb = cmd_obj.callback
        if cb is None:
            continue
        unwrapped = inspect.unwrap(cb)
        src = inspect.getsource(unwrapped)
        tree = ast.parse(src)
        uses_op_tool = False
        uses_allow_live = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "operator_tool":
                        uses_op_tool = True
                    if kw.arg == "allow_live_secrets":
                        uses_allow_live = True
        assert not uses_allow_live, f"{cmd_name} must not pass allow_live_secrets"
        if uses_op_tool:
            found_operator_cmds.add(cmd_name)
            assert cmd_name in allow_listed_cmds, (
                f"Unexpected command {cmd_name} sets operator_tool"
            )
            assert not any(
                cmd_name == p or cmd_name.startswith(p + " ") for p in forbidden_prefixes
            ), f"Forbidden command {cmd_name} sets operator_tool"

    assert found_operator_cmds == allow_listed_cmds


def test_login_status_shows_keys_stored_and_missing_never_secret_or_full_client_id(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_dir = tmp_project / ".algodesk"
    sec_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    main_p = sec_dir / "secrets.toml"
    live_p = sec_dir / "secrets_live.toml"
    main_p.write_text("", encoding="utf-8")
    main_p.chmod(0o600)

    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    monkeypatch.chdir(tmp_project)

    # 1. Missing keys
    res_missing = cli_runner.invoke(app, ["--root", str(tmp_project), "login", "status"])
    assert res_missing.exit_code == 0, res_missing.output
    assert "keys: missing" in res_missing.output
    assert "token: not stored" in res_missing.output

    # 2. Populated live store with valid token
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        prov = _make_file_provider(rt, main_path=main_p, live_path=live_p, allow_live_secrets=True)
        prov.set("zerodha_api_key", FAKE_KEY)
        prov.set("zerodha_api_secret", FAKE_SEC)
        prov.set("zerodha_access_token", f"AB1234:{FAKE_TOK}")
        exp_iso = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
        prov.set("zerodha_access_token_expires", exp_iso)

    res_ok = cli_runner.invoke(app, ["--root", str(tmp_project), "login", "status"])
    assert res_ok.exit_code == 0, res_ok.output
    assert "keys: stored in live store" in res_ok.output
    assert "token: valid" in res_ok.output
    assert FAKE_KEY not in res_ok.output
    assert FAKE_SEC not in res_ok.output
    assert FAKE_TOK not in res_ok.output
    assert "AB1234" not in res_ok.output


@pytest.mark.parametrize(
    "tool_name",
    [
        "runner login zerodha",
        "login zerodha",
        "login status",
        "zerodha probe",
        "instruments zerodha-map --fetch",
    ],
)
def test_allow_listed_operator_tools_succeed_in_research_mode(
    tmp_path: Path, tool_name: str
) -> None:
    main_p = tmp_path / "secrets.toml"
    live_p = tmp_path / "secrets_live.toml"
    with open_runtime(ensure=False) as rt:
        writer = _make_file_provider(
            rt, main_path=main_p, live_path=live_p, allow_live_secrets=True
        )
        writer.set("zerodha_api_key", FAKE_KEY)
        journal = _FakeJournal()
        prov = _make_file_provider(
            rt,
            main_path=main_p,
            live_path=live_p,
            mode=Mode.RESEARCH,
            journal=journal,
            operator_tool=tool_name,
        )
        assert prov.get("zerodha_api_key") == FAKE_KEY
        events = [e for e in journal.events if e[0] == "secrets.operator_access"]
        assert events[-1][1]["command"] == tool_name
        assert events[-1][1]["name"] == "zerodha_api_key"


@pytest.mark.parametrize(
    "secret_name",
    [
        "zerodha_api_key",
        "zerodha_api_secret",
        "zerodha_access_token",
        "zerodha_access_token_expires",
    ],
)
def test_non_live_refusal_for_all_order_capable_secret_names(
    tmp_path: Path, secret_name: str
) -> None:
    main_p = tmp_path / "secrets.toml"
    live_p = tmp_path / "secrets_live.toml"
    with open_runtime(ensure=False) as rt:
        journal = _FakeJournal()
        prov = _make_file_provider(
            rt, main_path=main_p, live_path=live_p, mode=Mode.PAPER, journal=journal
        )
        with pytest.raises(SafetyViolation):
            prov.get(secret_name)
        assert any(
            e[0] == "secrets.refused" and e[1]["name"] == secret_name for e in journal.events
        )


def test_login_status_shows_expired_token_and_stored_keys(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_dir = tmp_project / ".algodesk"
    sec_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    main_p = sec_dir / "secrets.toml"
    live_p = sec_dir / "secrets_live.toml"
    main_p.write_text("", encoding="utf-8")
    main_p.chmod(0o600)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    monkeypatch.chdir(tmp_project)
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        prov = _make_file_provider(rt, main_path=main_p, live_path=live_p, allow_live_secrets=True)
        prov.set("zerodha_api_key", FAKE_KEY)
        prov.set("zerodha_api_secret", FAKE_SEC)
        prov.set("zerodha_access_token", FAKE_TOK)
        exp = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        prov.set("zerodha_access_token_expires", exp)
    res = cli_runner.invoke(app, ["--root", str(tmp_project), "login", "status"])
    assert res.exit_code == 0, res.output
    assert "keys: stored in live store" in res.output
    assert "token: expired" in res.output
