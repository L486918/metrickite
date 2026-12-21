"""Opt-in OTLP/HTTP JSON. Only server-generated identifiers and allowlisted facts leave the store."""

from datetime import datetime
import http.client
import json
import os
from urllib.parse import urlsplit


def nanos(iso):
    stamp = datetime.fromisoformat(iso)
    return str(int(stamp.timestamp()) * 1_000_000_000 + stamp.microsecond * 1000)


def attributes(values):
    return [{"key": name, "value": {"stringValue": str(value)}}
            for name, value in values.items() if value is not None]


def span(tid, sid, parent, name, start, end, failed, fields):
    data = {"traceId": tid, "spanId": sid, "name": name, "kind": 1,
            "startTimeUnixNano": nanos(start), "endTimeUnixNano": nanos(end),
            "status": {"code": 2 if failed else 1}, "attributes": attributes(fields)}
    if parent:
        data["parentSpanId"] = parent
    return data


def export(spans):
    endpoint = os.getenv("METRICKITE_OTLP_ENDPOINT")
    if not endpoint:
        return "disabled"
    body = {"resourceSpans": [{"resource": {"attributes": attributes({"service.name": "metrickite"})},
                               "scopeSpans": [{"scope": {"name": "metrickite.tracing"}, "spans": spans}]}]}
    return send(endpoint, body, {})


def send(endpoint, body, headers):
    target = urlsplit(endpoint)
    if not target.hostname or target.username or target.password or target.query or target.fragment:
        return "invalid_configuration"
    if target.scheme == "https":
        client = http.client.HTTPSConnection
    elif target.scheme == "http" and target.hostname in {"127.0.0.1", "::1", "localhost"}:
        client = http.client.HTTPConnection
    else:
        return "invalid_configuration"
    connection = client(target.hostname, target.port, timeout=1)
    try:
        connection.request("POST", target.path or "/v1/traces", json.dumps(body).encode(),
                           {"Content-Type": "application/json", **headers})
        response = connection.getresponse()
        if response.status != 200:
            return "failed"
        ack = json.loads(response.read(65536) or b"{}")
        return "partial" if int(ack.get("partialSuccess", {}).get("rejectedSpans", 0)) else "exported"
    finally:
        connection.close()


def completed(store, *, call=None, trace=None):
    """This runs only after local commit. A collector can never roll back a business call."""
    if not os.getenv("METRICKITE_OTLP_ENDPOINT"):
        return "disabled"
    try:
        with store._transaction(write=False) as db:
            sid = call.span_id if call else trace["root_span_id"]
            row = db.execute("SELECT * FROM spans WHERE span_id=?", (sid,)).fetchone()
            tid = row["trace_id"] or call.call_id
            fields = {"metrickite.call_id": row["call_id"], "metrickite.status": row["status"]}
            spans = [span(tid, sid, row["parent_span_id"], "metrickite." + row["operation"],
                          row["started_at"], row["ended_at"], row["status"] == "failed", fields)]
            if call:
                for statement in call.queries.statements:
                    if not statement["started_at"] or not statement["ended_at"]:
                        continue
                    details = {"metrickite.call_id": call.call_id, "metrickite.sql_id": statement["sql_id"],
                               "metrickite.statement_type": statement["statement_type"]}
                    spans.append(span(tid, statement["sql_id"][:16], sid, "metrickite.semantic_query",
                                      statement["started_at"], statement["ended_at"],
                                      statement["execution_status"] == "failed", details))
        return export(spans)
    except Exception:
        return "failed"
