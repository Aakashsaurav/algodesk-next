"""Campaign plan TOML schema, validation, and canonical hashing (M8-1)."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from algodesk.api.errors import ConfigError


class CampaignCriteria(BaseModel):
    """Strict promotion criteria table for a paper campaign (M8 design §4.2)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    completed_sessions_pct: float = Field(ge=0.0, le=100.0)
    unhandled_exceptions: int = Field(ge=0)
    replay_equal_pct: float = Field(ge=0.0, le=100.0)
    signal_agreement_pct: float = Field(ge=0.0, le=100.0)
    median_entry_slippage_bps_max: float = Field(ge=0.0)
    hard_limit_breaches: int = Field(ge=0)
    unreviewed_blocks: int = Field(ge=0)


class CampaignPlan(BaseModel):
    """Strict schema for config/campaigns/<name>.toml (M8-1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    strategy: str
    run: str
    risk_profile: str
    backtest_run: str | None = None
    start_after: date | None = None
    min_sessions: int = Field(ge=1)
    min_trades: int = Field(ge=0)
    exception: str | None = None
    min_rebalances: int = Field(default=0, ge=0)
    criteria: CampaignCriteria

    @field_validator("name", "strategy", "run", "risk_profile")
    @classmethod
    def _non_empty_str(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("must be a non-empty string")
        return clean

    @field_validator("exception", "backtest_run")
    @classmethod
    def _clean_optional_str(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = v.strip()
        return clean if clean else None


@dataclass(frozen=True)
class PlanCheckResult:
    """Validation result for a campaign plan file."""

    plan: CampaignPlan | None
    plan_hash: str | None
    errors: list[tuple[str, str]]
    warnings: list[tuple[str, str]]

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0 and self.plan is not None


def canonical_plan_hash(plan: CampaignPlan) -> str:
    """Compute canonical sha256 hex digest over sorted JSON of the campaign plan."""
    payload = plan.model_dump(mode="json")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_campaign_plan(plan_path: Path | str) -> tuple[CampaignPlan, str]:
    """Load, validate, and hash a campaign plan TOML file; raise ConfigError on error."""
    p = Path(plan_path)
    if not p.is_file():
        raise ConfigError(
            what=f"Campaign plan file not found: {p}",
            where="load_campaign_plan",
            fix="Provide a valid path under config/campaigns/<name>.toml",
        )
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(
            what=f"Invalid TOML in {p}: {exc}",
            where="load_campaign_plan",
            fix=f"Fix TOML syntax in {p}",
        ) from exc

    try:
        plan = CampaignPlan.model_validate(raw)
    except Exception as exc:
        raise ConfigError(
            what=f"Campaign plan schema error in {p}: {exc}",
            where="load_campaign_plan",
            fix=f"Fix invalid/missing keys in {p}",
        ) from exc

    return plan, canonical_plan_hash(plan)


def validate_campaign_plan_file(
    plan_path: Path | str,
    *,
    root: Path | None = None,
    known_strategies: set[str] | None = None,
    known_risk_profiles: set[str] | None = None,
) -> PlanCheckResult:
    """Validate a campaign plan file and return structured errors and warnings."""
    p = Path(plan_path)
    errors: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []

    if not p.is_file():
        errors.append((str(p), "file not found"))
        return PlanCheckResult(plan=None, plan_hash=None, errors=errors, warnings=warnings)

    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append((f"{p}", f"TOML parse error: {exc}"))
        return PlanCheckResult(plan=None, plan_hash=None, errors=errors, warnings=warnings)

    try:
        plan = CampaignPlan.model_validate(raw)
    except Exception as exc:
        from pydantic import ValidationError

        if isinstance(exc, ValidationError):
            for err in exc.errors():
                loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
                errors.append((f"{p}:{loc}", str(err.get("msg", "invalid value"))))
        else:
            errors.append((str(p), str(exc)))
        return PlanCheckResult(plan=None, plan_hash=None, errors=errors, warnings=warnings)

    if known_strategies is not None and plan.strategy not in known_strategies:
        errors.append((f"{p}:strategy", f"unknown strategy plugin '{plan.strategy}'"))

    if known_risk_profiles is not None and plan.risk_profile not in known_risk_profiles:
        errors.append((f"{p}:risk_profile", f"unknown risk profile '{plan.risk_profile}'"))

    if root is not None:
        run_file = Path(root) / "config" / "runs" / f"{plan.run}.toml"
        if not run_file.is_file():
            warnings.append(
                (f"{p}:run", f"run file 'config/runs/{plan.run}.toml' does not exist yet")
            )

    return PlanCheckResult(
        plan=plan,
        plan_hash=canonical_plan_hash(plan),
        errors=errors,
        warnings=warnings,
    )
