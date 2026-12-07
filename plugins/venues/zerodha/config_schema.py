"""Configuration schema and redirect URI validation for venues/zerodha."""

from __future__ import annotations

import urllib.parse

from pydantic import BaseModel, ConfigDict, field_validator

from algodesk.api.errors import ConfigError


def validate_redirect_uri(uri: str) -> tuple[str, int, str]:
    """Validate Zerodha redirect URI: http://127.0.0.1:<port>/... (explicit port, never 80).

    Returns (host, port, path).
    """
    if not isinstance(uri, str) or not uri.strip():
        raise ConfigError(
            what="Zerodha redirect_uri cannot be empty",
            where="zerodha.redirect_uri",
            fix="Set zerodha.redirect_uri to http://127.0.0.1:5010/",
        )
    parsed = urllib.parse.urlparse(uri.strip())
    if parsed.scheme != "http":
        raise ConfigError(
            what=f"Invalid zerodha.redirect_uri scheme '{parsed.scheme}': must be 'http'",
            where="zerodha.redirect_uri",
            fix="Use http://127.0.0.1:5010/ (loopback HTTP only)",
        )
    if parsed.hostname != "127.0.0.1":
        raise ConfigError(
            what=f"Invalid zerodha.redirect_uri host '{parsed.hostname}': must be '127.0.0.1'",
            where="zerodha.redirect_uri",
            fix="Use http://127.0.0.1:5010/ (loopback 127.0.0.1 only)",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(
            what=f"Invalid port in zerodha.redirect_uri '{uri}': {exc}",
            where="zerodha.redirect_uri",
            fix="Specify an explicit non-80 port such as http://127.0.0.1:5010/",
        ) from exc
    if port is None:
        raise ConfigError(
            what=f"zerodha.redirect_uri '{uri}' must specify an explicit port",
            where="zerodha.redirect_uri",
            fix="Include an explicit port, e.g. http://127.0.0.1:5010/",
        )
    if port == 80:
        raise ConfigError(
            what="zerodha.redirect_uri cannot use port 80 (requires administrator rights)",
            where="zerodha.redirect_uri",
            fix="Use a non-privileged port such as http://127.0.0.1:5010/",
        )
    path = parsed.path or "/"
    return ("127.0.0.1", port, path)


class ZerodhaVenueConfig(BaseModel):
    """Configuration for the Zerodha Kite Connect v3 live execution venue."""

    model_config = ConfigDict(extra="forbid")

    api_key: str = "secret:zerodha_api_key"
    api_secret: str = "secret:zerodha_api_secret"
    access_token: str = "secret:zerodha_access_token"
    access_token_expires: str = "secret:zerodha_access_token_expires"
    redirect_uri: str = "http://127.0.0.1:5010/"
    base_url: str = "https://api.kite.trade"

    @field_validator("redirect_uri")
    @classmethod
    def _check_redirect_uri(cls, v: str) -> str:
        validate_redirect_uri(v)
        return v
