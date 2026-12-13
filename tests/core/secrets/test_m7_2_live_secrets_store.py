"""Tests for M7-2 CP2: live-only secrets store isolation, CLI, doctor, and secretscan."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from algodesk.api import ConfigError, Mode, SafetyViolation
from algodesk.cli.app import app
from algodesk.devtools.secretscan import run_secretscan
from algodesk.ops.checks import Severity, build_run_checks
from algodesk.ops.context import build_context
from algodesk.ops.runner_checks import check_runner_live_secrets
from algodesk.ops.runtime import open_runtime

runner = CliRunner()


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, dict(payload)))


def _make_file_provider(
    rt: Any,
    *,
    mode: Mode,
    main_path: Path,
    live_path: Path,
    allow_live_secrets: bool = False,
    store: str = "main",
    journal: Any = None,
) -> Any:
    ctx = build_context(
        mode,
        run_id="test_live_store",
        params=rt.params,
        journal=journal,
    )
    return rt.plugins.create(
        "secrets",
        "file",
        config={
            "path": str(main_path),
            "live_path": str(live_path),
            "allow_live_secrets": allow_live_secrets,
            "store": store,
        },
        ctx=ctx,
    )


def _populate_live_store(rt: Any, main_path: Path, live_path: Path) -> None:
    prov = _make_file_provider(
        rt,
        mode=Mode.RESEARCH,
        main_path=main_path,
        live_path=live_path,
        allow_live_secrets=True,
    )
    prov.set("zerodha_api_key", "fake_z_key_123456")  # fake-secret
    prov.set("zerodha_api_secret", "fake_z_sec_123456")  # fake-secret
    prov.set("zerodha_access_token", "fake_z_tok_123456")  # fake-secret
    prov.set("zerodha_access_token_expires", "2026-12-13T00:30:00+00:00")


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.BACKTEST, Mode.RESEARCH])
def test_non_live_modes_cannot_read_write_or_list_order_capable_secrets(
    tmp_project: Path, mode: Mode
) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _populate_live_store(rt, main_path, live_path)
        main_prov = _make_file_provider(
            rt, mode=Mode.RESEARCH, main_path=main_path, live_path=live_path
        )
        main_prov.set("telegram_bot_token", "fake_tg_tok_123")  # fake-secret

        journal = _FakeJournal()
        prov = _make_file_provider(
            rt, mode=mode, main_path=main_path, live_path=live_path, journal=journal
        )
        assert list(prov.names()) == ["telegram_bot_token"]
        assert prov.get("telegram_bot_token") == "fake_tg_tok_123"  # fake-secret

        for key in (
            "zerodha_api_key",
            "zerodha_api_secret",
            "zerodha_access_token",
            "zerodha_access_token_expires",
        ):
            with pytest.raises(SafetyViolation):
                prov.get(key)
            with pytest.raises(SafetyViolation):
                prov.set(key, "new_val")  # fake-secret
            with pytest.raises(SafetyViolation):
                prov.delete(key)

        refused = [e for e in journal.events if e[0] == "secrets.refused"]
        assert len(refused) == 12
        for _, payload in refused:
            assert "value" not in payload
            assert "fake_z_" not in str(payload)


def test_live_mode_and_ceremony_flag_can_access_live_store(tmp_project: Path) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _populate_live_store(rt, main_path, live_path)

        live_prov = _make_file_provider(
            rt, mode=Mode.LIVE, main_path=main_path, live_path=live_path
        )
        assert live_prov.get("zerodha_api_key") == "fake_z_key_123456"  # fake-secret
        assert "zerodha_access_token" in live_prov.names()

        ceremony_prov = _make_file_provider(
            rt,
            mode=Mode.PAPER,
            main_path=main_path,
            live_path=live_path,
            allow_live_secrets=True,
        )
        assert ceremony_prov.get("zerodha_api_secret") == "fake_z_sec_123456"  # fake-secret
        ceremony_prov.set("zerodha_access_token", "updated_tok")  # fake-secret
        assert live_prov.get("zerodha_access_token") == "updated_tok"  # fake-secret
        ceremony_prov.delete("zerodha_access_token")
        assert "zerodha_access_token" not in live_prov.names()


def test_no_order_capable_credentials_passes_in_paper_with_populated_live_store(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_project)
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _populate_live_store(rt, main_path, live_path)
        checks = build_run_checks(rt, "demo_paper_fast")
        noc = [c for c in checks if c.id == "run.safety.no_order_capable_credentials"][0]
        res = noc.run()
        assert res.ok is True


def test_live_store_loose_permissions_and_corrupt_toml_fail_closed(tmp_project: Path) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _populate_live_store(rt, main_path, live_path)
        os.chmod(live_path, 0o644)

        doc_res = check_runner_live_secrets(rt)
        assert doc_res.ok is False
        assert doc_res.severity == Severity.CRITICAL
        assert "0o644" in doc_res.message

        live_prov = _make_file_provider(
            rt, mode=Mode.LIVE, main_path=main_path, live_path=live_path
        )
        with pytest.raises(ConfigError, match="unsafe permissions"):
            live_prov.get("zerodha_api_key")

        os.chmod(live_path, 0o600)
        doc_ok = check_runner_live_secrets(rt)
        assert doc_ok.ok is True
        assert "present" in doc_ok.message

        live_path.write_text("not valid = [toml", encoding="utf-8")
        with pytest.raises(ConfigError, match="Corrupt"):
            live_prov.get("zerodha_api_key")


def test_cli_secrets_store_live_and_refusal_without_flag(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_project)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")

    # Setting order-capable secret without --store live must fail with exact command
    res_bad = runner.invoke(
        app,
        ["--root", str(tmp_project), "secrets", "set", "zerodha_api_key", "--stdin"],
        input="fake_key_val\n",
    )
    assert res_bad.exit_code != 0
    assert "algodesk secrets set --store live zerodha_api_key" in res_bad.output

    # Setting with --store live succeeds
    res_set = runner.invoke(
        app,
        [
            "--root",
            str(tmp_project),
            "secrets",
            "set",
            "--store",
            "live",
            "zerodha_api_key",
            "--stdin",
        ],
        input="fake_key_val\n",
    )
    assert res_set.exit_code == 0, res_set.output

    # List --store live shows names only
    res_list = runner.invoke(
        app, ["--root", str(tmp_project), "secrets", "list", "--store", "live"]
    )
    assert res_list.exit_code == 0, res_list.output
    assert "zerodha_api_key" in res_list.output
    assert "fake_key_val" not in res_list.output

    # Main list does NOT show zerodha_api_key
    res_main_list = runner.invoke(app, ["--root", str(tmp_project), "secrets", "list"])
    assert res_main_list.exit_code == 0, res_main_list.output
    assert "zerodha_api_key" not in res_main_list.output

    # Delete --store live removes it
    res_del = runner.invoke(
        app,
        ["--root", str(tmp_project), "secrets", "delete", "--store", "live", "zerodha_api_key"],
    )
    assert res_del.exit_code == 0, res_del.output


def test_secretscan_skips_live_store_only_when_safe_and_gitignored(tmp_project: Path) -> None:
    (tmp_project / ".gitignore").write_text(".algodesk/\n", encoding="utf-8")
    alg_dir = tmp_project / ".algodesk"
    alg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(alg_dir, 0o700)
    live_path = alg_dir / "secrets_live.toml"
    live_path.write_text('api_key = "a_very_long_live_secret_value_12345"\n')  # fake-secret
    os.chmod(live_path, 0o600)

    rep_safe = run_secretscan(tmp_project)
    assert rep_safe.exit_code == 0
    assert rep_safe.skipped_store_names == 1

    os.chmod(live_path, 0o644)
    rep_loose = run_secretscan(tmp_project)
    assert rep_loose.exit_code != 0
    assert any("secrets_live.toml" in f.path for f in rep_loose.findings)


@pytest.mark.parametrize(
    "secret_name",
    [
        "zerodha_api_key",
        "zerodha_api_secret",
        "zerodha_access_token",
        "zerodha_access_token_expires",
    ],
)
def test_cli_refuses_each_order_capable_name_without_store_live(
    tmp_project: Path, monkeypatch: pytest.MonkeyPatch, secret_name: str
) -> None:
    monkeypatch.chdir(tmp_project)
    monkeypatch.setenv("ALGODESK_PROFILE", "runner")
    res = runner.invoke(
        app,
        ["--root", str(tmp_project), "secrets", "set", secret_name, "--stdin"],
        input="fake_val_12345\n",
    )
    assert res.exit_code != 0
    assert f"algodesk secrets set --store live {secret_name}" in res.output


@pytest.mark.parametrize("bad_mode", [0o644, 0o640, 0o604, 0o660])
def test_doctor_live_secrets_critical_on_loose_file_modes(tmp_project: Path, bad_mode: int) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _populate_live_store(rt, main_path, live_path)
        os.chmod(live_path, bad_mode)
        res = check_runner_live_secrets(rt)
        assert res.ok is False
        assert res.severity == Severity.CRITICAL
        assert "fake_z_" not in res.message


def test_doctor_live_secrets_reports_absent_and_rejects_symlink(tmp_project: Path) -> None:
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        res_abs = check_runner_live_secrets(rt)
        assert res_abs.ok is True
        assert "absent" in res_abs.message

        target = tmp_project / "other.toml"
        target.write_text('zerodha_api_key = "fake"\n', encoding="utf-8")
        live_path.symlink_to(target)
        res_sym = check_runner_live_secrets(rt)
        assert res_sym.ok is False
        assert res_sym.severity == Severity.CRITICAL
        assert "symlink" in res_sym.message


def test_cli_secrets_invalid_store_rejected(tmp_project: Path) -> None:
    res = runner.invoke(
        app,
        ["--root", str(tmp_project), "secrets", "list", "--store", "invalid"],
    )
    assert res.exit_code != 0


def test_main_store_behaviour_unchanged_for_non_order_capable_secrets(tmp_project: Path) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        for mode in (Mode.PAPER, Mode.BACKTEST, Mode.RESEARCH, Mode.LIVE):
            prov = _make_file_provider(rt, mode=mode, main_path=main_path, live_path=live_path)
            prov.set("upstox_analytics_token", f"tok_{mode.value}")  # fake-secret
            assert prov.get("upstox_analytics_token") == f"tok_{mode.value}"
            assert "upstox_analytics_token" in prov.names()
            prov.delete("upstox_analytics_token")
            assert "upstox_analytics_token" not in prov.names()


def test_secretscan_does_not_skip_live_store_when_not_gitignored(tmp_project: Path) -> None:
    (tmp_project / ".gitignore").write_text("", encoding="utf-8")
    alg_dir = tmp_project / ".algodesk"
    alg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(alg_dir, 0o700)
    live_path = alg_dir / "secrets_live.toml"
    live_path.write_text('api_key = "a_very_long_live_secret_value_12345"\n')  # fake-secret
    os.chmod(live_path, 0o600)
    rep = run_secretscan(tmp_project)
    assert rep.exit_code != 0
    assert any("secrets_live.toml" in f.path for f in rep.findings)


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.BACKTEST, Mode.RESEARCH])
def test_store_live_refuses_names_without_allow_flag(tmp_project: Path, mode: Mode) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _populate_live_store(rt, main_path, live_path)
        prov = _make_file_provider(
            rt, mode=mode, main_path=main_path, live_path=live_path, store="live"
        )
        with pytest.raises(SafetyViolation):
            prov.names()


@pytest.mark.parametrize(
    "secret_name",
    [
        "zerodha_api_key",
        "zerodha_api_secret",
        "zerodha_access_token",
        "zerodha_access_token_expires",
    ],
)
def test_ceremony_flag_roundtrips_each_order_capable_secret(
    tmp_project: Path, secret_name: str
) -> None:
    main_path = tmp_project / ".algodesk" / "secrets.toml"
    live_path = tmp_project / ".algodesk" / "secrets_live.toml"
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        prov = _make_file_provider(
            rt,
            mode=Mode.PAPER,
            main_path=main_path,
            live_path=live_path,
            allow_live_secrets=True,
        )
        prov.set(secret_name, f"val_{secret_name}")  # fake-secret
        assert prov.get(secret_name) == f"val_{secret_name}"
        assert secret_name in prov.names()
        prov.delete(secret_name)
        assert secret_name not in prov.names()
