"""Optional OpenTelemetry SDK bootstrap for MCP deployments.

MetricKite itself only requires ``opentelemetry-api``. Importing this module
is the deployment's explicit opt-in to export the existing domain spans via a
standard OTLP endpoint such as Langfuse. Credentials and filtering stay in
OTEL_* environment variables and never enter source control.
"""

from __future__ import annotations

from collections.abc import Mapping
import os

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def configure_default_otlp_exporter(
    *,
    service_name: str = "metrickite-mcp",
    endpoint: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> TracerProvider | None:
    """Install one SDK provider unless a host already installed one."""
    current = trace.get_tracer_provider()
    if current.__class__.__module__.startswith("opentelemetry.sdk."):
        return None
    if endpoint:
        exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers)
    elif os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        exporter = OTLPSpanExporter(headers=headers)
    else:
        return None
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider
