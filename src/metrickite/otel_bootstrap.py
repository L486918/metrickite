"""Optional OpenTelemetry SDK bootstrap for MCP deployments.

MetricKite itself only requires ``opentelemetry-api``.  Importing this module
is the deployment's explicit opt-in to export the existing domain spans via a
standard OTLP endpoint such as Langfuse.  Credentials and filtering stay in
OTEL_* environment variables and never enter source control.
"""

from __future__ import annotations

import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter


def configure_default_otlp_exporter() -> None:
    """Install one SDK provider unless a host already installed one."""
    current = trace.get_tracer_provider()
    if current.__class__.__module__.startswith("opentelemetry.sdk."):
        return
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
    if not endpoint:
        return
    resource = Resource.create({"service.name": "metrickite-mcp"})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
