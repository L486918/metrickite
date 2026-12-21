import asyncio

from fastmcp import Client

from tests.test_trace_otel import receiver
from tests.test_trace_policy import call
from tests.test_trace_value import ledger, query, amount


def configure(monkeypatch, base):
    monkeypatch.delenv("METRICKITE_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("METRICKITE_LANGFUSE_ENABLED", "1")
    monkeypatch.setenv("LANGFUSE_BASE_URL", base)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "synthetic")
    monkeypatch.setenv("LANGFUSE_PROJECT_ID", "sandbox")


def attributes(span):
    return {a["key"]: a["value"]["stringValue"] for a in span["attributes"]}


def test_langfuse_mapping_and_opt_out(tmp_path, monkeypatch):
    async def run():
        with receiver() as (base, packets):
            configure(monkeypatch, base)
            async with Client(ledger(tmp_path)) as c:
                tid = (await call(c, "start_trace", question="sensitive question"))["trace_id"]
                args = dict(trace_context={"trace_id": tid})
                for metric in ("private_metric", "receipts", "receipts"):
                    reply = await call(c, "query_metrics", metrics=[metric], **args)
                    assert reply["export_status"] == "exported"
                await call(c, "inspect_trace", trace_id=tid)
                await call(c, "list_traces")
                await call(c, "finish_trace", trace_id=tid, status="completed")
                assert len(packets) == 4
                for path, headers, spans in packets:
                    assert path == "/api/public/otel/v1/traces"
                    assert headers["Authorization"] == "Bearer synthetic"
                    assert headers["langfuse-project-id"] == "sandbox" and headers["x-langfuse-ingestion-version"] == "4"
                    assert all(s["traceId"] == tid for s in spans)
                    assert not any(x in str(spans) for x in ("sensitive", "receipts", "private_metric", "SELECT", "synthetic"))
                assert attributes(packets[0][2][0])["metrickite.failure_stage"] == "validation"
                tool, sql = packets[2][2][:2]
                assert attributes(tool)["metrickite.occurrence"] == "2"
                assert attributes(tool)["metrickite.call_id"] == reply["call_id"]
                assert tool["spanId"] == reply["span_id"] == sql["parentSpanId"]
                assert float(attributes(sql)["metrickite.duration_ms"]) >= 0
                monkeypatch.setenv("METRICKITE_LANGFUSE_ENABLED", "0")
                await query(c)
                assert len(packets) == 4
    asyncio.run(run())


def test_langfuse_failure_keeps_local_evidence(tmp_path, monkeypatch):
    async def run():
        with receiver(503) as (base, packets):
            configure(monkeypatch, base)
            async with Client(ledger(tmp_path)) as c:
                tid, ref = await query(c)
                await call(c, "finish_trace", trace_id=tid, status="completed", answer="12,345.67", **amount(ref))
                assert (await call(c, "trace_value", binding_id="ba"))["evidence"][0]["cells"]["receipts"] == "12345.67"
                assert len(packets) == 2
                monkeypatch.delenv("LANGFUSE_PROJECT_ID")
                result = await call(c, "query_metrics", metrics=["receipts"])
                assert result["ok"] and result["export_status"] == "invalid_configuration"
                assert result["recording_status"] == "recorded" and len(packets) == 2
    asyncio.run(run())
