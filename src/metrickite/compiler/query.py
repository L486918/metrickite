"""Structured query protocol models for the online semantic compiler."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class FilterClause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    op: Literal["=", "!=", "in", ">", ">=", "<", "<="]
    value: Any


class HavingClause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: str = Field(min_length=1)
    op: Literal["=", "!=", ">", ">=", "<", "<="]
    value: int | float


class OrderClause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    direction: Literal["asc", "desc"] = "asc"
    nulls: Literal["first", "last"] = "last"


def dump_clauses(clauses: Sequence[BaseModel] | None) -> list[dict[str, Any]] | None:
    """Serialize typed query clause models to the engine's JSON-compatible dict contract."""
    return None if clauses is None else [clause.model_dump() for clause in clauses]


dump_order = dump_clauses


class MetricQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metrics: list[str] = Field(min_length=1)
    dimensions: list[str] = Field(default_factory=list)
    time_range: tuple[datetime, datetime] | tuple[date, date] | None = None
    time_grain: str = "total"
    time_dimension: str | None = None
    filters: list[FilterClause] = Field(default_factory=list)
    having: list[HavingClause] = Field(default_factory=list)
    order_by: list[OrderClause] = Field(default_factory=list)
    explicit_paths: dict[str, list[str]] = Field(default_factory=dict)
    limit: int = Field(default=1000, ge=1, le=10000)
