import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

from fastmcp import Client

from tests.test_trace_policy import call, TracePolicy, server
from tests.test_trace_value import ledger, query


@contextmanager
def receiver(status=200):
    requests = []

    class Collect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers, data["resourceSpans"][0]["scopeSpans"][0]["spans"]))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"{}")

    with ThreadingHTTPServer(("127.0.0.1", 0), Collect) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", requests
        finally:
            http.shutdown()
            thread.join()


def test_otlp_call_tree_and_standalone(tmp_path, monkeypatch):
    async def run():
        with receiver() as (url, packets):
            monkeypatch.setenv("METRICKITE_OTLP_ENDPOINT", url + "/v1/traces")
            async with Client(ledger(tmp_path)) as c:
                tid, parent = "a" * 32, "b" * 16
                root = await call(c, "start_trace", question="sensitive", traceparent=f"00-{tid}-{parent}-01")
                assert root["trace_id"] == tid
                sid = root["root_span_id"]
                result = await call(c, "query_metrics", metrics=["receipts"],
                                    trace_context={"traceparent": f"00-{tid}-{sid}-01"})
                assert result["export_status"] == "exported"
                assert result["traceparent"] == f"00-{tid}-{result['span_id']}-01"
                await call(c, "inspect_trace", trace_id=tid)
                await call(c, "finish_trace", trace_id=tid, status="completed")
                standalone = await call(c, "query_metrics", metrics=["private_metric"])
                assert len(packets) == 3
                path, headers, spans = packets[0]
                assert path == "/v1/traces" and headers["Content-Type"] == "application/json"
                assert spans[0]["parentSpanId"] == sid and spans[0]["spanId"] == result["span_id"]
                assert len(spans) > 1 and spans[1]["parentSpanId"] == result["span_id"]
                assert packets[1][2][0]["parentSpanId"] == parent
                failed = packets[2][2][0]
                assert "parentSpanId" not in failed and failed["traceId"] == standalone["call_id"]
                assert failed["status"]["code"] == 2
                raw = str(packets)
                assert not any(secret in raw for secret in ("sensitive", "receipts", "private_metric", "SELECT"))
    asyncio.run(run())


def test_disabled_and_unavailable_collectors(tmp_path, monkeypatch):
    async def run():
        monkeypatch.delenv("METRICKITE_OTLP_ENDPOINT", raising=False)
        async with Client(server(tmp_path, TracePolicy(arguments="none"))) as c:
            assert not (await call(c, "start_trace", traceparent="invalid"))["ok"]
            with receiver(503) as (url, packets):
                first = await call(c, "query_metrics", metrics=["private_name"])
                assert "export_status" not in first and not packets
                monkeypatch.setenv("METRICKITE_OTLP_ENDPOINT", url)
                result = await call(c, "query_metrics", metrics=["private_name"])
                assert result["export_status"] == "failed" and result["recording_status"] == "recorded"
                assert "private_name" not in str(packets)
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            assert ref and (await call(c, "inspect_trace", trace_id=tid))["call_count"] == 1
    asyncio.run(run())
