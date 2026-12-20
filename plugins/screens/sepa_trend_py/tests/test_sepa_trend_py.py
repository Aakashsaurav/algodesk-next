"""Conformance and smoke tests for sepa_trend_py screen plugin."""

from __future__ import annotations

import tomllib
from pathlib import Path

from algodesk.api.conformance import screen_problems
from algodesk.api.manifest import parse_manifest

from ..config_schema import SepaTrendConfig
from ..plugin import SepaTrendPyPlugin


def test_sepa_trend_py_conformance() -> None:
    p_toml = Path(__file__).parent.parent / "plugin.toml"
    with open(p_toml, "rb") as f:
        data = tomllib.load(f)
    manifest = parse_manifest(data, str(p_toml))
    assert manifest.verified_on is not None
    assert manifest.sources
    assert any("secondary, Not verified" in s for s in manifest.sources)
    plugin = SepaTrendPyPlugin(manifest=manifest)
    problems = screen_problems(plugin)
    assert not problems, f"Conformance problems: {problems}"


def test_sepa_trend_py_config_bounds() -> None:
    for kwargs in (
        {"sma200_lag": 0},
        {"low_mult": 0.9},
        {"high_mult": 1.1},
        {"rank_min": 101.0},
    ):
        try:
            SepaTrendConfig(**kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for {kwargs}")
