"""Guard tests ensuring plugin test fixtures are not hidden by .gitignore."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FIXTURE_REF_RE = re.compile(r'["\']([A-Za-z0-9_./-]+\.(?:json|toml|csv|parquet|bin|txt))["\']')


def _git_available(root: Path) -> bool:
    return shutil.which("git") is not None and (root / ".git").exists()


def _find_ignored_paths(root: Path, rel_paths: list[str]) -> list[str]:
    if not rel_paths:
        return []
    proc = subprocess.run(
        ["git", "check-ignore", "--stdin"],
        cwd=root,
        input="\n".join(rel_paths) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise AssertionError(f"git check-ignore failed ({proc.returncode}): {proc.stderr}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def test_plugin_test_fixtures_not_git_ignored() -> None:
    """No file under plugins/**/tests or referenced by plugin tests may be git-ignored."""
    if not _git_available(_REPO_ROOT):
        pytest.skip("git executable or .git directory unavailable")

    candidates: set[str] = set()
    plugins_dir = _REPO_ROOT / "plugins"
    for p in sorted(plugins_dir.rglob("*")):
        if not p.is_file() or "__pycache__" in p.parts or p.suffix == ".pyc":
            continue
        if "tests" not in p.parts:
            continue
        rel = p.relative_to(_REPO_ROOT).as_posix()
        candidates.add(rel)

        if p.suffix == ".py":
            text = p.read_text(encoding="utf-8")
            for match in _FIXTURE_REF_RE.findall(text):
                # Check relative to test dir and relative to fixtures dir
                for base in (p.parent, p.parent / "fixtures"):
                    resolved = (base / match).resolve()
                    if resolved.is_file() and resolved.is_relative_to(_REPO_ROOT):
                        candidates.add(resolved.relative_to(_REPO_ROOT).as_posix())

    ignored = _find_ignored_paths(_REPO_ROOT, sorted(candidates))
    assert not ignored, f"Plugin test files are ignored by .gitignore: {ignored}"


def test_find_ignored_paths_detects_ignored_json_outside_fixtures() -> None:
    """Failure-case check: a bare .json path outside fixtures is caught by git check-ignore."""
    if not _git_available(_REPO_ROOT):
        pytest.skip("git executable or .git directory unavailable")

    ignored = _find_ignored_paths(_REPO_ROOT, ["plugins/brokers/upstox/tests/untracked.json"])
    assert ignored == ["plugins/brokers/upstox/tests/untracked.json"]
