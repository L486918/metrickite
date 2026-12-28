"""Tests for offline inspect_session, failure_stage tagging, and minimal OTel enrichment."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path

from fastmcp import Client
from opentelemetry.trace import INVALID_SPAN_CONTEXT, StatusCode

from metrickite import observability
from metrickite.mcp_server.server import create_mcp_server


class _FakeSpan:
    def __init__(self, name: str) -> None:
        self.name = name
        self.attrs: dict = {}
        self.status = None

    def is_recording(self) -> bool:
        return True

    def set_attribute(self, key: str, value) -> None:
        self.attrs[key] = value

    def set_status(self, status) -> None:
        self.status = status


class _FakeTracer:
    def __init__(self) -> None:
        self.spans: list[_FakeSpan] = []

    @contextmanager
    def start_as_current_span(self, name: str):
        span = _FakeSpan(name)
        self.spans.append(span)
        yield span


def test_offline_inspect_session_and_failure_stages(
    model_yaml_path: Path,
    warehouse_db: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    sessions_dir = tmp_path / "sessions"

    async def _run() -> None:
        async with Client(
            create_mcp_server(model_path=model_yaml_path, db_path=warehouse_db, sessions_dir=sessions_dir)
        ) as client:
            q = (
                await client.call_tool(
                    "query_metrics",
                    {
                        "metrics": ["fulfillment_rate"],
                        "dimensions": ["dim_store.region"],
                        "start_date": "2026-07-01",
                        "end_date": "2026-08-01",
                    },
                )
            ).data
            assert q["ok"] is True
            sid, fid = q["session_id"], q["frame_id"]
            for token in (sid, fid, "catalog=", "rows=", "preview_truncated=", "limit_truncated="):
                assert token in q["citation"]

            tools = {t.name: t.description or "" for t in await client.list_tools()}
            for name in ("query_metrics", "compare_periods", "breakdown_contribution", "get_frame"):
                assert "citation" in tools[name]
            assert "sessions_dir" in tools["load_workspace"]

            bad = (await client.call_tool("query_metrics", {"metrics": ["no_such_metric"]})).data
            assert bad["ok"] is False and bad["failure_stage"] == "validation"

        # Standby server with no model or database can still inspect frozen SQL and definitions.
        async with Client(create_mcp_server(sessions_dir=sessions_dir)) as client:
            standby_err = (await client.call_tool("query_metrics", {"metrics": ["fulfillment_rate"]})).data
            assert standby_err["ok"] is False and standby_err["failure_stage"] == "workspace"

            missing_frame = (
                await client.call_tool("inspect_session", {"session_id": sid, "frame_id": "f_999"})
            ).data
            assert missing_frame["ok"] is False and missing_frame["failure_stage"] == "frame_read"

            listing = (await client.call_tool("inspect_session", {"session_id": sid})).data
            assert listing["ok"] is True and listing["frame_count"] == 1
            assert listing["frames"][0]["frame_id"] == fid
            assert listing["frames"][0]["frame_complete"] is True

            detail = (await client.call_tool("inspect_session", {"session_id": sid, "frame_id": fid})).data
            assert detail["ok"] is True
            for token in (sid, fid, "catalog=", "rows=", "preview_truncated=", "limit_truncated="):
                assert token in detail["citation"]
            assert "SELECT" in detail["compiled_sql"].upper()
            assert detail["catalog_version"].startswith("sha256:")
            metrics_scope = detail["business_scope"]["metrics"]
            assert "fulfillment_rate" in metrics_scope
            assert metrics_scope["fulfillment_rate"]["dependencies"]

            frame = (await client.call_tool("get_frame", {"session_id": sid, "frame_id": fid})).data
            assert frame["ok"] is True
            for token in (sid, fid, "catalog=", "rows=", "preview_truncated=", "limit_truncated="):
                assert token in frame["citation"]

    asyncio.run(_run())


def test_otel_span_enrichment_and_sql_toggle(monkeypatch) -> None:
    span = _FakeSpan("tool.query_metrics")
    tracer = _FakeTracer()
    monkeypatch.setattr(observability.trace, "get_current_span", lambda *args, **kwargs: span)
    monkeypatch.setattr(observability.trace, "get_tracer", lambda _name: tracer)

    payload = {
        "ok": True,
        "session_id": "s_1",
        "frame_id": "f_001",
        "catalog_version": "sha256:abc",
        "row_count": 356,
        "returned_row_count": 50,
        "frame_complete": True,
        "limit_truncated": False,
        "preview_truncated": True,
        "citation": "session=s_1 / frame=f_001 | catalog=sha256:abc | rows=50/356 (preview_truncated=true, limit_truncated=false)",
        "evidence": {
            "evidence_id": "ev_1",
            "traceability": "metrickite",
            "data_version": "sha256:data",
            "content_hash": "sha256:content",
            "evidence_complete": True,
        },
        "compiled_sql": "SELECT 1",
        "query": {"metrics": ["receipts"]},
    }
    monkeypatch.delenv("METRICKITE_OTEL_RECORD_SQL", raising=False)
    observability.enrich_tool_span("query_metrics", payload)
    assert span.attrs["metrickite.session_id"] == "s_1"
    assert span.attrs["metrickite.frame_id"] == "f_001"
    assert span.attrs["metrickite.citation"] == payload["citation"]
    assert span.attrs["metrickite.compiled_sql"] == "SELECT 1"
    assert span.attrs["metrickite.metrics"] == ["receipts"]
    assert span.attrs["metrickite.evidence_id"] == "ev_1"
    assert span.attrs["metrickite.traceability"] == "metrickite"
    assert span.attrs["metrickite.data_version"] == "sha256:data"
    assert span.attrs["metrickite.content_hash"] == "sha256:content"
    assert span.attrs["metrickite.evidence_complete"] is True

    with observability.duckdb_query_span("SELECT 42", statement_type="main", catalog_version="sha256:abc"):
        pass
    assert tracer.spans[0].attrs["db.system"] == "duckdb"
    assert tracer.spans[0].attrs["db.statement"] == "SELECT 42"

    # Toggle off SQL recording
    span2 = _FakeSpan("tool.query_metrics")
    monkeypatch.setattr(observability.trace, "get_current_span", lambda *args, **kwargs: span2)
    monkeypatch.setenv("METRICKITE_OTEL_RECORD_SQL", "0")
    observability.enrich_tool_span("query_metrics", {"ok": False, "code": "UNKNOWN_METRIC", "compiled_sql": "SECRET"})
    assert "metrickite.compiled_sql" not in span2.attrs
    assert span2.attrs["metrickite.error_code"] == "UNKNOWN_METRIC"
    assert span2.status.status_code == StatusCode.ERROR

    with observability.duckdb_query_span("SECRET SQL"):
        pass
    assert "db.statement" not in tracer.spans[1].attrs


def test_real_mcp_evidence_attributes_and_noop_isolation(
    model_yaml_path: Path,
    warehouse_db: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    sessions = tmp_path / "sessions"

    class Recorder:
        def __init__(self):
            self.attributes = {}

        def get_span_context(self):
            return INVALID_SPAN_CONTEXT

        def is_recording(self):
            return True

        def set_attribute(self, key, value):
            self.attributes[key] = value

        def set_status(self, status):
            pass

    recorder = Recorder()
    monkeypatch.setattr(observability.trace, "get_current_span", lambda *args, **kwargs: recorder)

    async def run():
        async with Client(create_mcp_server(model_yaml_path, warehouse_db, sessions)) as client:
            result = (
                await client.call_tool("query_metrics", {
                    "metrics": ["fulfillment_rate"], "dimensions": ["dim_store.region"],
                    "start_date": "2026-07-01", "end_date": "2026-08-01",
                })
            ).data
            assert result["ok"] is True
            assert recorder.attributes["metrickite.evidence_id"] == result["evidence"]["evidence_id"]
            assert recorder.attributes["metrickite.session_id"] == result["session_id"]
            assert recorder.attributes["metrickite.frame_id"] == result["frame_id"]
            assert recorder.attributes["metrickite.catalog_version"] == result["catalog_version"]
            assert recorder.attributes["metrickite.data_version"] == result["evidence"]["data_version"]
            assert recorder.attributes["metrickite.traceability"] == "metrickite"
            assert recorder.attributes["metrickite.metrics"] == ["fulfillment_rate"]
            assert recorder.attributes["metrickite.evidence_complete"] is True

        offline = Recorder()
        monkeypatch.setattr(observability.trace, "get_current_span", lambda *args, **kwargs: offline)
        async with Client(create_mcp_server(sessions_dir=sessions)) as client:
            frame = (
                await client.call_tool("get_frame", {
                    "session_id": result["session_id"], "frame_id": result["frame_id"],
                })
            ).data
            assert frame["ok"] is True
            assert offline.attributes["metrickite.evidence_id"] == result["evidence"]["evidence_id"]

    asyncio.run(run())
