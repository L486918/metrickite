"""Structured error hierarchy and candidate suggestion helpers."""

from __future__ import annotations

from difflib import get_close_matches
from typing import Any, Iterable


def suggest_candidates(value: str, pool: Iterable[str], limit: int = 5) -> list[str]:
    """Return close matches from pool using substring and fuzzy similarity."""
    items = list(dict.fromkeys(pool))
    if not items:
        return []

    needle = value.strip().lower()
    exact_ci = [item for item in items if item.lower() == needle]
    if exact_ci:
        return exact_ci[:limit]

    substr = [item for item in items if needle and needle in item.lower()]
    fuzzy = get_close_matches(value, items, n=limit, cutoff=0.4)
    if not fuzzy and needle:
        lowered_map = {item.lower(): item for item in items}
        fuzzy = [
            lowered_map[m]
            for m in get_close_matches(needle, list(lowered_map.keys()), n=limit, cutoff=0.35)
        ]

    combined = list(dict.fromkeys([*substr, *fuzzy]))
    return combined[:limit]


class SemanticEngineError(Exception):
    """Base structured error carrying diagnostics and repair hints for agents."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        expected: Any = None,
        received: Any = None,
        candidates: list[str] | None = None,
        repair_hint: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.expected = expected
        self.received = received
        self.candidates = list(candidates or [])
        self.repair_hint = repair_hint
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error_type": self.__class__.__name__,
            "code": self.code,
            "message": self.message,
        }
        if self.expected is not None:
            payload["expected"] = self.expected
        if self.received is not None:
            payload["received"] = self.received
        if self.candidates:
            payload["candidates"] = self.candidates
        if self.repair_hint:
            payload["repair_hint"] = self.repair_hint
        if self.details:
            payload["details"] = self.details
        return payload

    def __str__(self) -> str:
        parts = [f"[{self.code}] {self.message}"]
        if self.candidates:
            parts.append(f"candidates={self.candidates}")
        if self.repair_hint:
            parts.append(f"hint={self.repair_hint}")
        return " | ".join(parts)


class SemanticValidationError(SemanticEngineError):
    """Raised during static validation of Apache Ossie semantic YAML models."""


class StructuredQueryError(SemanticEngineError):
    """Raised during online query planning, guardrail checks, or SQL compilation."""


class ExecutionError(SemanticEngineError):
    """Raised during database execution or session snapshot persistence/recovery."""
