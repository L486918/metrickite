"""Agent event protocol. Core observations never pass through this input channel."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any

from metrickite.errors import StructuredQueryError
from metrickite.tracing.context import normalize_id
from metrickite.tracing.policy import TracePolicy, fingerprint

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_receipts (
    event_id TEXT PRIMARY KEY REFERENCES events(event_id),
    digest TEXT NOT NULL,
    correction_of TEXT REFERENCES events(event_id)
);
CREATE TABLE IF NOT EXISTS event_batches (
    trace_id TEXT REFERENCES traces(trace_id),
    batch_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (trace_id, batch_id)
);
"""

# Each public event has a bounded payload schema. A client cannot choose its source.
_TEXT_FIELDS = {
    "user.question": "question", "agent.clarification": "question",
    "user.clarification": "answer", "agent.intent": "intent", "agent.assumption": "assumption",
}
_BASIS = {"user_confirmation", "model_definition", "enterprise_policy", "historical_analysis", "agent_assumption"}
_FIELDS = {"event_id", "event_type", "trace_id", "schema_version", "occurred_at", "payload",
           "metadata", "correction_of", "source", "span_id", "call_id"}


def _invalid(message: str) -> StructuredQueryError:
    return StructuredQueryError("INVALID_TRACE_EVENT", message)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def utc(value: str) -> str:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is None:
            raise ValueError
        return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, TypeError, OverflowError) as exc:
        raise _invalid("Supply an ISO 8601 timestamp with a UTC offset.") from exc


def _payload(kind: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _invalid("A structured payload is required.")
    data = dict(raw)
    if kind in {"agent.claim", "agent.artifact", "agent.transform"}:
        return data
    if kind in _TEXT_FIELDS:
        field = _TEXT_FIELDS[kind]
        if "text" in data and field not in data:
            data[field] = data.pop("text")
        if not _text(data.get(field)):
            raise _invalid(f"Provide a nonempty {field}.")
        allowed = {field}
    elif kind == "host.gap":
        allowed = {"reason"}
        if not _text(data.get("reason")):
            raise _invalid("Provide a reason.")
    elif kind == "agent.answer":
        allowed = {"answer", "answer_status"}
        if not _text(data.get("answer")) or data.setdefault("answer_status", "proposed") not in ("proposed", "delivered"):
            raise _invalid("Provide answer and a valid answer_status.")
    elif kind == "trace.call_linked":
        allowed = {"call_id", "host_tool_call_id"}
        if not _text(data.get("call_id")):
            raise _invalid("Provide call_id.")
    elif kind == "agent.decision":
        allowed = {"choice", "rationale", "basis", "confirmation_event_id", "reference"}
        if not all(_text(data.get(key)) for key in ("choice", "rationale", "basis")) or data["basis"] not in _BASIS:
            raise _invalid("A decision requires choice, rationale and a supported basis.")
        if (data["basis"] == "user_confirmation") != ("confirmation_event_id" in data):
            raise _invalid("Only user_confirmation decisions require a confirmation_event_id.")
    else:
        raise _invalid("Unsupported agent event type.")
    if set(data) - allowed - {"event_refs", "turn_id"}:
        raise _invalid("Unexpected payload field.")
    refs = data.get("event_refs", [])
    if not isinstance(refs, list) or not all(_text(ref) for ref in refs):
        raise _invalid("event_refs must be a list of event IDs.")
    if any(not _text(value) for key, value in data.items() if key != "event_refs"):
        raise _invalid("Invalid payload value.")
    return data


def protected(policy: TracePolicy, kind: str, data: dict[str, Any]) -> dict[str, Any]:
    if kind == "agent.answer":
        return {**data, "answer": policy.protect("answer", data["answer"])}
    if kind == "result.delivered":
        return {**data, "delivery_spec": policy.delivery(data["delivery_spec"])}
    if kind == "tool.started":
        return {**data, "arguments": policy.call_arguments(data["tool_name"], data.get("arguments"))}
    if kind in {"tool.completed", "tool.failed", "metric.searched", "metric.described"}:
        return {**data, "response_summary": policy.call_summary(data["response_summary"])}
    if kind not in _TEXT_FIELDS and kind != "agent.decision":
        return data
    group = "question" if kind == "user.question" else (
        "clarifications" if kind.endswith(".clarification") else "decisions"
    )
    links = {"turn_id", "event_refs", "confirmation_event_id", "basis"}
    return {k: v if k in links else policy.protect(group, v) for k, v in data.items()}


def _normalize(trace_id: str, raw: dict[str, Any], source: str) -> dict[str, Any]:
    if not _text(raw.get("event_id")) or not _text(raw.get("event_type")):
        raise _invalid("Provide event_id and event_type.")
    version = raw.get("schema_version")
    if not _text(version) or not re.fullmatch(r"1\.[0-9]+", version):
        raise StructuredQueryError("UNSUPPORTED_EVENT_VERSION", "Expected schema_version 1.x.")
    if source != "host" and raw["event_type"] == "host.gap":
        raise _invalid("Host observations are reserved.")
    if raw.get("source", source) != source or set(raw) - _FIELDS:
        raise _invalid("Only agent events may be reported on this channel.")
    if "trace_id" in raw and (not _text(raw["trace_id"]) or normalize_id(raw["trace_id"]) != trace_id):
        raise _invalid("Event trace_id must match the batch.")
    if not isinstance(raw.get("metadata", {}), dict):
        raise _invalid("metadata must be an object.")
    for key in ("span_id", "call_id", "correction_of"):
        if key in raw and not _text(raw[key]):
            raise _invalid(f"Invalid {key}.")
    if raw["event_type"] == "trace.call_linked" and "call_id" in raw and isinstance(raw.get("payload"), dict):
        raw = {**raw, "payload": {"call_id": raw["call_id"], **raw["payload"]}}
    if (source != "host" and raw["event_type"] == "agent.answer"
            and isinstance(raw.get("payload"), dict) and raw["payload"].get("answer_status") == "delivered"):
        raise _invalid("Only the trusted host may report delivered answers.")
    return {
        **raw, "trace_id": trace_id, "source": source, "occurred_at": utc(raw.get("occurred_at")),
        "payload": _payload(raw["event_type"], raw.get("payload")),
        "metadata": raw.get("metadata", {}),
    }


def _check_links(db: sqlite3.Connection, event: dict[str, Any]) -> None:
    trace_id = event["trace_id"]
    payload = event["payload"]
    refs = list(payload.get("event_refs", []))
    for ref in (payload.get("confirmation_event_id"), event.get("correction_of")):
        if ref:
            refs.append(ref)
    for ref in refs:
        row = db.execute(
            "SELECT event_type FROM events WHERE trace_id = ? AND event_id = ?", (trace_id, ref)
        ).fetchone()
        if not row or (ref == payload.get("confirmation_event_id") and row[0] != "user.clarification") or (
            ref == event.get("correction_of") and row[0] != event["event_type"]
        ):
            raise _invalid("Invalid event reference, confirmation or correction in this trace.")
    if "call_id" in event or "span_id" in event:
        span, call = event.get("span_id"), event.get("call_id")
        if not db.execute(
            """SELECT 1 FROM spans WHERE trace_id = ? AND (? IS NULL OR span_id = ?)
               AND (? IS NULL OR call_id = ?)""", (trace_id, span, span, call, call)
        ).fetchone():
            raise _invalid("Call or span unavailable in this trace.")


def record(
    db: sqlite3.Connection, policy: TracePolicy, trace_id: str,
    events: list[dict[str, Any]], batch_id: str | None, *, source: str = "agent",
) -> dict[str, Any]:
    if not events or (batch_id is not None and not _text(batch_id)):
        raise _invalid("Expected a nonempty batch and a valid optional batch_id.")
    written, existing, digests = [], [], []
    for index, raw in enumerate(events):
        if not isinstance(raw, dict):
            raise StructuredQueryError("INVALID_TRACE_EVENT", "Each event must be an object.",
                                       details={"index": index, "event_id": None})
        try:
            event = _normalize(trace_id, raw, source)
            key = event["event_id"]
            digest = fingerprint(event)
            digests.append(digest)
            previous = db.execute(
                """SELECT r.digest FROM events e LEFT JOIN event_receipts r USING (event_id)
                   WHERE e.event_id = ?""", (key,),
            ).fetchone()
            if previous:
                if previous[0] != digest:
                    raise StructuredQueryError("EVENT_CONFLICT", "Event ID already has different content.")
                existing.append(key)
                continue
            kind = event["event_type"]
            if kind == "trace.call_linked":
                from metrickite.tracing.calls import link
                link(db, event)
            from metrickite.tracing.retention import require_active
            if kind in _TEXT_FIELDS or kind in {"agent.answer", "agent.decision"}:
                require_active(db, "conversation", trace_id)
            _check_links(db, event)
            payload = protected(policy, kind, event["payload"])
            if kind == "agent.transform":
                from metrickite.tracing import transforms
                payload = transforms.register(db, policy, trace_id, payload)
            if kind == "agent.artifact":
                from metrickite.tracing import artifacts
                payload = artifacts.save(db, policy, trace_id, payload)
            if kind == "agent.claim":
                from metrickite.tracing import claims
                payload = claims.register(db, policy, trace_id, payload)
            db.execute(
                """INSERT INTO events
                   (schema_version,event_id,trace_id,span_id,call_id,event_type,source,payload,
                    occurred_at,recorded_at,metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (event["schema_version"], key, trace_id, event.get("span_id"), event.get("call_id"),
                 kind, source, json.dumps(payload), event["occurred_at"], datetime.now(timezone.utc).isoformat(),
                 json.dumps(policy.metadata(event["metadata"]))),
            )
            db.execute("INSERT INTO event_receipts VALUES (?,?,?)", (key, digest, event.get("correction_of")))
            written.append(key)
        except StructuredQueryError as exc:
            exc.details.update(index=index, event_id=raw.get("event_id"))
            raise
    if batch_id is not None:
        digest = fingerprint(digests)
        previous = db.execute(
            "SELECT digest FROM event_batches WHERE trace_id = ? AND batch_id = ?", (trace_id, batch_id)
        ).fetchone()
        if previous and previous[0] != digest:
            raise StructuredQueryError("BATCH_CONFLICT", "Batch ID already has different events.")
        db.execute("INSERT OR IGNORE INTO event_batches VALUES (?,?,?)", (trace_id, batch_id, digest))
    return {"ok": True, "committed": True, "batch_id": batch_id, "trace_id": trace_id,
            "written": written, "existing": existing, "rejected": []}


def timeline(
    db: sqlite3.Connection, policy: TracePolicy, trace_id: str | None, view: str, *,
    event_type: str | None = None, start_time: str | None = None, end_time: str | None = None,
    call_id: str | None = None, span_id: str | None = None, page_size: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    if not 1 <= page_size <= 500:
        raise StructuredQueryError("INVALID_PAGE_SIZE", "page_size must be between 1 and 500.")
    clauses = ["e.trace_id IS ?"]
    values: list[Any] = [trace_id]
    if view == "decisions":
        clauses.append("e.event_type = 'agent.decision'")
    elif view == "lineage":
        clauses.append("e.source = 'metrickite'")
        clauses.append("e.event_type IN ('frame.created','frame.derived','frame.read','frame.reused','result.delivered')")
    elif view == "queries":
        event_type = event_type or "query.compiled"
        if event_type not in {"query.compiled", "query.executed", "query.failed", "query.planned", "query.validated"}:
            raise StructuredQueryError("INVALID_EVENT_FILTER", "Use a query event type.")
        clauses.append("e.source = 'metrickite'")
    elif view in {"calls", "errors"}:
        kinds = {"tool.failed"} if view == "errors" else {"tool.started", "tool.completed", "tool.failed"}
        event_type = event_type or ("tool.failed" if view == "errors" else "tool.started")
        if event_type not in kinds:
            raise StructuredQueryError("INVALID_EVENT_FILTER", "Use a matching tool event type for this view.")
        clauses.append("e.source = 'metrickite'")
    for column, value in (("event_type", event_type), ("call_id", call_id), ("span_id", span_id)):
        if value is not None:
            clauses.append(f"e.{column} = ?")
            values.append(value)
    for op, value in ((">=", start_time), ("<", end_time)):
        if value is not None:
            clauses.append(f"e.occurred_at {op} ?")
            values.append(utc(value))
    scope = fingerprint([policy.owner, view, clauses, values])
    if cursor is not None:
        offset, _, check = cursor.partition(".")
        if not re.fullmatch(r"[0-9]{1,18}", offset) or check != fingerprint([scope, offset]):
            raise StructuredQueryError("INVALID_TRACE_CURSOR", "Repeat the original trace and filters.")
        clauses.append("e.sequence_no > ?")
        values.append(int(offset))
    # The original lifecycle store is still readable without running a write migration.
    receipts = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'event_receipts'").fetchone()
    select = ("SELECT e.*,r.correction_of FROM events e LEFT JOIN event_receipts r USING (event_id)"
              if receipts else "SELECT e.*,NULL AS correction_of FROM events e")
    rows = db.execute(
        select + " WHERE " + " AND ".join(clauses) + " ORDER BY e.sequence_no LIMIT ?", (*values, page_size + 1),
    ).fetchall()
    items = []
    for row in rows[:page_size]:
        payload = protected(policy, row["event_type"], json.loads(row["payload"]))
        metadata = policy.metadata(json.loads(row["metadata"])) if row["metadata"] else None
        items.append({**dict(row), "payload": payload, "metadata": metadata})
    next_cursor = None
    if len(rows) > page_size:
        offset = str(items[-1]["sequence_no"])
        next_cursor = offset + "." + fingerprint([scope, offset])
    return {"events": items, "event_ids": [item["event_id"] for item in items], "next_cursor": next_cursor}
