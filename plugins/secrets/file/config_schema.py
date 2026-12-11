"""Configuration schema for file-backed secrets plugin."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class FileSecretsConfig(BaseModel):
    """Configuration options for the owner-only TOML file secrets provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str | None = Field(
        default=None,
        description="Optional path to TOML secrets file (defaults to runner.secrets_path or .algodesk/secrets.toml)",
    )


FileSecretsConfig.model_rebuild()
