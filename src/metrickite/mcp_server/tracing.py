"""MCP entry points for analysis lifecycles, available in standby mode."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from metrickite.errors import SemanticEngineError, StructuredQueryError
from metrickite.tracing.context import TraceContext
from metrickite.tracing.store import FINISH_STATES, TraceStore


def register(mcp: FastMCP, store: TraceStore) -> None:
    @mcp.tool()
    def start_trace(
        trace_id: str | None = None,
        conversation_id: str | None = None,
        turn_id: str | None = None,
        host_name: str | None = None,
        host_session_id: str | None = None,
        question: str | None = None,
        related_trace_ids: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        action: str = "create",
    ) -> dict[str, Any]:
        """Start an analysis. Retry with the same 32-hex trace_id and creation fields.

        To await clarification or resume a waiting/interrupted trace, send only
        trace_id, action='wait' or 'resume', and optionally the new turn_id.
        """
        try:
            if action == "create":
                return store.start(
                    trace_id=trace_id, conversation_id=conversation_id, turn_id=turn_id,
                    host_name=host_name, host_session_id=host_session_id, question=question,
                    related_trace_ids=related_trace_ids, metadata=metadata,
                )
            if action not in {"wait", "resume"} or trace_id is None or any(
                item is not None for item in
                (conversation_id, host_name, host_session_id, question, related_trace_ids, metadata)
            ):
                raise StructuredQueryError(
                    "INVALID_TRACE_ACTION", "Use create, or send wait/resume with trace_id and optional turn_id.",
                )
            return store.transition(
                TraceContext(trace_id, turn_id=turn_id),
                "waiting_for_user" if action == "wait" else "running",
            )
        except SemanticEngineError as exc:
            return exc.to_dict()

    @mcp.tool()
    def finish_trace(trace_id: str, status: str, turn_id: str | None = None) -> dict[str, Any]:
        """End an analysis as completed, failed, cancelled, or interrupted. Only interrupted can resume."""
        try:
            if status not in FINISH_STATES:
                raise StructuredQueryError("INVALID_TRACE_STATUS", "Expected a finish status.",
                                           expected=sorted(FINISH_STATES))
            return store.transition(TraceContext(trace_id, turn_id=turn_id), status)
        except SemanticEngineError as exc:
            return exc.to_dict()

    @mcp.tool(annotations={"readOnlyHint": True})
    def inspect_trace(trace_id: str, view: str = "summary") -> dict[str, Any]:
        """Read a persisted analysis summary or its timeline without running a business query."""
        try:
            return store.inspect(trace_id, view)
        except SemanticEngineError as exc:
            return exc.to_dict()
