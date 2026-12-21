"""Explicit identifiers for one analysis or tool invocation."""

from __future__ import annotations

from dataclasses import dataclass
import re

from metrickite.errors import StructuredQueryError


def normalize_id(value: str, kind: str = "trace") -> str:
    size = 32 if kind == "trace" else 16
    if not isinstance(value, str) or not re.fullmatch(rf"[a-fA-F0-9]{{{size}}}", value) or int(value, 16) == 0:
        raise StructuredQueryError(
            f"INVALID_{kind.upper()}_ID",
            f"Expected a nonzero {size}-digit hexadecimal {kind}_id.",
        )
    return value.lower()


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    parent_span_id: str | None = None
    host_tool_call_id: str | None = None
    turn_id: str | None = None
    correlation_id: str | None = None

    @classmethod
    def parse(cls, data: dict) -> TraceContext:
        try:
            return cls(**data)
        except TypeError as exc:
            raise StructuredQueryError("INVALID_TRACE_CONTEXT", "Expected trace_id and supported context fields.") from exc

    def __post_init__(self) -> None:
        object.__setattr__(self, "trace_id", normalize_id(self.trace_id))
        if self.parent_span_id is not None:
            object.__setattr__(self, "parent_span_id", normalize_id(self.parent_span_id, "span"))
        for value in (self.host_tool_call_id, self.turn_id, self.correlation_id):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise StructuredQueryError("INVALID_TRACE_CONTEXT", "Context identifiers must be nonempty strings.")
