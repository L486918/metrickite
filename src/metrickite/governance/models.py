"""Shared Pydantic request schemas and status helpers for governance workflows."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
import yaml

from metrickite.errors import SemanticValidationError


_Name = Annotated[str, Field(min_length=1)]
_Paths = dict[_Name, list[_Name]]
CheckRecord = dict[str, Any]


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class TimeRole(StrictInput):
    name: _Name
    time_dimension: _Name
    start_date: _Name | datetime | date | None = None
    end_date: _Name | datetime | date | None = None
    time_grain: _Name = "total"
    explicit_paths: _Paths = Field(default_factory=dict)


class BusinessScope(StrictInput):
    name: _Name
    metrics: list[_Name] = Field(default_factory=list)
    search_terms: dict[_Name, list[_Name]] = Field(default_factory=dict)
    dimension_combinations: list[list[_Name]] = Field(default_factory=list)
    time_roles: list[TimeRole] = Field(default_factory=list)
    explicit_paths: _Paths = Field(default_factory=dict)
    # A reference is a request for verification, never proof of success.
    reconciliation: str | dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check_targets(self) -> BusinessScope:
        if set(self.search_terms) - set(self.metrics):
            raise ValueError("search_terms keys must be requested metric names.")
        if len({role.name for role in self.time_roles}) != len(self.time_roles):
            raise ValueError("Use a distinct name for each time role in a scope.")
        return self


class AuditRequest(StrictInput):
    scopes: list[BusinessScope] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_names(self) -> AuditRequest:
        if len({s.name for s in self.scopes}) != len(self.scopes):
            raise ValueError("Use a distinct name for each business scope.")
        return self


class _ScopeLoader(yaml.SafeLoader):
    """Do not silently replace requirements in YAML or JSON with duplicate keys."""

    def construct_mapping(self, node, deep=False):
        data = super().construct_mapping(node, deep=deep)
        if len(data) != len(node.value):
            raise yaml.YAMLError(f"Duplicate mapping key near {node.start_mark}")
        return data


def parse_audit_request(raw: Any) -> AuditRequest:
    try:
        return AuditRequest.model_validate({} if raw is None else raw)
    except ValidationError as exc:
        raise SemanticValidationError(
            "INVALID_AUDIT_SCOPE",
            str(exc),
            repair_hint="Use a scopes list with unique names and metric-specific search_terms.",
        ) from exc


def load_scope(path: str | Path) -> AuditRequest:
    """Read an audit request separately from the Ossie model."""
    try:
        return parse_audit_request(yaml.load(Path(path).read_bytes(), Loader=_ScopeLoader))
    except (yaml.YAMLError, ValueError) as exc:
        raise SemanticValidationError(
            "INVALID_AUDIT_SCOPE", str(exc), repair_hint="Check scope YAML or JSON syntax."
        ) from exc


def make_check(check: str, status: str, next_step: str, **evidence: Any) -> CheckRecord:
    return {"check": check, "status": status, "evidence": evidence, "next_step": next_step}


def aggregate_status(checks: list[CheckRecord]) -> str:
    if not checks:
        return "not_checked"
    statuses = {c["status"] for c in checks}
    return next(s for s in ("failed", "needs_review", "not_checked", "passed") if s in statuses)
