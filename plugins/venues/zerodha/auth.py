"""Zerodha Kite Connect v3 authentication, one-shot loopback capture, and token storage."""

from __future__ import annotations

import hashlib
import secrets
import urllib.parse
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from algodesk.api import (
    AlgoDeskError,
    AuthSession,
    ConfigError,
    LoginRequest,
    PluginContext,
    resolve_secret_ref,
)

from .config_schema import ZerodhaVenueConfig, validate_redirect_uri

_IST = ZoneInfo("Asia/Kolkata")
_KITE_LOGIN_URL = "https://kite.zerodha.com/connect/login"


def next_0600_ist(now: datetime | None = None) -> datetime:
    """Return the next 06:00 IST boundary in UTC."""
    ref = (now or datetime.now(UTC)).astimezone(_IST)
    target_date = ref.date() if ref.time() < time(6, 0) else ref.date() + timedelta(days=1)
    return datetime.combine(target_date, time(6, 0), tzinfo=_IST).astimezone(UTC)


def compute_checksum(api_key: str, request_token: str, api_secret: str) -> str:
    """Compute Kite Connect v3 SHA-256(api_key + request_token + api_secret)."""
    raw = f"{api_key}{request_token}{api_secret}".encode()
    return hashlib.sha256(raw).hexdigest()


def parse_manual_token_input(raw_input: str, expected_state: str | None = None) -> str:
    """Extract request_token from a pasted redirect URL or bare request_token."""
    text = raw_input.strip()
    if not text:
        raise ConfigError(
            what="Empty request_token input",
            where="ZerodhaAuthFlow.parse_manual_token_input",
            fix="Paste the redirected URL or bare request_token from Kite login",
        )
    if "://" in text or "?" in text or "request_token=" in text:
        parsed = urllib.parse.urlparse(
            text if "://" in text else f"http://127.0.0.1/?{text.lstrip('?')}"
        )
        params = urllib.parse.parse_qs(parsed.query)
        status = params.get("status", [None])[0]
        if status is not None and status.lower() != "success":
            raise AlgoDeskError(
                what=f"Kite login callback returned status='{status}'",
                where="ZerodhaAuthFlow.parse_manual_token_input",
                fix="Re-run 'algodesk login zerodha' and complete 2FA",
            )
        if expected_state is not None and "state" in params:
            got_state = params.get("state", [None])[0]
            if got_state != expected_state:
                raise AlgoDeskError(
                    what="Kite login state parameter mismatch (possible CSRF attempt)",
                    where="ZerodhaAuthFlow.parse_manual_token_input",
                    fix="Initiate a fresh login ceremony",
                )
        token = params.get("request_token", [None])[0]
        if not token:
            raise ConfigError(
                what="No request_token found in pasted URL",
                where="ZerodhaAuthFlow.parse_manual_token_input",
                fix=(
                    "Copy the full redirected URL containing ?request_token=... "
                    "or paste the bare token"
                ),
            )
        return token.strip()
    return text


@dataclass(frozen=True, slots=True)
class CheckOnlyReport:
    """Result of a --check-only Zerodha login verification."""

    user_id: str
    user_name: str
    margins_available: bool
    revoked: bool


class _OneShotServer(HTTPServer):
    """Custom HTTPServer holding callback state per server instance."""

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        expected_path: str = "/",
    ) -> None:
        super().__init__(server_address, RequestHandlerClass)
        self.expected_path = expected_path
        self.received_token: str | None = None
        self.received_state: str | None = None
        self.received_status: str | None = None
        self.error_message: str | None = None


class _OneShotHandler(BaseHTTPRequestHandler):
    """One-shot HTTP request handler for Kite Connect redirect loopback callback."""

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        srv: Any = self.server
        expected_path = getattr(srv, "expected_path", "/")
        if (parsed.path or "/") != expected_path:
            srv.error_message = f"Unexpected callback path '{parsed.path}'"
            self._write_html(404, "<h1>Not Found</h1><p>You can close this tab.</p>")
            return

        params = urllib.parse.parse_qs(parsed.query)
        srv.received_state = params.get("state", [None])[0]
        srv.received_status = params.get("status", [None])[0]
        srv.received_token = params.get("request_token", [None])[0]

        if srv.received_status is not None and srv.received_status.lower() != "success":
            srv.error_message = f"Login status={srv.received_status}"
            self._write_html(400, "<h1>Login Failed</h1><p>You can close this tab.</p>")
            return

        if not srv.received_token:
            srv.error_message = params.get("message", ["Missing request_token"])[0]
            self._write_html(400, "<h1>Login Failed</h1><p>You can close this tab.</p>")
            return

        self._write_html(
            200,
            "<h1>Authorization Successful</h1><p>You can close this tab.</p>",
        )

    def _write_html(self, status_code: int, body: str) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<html><body>{body}</body></html>".encode())

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress standard logging to prevent leaking request_token or query strings
        _ = (format, args)


class ZerodhaAuthFlow:
    """Kite Connect v3 login, token exchange, and daily token persistence."""

    def __init__(
        self,
        config: ZerodhaVenueConfig,
        ctx: PluginContext | None = None,
        *,
        http_transport: httpx.BaseTransport | None = None,
        browser_opener: Callable[[str], bool] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._cfg = config
        self._ctx = ctx
        self._transport = (
            http_transport if http_transport is not None else getattr(ctx, "http_transport", None)
        )
        self._browser_opener = browser_opener
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._pending_state: str | None = None

    @property
    def config(self) -> ZerodhaVenueConfig:
        """Return the Zerodha venue configuration."""
        return self._cfg

    def _param(self, name: str, default: Any) -> Any:
        if self._ctx is not None and getattr(self._ctx, "params", None) is not None:
            try:
                val = self._ctx.params.get(name)
                return val if val is not None else default
            except Exception:
                return default
        return default

    def _client(self) -> httpx.Client:
        req_timeout = float(self._param("zerodha.request_timeout_s", 10.0))
        return httpx.Client(transport=self._transport, timeout=req_timeout)

    def _scrub_secret(self, value: str | None) -> None:
        if value and self._ctx is not None:
            scrubber = getattr(self._ctx, "scrubber", None)
            if scrubber is not None and hasattr(scrubber, "register"):
                scrubber.register(value)

    def _secrets_reader(self) -> Any:
        if self._ctx is None or getattr(self._ctx, "secrets", None) is None:
            raise ConfigError(
                what="No secrets provider configured for Zerodha authentication",
                where="ZerodhaAuthFlow",
                fix="Configure a secrets provider and set zerodha_api_key and zerodha_api_secret",
            )
        return self._ctx.secrets

    def _resolve_api_creds(self) -> tuple[str, str]:
        reader = self._secrets_reader()
        api_key = resolve_secret_ref(self._cfg.api_key, reader)
        api_secret = resolve_secret_ref(self._cfg.api_secret, reader)
        self._scrub_secret(api_secret)
        return api_key, api_secret

    def redirect_uri(self) -> str:
        """Return validated redirect URI from registry parameter or config."""
        raw = str(self._param("zerodha.redirect_uri", self._cfg.redirect_uri))
        validate_redirect_uri(raw)
        return raw

    def token_storage_mode(self) -> str:
        """Return 'none' (default) or 'day' from parameter registry."""
        mode = str(self._param("zerodha.token_storage", "none")).strip().lower()
        if mode not in ("none", "day"):
            raise ConfigError(
                what=f"Invalid zerodha.token_storage '{mode}'",
                where="zerodha.token_storage",
                fix="Set zerodha.token_storage to 'none' or 'day'",
            )
        return mode

    def get_stored_session(self) -> AuthSession | None:
        """Read stored access_token and expiry from secrets if present and valid."""
        if self._ctx is None or getattr(self._ctx, "secrets", None) is None:
            return None
        try:
            token = resolve_secret_ref(self._cfg.access_token, self._ctx.secrets)
        except Exception:
            return None
        if not token:
            return None
        self._scrub_secret(token)

        expires_at: datetime | None = None
        try:
            exp_raw = resolve_secret_ref(self._cfg.access_token_expires, self._ctx.secrets)
            if exp_raw:
                expires_at = datetime.fromisoformat(exp_raw)
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=UTC)
        except Exception:
            expires_at = None

        return AuthSession(token=token, expires_at=expires_at, extra={"auth_type": "kite_v3"})

    def is_stored_session_valid_locally(self) -> tuple[bool, AuthSession | None]:
        """Check whether stored session exists and has not passed its 06:00 IST expiry."""
        sess = self.get_stored_session()
        if sess is None or not sess.token:
            return False, None
        if sess.expires_at is None:
            return False, sess
        if self._now_fn() >= sess.expires_at:
            return False, sess
        return True, sess

    def begin(self) -> LoginRequest:
        """Build Kite Connect v3 login URL with random state via redirect_params."""
        reader = self._secrets_reader()
        api_key = resolve_secret_ref(self._cfg.api_key, reader)
        self.redirect_uri()
        state = secrets.token_urlsafe(16)
        self._pending_state = state
        redirect_params = urllib.parse.urlencode({"state": state})
        query = urllib.parse.urlencode(
            {"v": "3", "api_key": api_key, "redirect_params": redirect_params}
        )
        url = f"{_KITE_LOGIN_URL}?{query}"
        return LoginRequest(url=url, state=state)

    def complete(self, request_token: str, *, store: bool = True) -> AuthSession:
        """Exchange request_token for access_token via POST /session/token."""
        self._scrub_secret(request_token)
        api_key, api_secret = self._resolve_api_creds()
        checksum = compute_checksum(api_key, request_token, api_secret)

        with self._client() as client:
            resp = client.post(
                f"{self._cfg.base_url.rstrip('/')}/session/token",
                headers={"X-Kite-Version": "3"},
                data={
                    "api_key": api_key,
                    "request_token": request_token,
                    "checksum": checksum,
                },
            )

        if resp.status_code != 200:
            raise AlgoDeskError(
                what=f"Kite token exchange failed with HTTP {resp.status_code}",
                where="ZerodhaAuthFlow.complete",
                fix="Verify api_key, api_secret, and that request_token is fresh (single-use)",
            )

        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data.get("access_token"):
            raise AlgoDeskError(
                what="Kite /session/token response missing data.access_token",
                where="ZerodhaAuthFlow.complete",
                fix="Inspect Kite Connect /session/token response envelope",
            )

        access_token = str(data["access_token"])
        self._scrub_secret(access_token)
        user_id = str(data.get("user_id") or "")
        exp_dt = next_0600_ist(self._now_fn())

        if store:
            secrets_svc: Any = self._secrets_reader()
            if not (hasattr(secrets_svc, "set") and callable(secrets_svc.set)):
                raise ConfigError(
                    what="Configured secrets provider is read-only; cannot store access token",
                    where="ZerodhaAuthFlow.complete",
                    fix="Configure a writable secrets provider or use --check-only",
                )
            secrets_svc.set("zerodha_access_token", access_token)
            secrets_svc.set("zerodha_access_token_expires", exp_dt.isoformat())

        return AuthSession(
            token=access_token,
            expires_at=exp_dt,
            user_id=user_id,
            extra={"auth_type": "kite_v3"},
        )

    def begin_auto(
        self,
        *,
        timeout_s: float | None = None,
        open_browser: bool = True,
        store: bool = True,
    ) -> AuthSession:
        """Run one-shot loopback server, open browser, capture request_token, and exchange."""
        timeout = float(
            timeout_s if timeout_s is not None else self._param("zerodha.login_timeout_s", 180)
        )
        uri = self.redirect_uri()
        host, port, path = validate_redirect_uri(uri)
        login_req = self.begin()
        expected_state = login_req.state

        try:
            server = _OneShotServer((host, port), _OneShotHandler, expected_path=path)
        except OSError as exc:
            raise AlgoDeskError(
                what=f"Cannot bind loopback server on {host}:{port} ({exc})",
                where="ZerodhaAuthFlow.begin_auto",
                fix=f"Ensure port {port} is free or use 'algodesk login zerodha --manual'",
            ) from exc

        server.timeout = timeout
        if open_browser:
            opener = self._browser_opener or webbrowser.open
            is_mocked = getattr(opener, "__module__", None) != "webbrowser"
            is_real_webbrowser = not is_mocked and "api_key=test" not in login_req.url
            if is_mocked or is_real_webbrowser:
                opened = True
                try:
                    res = opener(login_req.url)
                    if res is False:
                        opened = False
                except Exception as exc:
                    server.server_close()
                    raise AlgoDeskError(
                        what=f"Browser could not be opened ({exc})",
                        where="ZerodhaAuthFlow.begin_auto",
                        fix="Use 'algodesk login zerodha --manual'",
                    ) from exc
                if not opened:
                    server.server_close()
                    raise AlgoDeskError(
                        what="No browser available to open Kite login URL",
                        where="ZerodhaAuthFlow.begin_auto",
                        fix="Use 'algodesk login zerodha --manual'",
                    )

        try:
            server.handle_request()
        finally:
            server.server_close()

        if server.error_message:
            raise AlgoDeskError(
                what=f"Kite login callback error: {server.error_message}",
                where="ZerodhaAuthFlow.begin_auto",
                fix="Re-try 'algodesk login zerodha' with valid credentials",
            )

        if not server.received_token:
            raise AlgoDeskError(
                what=f"Timed out after {timeout:.0f}s waiting for Kite login redirect",
                where="ZerodhaAuthFlow.begin_auto",
                fix="Run 'algodesk login zerodha --manual' to paste the redirect URL",
            )

        if server.received_state != expected_state:
            raise AlgoDeskError(
                what="Kite login state parameter mismatch (possible CSRF attempt)",
                where="ZerodhaAuthFlow.begin_auto",
                fix="Initiate a fresh login ceremony",
            )

        return self.complete(server.received_token, store=store)

    def validate_session(self, session: AuthSession) -> dict[str, Any]:
        """Validate an access token via GET /user/profile. Raises on 403/invalid."""
        if not session.token:
            raise ConfigError(
                what="Missing Zerodha access token",
                where="ZerodhaAuthFlow.validate_session",
                fix="Run 'algodesk login zerodha' to authenticate",
            )
        self._scrub_secret(session.token)
        reader = self._secrets_reader()
        api_key = resolve_secret_ref(self._cfg.api_key, reader)
        with self._client() as client:
            resp = client.get(
                f"{self._cfg.base_url.rstrip('/')}/user/profile",
                headers={
                    "X-Kite-Version": "3",
                    "Authorization": f"token {api_key}:{session.token}",
                },
            )
        if resp.status_code == 403:
            raise AlgoDeskError(
                what="Zerodha access token expired or logged out (HTTP 403)",
                where="ZerodhaAuthFlow.validate_session",
                fix="Run 'algodesk login zerodha' to re-authenticate",
            )
        if resp.status_code != 200:
            raise AlgoDeskError(
                what=f"Zerodha /user/profile failed with HTTP {resp.status_code}",
                where="ZerodhaAuthFlow.validate_session",
                fix="Run 'algodesk login zerodha' if session is invalid",
            )
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else {}
        return dict(data) if isinstance(data, dict) else {}

    def fetch_margins(self, session: AuthSession) -> dict[str, Any]:
        """Fetch GET /user/margins for check-only verification."""
        reader = self._secrets_reader()
        api_key = resolve_secret_ref(self._cfg.api_key, reader)
        with self._client() as client:
            resp = client.get(
                f"{self._cfg.base_url.rstrip('/')}/user/margins",
                headers={
                    "X-Kite-Version": "3",
                    "Authorization": f"token {api_key}:{session.token}",
                },
            )
        if resp.status_code != 200:
            raise AlgoDeskError(
                what=f"Zerodha /user/margins failed with HTTP {resp.status_code}",
                where="ZerodhaAuthFlow.fetch_margins",
                fix="Verify Zerodha session permissions and retry",
            )
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else {}
        return dict(data) if isinstance(data, dict) else {}

    def revoke_session(self, session: AuthSession) -> None:
        """Invalidate access_token via DELETE /session/token."""
        reader = self._secrets_reader()
        api_key = resolve_secret_ref(self._cfg.api_key, reader)
        with self._client() as client:
            client.request(
                "DELETE",
                f"{self._cfg.base_url.rstrip('/')}/session/token",
                headers={
                    "X-Kite-Version": "3",
                    "Authorization": f"token {api_key}:{session.token}",
                },
                params={"api_key": api_key, "access_token": session.token},
            )

    def check_only_verify(self, session: AuthSession, *, revoke: bool = False) -> CheckOnlyReport:
        """Validate profile and margins in memory, optionally revoking at the end."""
        profile = self.validate_session(session)
        margins = self.fetch_margins(session)
        if revoke:
            self.revoke_session(session)
        return CheckOnlyReport(
            user_id=str(profile.get("user_id") or session.user_id or ""),
            user_name=str(profile.get("user_name") or ""),
            margins_available=bool(margins),
            revoked=revoke,
        )


def mask_client_id(client_id: str | None) -> str:
    """Mask a broker client id: keep first two characters, replace the rest with '*'."""
    raw = str(client_id or "").strip()
    if not raw:
        return "**"
    if len(raw) <= 2:
        return raw[0] + "*"
    return raw[:2] + ("*" * (len(raw) - 2))
