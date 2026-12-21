"""NSE corporate actions reference plugin implementation."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from algodesk.api.errors import DataError
from algodesk.api.manifest import PluginManifest
from algodesk.api.market import ActionRecord
from algodesk.api.plugin import PluginBase
from algodesk.api.services import PluginContext

from .parser import parse_nse_item

_NSE_ACTIONS_URL = "https://www.nseindia.com/api/corporates-corporateActions"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_REDIRECT_HOPS = 3
_BASE_HOST = urlsplit(_NSE_ACTIONS_URL).hostname or "www.nseindia.com"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-actions",
}


def _registrable_host(host: str) -> str:
    parts = host.lower().strip().split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower().strip()


def _is_same_site_https(url_str: str, base_host: str = _BASE_HOST) -> bool:
    parsed = urlsplit(url_str)
    target_host = (parsed.hostname or "").lower().strip()
    if parsed.scheme.lower() != "https" or not target_host:
        return False
    return _registrable_host(target_host) == _registrable_host(base_host)


def _sanitize_redirect_target(raw_location: str, current_url: str) -> str:
    resolved = urljoin(current_url, raw_location)
    parsed = urlsplit(resolved)
    host = (parsed.hostname or "").strip()
    path = parsed.path or "/"
    return f"{host}{path}" if host else path


def _is_json_response(resp: httpx.Response) -> bool:
    ctype = resp.headers.get("content-type", "").lower()
    return "json" in ctype


class NSEActionsReferencePlugin(PluginBase):
    """ReferenceSource plugin providing verified corporate actions from NSE."""

    def __init__(
        self,
        manifest: PluginManifest,
        config: Mapping[str, Any] | None = None,
        ctx: PluginContext | None = None,
        *,
        _transport: httpx.BaseTransport | None = None,
        _fixture_path: Path | str | None = None,
        _data_dir: Path | str | None = None,
    ) -> None:
        self.manifest = manifest
        self._cfg = dict(config or {})
        self._ctx = ctx
        self._transport = _transport
        self._fixture_path = Path(_fixture_path) if _fixture_path else None
        self._data_dir = Path(_data_dir) if _data_dir else Path("data")

    def _cache_raw_response(self, symbol: str, raw_bytes: bytes) -> Path:
        raw_dir = self._data_dir / "actions" / "raw" / "nse"
        raw_dir.mkdir(parents=True, exist_ok=True)
        today_str = datetime.now(UTC).date().strftime("%Y%m%d")
        target = raw_dir / f"{symbol.upper()}_{today_str}.json"
        target.write_bytes(raw_bytes)
        return target

    def _get_with_safe_redirects(
        self,
        client: httpx.Client,
        symbol: str,
        params: dict[str, str],
    ) -> tuple[httpx.Response, str | None, int | None]:
        current_url = _NSE_ACTIONS_URL
        current_params: dict[str, str] | None = params
        visited: set[str] = set()
        last_target: str | None = None
        last_status: int | None = None

        for hop in range(_REDIRECT_HOPS + 1):
            resp = client.get(current_url, params=current_params)
            if resp.status_code not in _REDIRECT_STATUSES:
                return resp, last_target, last_status

            raw_loc = resp.headers.get("location", "").strip()
            target_desc = (
                _sanitize_redirect_target(raw_loc, str(resp.url)) if raw_loc else "unknown"
            )
            if not raw_loc:
                raise DataError(
                    what=(
                        f"NSE API returned HTTP {resp.status_code} for {symbol} "
                        f"with no redirect target"
                    ),
                    where="NSEActionsReferencePlugin.corporate_actions",
                    fix="Check NSE availability or sync corporate actions from a permitted network",
                )
            resolved = urljoin(str(resp.url), raw_loc)
            if not _is_same_site_https(resolved):
                raise DataError(
                    what=(
                        f"NSE API returned HTTP {resp.status_code} for {symbol} "
                        f"redirecting to disallowed target {target_desc} (must be same-site https)"
                    ),
                    where="NSEActionsReferencePlugin.corporate_actions",
                    fix="Refresh corporate actions from Mac and rsync to server",
                )
            visited.add(str(resp.url))
            if resolved in visited or hop >= _REDIRECT_HOPS:
                raise DataError(
                    what=(
                        f"NSE API returned HTTP {resp.status_code} redirect loop for {symbol} "
                        f"(exceeded {_REDIRECT_HOPS} redirects) at {target_desc}"
                    ),
                    where="NSEActionsReferencePlugin.corporate_actions",
                    fix="Refresh corporate actions from Mac and rsync to server",
                )
            last_target = target_desc
            last_status = resp.status_code
            current_url = resolved
            current_params = None

        raise DataError(
            what=f"NSE API redirect loop for {symbol} (exceeded {_REDIRECT_HOPS} redirects)",
            where="NSEActionsReferencePlugin.corporate_actions",
            fix="Refresh corporate actions from Mac and rsync to server",
        )

    def _fetch_from_api(
        self,
        symbol: str,
        start: date | None,
        end: date | None,
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {"index": "equities", "symbol": symbol}
        if start:
            params["from_date"] = start.strftime("%d-%m-%Y")
        if end:
            params["to_date"] = end.strftime("%d-%m-%Y")

        client_kwargs: dict[str, Any] = {
            "headers": _HEADERS,
            "timeout": 15.0,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        try:
            with httpx.Client(**client_kwargs) as client:
                resp, redir_target, redir_status = self._get_with_safe_redirects(
                    client, symbol, params
                )
                redir_note = (
                    f" (after HTTP {redir_status} redirect to {redir_target})"
                    if redir_target
                    else ""
                )
                if resp.status_code != 200:
                    raise DataError(
                        what=f"NSE API returned HTTP {resp.status_code} for {symbol}{redir_note}",
                        where="NSEActionsReferencePlugin.corporate_actions",
                        fix="Check NSE availability or RateLimiter backoff",
                    )
                if not _is_json_response(resp):
                    ctype = resp.headers.get("content-type", "unknown").split(";", 1)[0].strip()
                    raise DataError(
                        what=(
                            f"NSE API returned non-JSON response (HTTP {resp.status_code}, "
                            f"{ctype}) for {symbol}{redir_note}"
                        ),
                        where="NSEActionsReferencePlugin.corporate_actions",
                        fix="Refresh corporate actions from Mac and rsync to server",
                    )
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise DataError(
                        what=(
                            f"NSE API returned invalid JSON (HTTP {resp.status_code}) "
                            f"for {symbol}{redir_note}"
                        ),
                        where="NSEActionsReferencePlugin.corporate_actions",
                        fix="Refresh corporate actions from Mac and rsync to server",
                    ) from exc
                self._cache_raw_response(symbol, resp.content)
                return data if isinstance(data, list) else []
        except DataError:
            raise
        except Exception as exc:
            raise DataError(
                what=f"Failed to fetch corporate actions from NSE for {symbol}: {exc}",
                where="NSEActionsReferencePlugin.corporate_actions",
                fix="Ensure internet connectivity and valid User-Agent",
            ) from exc

    def corporate_actions(
        self,
        symbol_or_isin: str,
        start: date | None = None,
        end: date | None = None,
    ) -> Sequence[ActionRecord]:
        """Fetch and parse corporate actions for an instrument symbol or ISIN."""
        clean_sym = symbol_or_isin.split(":")[-1].strip().upper()
        if self._fixture_path is not None and self._fixture_path.is_file():
            content = self._fixture_path.read_bytes()
            self._cache_raw_response(clean_sym, content)
            items = json.loads(content.decode("utf-8"))
        else:
            items = self._fetch_from_api(clean_sym, start, end)

        now_iso = datetime.now(UTC).isoformat()
        records: list[ActionRecord] = []
        for item in items:
            if isinstance(item, dict):
                parsed = parse_nse_item(item, now_iso=now_iso)
                for act in parsed:
                    if start and act.ex_date < start:
                        continue
                    if end and act.ex_date > end:
                        continue
                    records.append(act)

        return sorted(records, key=lambda a: (a.ex_date, a.type))
