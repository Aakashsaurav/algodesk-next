"""Configuration schema for file-backed secrets plugin."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class FileSecretsConfig(BaseModel):
    """Configuration options for the owner-only TOML file secrets provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str | None = Field(
        default=None,
        description=(
            "Optional path to TOML secrets file (defaults to runner.secrets_path "
            "or .algodesk/secrets.toml)"
        ),
    )
    live_path: str | None = Field(
        default=None,
        description=(
            "Optional path to live-only TOML secrets file (defaults to "
            "runner.live_secrets_path or .algodesk/secrets_live.toml)"
        ),
    )
    allow_live_secrets: bool = Field(
        default=False,
        description=(
            "Explicit flag granting access to live-only secrets "
            "(e.g. login ceremony or CLI --store live)"
        ),
    )
    operator_tool: str | None = Field(
        default=None,
        description=(
            "Explicit allow-listed operator CLI command name granting live-store access "
            "outside live mode"
        ),
    )
    store: str = Field(
        default="main",
        description="Target store for CLI operations: 'main' or 'live'",
    )


FileSecretsConfig.model_rebuild()
