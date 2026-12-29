"""OpenTelemetry + Langfuse observability helpers for MetricKite Studio.

Uses PydanticAI's built-in ``Instrumentation`` capability to emit standard
OpenTelemetry GenAI semantic convention spans (``invoke_agent``, ``chat``,
``execute_tool``) and enriches the same trace tree with MetricKite session,
validation, and evidence attributes. When no OTLP/Langfuse endpoint is
configured, everything stays a zero-overhead no-op.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
import logging
import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from dotenv import dotenv_values
from opentelemetry import trace
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.models.instrumented import InstrumentationSettings

logger = logging.getLogger(__name__)

_TRACER_NAME = "metrickite.studio"
_DEFAULT_LANGFUSE_BASE_URL = "https://cloud.langfuse.com"


def _load_env_file() -> dict[str, str | None]:
    env_path = Path.cwd() / ".env"
    if not env_path.is_file():
        return {}
    try:
        return dotenv_values(env_path, interpolate=False, encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return {}


def _setting(name: str, file_values: dict[str, str | None] | None = None) -> str:
    values = _load_env_file() if file_values is None else file_values
    file_val = (values.get(name) or "").strip()
    if file_val:
        return file_val
    return (os.getenv(name) or "").strip()


def _parse_otlp_headers(raw: str) -> dict[str, str] | None:
    headers: dict[str, str] = {}
    for entry in raw.split(","):
        item = entry.strip()
        if not item or "=" not in item:
            continue
        key, value = item.split("=", 1)
        key = key.strip()
        if key:
            headers[key] = unquote(value.strip())
    return headers or None


def resolve_otlp_config() -> tuple[str | None, dict[str, str] | None]:
    """Resolve OTLP trace endpoint and headers from workspace ``.env`` or env vars.

    Precedence:
    1. ``METRICKITE_OTEL_EXPORT_OTLP=0`` disables export.
    2. Standard ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` / ``OTEL_EXPORTER_OTLP_ENDPOINT``.
    3. Langfuse convenience keys (``LANGFUSE_PUBLIC_KEY`` + ``LANGFUSE_SECRET_KEY``).
    """
    env = _load_env_file()
    if _setting("METRICKITE_OTEL_EXPORT_OTLP", env) == "0":
        return None, None

    headers_raw = _setting("OTEL_EXPORTER_OTLP_HEADERS", env)
    headers = _parse_otlp_headers(headers_raw) if headers_raw else None

    traces_endpoint = _setting("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", env)
    if traces_endpoint:
        return traces_endpoint, headers

    base_endpoint = _setting("OTEL_EXPORTER_OTLP_ENDPOINT", env)
    if base_endpoint:
        ep = base_endpoint.rstrip("/")
        if not ep.endswith("/v1/traces"):
            ep = f"{ep}/v1/traces"
        return ep, headers

    public_key = _setting("LANGFUSE_PUBLIC_KEY", env)
    secret_key = _setting("LANGFUSE_SECRET_KEY", env)
    if public_key and secret_key:
        host = (
            _setting("LANGFUSE_BASE_URL", env)
            or _setting("LANGFUSE_HOST", env)
            or _DEFAULT_LANGFUSE_BASE_URL
        ).rstrip("/")
        endpoint = f"{host}/api/public/otel/v1/traces"
        token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
        return endpoint, {"Authorization": f"Basic {token}"}

    return None, None


def configure_studio_observability() -> Any | None:
    """Install the default OTLP SDK provider when configured via env or ``.env``."""
    endpoint, headers = resolve_otlp_config()
    if not endpoint:
        return None
    try:
        from metrickite.observability.otlp import configure_default_otlp_exporter
    except ImportError:
        logger.warning(
            "OTLP/Langfuse endpoint is configured, but OpenTelemetry SDK packages are missing. "
            "Install `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` "
            "(e.g. `uv sync --extra studio`)."
        )
        return None
    service_name = _setting("OTEL_SERVICE_NAME") or "metrickite-studio"
    return configure_default_otlp_exporter(
        service_name=service_name,
        endpoint=endpoint,
        headers=headers,
    )


def shutdown_studio_observability(provider: Any | None) -> None:
    """Flush and shut down an SDK TracerProvider created during Studio lifespan."""
    if provider is not None:
        shutdown = getattr(provider, "shutdown", None)
        if callable(shutdown):
            shutdown()


def is_otel_active(tracer_provider: Any | None = None) -> bool:
    """Return True when an explicit or non-noop global TracerProvider is installed."""
    if tracer_provider is not None:
        return True
    current = trace.get_tracer_provider()
    return not isinstance(current, (trace.NoOpTracerProvider, trace.ProxyTracerProvider))


def include_content_enabled() -> bool:
    """Whether prompts/completions should be attached to OTel/Langfuse spans."""
    return _setting("METRICKITE_OTEL_INCLUDE_CONTENT") != "0"


def build_instrumentation_capability(
    *, tracer_provider: Any | None = None
) -> Instrumentation | None:
    """Create PydanticAI's ``Instrumentation`` capability only when OTel is active."""
    if not is_otel_active(tracer_provider):
        return None
    env = _load_env_file()
    include_content = _setting("METRICKITE_OTEL_INCLUDE_CONTENT", env) != "0"
    include_message_history = _setting("METRICKITE_OTEL_INCLUDE_HISTORY", env) != "0"
    include_model_request_parameters = _setting("METRICKITE_OTEL_INCLUDE_MODEL_PARAMS", env) == "1"
    version: Literal[5, 6] = 6 if _setting("METRICKITE_OTEL_GENAI_VERSION", env) == "6" else 5
    return Instrumentation(
        InstrumentationSettings(
            tracer_provider=tracer_provider,
            include_content=include_content,
            include_message_history=include_message_history,
            include_model_request_parameters=include_model_request_parameters,
            version=version,
        )
    )


def _get_tracer(tracer_provider: Any | None) -> Any:
    if tracer_provider is not None:
        return tracer_provider.get_tracer(_TRACER_NAME)
    return trace.get_tracer(_TRACER_NAME)


def record_answer_delivery_attributes(span: Any, answer: dict[str, Any]) -> None:
    """Attach MetricKite evidence verification attributes to a span."""
    if span is None or not span.is_recording():
        return
    citations = answer.get("citations") or []
    tables = answer.get("tables") or []
    degraded = bool(answer.get("degraded"))
    has_llm_numbers = any(c.get("source") == "llm" for c in citations)
    evidence_ids = list(
        dict.fromkeys(
            eid
            for c in citations
            if isinstance((eid := c.get("evidence_id")), str) and eid
        )
    )
    frame_ids = list(
        dict.fromkeys(
            [c["frame_id"] for c in citations if isinstance(c.get("frame_id"), str)]
            + [t["frame_id"] for t in tables if isinstance(t.get("frame_id"), str)]
        )
    )
    span.set_attribute("metrickite.degraded", degraded)
    span.set_attribute("metrickite.has_llm_numbers", has_llm_numbers)
    span.set_attribute("metrickite.delivery_verified", not degraded)
    span.set_attribute("metrickite.citation_count", len(citations))
    span.set_attribute("metrickite.table_count", len(tables))
    if evidence_ids:
        span.set_attribute("metrickite.evidence_ids", evidence_ids)
    if frame_ids:
        span.set_attribute("metrickite.frame_ids", frame_ids)


@contextmanager
def studio_turn_span(
    *,
    thread_id: str,
    session_id: str,
    message_id: str,
    mode: str,
    prompt: str,
    workspace_id: str | None = None,
    tracer_provider: Any | None = None,
) -> Iterator[Any]:
    """Root span for one Studio conversation turn, compatible with Langfuse sessions."""
    tracer = _get_tracer(tracer_provider)
    with tracer.start_as_current_span("metrickite.studio.turn") as span:
        if span.is_recording():
            span.set_attribute("langfuse.session.id", thread_id)
            span.set_attribute("langfuse.trace.name", "metrickite.studio.turn")
            span.set_attribute("metrickite.thread_id", thread_id)
            span.set_attribute("metrickite.session_id", session_id)
            span.set_attribute("metrickite.message_id", message_id)
            span.set_attribute("metrickite.delivery_mode", mode)
            span.set_attribute("metrickite.prompt_length", len(prompt))
            if workspace_id:
                span.set_attribute("metrickite.workspace_id", workspace_id)
            if include_content_enabled():
                span.set_attribute("langfuse.trace.input", prompt)
        yield span


@contextmanager
def validation_span(
    *,
    retry: int,
    max_retries: int,
    mode: str,
    tracer_provider: Any | None = None,
) -> Iterator[Any]:
    """Child span covering ``resolve_answer`` guardrail checks per output attempt."""
    tracer = _get_tracer(tracer_provider)
    with tracer.start_as_current_span("metrickite.studio.validate_answer") as span:
        if span.is_recording():
            span.set_attribute("metrickite.validation.retry", retry)
            span.set_attribute("metrickite.validation.max_retries", max_retries)
            span.set_attribute("metrickite.delivery_mode", mode)
        yield span
