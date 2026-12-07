"""Plugin tests for translators/zerodha."""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from decimal import Decimal
from pathlib import Path

from algodesk.api.conformance import translator_problems
from algodesk.api.manifest import parse_manifest
from algodesk.api.market import Instrument
from algodesk.api.trading import OrderSpec, OrderType, Product, Side, Validity


def _load_plugin():
    p_dir = Path(__file__).parent.parent
    p_toml = p_dir / "plugin.toml"
    data = tomllib.loads(p_toml.read_text(encoding="utf-8"))
    manifest = parse_manifest(data, str(p_toml))

    pkg_name = "_test_zerodha_translator_pkg"
    if pkg_name not in sys.modules:
        import types

        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(p_dir)]
        sys.modules[pkg_name] = pkg

    spec = importlib.util.spec_from_file_location(f"{pkg_name}.plugin", p_dir / "plugin.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = pkg_name
    sys.modules[f"{pkg_name}.plugin"] = mod
    spec.loader.exec_module(mod)
    return mod.ZerodhaTranslator(manifest=manifest, config={}, ctx=None)


def test_zerodha_translator_conformance() -> None:
    plugin = _load_plugin()
    problems = translator_problems(plugin)
    assert not problems, f"Conformance problems: {problems}"


def test_zerodha_translator_build_market() -> None:
    plugin = _load_plugin()
    inst = Instrument(exchange="NSE", segment="EQ", symbol="SBIN", tick_size=Decimal("0.05"))
    spec = OrderSpec(
        instrument=inst.id,
        side=Side.BUY,
        qty=1,
        type=OrderType.MARKET,
        product=Product.CNC,
        validity=Validity.DAY,
    )
    req = plugin.build(spec, "run1-1", inst)
    assert req.method == "POST"
    assert req.path == "/orders/regular"
    assert req.form["order_type"] == "MARKET"
    assert req.form["market_protection"] == "-1"
