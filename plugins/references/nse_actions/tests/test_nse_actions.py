"""Unit and conformance tests for NSEActionsReferencePlugin without network."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx

from algodesk.api.conformance import kind_problems, reference_problems
from algodesk.api.errors import DataError
from algodesk.api.manifest import PluginManifest

from ..parser import parse_nse_item
from ..plugin import NSEActionsReferencePlugin

_FIXTURE_DIR = Path(__file__).parents[4] / "tests" / "fixtures" / "reference" / "nse"


def _make_plugin(fixture_name: str, tmp_path: Path) -> NSEActionsReferencePlugin:
    manifest = PluginManifest.model_validate(
        {
            "name": "nse_actions",
            "kind": "reference",
            "version": "0.1.0",
            "api_version": 1,
            "entry": "plugin:NSEActionsReferencePlugin",
            "verified_on": "2026-11-03",
            "sources": ["https://www.nseindia.com"],
            "capabilities": {"corporate_actions": True},
            "limits": {
                "corporate_actions": {
                    "requests_per_second": 1,
                    "requests_per_minute": 30,
                    "requests_per_30min": 600,
                }
            },
        }
    )
    fixture_path = _FIXTURE_DIR / fixture_name
    return NSEActionsReferencePlugin(
        manifest=manifest,
        _fixture_path=fixture_path,
        _data_dir=tmp_path / "data",
    )


def test_conformance_suite(tmp_path: Path) -> None:
    plugin = _make_plugin("reliance_actions.json", tmp_path)
    problems = kind_problems(plugin)
    assert not problems, f"Conformance problems: {problems}"
    ref_probs = reference_problems(plugin)
    assert not ref_probs, f"Reference problems: {ref_probs}"


def test_reliance_bonus_and_rights_and_raw_cache(tmp_path: Path) -> None:
    plugin = _make_plugin("reliance_actions.json", tmp_path)
    actions = plugin.corporate_actions("NSE:EQ:RELIANCE")
    assert len(actions) > 0

    # Check bonus 2024-10-28
    bonuses = [a for a in actions if a.type == "bonus" and a.ex_date == date(2024, 10, 28)]
    assert len(bonuses) == 1
    assert bonuses[0].ratio == 1.0
    assert bonuses[0].ratio_new == 1.0
    assert bonuses[0].ratio_old == 1.0
    assert bonuses[0].status == "unverified"

    # Check rights 2020-05-13 (ratio 1:15, premium Rs 1247 -> manual_required)
    rights = [a for a in actions if a.type == "rights" and a.ex_date == date(2020, 5, 13)]
    assert len(rights) == 1
    assert rights[0].ratio == 1.0 / 15.0
    assert rights[0].status == "manual_required"

    # Check demerger 2023-07-20
    demergers = [a for a in actions if a.ex_date == date(2023, 7, 20)]
    assert len(demergers) == 1
    assert demergers[0].type == "other"
    assert demergers[0].status == "manual_required"

    # Check raw cache file written under data/actions/raw/nse/
    raw_files = list((tmp_path / "data" / "actions" / "raw" / "nse").glob("RELIANCE_*.json"))
    assert len(raw_files) == 1
    cached_data = json.loads(raw_files[0].read_text(encoding="utf-8"))
    assert len(cached_data) > 0


def test_irctc_stock_split(tmp_path: Path) -> None:
    plugin = _make_plugin("irctc_actions.json", tmp_path)
    actions = plugin.corporate_actions("IRCTC")
    splits = [a for a in actions if a.type == "split" and a.ex_date == date(2021, 10, 28)]
    assert len(splits) == 1
    assert splits[0].ratio_old == 10.0
    assert splits[0].ratio_new == 2.0
    assert splits[0].ratio == 5.0
    assert splits[0].status == "unverified"


def test_eichermot_stock_split_ten_to_one(tmp_path: Path) -> None:
    plugin = _make_plugin("eichermot_actions.json", tmp_path)
    actions = plugin.corporate_actions("EICHERMOT")
    splits = [a for a in actions if a.type == "split" and a.ex_date == date(2020, 8, 24)]
    assert len(splits) == 1
    assert splits[0].ratio_old == 10.0
    assert splits[0].ratio_new == 1.0
    assert splits[0].ratio == 10.0


def test_tcs_dividends_and_date_filtering(tmp_path: Path) -> None:
    plugin = _make_plugin("tcs_actions.json", tmp_path)
    filtered = plugin.corporate_actions(
        "TCS",
        start=date(2024, 1, 1),
        end=date(2024, 12, 31),
    )
    assert len(filtered) > 0
    for a in filtered:
        assert date(2024, 1, 1) <= a.ex_date <= date(2024, 12, 31)


def test_parser_synthetic_cases() -> None:
    # Explicit rights price
    rec = parse_nse_item(
        {
            "symbol": "ABC",
            "exDate": "15-Jan-2025",
            "subject": "Rights 1:2 @ Rs 50 Per Share",
        }
    )
    assert len(rec) == 1
    assert rec[0].type == "rights"
    assert rec[0].ratio == 0.5
    assert rec[0].issue_price == Decimal("50")
    assert rec[0].status == "unverified"

    # Combined bonus + dividend
    rec_combo = parse_nse_item(
        {
            "symbol": "XYZ",
            "exDate": "20-May-2025",
            "subject": "Bonus 1:1 / Dividend - Rs 5 Per Share",
        }
    )
    assert len(rec_combo) == 2
    b = next(a for a in rec_combo if a.type == "bonus")
    d = next(a for a in rec_combo if a.type == "dividend")
    assert b.ratio == 1.0
    assert d.amount == Decimal("5")

    # Merger text
    rec_merger = parse_nse_item(
        {
            "symbol": "MNO",
            "exDate": "10-Jun-2025",
            "subject": "Scheme of Amalgamation and Merger",
        }
    )
    assert len(rec_merger) == 1
    assert rec_merger[0].type == "other"
    assert rec_merger[0].status == "manual_required"


def _make_transport_plugin(tmp_path: Path, handler: object) -> NSEActionsReferencePlugin:
    manifest = PluginManifest.model_validate(
        {
            "name": "nse_actions",
            "kind": "reference",
            "version": "0.1.0",
            "api_version": 1,
            "entry": "plugin:NSEActionsReferencePlugin",
            "verified_on": "2026-11-03",
            "sources": ["https://www.nseindia.com"],
            "capabilities": {"corporate_actions": True},
            "limits": {
                "corporate_actions": {
                    "requests_per_second": 1,
                    "requests_per_minute": 30,
                    "requests_per_30min": 600,
                }
            },
        }
    )
    return NSEActionsReferencePlugin(
        manifest=manifest,
        _transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        _data_dir=tmp_path / "data",
    )


def test_redirect_301_to_json_ok(tmp_path: Path) -> None:
    seen: list[str] = []
    payload = [
        {"symbol": "RELIANCE", "exDate": "28-Oct-2024", "subject": "Bonus 1:1"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/api/corporates-corporateActions":
            return httpx.Response(
                301,
                headers={
                    "Location": "https://www.nseindia.com/api/v2/corporates-corporateActions?symbol=RELIANCE"
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json; charset=utf-8"},
            json=payload,
        )

    plugin = _make_transport_plugin(tmp_path, handler)
    actions = plugin.corporate_actions("NSE:EQ:RELIANCE")
    assert len(seen) == 2
    assert len(actions) == 1
    assert actions[0].type == "bonus"


def test_redirect_301_same_site_subdomain_to_json_ok(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "www.nseindia.com":
            return httpx.Response(
                301,
                headers={"Location": "https://nseindia.com/api/corporates-corporateActions"},
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=[],
        )

    plugin = _make_transport_plugin(tmp_path, handler)
    assert list(plugin.corporate_actions("RELIANCE")) == []
    assert len(seen) == 2


def _assert_data_error(plugin: NSEActionsReferencePlugin, symbol: str) -> DataError:
    try:
        plugin.corporate_actions(symbol)
    except DataError as exc:
        return exc
    raise AssertionError(f"Expected DataError for {symbol}")


def test_redirect_301_to_html_error_names_target(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/corporates-corporateActions":
            return httpx.Response(
                301,
                headers={
                    "Location": (
                        "https://www.nseindia.com/maintenance/page?token=SECRET123&cookie=abc"
                    )
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html>blocked</html>",
        )

    plugin = _make_transport_plugin(tmp_path, handler)
    msg = _assert_data_error(plugin, "RELIANCE").what
    assert "301" in msg
    assert "www.nseindia.com/maintenance/page" in msg
    assert "non-JSON" in msg
    assert "SECRET123" not in msg
    assert "token=" not in msg
    assert "cookie=" not in msg


def test_redirect_loop_error_names_target(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        hop = len(seen)
        return httpx.Response(
            301,
            headers={
                "Location": f"https://www.nseindia.com/api/hop-{hop}?tok=LOOPSECRET",
            },
        )

    plugin = _make_transport_plugin(tmp_path, handler)
    msg = _assert_data_error(plugin, "RELIANCE").what
    assert "301" in msg
    assert "redirect loop" in msg
    assert "www.nseindia.com/api/hop-" in msg
    assert "LOOPSECRET" not in msg
    assert "tok=" not in msg
    assert len(seen) == 4  # initial + 3 redirects max


def test_redirect_to_other_host_refused(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            301,
            headers={"Location": "https://evil.example/api?session=XYZ"},
        )

    plugin = _make_transport_plugin(tmp_path, handler)
    msg = _assert_data_error(plugin, "RELIANCE").what
    assert "301" in msg
    assert "evil.example/api" in msg
    assert "disallowed target" in msg
    assert "XYZ" not in msg
    assert "session=" not in msg
    assert len(seen) == 1


def test_redirect_to_http_downgrade_refused(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            301,
            headers={"Location": "http://www.nseindia.com/api/corporates-corporateActions?k=v"},
        )

    plugin = _make_transport_plugin(tmp_path, handler)
    msg = _assert_data_error(plugin, "RELIANCE").what
    assert "301" in msg
    assert "www.nseindia.com/api/corporates-corporateActions" in msg
    assert "same-site https" in msg
    assert "k=v" not in msg
    assert len(seen) == 1


def test_redirect_without_location_error(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(301)

    plugin = _make_transport_plugin(tmp_path, handler)
    msg = _assert_data_error(plugin, "RELIANCE").what
    assert "301" in msg
    assert "no redirect target" in msg


def test_redirect_to_non_200_names_target(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/corporates-corporateActions":
            return httpx.Response(
                302,
                headers={"Location": "https://www.nseindia.com/blocked?tok=999"},
            )
        return httpx.Response(403, text="Forbidden")

    plugin = _make_transport_plugin(tmp_path, handler)
    msg = _assert_data_error(plugin, "RELIANCE").what
    assert "403" in msg
    assert "302" in msg
    assert "www.nseindia.com/blocked" in msg
    assert "999" not in msg
    assert "tok=" not in msg
