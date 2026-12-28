"""Minimal OpenTelemetry enrichment for MetricKite MCP tools and DuckDB queries.

Zero extra dependencies: reuses `opentelemetry-api` shipped with FastMCP.
When no OTel SDK/exporter is configured, all span operations are pure no-ops.
When an upstream Harness or `opentelemetry-instrument` exports to Langfuse / OTLP,
FastMCP extracts SEP-414 `_meta.traceparent` and this module attaches domain attributes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
import os
from typing import Any, Callable

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

_TRACER_NAME = "metrickite"
_SCALAR_FIELDS = (
    "session_id",
    "frame_id",
    "catalog_version",
    "row_count",
    "returned_row_count",
    "matched_row_count",
    "frame_complete",
    "result_complete",
    "limit_truncated",
    "preview_truncated",
    "export_file",
    "report_file",
    "citation",
    "failure_stage",
)


def _record_sql_enabled() -> bool:
    return os.getenv("METRICKITE_OTEL_RECORD_SQL", "1") != "0"


def classify_failure_stage(tool_name: str, result: dict[str, Any]) -> str:
    code = result.get("code")
    if code == "NO_MODEL_LOADED" or tool_name == "load_workspace":
        return "workspace"
    if result.get("error_type") == "StructuredQueryError" or tool_name == "validate_model":
        return "validation"
    if tool_name in {"get_frame", "inspect_session"}:
        return "frame_read"
    return "execution"


def enrich_tool_span(tool_name: str, result: Any) -> None:
    span = trace.get_current_span()
    if span is None or not span.is_recording():
        return
    span.set_attribute("metrickite.tool_name", tool_name)
    if not isinstance(result, dict):
        return
    ok = bool(result.get("ok"))
    span.set_attribute("metrickite.ok", ok)
    for field in _SCALAR_FIELDS:
        value = result.get(field)
        if isinstance(value, (bool, int, float, str)):
            span.set_attribute(f"metrickite.{field}", value)
    if _record_sql_enabled():
        compiled_sql = result.get("compiled_sql")
        if isinstance(compiled_sql, str) and compiled_sql:
            span.set_attribute("metrickite.compiled_sql", compiled_sql)
        query = result.get("query")
        if isinstance(query, dict) and isinstance(query.get("metrics"), list):
            metrics = [m for m in query["metrics"] if isinstance(m, str)]
            if metrics:
                span.set_attribute("metrickite.metrics", metrics)
    evidence_ids = result.get("evidence_ids")
    if isinstance(evidence_ids, list):
        values = [value for value in evidence_ids if isinstance(value, str) and value]
        if values:
            span.set_attribute("metrickite.evidence_ids", values)
    evidence = result.get("evidence")
    if isinstance(evidence, dict):
        evidence_id = evidence.get("evidence_id")
        if isinstance(evidence_id, str) and evidence_id:
            span.set_attribute("metrickite.evidence_id", evidence_id)
        traceability = evidence.get("traceability")
        if isinstance(traceability, str) and traceability:
            span.set_attribute("metrickite.traceability", traceability)
        for field in ("data_version", "content_hash"):
            value = evidence.get(field)
            if isinstance(value, str) and value:
                span.set_attribute(f"metrickite.{field}", value)
        if evidence.get("evidence_complete") is not None:
            span.set_attribute("metrickite.evidence_complete", bool(evidence["evidence_complete"]))
    review = result.get("delivery_review")
    if isinstance(review, dict):
        answer_id = review.get("answer_id")
        if isinstance(answer_id, str) and answer_id:
            span.set_attribute("metrickite.answer_id", answer_id)
        answer_hash = review.get("answer_hash")
        if isinstance(answer_hash, str) and answer_hash:
            span.set_attribute("metrickite.answer_hash", answer_hash)
        review_evidence_ids = review.get("evidence_ids")
        if isinstance(review_evidence_ids, list):
            values = [value for value in review_evidence_ids if isinstance(value, str) and value]
            if values:
                span.set_attribute("metrickite.evidence_ids", values)
        langfuse_attributes = review.get("langfuse_attributes")
        if isinstance(langfuse_attributes, dict):
            for key in (
                "metrickite.has_llm_numbers", "metrickite.evidence_ids", "metrickite.warnings_complete",
                "metrickite.delivery_verified",
            ):
                value = langfuse_attributes[key]
                if key == "metrickite.evidence_ids":
                    if isinstance(value, list):
                        values = [item for item in value if isinstance(item, str) and item]
                        if values:
                            span.set_attribute(key, values)
                elif isinstance(value, bool):
                    span.set_attribute(key, value)
        gaps = result.get("delivery_gaps")
        if gaps:
            span.set_attribute("metrickite.delivery_gap_count", len(gaps))
            span.set_attribute("metrickite.delivery_gaps", gaps)
    if not ok:
        code = str(result.get("code") or "TOOL_EXECUTION_FAILED")
        span.set_attribute("metrickite.error_code", code)
        span.set_status(Status(StatusCode.ERROR, code))


@contextmanager
def duckdb_query_span(
    sql: str,
    *,
    statement_type: str = "main",
    catalog_version: str | None = None,
    evidence_id: str | None = None,
    metrics: list[str] | None = None,
    data_version: str | None = None,
) -> Iterator[None]:
    tracer = trace.get_tracer(_TRACER_NAME)
    with tracer.start_as_current_span("metrickite.duckdb_query") as span:
        if span.is_recording():
            span.set_attribute("db.system", "duckdb")
            span.set_attribute("metrickite.statement_type", statement_type)
            if catalog_version:
                span.set_attribute("metrickite.catalog_version", catalog_version)
            if evidence_id:
                span.set_attribute("metrickite.evidence_id", evidence_id)
            if metrics:
                span.set_attribute("metrickite.metrics", metrics)
            if data_version:
                span.set_attribute("metrickite.data_version", data_version)
            if _record_sql_enabled():
                span.set_attribute("db.statement", sql)
        try:
            yield
        except Exception as exc:
            if span.is_recording():
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def observed_tool(mcp: Any) -> Callable[..., Any]:
    """Register an MCP tool that enriches the active span and tags failure_stage on errors."""

    def decorator(**options: Any) -> Callable[[Callable[..., Any]], Any]:
        def register(fn: Callable[..., Any]) -> Any:
            @wraps(fn)
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                result = fn(*args, **kwargs)
                if isinstance(result, dict) and result.get("ok") is False:
                    result.setdefault("failure_stage", classify_failure_stage(fn.__name__, result))
                enrich_tool_span(fn.__name__, result)
                return result

            return mcp.tool(**options)(wrapped)

        return register

    return decorator
