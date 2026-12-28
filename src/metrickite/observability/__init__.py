"""Zero-dependency OpenTelemetry enrichment for MetricKite tools and DuckDB queries."""

from opentelemetry import trace

from metrickite.observability.spans import (
    classify_failure_stage,
    duckdb_query_span,
    enrich_tool_span,
    observed_tool,
)

__all__ = [
    "classify_failure_stage",
    "duckdb_query_span",
    "enrich_tool_span",
    "observed_tool",
    "trace",
]
