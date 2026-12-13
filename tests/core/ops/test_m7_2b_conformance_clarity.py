"""Tests for M7-2b CP4: runner conformance error hint and runner status conformance line."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from algodesk.ops.checks import build_run_checks
from algodesk.ops.runner_heartbeat import collect_runner_status, format_runner_status
from algodesk.ops.runtime import open_runtime


def _clear_conformance(rt: Any) -> None:
    import shutil

    cdir = getattr(getattr(rt, "state", None), "conformance_dir", None)
    if cdir is not None and Path(cdir).exists():
        shutil.rmtree(cdir)
        Path(cdir).mkdir(parents=True, exist_ok=True)
    # Also clear in-memory cache if present
    store = getattr(rt.plugins, "_store", None)
    if store is not None and hasattr(store, "_records"):
        store._records.clear()


def test_conformance_check_runner_profile_names_full_runner_exec_command(tmp_project: Path) -> None:
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _clear_conformance(rt)
        checks = build_run_checks(rt, "demo_shadow")
        conf_checks = [c for c in checks if c.id == "plugins.conformance"]
        assert len(conf_checks) == 1
        res = conf_checks[0].run()
        assert res.ok is False
        assert "Plugin conformance missing or stale for:" in res.message
        assert res.fix == "bash scripts/runner_exec.sh plugins test --all --run demo_shadow"


def test_conformance_check_non_runner_profile_keeps_algodesk_plugins_test_hint(
    tmp_project: Path,
) -> None:
    with open_runtime(tmp_project, profile=None, ensure=True) as rt:
        _clear_conformance(rt)
        checks = build_run_checks(rt, "demo_paper")
        conf_checks = [c for c in checks if c.id == "plugins.conformance"]
        assert len(conf_checks) == 1
        res = conf_checks[0].run()
        assert res.ok is False
        assert res.fix is not None
        assert res.fix.startswith("algodesk plugins test ")


def test_runner_status_reports_conformance_stale_and_current(tmp_project: Path) -> None:
    # 1. Cleared conformance records -> stale (N plugins)
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        _clear_conformance(rt)
        st_stale = collect_runner_status(rt, platform="darwin")
        assert st_stale["conformance"]["current"] is False
        n_stale = st_stale["conformance"]["stale_count"]
        assert n_stale >= 1
        txt_stale = format_runner_status(st_stale)
        assert f"conformance: stale ({n_stale} plugins)" in txt_stale

    # 2. When all plugins report current -> conformance: current
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        orig_fn = rt.plugins.conformance_status
        object.__setattr__(rt.plugins, "conformance_status", lambda _k, _n: "current")
        try:
            st_cur = collect_runner_status(rt, platform="darwin")
        finally:
            object.__setattr__(rt.plugins, "conformance_status", orig_fn)
        assert st_cur["conformance"] == {"current": True, "stale_count": 0}
        txt_cur = format_runner_status(st_cur)
        assert "conformance: current" in txt_cur


def test_conformance_check_passes_when_records_current(tmp_project: Path) -> None:
    with open_runtime(tmp_project, profile="runner", ensure=True) as rt:
        checks = build_run_checks(rt, "demo_shadow")
        conf_checks = [c for c in checks if c.id == "plugins.conformance"]
        assert len(conf_checks) == 1
        res = conf_checks[0].run()
        assert res.ok is True
        assert "current conformance records" in res.message
