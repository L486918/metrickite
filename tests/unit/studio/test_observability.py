"""Unit tests for Studio OpenTelemetry / Langfuse observability integration."""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, SpanContext, StatusCode, TraceFlags
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from metrickite_studio.agent import StudioDeps, TraceCapability, analyze
from metrickite_studio.agent.observability import (
    build_instrumentation_capability,
    configure_studio_observability,
    resolve_otlp_config,
    shutdown_studio_observability,
    studio_turn_span,
)
from metrickite_studio.services.turns import stream_turn
from metrickite_studio.services.workspace import Workspace

from tests.fixtures.studio_helpers import QUERY, make_deps


class _RecordingSpan(Span):
    def __init__(self, name: str, span_id: int, parent_span_id: int | None = None) -> None:
        self.name = name
        self.parent_span_id = parent_span_id
        self.attrs: dict[str, Any] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.status = None
        self._ctx = SpanContext(
            trace_id=0x1234567890ABCDEF1234567890ABCDEF,
            span_id=span_id,
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )

    def is_recording(self) -> bool:
        return True

    def set_attribute(self, key: str, value: Any) -> None:
        self.attrs[key] = value

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        self.attrs.update(attributes)

    def update_name(self, name: str) -> None:
        self.name = name

    def add_event(self, name: str, attributes: dict[str, Any] | None = None, timestamp: int | None = None) -> None:
        self.events.append((name, dict(attributes or {})))

    def record_exception(self, exception: BaseException, **kwargs: Any) -> None:
        self.events.append(("exception", {"type": type(exception).__name__, "message": str(exception)}))

    def set_status(self, status: Any, description: str | None = None) -> None:
        self.status = status

    def end(self, end_time: int | None = None) -> None:
        pass

    def get_span_context(self) -> SpanContext:
        return self._ctx


class _RecordingTracer:
    def __init__(self) -> None:
        self.spans: list[_RecordingSpan] = []

    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: Any):
        parent = trace.get_current_span()
        parent_ctx = parent.get_span_context() if parent is not None else None
        parent_id = parent_ctx.span_id if parent_ctx and parent_ctx.is_valid else None
        span = _RecordingSpan(name, len(self.spans) + 1, parent_span_id=parent_id)
        self.spans.append(span)
        with trace.use_span(span, end_on_exit=True):
            yield span


class _RecordingProvider:
    def __init__(self) -> None:
        self.tracer = _RecordingTracer()

    def get_tracer(self, *args: Any, **kwargs: Any) -> _RecordingTracer:
        return self.tracer


def _clear_otel_env(monkeypatch) -> None:
    for key in (
        "METRICKITE_OTEL_EXPORT_OTLP",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_HOST",
    ):
        monkeypatch.delenv(key, raising=False)


def test_resolve_otlp_config_langfuse_and_standard(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_otel_env(monkeypatch)

    # Empty env -> disabled
    assert resolve_otlp_config() == (None, None)
    assert build_instrumentation_capability() is None

    # Langfuse keys in workspace .env with default cloud host
    env_file = tmp_path / ".env"
    env_file.write_text("LANGFUSE_PUBLIC_KEY=pk-lf-123\nLANGFUSE_SECRET_KEY=sk-lf-456\n", encoding="utf-8")
    endpoint, headers = resolve_otlp_config()
    expected_auth = "Basic " + base64.b64encode(b"pk-lf-123:sk-lf-456").decode("ascii")
    assert endpoint == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    assert headers == {"Authorization": expected_auth}

    # Custom LANGFUSE_BASE_URL
    env_file.write_text(
        "LANGFUSE_PUBLIC_KEY=pk-lf-123\nLANGFUSE_SECRET_KEY=sk-lf-456\nLANGFUSE_BASE_URL=https://lf.local/\n",
        encoding="utf-8",
    )
    endpoint, headers = resolve_otlp_config()
    assert endpoint == "https://lf.local/api/public/otel/v1/traces"
    assert headers == {"Authorization": expected_auth}

    # Explicit disable toggle overrides Langfuse keys
    monkeypatch.setenv("METRICKITE_OTEL_EXPORT_OTLP", "0")
    assert resolve_otlp_config() == (None, None)
    monkeypatch.delenv("METRICKITE_OTEL_EXPORT_OTLP")

    # Standard OTEL_EXPORTER_OTLP_ENDPOINT appends /v1/traces and decodes headers
    env_file.unlink()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com/api/public/otel/")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Basic%20abc123,X-Env=dev")
    endpoint, headers = resolve_otlp_config()
    assert endpoint == "https://otel.example.com/api/public/otel/v1/traces"
    assert headers == {"Authorization": "Basic abc123", "X-Env": "dev"}

    # Already ending with /v1/traces is preserved
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com/v1/traces")
    endpoint, _ = resolve_otlp_config()
    assert endpoint == "https://otel.example.com/v1/traces"

    # OTEL_EXPORTER_OTLP_TRACES_ENDPOINT is used verbatim
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://collector.local/custom/traces")
    endpoint, _ = resolve_otlp_config()
    assert endpoint == "https://collector.local/custom/traces"


def test_studio_end_to_end_genai_and_evidence_span_tree(
    tmp_path, model_yaml_path, warehouse_db, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_otel_env(monkeypatch)
    provider = _RecordingProvider()
    monkeypatch.setattr("metrickite.observability.spans.trace.get_tracer", lambda _name: provider.tracer)

    ws = Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions")
    events: list[tuple[str, dict[str, Any]]] = []
    step = 0

    def model(messages, info):
        nonlocal step
        step += 1
        if step == 1:
            return ModelResponse(parts=[ToolCallPart("query_metrics", QUERY)])
        # Attempt 0 fails strict unbound literal check; attempt 1 succeeds degraded=True.
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "template": "本期 {a}，估计 88",
                        "bindings": [{"token": "a", "frame_id": "f_001", "column": "gross_sales", "row": 0}],
                    },
                )
            ]
        )

    async def run():
        deps = await make_deps(ws, events)
        db = deps.observer.db
        thread = (await db.threads())[0]
        mid = deps.observer.message_id
        try:
            chunks = [
                chunk
                async for chunk in stream_turn(
                    db=db,
                    active=set(),
                    agent_model=FunctionModel(model),
                    ws=ws,
                    thread=thread,
                    message_id=mid,
                    prompt="7月销售额是多少？",
                    mode="strict",
                    prior=[],
                    tracer_provider=provider,
                )
            ]
            assert any("answer_final" in chunk for chunk in chunks)
            return thread, mid
        finally:
            await db.close()

    thread, mid = asyncio.run(run())
    spans = provider.tracer.spans
    by_name: dict[str, list[_RecordingSpan]] = {}
    for span in spans:
        by_name.setdefault(span.name, []).append(span)

    turn_span = by_name["metrickite.studio.turn"][0]
    assert turn_span.attrs["langfuse.session.id"] == thread["id"]
    assert turn_span.attrs["metrickite.message_id"] == mid
    assert turn_span.attrs["metrickite.delivery_mode"] == "strict"
    assert turn_span.attrs["metrickite.degraded"] is True
    assert turn_span.attrs["metrickite.has_llm_numbers"] is True
    assert turn_span.attrs["metrickite.delivery_verified"] is False
    assert turn_span.attrs["metrickite.evidence_ids"]
    assert turn_span.attrs["langfuse.trace.input"] == "7月销售额是多少？"
    assert "本期 {a}" in turn_span.attrs["langfuse.trace.output"]

    assert "invoke_agent metrickite-studio" in by_name
    chat_spans = [s for s in spans if s.name.startswith("chat ")]
    assert len(chat_spans) >= 2
    assert all("gen_ai.request.model" in s.attrs for s in chat_spans)

    tool_span = by_name["execute_tool query_metrics"][0]
    assert tool_span.attrs["metrickite.frame_id"] == "f_001"
    assert tool_span.attrs["metrickite.evidence_id"].startswith("ev_")
    assert "SELECT" in tool_span.attrs["metrickite.compiled_sql"].upper()
    assert tool_span.attrs["metrickite.metrics"] == ["gross_sales"]

    duckdb_spans = by_name["metrickite.duckdb_query"]
    assert duckdb_spans
    assert duckdb_spans[0].attrs["db.system"] == "duckdb"
    assert "SELECT" in duckdb_spans[0].attrs["db.statement"].upper()
    assert duckdb_spans[0].parent_span_id == tool_span.get_span_context().span_id

    val_spans = by_name["metrickite.studio.validate_answer"]
    assert len(val_spans) == 2
    assert val_spans[0].attrs["metrickite.validation.ok"] is False
    assert val_spans[0].attrs["metrickite.validation.will_retry"] is True
    assert "未绑定数字" in val_spans[0].attrs["metrickite.validation.error"]
    assert val_spans[0].status.status_code == StatusCode.ERROR
    assert val_spans[1].attrs["metrickite.validation.ok"] is True
    assert val_spans[1].attrs["metrickite.delivery_verified"] is False


def test_configure_studio_observability_passes_service_endpoint_and_headers(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_otel_env(monkeypatch)
    (tmp_path / ".env").write_text(
        "LANGFUSE_PUBLIC_KEY=pk-lf-test\n"
        "LANGFUSE_SECRET_KEY=sk-lf-test\n"
        "LANGFUSE_BASE_URL=https://lf.example.com\n",
        encoding="utf-8",
    )

    import metrickite.observability.otlp as otlp

    captured: dict[str, Any] = {}
    installed: list[Any] = []
    shut_down: list[bool] = []

    class _FakeExporter:
        def __init__(self, *, endpoint=None, headers=None, **kwargs):
            captured["endpoint"] = endpoint
            captured["headers"] = headers

        def export(self, spans):
            return None

        def shutdown(self):
            shut_down.append(True)

        def force_flush(self, timeout_millis=30000):
            return True

    monkeypatch.setattr(otlp, "OTLPSpanExporter", _FakeExporter)
    monkeypatch.setattr(otlp.trace, "get_tracer_provider", lambda: trace.NoOpTracerProvider())
    monkeypatch.setattr(otlp.trace, "set_tracer_provider", lambda p: installed.append(p))

    provider = configure_studio_observability()
    try:
        assert provider is not None and installed == [provider]
        assert provider.resource.attributes["service.name"] == "metrickite-studio"
        assert captured["endpoint"] == "https://lf.example.com/api/public/otel/v1/traces"
        expected_auth = "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-test").decode("ascii")
        assert captured["headers"] == {"Authorization": expected_auth}
    finally:
        shutdown_studio_observability(provider)
    assert shut_down == [True]


def test_noop_when_otel_not_configured(tmp_path, model_yaml_path, warehouse_db, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_otel_env(monkeypatch)
    assert build_instrumentation_capability() is None

    events: list[tuple[str, dict[str, Any]]] = []

    def model(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"template": "无数据"})])

    async def run():
        deps = await make_deps(Workspace(model_yaml_path, warehouse_db, tmp_path / "sessions"), events)
        try:
            with studio_turn_span(
                thread_id="t1",
                session_id=deps.session_id,
                message_id=deps.observer.message_id,
                mode="strict",
                prompt="hi",
            ):
                result = await analyze("hi", deps, model=FunctionModel(model))
            assert result["template"] == "无数据"
        finally:
            await deps.observer.db.close()

    asyncio.run(run())
