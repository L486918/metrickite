"""MCP entry points for analysis lifecycles, available in standby mode."""

from __future__ import annotations

from copy import copy
from inspect import Parameter, signature
from typing import Any, Callable

from fastmcp import FastMCP

from metrickite.errors import SemanticEngineError, StructuredQueryError
from metrickite.tracing.calls import Call
from metrickite.tracing.context import TraceContext
from metrickite.tracing.policy import fingerprint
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
        action: str = "create", traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Start an analysis. Retry with the same 32-hex trace_id and creation fields.

        Supply a W3C traceparent to attach this analysis to an upstream span.
        To await clarification or resume a waiting/interrupted trace, send only
        trace_id, action='wait' or 'resume', and optionally the new turn_id.
        """
        try:
            if action == "create":
                return store.start(
                    trace_id=trace_id, conversation_id=conversation_id, turn_id=turn_id,
                    host_name=host_name, host_session_id=host_session_id, question=question,
                    related_trace_ids=related_trace_ids, metadata=metadata, traceparent=traceparent,
                )
            if action not in {"wait", "resume"} or trace_id is None or any(
                item is not None for item in
                (conversation_id, host_name, host_session_id, question, related_trace_ids, metadata, traceparent)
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
    def finish_trace(
        trace_id: str, status: str, turn_id: str | None = None, answer: str | None = None,
        answer_status: str = "proposed", answer_event_id: str | None = None,
        claims: list[dict[str, Any]] | None = None, evidence: list[dict[str, Any]] | None = None,
        bindings: list[dict[str, Any]] | None = None, artifacts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """End an analysis as completed, failed, cancelled, or interrupted. Only interrupted can resume.

        Send proposed answer text and an optional immutable answer_event_id.
        Only trusted host integrations can capture delivered output.
        """
        try:
            if status not in FINISH_STATES:
                raise StructuredQueryError("INVALID_TRACE_STATUS", "Expected a finish status.",
                                           expected=sorted(FINISH_STATES))
            return store.transition(TraceContext(trace_id, turn_id=turn_id), status, answer=answer,
                                    answer_status=answer_status, answer_event_id=answer_event_id,
                                    claims=claims, evidence=evidence, bindings=bindings, artifacts=artifacts)
        except SemanticEngineError as exc:
            return exc.to_dict()

    @mcp.tool()
    def record_trace_events(
        trace_id: str, events: list[Any], batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Append an atomic ordered batch, including late events on ended analyses.

        Each needs schema_version="1.0", event_id, event_type, occurred_at (ISO with
        offset), payload. Use text for user.question, agent.clarification, user.clarification,
        agent.intent or agent.assumption. For agent.decision send choice, rationale,
        basis (user_confirmation, model_definition, enterprise_policy, historical_analysis
        or agent_assumption), and confirmation_event_id for user_confirmation.
        agent.transform takes transform_id, operation, output_id, parameters and inputs
        (one frame_ref_id, batch_id, transform_id or output_id per input).
        agent.artifact needs artifact_id, name, version, kind (csv/excel/html/chart), content_base64.
        agent.claim takes claims [{claim_id,claim_type,value,unit}], evidence
        [{claim_id,evidence_id,frame_ref_id,row_selector:{dimension:value},columns:[metric]}],
        bindings [{claim_id,binding_id,answer_event_id,location_type,location,display_value,raw_value,format_spec}].
        Use agent.answer with answer and answer_status=proposed.
        Use trace.call_linked with payload call_id and optional host_tool_call_id.
        Optional event_refs refer to earlier events. For corrections use a new event_id
        and top-level correction_of. The source is always agent.
        """
        try:
            return store.record_events(trace_id, events, batch_id)
        except SemanticEngineError as exc:
            return {**exc.to_dict(), "committed": False, "batch_id": batch_id, "written": [], "existing": [],
                    "rejected": [{"code": exc.code, **exc.details}]}

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_traces(
        view: str = "traces", page_size: int = 100, cursor: str | None = None,
        start_time: str | None = None, end_time: str | None = None, call_id: str | None = None,
        keyword: str | None = None, metric: str | None = None, host_name: str | None = None,
        conversation_id: str | None = None, workspace_id: str | None = None, status: str | None = None,
        capture_completeness: str | None = None, verification_status: str | None = None,
    ) -> dict[str, Any]:
        """Search history newest first. Use view=unlinked_calls for standalone calls."""
        try:
            if view == "traces":
                return store.list_traces(page_size, cursor, keyword=keyword, metric=metric, host_name=host_name,
                                         conversation_id=conversation_id, workspace_id=workspace_id, status=status,
                                         capture_completeness=capture_completeness, start_time=start_time,
                                         end_time=end_time, verification_status=verification_status)
            if view != "unlinked_calls":
                raise StructuredQueryError("INVALID_TRACE_VIEW", "Use unlinked_calls.")
            return store.standalone(page_size=page_size, cursor=cursor, start_time=start_time,
                                    end_time=end_time, call_id=call_id)
        except SemanticEngineError as exc:
            return exc.to_dict()

    @mcp.tool()
    def verify_claim(trace_id: str, claim_id: str, verification_scope: str = "full") -> dict[str, Any]:
        """Check stored evidence and record a new run. Scope is raw_value, calculation, display or full."""
        try:
            return store.verify_claim(trace_id, claim_id, verification_scope)
        except SemanticEngineError as exc:
            return exc.to_dict()

    @mcp.tool(annotations={"readOnlyHint": True})
    def trace_value(
        trace_id: str | None = None, binding_id: str | None = None, claim_id: str | None = None,
        answer_event_id: str | None = None, location: dict[str, Any] | None = None, value: Any = None,
        artifact_id: str | None = None, artifact_version: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a binding, claim or trace plus location/value, or artifact_id and location. Multiple matches return candidates."""
        try:
            return store.trace_value(trace_id, binding_id, claim_id, answer_event_id=answer_event_id,
                                     location=location, value=value, artifact_id=artifact_id,
                                     artifact_version=artifact_version)
        except SemanticEngineError as exc:
            return exc.to_dict()

    @mcp.tool(annotations={"readOnlyHint": True})
    def inspect_trace(
        trace_id: str, view: str = "summary", event_type: str | None = None,
        start_time: str | None = None, end_time: str | None = None,
        call_id: str | None = None, span_id: str | None = None,
        page_size: int = 100, cursor: str | None = None, artifact_id: str | None = None,
        download: bool = False, offset: int = 0,
    ) -> dict[str, Any]:
        """Read summary, timeline, decisions, calls, errors, queries, claims, artifacts, coverage or lineage.
        For artifact bytes pass artifact_id and download=true, repeating with next_offset. Filter by [start_time, end_time),
        type, call or span. Calls default to tool.started, errors to tool.failed.
        Repeat filters with next_cursor. Order follows ingestion sequence.
        """
        try:
            return store.inspect(
                trace_id, view, event_type=event_type, start_time=start_time, end_time=end_time,
                call_id=call_id, span_id=span_id, page_size=page_size, cursor=cursor,
                artifact_id=artifact_id, download=download, offset=offset,
            )
        except SemanticEngineError as exc:
            return exc.to_dict()


def business_tools(mcp: FastMCP, store: TraceStore, current: Callable[[], dict[str, Any]]) -> Callable:
    """Expose one optional context on business tools, keeping the workspace server-only."""
    def workspace_id(workspace: dict[str, Any]) -> str:
        return store.policy.workspace_id or fingerprint([
            workspace["model_path"], workspace["db_path"], str(workspace["sessions_dir"].resolve()),
        ])

    def tool(**options: Any) -> Callable:
        def register_tool(fn: Callable) -> Any:
            original = signature(fn, eval_str=True)
            params = [p for p in original.parameters.values() if p.name != "workspace"]
            params.append(Parameter("trace_context", Parameter.KEYWORD_ONLY, default=None,
                                    annotation=dict[str, Any] | None))
            public = original.replace(parameters=params)

            def traced(**kwargs: Any) -> dict[str, Any]:
                bound = public.bind(**kwargs)
                bound.apply_defaults()
                args = bound.arguments
                context = args.pop("trace_context")
                workspace = current().copy()
                call = Call(fn.__name__, workspace_id(workspace))

                def invoke() -> dict[str, Any]:
                    if "workspace" not in original.parameters:
                        return fn(**args)
                    workspace["frames"] = call.frames
                    if workspace["engine"] is not None:
                        # The active engine is shared. Attach the observer only to this invocation.
                        engine = copy(workspace["engine"])
                        call.queries.catalog_version = engine.catalog.version_hash
                        engine.queries = call.queries
                        engine.session_store = copy(engine.session_store)
                        engine.session_store.frames = call.frames
                        workspace["engine"] = engine
                    result = fn(workspace, **args)
                    if call.tool_name == "load_workspace" and result["ok"]:
                        call.workspace_id = workspace_id(workspace)
                    return result

                return store.run_call(call, args, context, invoke)

            traced.__name__ = fn.__name__
            traced.__doc__ = (fn.__doc__ or "") + (
                "\n\nOptional trace_context accepts W3C traceparent or trace_id, parent_span_id, host_tool_call_id, "
                "turn_id and correlation_id. Omit it for a standalone call. Check recording_status separately."
            )
            traced.__signature__ = public
            traced.__annotations__ = {p.name: p.annotation for p in params} | {"return": public.return_annotation}
            return mcp.tool(**options)(traced)
        return register_tool
    return tool
