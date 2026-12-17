"""Pytest test suite configuration and global fixtures for AlgoDesk Next."""

from __future__ import annotations

import functools
import ipaddress
import os
import shutil
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest


class RealRepoAccessError(RuntimeError):
    """Raised immediately when a test attempts to resolve or write to real repository state."""


_REAL_ROOT: Path = Path(__file__).resolve().parent.parent
_REAL_STATE_DIRS: tuple[Path, ...] = (
    _REAL_ROOT / "data",
    _REAL_ROOT / "results",
    _REAL_ROOT / "logs",
    _REAL_ROOT / ".algodesk",
)


def _assert_not_real_repo_state(path: Path | str, *, allow_root: bool = False) -> Path:
    """Raise RealRepoAccessError if path resolves to the real repo root or its state dirs."""
    resolved = Path(path).resolve()
    if not allow_root and resolved == _REAL_ROOT:
        raise RealRepoAccessError(f"Real repository root access blocked during tests: {resolved}")
    for state_dir in _REAL_STATE_DIRS:
        if resolved == state_dir or state_dir in resolved.parents:
            raise RealRepoAccessError(
                f"Real repository state access blocked during tests: {resolved}"
            )
    return resolved


_ORIGINAL_CONNECT = socket.socket.connect
_ORIGINAL_CONNECT_EX = socket.socket.connect_ex
_CURRENT_TEST_IS_LIVE = False


def _is_loopback(host: str) -> bool:
    clean_host = host.strip().lower()
    if clean_host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", ""):
        return True
    try:
        ip = ipaddress.ip_address(clean_host)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def _guarded_connect(self: socket.socket, address: Any) -> Any:
    if os.environ.get("ALGODESK_LIVE_TESTS") == "1" or _CURRENT_TEST_IS_LIVE:
        return _ORIGINAL_CONNECT(self, address)

    # Allow AF_UNIX sockets
    if getattr(self, "family", None) == getattr(socket, "AF_UNIX", -1):
        return _ORIGINAL_CONNECT(self, address)

    # Address is usually (host, port) or (host, port, flowinfo, scopeid)
    if isinstance(address, tuple) and len(address) >= 1:
        host = str(address[0])
        if _is_loopback(host):
            return _ORIGINAL_CONNECT(self, address)

    try:
        self.close()
    except Exception:
        pass
    raise RuntimeError(
        f"Network connection to {address} blocked during tests! "
        "Tests must not touch external network unless marked @pytest.mark.live "
        "or ALGODESK_LIVE_TESTS=1 is set."
    )


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    if os.environ.get("ALGODESK_LIVE_TESTS") == "1" or _CURRENT_TEST_IS_LIVE:
        return _ORIGINAL_CONNECT_EX(self, address)

    if getattr(self, "family", None) == getattr(socket, "AF_UNIX", -1):
        return _ORIGINAL_CONNECT_EX(self, address)

    if isinstance(address, tuple) and len(address) >= 1:
        host = str(address[0])
        if _is_loopback(host):
            return _ORIGINAL_CONNECT_EX(self, address)

    try:
        self.close()
    except Exception:
        pass
    raise RuntimeError(
        f"Network connection (connect_ex) to {address} blocked during tests! "
        "Tests must not touch external network unless marked @pytest.mark.live "
        "or ALGODESK_LIVE_TESTS=1 is set."
    )


_ISOLATION_GUARDS_INSTALLED = False


def _install_real_repo_guards() -> None:
    """Install point-of-access guards against real repository state before test imports."""
    global _ISOLATION_GUARDS_INSTALLED
    if _ISOLATION_GUARDS_INSTALLED:
        return
    _ISOLATION_GUARDS_INSTALLED = True

    import algodesk.cli.recon as cli_recon
    import algodesk.cli.risk as cli_risk
    import algodesk.engine.runner as engine_runner
    import algodesk.journal.writer as journal_writer
    import algodesk.ops as ops_pkg
    import algodesk.ops.paths as ops_paths
    import algodesk.ops.runtime as ops_runtime
    import algodesk.params.registry as params_registry
    import algodesk.results.campaign_state as results_campaign_state
    import algodesk.results.lifecycle as results_lifecycle
    import algodesk.risk.killswitch as risk_ks
    import algodesk.risk.state as risk_state

    orig_find_root = ops_paths.find_project_root
    orig_open_rt = ops_runtime.open_runtime
    orig_ks_init = risk_ks.KillSwitch.__init__
    orig_ks_write = risk_ks.KillSwitch._write_atomic
    orig_rs_init = risk_state.RiskState.__init__
    orig_pr_init = params_registry.ParamRegistry.__init__
    orig_j_init = journal_writer.Journal.__init__
    orig_ls_init = results_lifecycle.LifecycleStore.__init__
    orig_cs_init = results_campaign_state.CampaignStateStore.__init__
    orig_sr_init = engine_runner.SessionRunner.__init__
    orig_path_mkdir = Path.mkdir
    orig_path_write_text = Path.write_text
    orig_path_write_bytes = Path.write_bytes

    @functools.wraps(orig_find_root)
    def _guarded_find_root(start: Path | str | None = None) -> Path:
        res = orig_find_root(start)
        if res.resolve() == _REAL_ROOT:
            raise RealRepoAccessError(
                f"find_project_root() resolved to real repository: {res} (use tmp_project)"
            )
        return res

    @functools.wraps(orig_open_rt)
    def _guarded_open_rt(root: Path | str | None = None, **kwargs: Any) -> Any:
        if root is not None:
            _assert_not_real_repo_state(root)
        return orig_open_rt(root, **kwargs)

    @functools.wraps(orig_ks_init)
    def _guarded_ks_init(
        self: Any, state_file: Path | str | None = None, *a: Any, **kw: Any
    ) -> None:
        if not kw.get("in_memory", False):
            target = Path(state_file or "data/state/killswitch.json")
            _assert_not_real_repo_state(target)
        orig_ks_init(self, state_file, *a, **kw)

    @functools.wraps(orig_ks_write)
    def _guarded_ks_write(self: Any, data: dict[str, Any]) -> None:
        if not getattr(self, "in_memory", False):
            _assert_not_real_repo_state(self.state_file)
        orig_ks_write(self, data)

    @functools.wraps(orig_rs_init)
    def _guarded_rs_init(
        self: Any, state_file: Path | str | None = None, *a: Any, **kw: Any
    ) -> None:
        target = Path(state_file or "data/state/risk_state.json")
        _assert_not_real_repo_state(target)
        orig_rs_init(self, state_file, *a, **kw)

    @functools.wraps(orig_pr_init)
    def _guarded_pr_init(self: Any, db_path: Path | str, *a: Any, **kw: Any) -> None:
        if str(db_path) != ":memory:":
            _assert_not_real_repo_state(db_path)
        orig_pr_init(self, db_path, *a, **kw)

    @functools.wraps(orig_j_init)
    def _guarded_j_init(self: Any, db_path: Path | str, *a: Any, **kw: Any) -> None:
        _assert_not_real_repo_state(db_path)
        orig_j_init(self, db_path, *a, **kw)

    @functools.wraps(orig_ls_init)
    def _guarded_ls_init(self: Any, db_path: Path | str, *a: Any, **kw: Any) -> None:
        if str(db_path) != ":memory:":
            _assert_not_real_repo_state(db_path)
        orig_ls_init(self, db_path, *a, **kw)

    @functools.wraps(orig_cs_init)
    def _guarded_cs_init(
        self: Any, root: Path | str, campaign_name: str, *a: Any, **kw: Any
    ) -> None:
        _assert_not_real_repo_state(Path(root) / "data" / "campaigns" / campaign_name)
        orig_cs_init(self, root, campaign_name, *a, **kw)

    @functools.wraps(orig_sr_init)
    def _guarded_sr_init(self: Any, runtime: Any, *a: Any, **kw: Any) -> None:
        if getattr(runtime, "root", None) is not None:
            _assert_not_real_repo_state(runtime.root)
        orig_sr_init(self, runtime, *a, **kw)

    @functools.wraps(orig_path_mkdir)
    def _guarded_mkdir(self: Path, *a: Any, **kw: Any) -> None:
        _assert_not_real_repo_state(self, allow_root=True)
        orig_path_mkdir(self, *a, **kw)

    @functools.wraps(orig_path_write_text)
    def _guarded_write_text(self: Path, *a: Any, **kw: Any) -> int:
        _assert_not_real_repo_state(self, allow_root=True)
        return orig_path_write_text(self, *a, **kw)

    @functools.wraps(orig_path_write_bytes)
    def _guarded_write_bytes(self: Path, *a: Any, **kw: Any) -> int:
        _assert_not_real_repo_state(self, allow_root=True)
        return orig_path_write_bytes(self, *a, **kw)

    ops_paths.find_project_root = _guarded_find_root
    ops_pkg.find_project_root = _guarded_find_root
    ops_runtime.find_project_root = _guarded_find_root
    cli_risk.find_project_root = _guarded_find_root
    cli_recon.find_project_root = _guarded_find_root
    ops_runtime.open_runtime = _guarded_open_rt
    risk_ks.KillSwitch.__init__ = _guarded_ks_init  # type: ignore[method-assign]
    risk_ks.KillSwitch._write_atomic = _guarded_ks_write  # type: ignore[method-assign]
    risk_state.RiskState.__init__ = _guarded_rs_init  # type: ignore[method-assign]
    params_registry.ParamRegistry.__init__ = _guarded_pr_init  # type: ignore[method-assign]
    journal_writer.Journal.__init__ = _guarded_j_init  # type: ignore[method-assign]
    results_lifecycle.LifecycleStore.__init__ = _guarded_ls_init  # type: ignore[method-assign]
    results_campaign_state.CampaignStateStore.__init__ = _guarded_cs_init  # type: ignore[method-assign]
    engine_runner.SessionRunner.__init__ = _guarded_sr_init  # type: ignore[method-assign]
    Path.mkdir = _guarded_mkdir  # type: ignore[method-assign]
    Path.write_text = _guarded_write_text  # type: ignore[method-assign]
    Path.write_bytes = _guarded_write_bytes  # type: ignore[method-assign]


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    socket.socket.connect = _guarded_connect  # type: ignore[assignment]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[assignment]
    _install_real_repo_guards()


def pytest_runtest_setup(item: pytest.Item) -> None:
    global _CURRENT_TEST_IS_LIVE
    _CURRENT_TEST_IS_LIVE = (
        os.environ.get("ALGODESK_LIVE_TESTS") == "1" or item.get_closest_marker("live") is not None
    )
    import logging

    algodesk_l = logging.getLogger("algodesk")
    algodesk_l.propagate = True
    algodesk_l.setLevel(logging.NOTSET)


def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> None:
    global _CURRENT_TEST_IS_LIVE
    _CURRENT_TEST_IS_LIVE = False
    import logging

    algodesk_l = logging.getLogger("algodesk")
    algodesk_l.propagate = True
    algodesk_l.setLevel(logging.NOTSET)


GUARDED_FOLDERS: tuple[str, ...] = ("data", "results", ".algodesk")
_BEFORE_TEST_SESSION_SNAPSHOT: set[str] | None = None
_BEFORE_TEST_SESSION_HASHES: dict[str, str] | None = None


def snapshot_guarded_hashes(root: Path) -> dict[str, str]:
    """Capture SHA-256 hashes of critical database and configuration files."""
    import hashlib

    hashes: dict[str, str] = {}
    specs = [
        ("data/state", "*.db"),
        ("config/groups", "*.toml"),
        ("config/screens", "*.toml"),
    ]
    for sub, pat in specs:
        folder = root / sub
        if folder.is_dir():
            for p in sorted(folder.glob(pat)):
                name = p.name
                if (
                    name.endswith(".db-shm")
                    or name.endswith(".db-wal")
                    or name.endswith(".lock")
                    or name.startswith("journal_replay")
                    or name == ".DS_Store"
                ):
                    continue
                try:
                    rel = f"{sub}/{p.name}"
                    hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    pass
    ks_path = root / "data" / "state" / "killswitch.json"
    if ks_path.is_file():
        try:
            hashes["data/state/killswitch.json"] = hashlib.sha256(ks_path.read_bytes()).hexdigest()
        except OSError:
            pass
    rs_path = root / "data" / "state" / "risk_state.json"
    if rs_path.is_file():
        try:
            hashes["data/state/risk_state.json"] = hashlib.sha256(rs_path.read_bytes()).hexdigest()
        except OSError:
            pass
    return hashes


def verify_guarded_hashes(before: dict[str, str], after: dict[str, str]) -> None:
    """Compare before and after SHA-256 hashes and raise if files were modified."""
    modified: list[str] = []
    for path, b_sha in sorted(before.items()):
        if path not in after:
            modified.append(f"Guarded file removed: {path}")
        elif after[path] != b_sha:
            modified.append(
                f"Guarded file modified: {path} (sha256 {b_sha[:8]} -> {after[path][:8]})"
            )
    for path in sorted(after.keys()):
        if path not in before:
            modified.append(f"Guarded file added: {path}")

    if modified:
        msg = [
            "Hermetic test violation: guarded database or configuration "
            "modified during test execution!",
            *modified,
        ]
        raise RuntimeError("\n".join(msg))


def snapshot_guarded_paths(root: Path) -> set[str]:
    """Capture relative paths of all files in guarded directories."""
    files: set[str] = set()
    for folder in GUARDED_FOLDERS:
        folder_path = root / folder
        if folder_path.is_dir():
            for p in folder_path.rglob("*"):
                name = p.name
                if (
                    name == ".DS_Store"
                    or "__pycache__" in p.as_posix()
                    or name.endswith(".pyc")
                    or name.endswith(".db-shm")
                    or name.endswith(".db-wal")
                ):
                    continue
                files.add(f"{folder}/{p.relative_to(folder_path).as_posix()}")
    return files


def verify_repo_state_snapshot(before: set[str], after: set[str]) -> None:
    """Compare before and after state snapshots and raise if files leaked."""
    added = after - before
    removed = before - after
    # Active concurrent paper/live session processes write live tick parts in data/ticks
    # and write run bundles in results/; xdist workers create journal_replay_gw*.db in data/state
    added = {
        f
        for f in added
        if not (f.startswith("data/ticks/") and "/date=" in f and f.endswith(".parquet"))
        and not f.startswith("results/demo_paper_")
        and not f.startswith("data/state/journal_replay")
    }
    removed = {
        f
        for f in removed
        if not (f.startswith("data/ticks/") and "/date=" in f and f.endswith(".parquet"))
        and not f.startswith("results/demo_paper_")
        and not f.startswith("data/state/journal_replay")
    }
    if added or removed:
        msg: list[str] = [
            "Hermetic test violation: repository state changed during test execution!"
        ]
        if added:
            msg.append(f"Added files ({len(added)}): " + ", ".join(sorted(added)[:10]))
        if removed:
            msg.append(f"Removed files ({len(removed)}): " + ", ".join(sorted(removed)[:10]))
        raise RuntimeError("\n".join(msg))


@pytest.fixture
def tmp_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an isolated, temporary AlgoDesk workspace root for hermetic testing."""
    proj = tmp_path / "project"
    proj.mkdir(parents=True, exist_ok=True)
    real_root = Path(__file__).resolve().parent.parent

    # Copy pyproject.toml
    shutil.copyfile(real_root / "pyproject.toml", proj / "pyproject.toml")

    # Copy config directory
    if (real_root / "config").is_dir():
        shutil.copytree(real_root / "config", proj / "config")

    # Copy plugins directory (copying required to satisfy NFR-14 workspace root constraint)
    plugins_src = real_root / "plugins"
    if plugins_src.is_dir():
        shutil.copytree(plugins_src, proj / "plugins")

    # Symlink or copy src directory
    src_dir = real_root / "src"
    if src_dir.is_dir():
        try:
            os.symlink(src_dir, proj / "src")
        except OSError:
            shutil.copytree(src_dir, proj / "src")

    # Symlink or copy scripts directory
    scripts_dir = real_root / "scripts"
    if scripts_dir.is_dir():
        try:
            os.symlink(scripts_dir, proj / "scripts")
        except OSError:
            shutil.copytree(scripts_dir, proj / "scripts")

    # Ensure empty isolated state directories exist
    (proj / "data").mkdir(mode=0o700, parents=True, exist_ok=True)
    (proj / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    (proj / "results").mkdir(mode=0o700, parents=True, exist_ok=True)
    (proj / ".algodesk").mkdir(mode=0o700, parents=True, exist_ok=True)
    (proj / ".local").mkdir(mode=0o700, parents=True, exist_ok=True)
    (proj / "_workbench").mkdir(mode=0o700, parents=True, exist_ok=True)

    # Seed conformance records if available
    real_conf = real_root / ".algodesk" / "conformance.json"
    if real_conf.is_file():
        shutil.copyfile(real_conf, proj / ".algodesk" / "conformance.json")

    monkeypatch.chdir(proj)
    return proj


@pytest.fixture(scope="session", autouse=True)
def _isolate_session_root(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Isolate the default project root and guard real repository state paths at point of access."""
    session_root = tmp_path_factory.mktemp("algodesk_session_root")
    shutil.copyfile(_REAL_ROOT / "pyproject.toml", session_root / "pyproject.toml")
    if (_REAL_ROOT / ".importlinter").is_file():
        shutil.copyfile(_REAL_ROOT / ".importlinter", session_root / ".importlinter")
    if (_REAL_ROOT / "README.md").is_file():
        shutil.copyfile(_REAL_ROOT / "README.md", session_root / "README.md")
    if (_REAL_ROOT / "config").is_dir():
        shutil.copytree(_REAL_ROOT / "config", session_root / "config")
    if (_REAL_ROOT / "plugins").is_dir():
        shutil.copytree(_REAL_ROOT / "plugins", session_root / "plugins")
    for folder in ("src", "scripts", "docs", "tests"):
        src_folder = _REAL_ROOT / folder
        if src_folder.is_dir():
            try:
                os.symlink(src_folder, session_root / folder)
            except OSError:
                shutil.copytree(src_folder, session_root / folder)
    for state_sub in ("data/state", "logs", "results", ".algodesk", ".local", "_workbench"):
        (session_root / state_sub).mkdir(mode=0o700, parents=True, exist_ok=True)
    real_local_py = _REAL_ROOT / ".local" / "python"
    if real_local_py.is_dir():
        try:
            os.symlink(real_local_py, session_root / ".local" / "python")
        except OSError:
            pass
    real_conf = _REAL_ROOT / ".algodesk" / "conformance.json"
    if real_conf.is_file():
        shutil.copyfile(real_conf, session_root / ".algodesk" / "conformance.json")

    prev_cwd = os.getcwd()
    os.chdir(session_root)
    try:
        yield session_root
    finally:
        os.chdir(prev_cwd)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Snapshot repository state before tests begin (controller only)."""
    global _BEFORE_TEST_SESSION_SNAPSHOT, _BEFORE_TEST_SESSION_HASHES
    if hasattr(session.config, "workerinput"):
        return
    real_root = Path(__file__).resolve().parent.parent
    _BEFORE_TEST_SESSION_SNAPSHOT = snapshot_guarded_paths(real_root)
    _BEFORE_TEST_SESSION_HASHES = snapshot_guarded_hashes(real_root)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Verify repository state is unchanged after tests complete (controller only)."""
    global _BEFORE_TEST_SESSION_SNAPSHOT, _BEFORE_TEST_SESSION_HASHES
    if hasattr(session.config, "workerinput"):
        return
    if _BEFORE_TEST_SESSION_SNAPSHOT is None:
        return
    real_root = Path(__file__).resolve().parent.parent
    after_snapshot = snapshot_guarded_paths(real_root)
    after_hashes = snapshot_guarded_hashes(real_root)
    try:
        verify_repo_state_snapshot(_BEFORE_TEST_SESSION_SNAPSHOT, after_snapshot)
        if _BEFORE_TEST_SESSION_HASHES is not None:
            verify_guarded_hashes(_BEFORE_TEST_SESSION_HASHES, after_hashes)
    except RuntimeError as exc:
        pytest.exit(f"Session Guard Failed: {exc}", returncode=1)
