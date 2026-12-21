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


def parse_parent(value: str) -> tuple[str, str, str]:
    if not isinstance(value, str) or not re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", value):
        raise StructuredQueryError("INVALID_TRACEPARENT", "Expected a W3C version 00 traceparent.")
    _, trace_id, span_id, flags = value.split("-")
    return normalize_id(trace_id), normalize_id(span_id, "span"), flags


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    parent_span_id: str | None = None
    host_tool_call_id: str | None = None
    turn_id: str | None = None
    correlation_id: str | None = None
    trace_flags: str = "01"

    @classmethod
    def parse(cls, data: dict) -> TraceContext:
        try:
            data = dict(data)
            if "trace_flags" in data:
                raise TypeError
            if "traceparent" in data:
                tid, sid, flags = parse_parent(data.pop("traceparent"))
                if data.get("trace_id", tid) != tid or data.get("parent_span_id", sid) != sid:
                    raise StructuredQueryError("INVALID_TRACEPARENT", "Conflicting trace or parent span.")
                data.update(trace_id=tid, parent_span_id=sid, trace_flags=flags)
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
