"""Atomic SQLite persistence for analysis lifecycles and their events."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator
from uuid import uuid4

from metrickite.errors import ExecutionError, SemanticEngineError, StructuredQueryError
from metrickite.tracing import artifacts as files, calls, frames, queries, transforms, history, retention, verification, telemetry
from metrickite.tracing import claims as conclusions
from metrickite.tracing import events as protocol
from metrickite.tracing.context import TraceContext, normalize_id, parse_parent
from metrickite.tracing.policy import TracePolicy, fingerprint


_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    root_span_id TEXT NOT NULL UNIQUE,
    attributes TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY,
    trace_id TEXT REFERENCES traces(trace_id),
    call_id TEXT,
    parent_span_id TEXT,
    operation TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    sequence_no INTEGER PRIMARY KEY AUTOINCREMENT,
    schema_version TEXT NOT NULL,
    event_id TEXT UNIQUE NOT NULL,
    trace_id TEXT REFERENCES traces(trace_id),
    span_id TEXT REFERENCES spans(span_id),
    call_id TEXT,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    metadata TEXT
);
CREATE INDEX IF NOT EXISTS events_trace_seq ON events(trace_id, sequence_no);
"""

FINISH_STATES = {"completed", "failed", "cancelled", "interrupted"}
_TRANSITIONS = {
    "running": FINISH_STATES | {"waiting_for_user"},
    "waiting_for_user": FINISH_STATES | {"running"},
    "interrupted": {"running"},
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _lookup(db: sqlite3.Connection, trace_id: str) -> sqlite3.Row:
    retention.require_active(db, "metadata", trace_id)
    row = db.execute("SELECT * FROM traces WHERE trace_id = ?", (trace_id,)).fetchone()
    if row is None:
        raise StructuredQueryError("TRACE_NOT_FOUND", "Trace unavailable in this trace store.")
    return row


def _event(
    db: sqlite3.Connection, trace: sqlite3.Row, event_type: str,
    payload: dict[str, Any], occurred_at: str, *, source: str = "metrickite",
) -> None:
    db.execute(
        """INSERT INTO events
           (schema_version, event_id, trace_id, span_id, event_type, source, payload, occurred_at, recorded_at)
           VALUES ('1.0', ?, ?, ?, ?, ?, ?, ?, ?)""",
        (uuid4().hex, trace["trace_id"], trace["root_span_id"], event_type,
         source, _json(payload), occurred_at, _now()),
    )


def _summary(db: sqlite3.Connection, trace: sqlite3.Row, policy: TracePolicy, *, include_ids: bool = True) -> dict[str, Any]:
    result = dict(trace)
    result.update(json.loads(result.pop("attributes")))
    result.pop("_creation_hash", None)
    result["metadata"] = policy.metadata(result.get("metadata"))
    scope = (trace["trace_id"],)
    question = db.execute(
        """SELECT payload FROM events WHERE trace_id = ? AND event_type = 'user.question'
           ORDER BY sequence_no LIMIT 1""", scope,
    ).fetchone()
    result["question"] = json.loads(question["payload"])["question"] if question else None
    result["question"] = policy.protect("question", result["question"])
    if include_ids:
        result["event_ids"] = [
            row["event_id"] for row in db.execute(
                "SELECT event_id FROM events WHERE trace_id = ? ORDER BY sequence_no", scope,
            )
        ]
    missing = [] if result["question"] else ["user_question"]
    answers = []
    for row in db.execute("""SELECT event_id,source,occurred_at,recorded_at,payload FROM events
                             WHERE trace_id=? AND event_type='agent.answer' ORDER BY sequence_no""", scope):
        item = dict(row)
        item.update(protocol.protected(policy, "agent.answer", json.loads(item.pop("payload"))))
        answers.append(item)
    result["answers"] = answers
    delivered = [a for a in answers if a["answer_status"] == "delivered" and a["source"] == "host"]
    result["final_answer"] = delivered[-1] if delivered else None
    if not delivered and (trace["status"] in FINISH_STATES or answers):
        missing.extend(["final_answer", "answer_bindings"])
    records = conclusions.items(db, policy, trace["trace_id"])
    if delivered and any(c.isdigit() for c in str(delivered[-1]["answer"])) and not any(
        b.get("answer_event_id") == delivered[-1]["event_id"] for b in records["bindings"]
    ):
        missing.append("answer_bindings")
    if any(not any(e["claim_id"] == c["claim_id"] for e in records["evidence"]) for c in records["claims"]):
        missing.append("claim_evidence")
    result.update(
        ok=True, capture_completeness="partial" if missing else "unknown",
        missing_items=missing, unverified_claim_count=sum(
            c["verification_status"] == "unverified" for c in records["claims"]), **calls.counts(db, trace["trace_id"]),
    )
    history.coverage(db, policy, result, records)
    return result


class TraceStore:
    """One connection per operation. Readers see a snapshot, writers serialize before lookup."""

    def __init__(self, root: Path | str, policy: TracePolicy | None = None, sessions: Path | None = None):
        self.sessions = sessions
        self.policy = policy or TracePolicy()
        self.path = self.policy.directory(Path(root).resolve()) / "traces.sqlite3"

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        try:
            if self.path.is_symlink():
                raise ExecutionError("TRACE_STORE_ERROR", "Trace storage unavailable.")
            if write:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif not self.path.exists():
                raise StructuredQueryError("TRACE_NOT_FOUND", "Trace unavailable in this trace store.")
            mode = "rwc" if write else "ro"
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                if write:
                    from metrickite.tracing.hooks import SCHEMA as HOST_SCHEMA
                    db.executescript(
                        _SCHEMA + protocol.SCHEMA + calls.SCHEMA + queries.SCHEMA + frames.SCHEMA
                        + conclusions.SCHEMA + files.SCHEMA + transforms.SCHEMA + retention.SCHEMA
                        + verification.SCHEMA + HOST_SCHEMA
                    )
                with db:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield db
        except (sqlite3.Error, OSError) as exc:
            raise ExecutionError(
                "TRACE_STORE_ERROR", "Trace storage operation failed.",
                repair_hint="Check the configured trace directory and database permissions.",
            ) from exc

    def start(
        self, *, trace_id: str | None = None, question: str | None = None,
        conversation_id: str | None = None, turn_id: str | None = None,
        host_name: str | None = None, host_session_id: str | None = None,
        related_trace_ids: list[str] | None = None, metadata: dict[str, Any] | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        upstream = None
        if traceparent is not None:
            parent_tid, upstream, flags = parse_parent(traceparent)
            if trace_id is not None and normalize_id(trace_id) != parent_tid:
                raise StructuredQueryError("INVALID_TRACEPARENT", "Conflicting trace IDs.")
            trace_id = parent_tid
        context = TraceContext(uuid4().hex if trace_id is None else trace_id, turn_id=turn_id)
        related = sorted({normalize_id(value) for value in related_trace_ids or []})
        if context.trace_id in related:
            raise StructuredQueryError("INVALID_RELATED_TRACE", "A trace cannot reference itself.")
        attributes = {
            "conversation_id": conversation_id, "turn_id": turn_id, "host_name": host_name,
            "host_session_id": host_session_id, "related_trace_ids": related, "metadata": metadata or {},
        }
        if upstream:
            attributes["upstream_traceparent"] = traceparent
        creation_hash = fingerprint([attributes, question])
        attributes["metadata"] = self.policy.metadata(metadata)
        attributes["_creation_hash"] = creation_hash
        with self._transaction(write=True) as db:
            previous = db.execute("SELECT * FROM traces WHERE trace_id = ?", (context.trace_id,)).fetchone()
            if previous:
                retention.require_active(db, "metadata", context.trace_id)
                summary = _summary(db, previous, self.policy)
                prior = json.loads(previous["attributes"])
                old_hash = prior.get("_creation_hash") or fingerprint([prior, summary["question"]])
                if old_hash != creation_hash:
                    raise StructuredQueryError("TRACE_CONFLICT", "Trace ID already has different creation data.")
                return summary

            for related_id in related:
                _lookup(db, related_id)
            now = _now()
            span_id = uuid4().hex[:16]
            db.execute(
                """INSERT INTO traces (trace_id, root_span_id, attributes, status, started_at)
                   VALUES (?, ?, ?, 'running', ?)""", (context.trace_id, span_id, _json(attributes), now),
            )
            db.execute(
                """INSERT INTO spans (span_id, trace_id, operation, source, status, started_at)
                   VALUES (?, ?, 'analysis', 'metrickite', 'running', ?)""", (span_id, context.trace_id, now),
            )
            if upstream:
                db.execute("UPDATE spans SET parent_span_id=? WHERE span_id=?", (upstream, span_id))
            trace = _lookup(db, context.trace_id)
            _event(db, trace, "trace.started", {"turn_id": context.turn_id}, now)
            question = self.policy.protect("question", question)
            if question is not None:
                _event(db, trace, "user.question", {"question": question, "turn_id": turn_id}, now, source="agent")
            return _summary(db, trace, self.policy)

    def host_events(self, trace_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        """Local trusted adapter only. The MCP tools have no source override."""
        with self._transaction(write=True) as db:
            tid = normalize_id(trace_id)
            _lookup(db, tid)
            return protocol.record(db, self.policy, tid, events, None, source="host")

    def transition(
        self, context: TraceContext, status: str, *, answer: str | None = None,
        answer_status: str = "proposed", answer_event_id: str | None = None,
        claims=None, evidence=None, bindings=None, artifacts=None,
    ) -> dict[str, Any]:
        with self._transaction(write=True) as db:
            trace = _lookup(db, context.trace_id)
            if answer is not None:
                key = answer_event_id or fingerprint([context.trace_id, context.turn_id, answer, answer_status])
                prior = db.execute("SELECT occurred_at FROM events WHERE event_id=?", (key,)).fetchone()
                payload = {"answer": answer, "answer_status": answer_status}
                if context.turn_id:
                    payload["turn_id"] = context.turn_id
                protocol.record(db, self.policy, context.trace_id, [{
                    "event_id": key, "event_type": "agent.answer", "schema_version": "1.0",
                    "occurred_at": prior[0] if prior else _now(), "payload": payload,
                }], None)
                answer_event_id = key
            elif answer_status != "proposed":
                raise StructuredQueryError("INVALID_TRACE_EVENT", "Only a host can capture delivered answers.")
            if answer_event_id and not db.execute(
                "SELECT 1 FROM events WHERE trace_id=? AND event_id=? AND event_type='agent.answer'",
                (context.trace_id, answer_event_id),
            ).fetchone():
                raise StructuredQueryError("INVALID_ANSWER", "Answer version unavailable.")
            for artifact in artifacts or []:
                key = fingerprint([context.trace_id, "artifact", artifact])
                prior = db.execute("SELECT occurred_at FROM events WHERE event_id=?", (key,)).fetchone()
                protocol.record(db, self.policy, context.trace_id, [{
                    "event_id": key, "event_type": "agent.artifact", "schema_version": "1.0",
                    "occurred_at": prior[0] if prior else _now(), "payload": artifact,
                }], None)
            if claims or evidence or bindings:
                def with_version(rows):
                    return [({"answer_event_id": answer_event_id, **r} if answer_event_id else r)
                            for r in rows or []]

                batch = {"claims": with_version(claims), "evidence": evidence or [],
                         "bindings": with_version(bindings)}
                key = fingerprint([context.trace_id, batch])
                prior = db.execute("SELECT occurred_at FROM events WHERE event_id=?", (key,)).fetchone()
                protocol.record(db, self.policy, context.trace_id, [{
                    "event_id": key, "event_type": "agent.claim", "schema_version": "1.0",
                    "occurred_at": prior[0] if prior else _now(), "payload": batch,
                }], None)
            old = trace["status"]
            if old == status:
                return _summary(db, trace, self.policy)
            if status not in _TRANSITIONS.get(old, set()):
                raise StructuredQueryError("INVALID_TRACE_TRANSITION", f"Cannot change {old} to {status}.")
            now = _now()
            ended_at = now if status in FINISH_STATES else None
            db.execute(
                "UPDATE traces SET status = ?, ended_at = ? WHERE trace_id = ?",
                (status, ended_at, context.trace_id),
            )
            db.execute(
                "UPDATE spans SET status = ?, ended_at = ? WHERE span_id = ?",
                (status, ended_at, trace["root_span_id"]),
            )
            event_type = "trace.resumed" if status == "running" else f"trace.{status}"
            _event(db, trace, event_type, {"from": old, "status": status, "turn_id": context.turn_id}, now)
            summary = _summary(db, _lookup(db, context.trace_id), self.policy)
        if ended_at:
            telemetry.completed(self, trace=summary)
        return summary

    def run_call(
        self, call: calls.Call, arguments: dict[str, Any],
        trace_context: dict[str, Any] | None, invoke: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Commit the start before executing. A failed trace write cannot undo a query."""
        rejected = None
        recording_error = None
        try:
            if trace_context is not None:
                call.context = TraceContext.parse(trace_context)
        except StructuredQueryError as exc:
            rejected = exc

        try:
            with self._transaction(write=True) as db:
                parent = None
                if call.context:
                    try:
                        parent = calls.resolve(db, call.context)
                    except StructuredQueryError as exc:
                        # Keep the rejected invocation standalone. Never write into another trace.
                        call.context = None
                        rejected = exc
                call.start(db, parent, self.policy.call_arguments(call.tool_name, arguments))
        except ExecutionError as exc:
            recording_error = exc.code

        if rejected:
            result = {**rejected.to_dict(), "failure_stage": "trace_context"}
        else:
            try:
                result = invoke()
            except SemanticEngineError as exc:
                result = {**exc.to_dict(), "failure_stage": "execution"}
            except Exception as exc:
                result = {"ok": False, "code": "TOOL_EXECUTION_FAILED", "error_type": type(exc).__name__,
                          "message": "Tool execution failed.", "failure_stage": "execution"}
        result = dict(result)
        call.export = result.pop("_csv", None)
        if not result["ok"]:
            result.setdefault("code", "TOOL_EXECUTION_FAILED")
            stage = "execution"
            if result["code"] == "NO_MODEL_LOADED" or call.tool_name == "load_workspace":
                stage = "workspace"
            elif result["code"] == "ACCESS_DENIED":
                stage = "authorization"
            elif result.get("error_type") == "StructuredQueryError" or call.tool_name == "validate_model":
                stage = "validation"
            elif call.tool_name in {"get_frame", "inspect_session"}:
                stage = "frame_read"
            result.setdefault("failure_stage", stage)
        if not recording_error:
            try:
                with self._transaction(write=True) as db:
                    references = call.finish(db, result, self.policy)
                result.update(references)
            except ExecutionError as exc:
                recording_error = exc.code
        response = result
        response.update(call_id=call.call_id, span_id=call.span_id, trace_id=call.trace_id,
                        recording_status="failed" if recording_error else "recorded")
        if recording_error:
            response["recording_error"] = recording_error
        else:
            flags = call.context.trace_flags if call.context else "01"
            response["traceparent"] = f"00-{call.trace_id or call.call_id}-{call.span_id}-{flags}"
            exported = telemetry.completed(self, call=call)
            if exported != "disabled":
                response["export_status"] = exported
        return response

    def list_traces(self, page_size=100, cursor=None, **filters):
        if not self.path.exists():
            return {"ok": True, "traces": [], "next_cursor": None}
        with self._transaction(write=False) as db:
            return history.search(db, self.policy,
                                  lambda tid: _summary(db, _lookup(db, tid), self.policy, include_ids=False),
                                  page_size, cursor, **filters)

    def standalone(self, **filters: Any) -> dict[str, Any]:
        if not self.path.exists():
            return {"ok": True, "calls": [], "next_cursor": None}
        with self._transaction(write=False) as db:
            return {"ok": True, **calls.inspect(db, self.policy, None, "calls", **filters)}

    def resolve_frame(self, frame_ref_id: str) -> sqlite3.Row:
        with self._transaction(write=False) as db:
            return frames.resolve(db, frame_ref_id)

    def record_events(
        self, trace_id: str, events: list[dict[str, Any]], batch_id: str | None = None,
    ) -> dict[str, Any]:
        trace_id = normalize_id(trace_id)
        with self._transaction(write=True) as db:
            _lookup(db, trace_id)
            return protocol.record(db, self.policy, trace_id, events, batch_id)

    def verify_claim(self, trace_id, claim_id, verification_scope="full"):
        tid = normalize_id(trace_id)
        with self._transaction(write=True) as db:
            summary = _summary(db, _lookup(db, tid), self.policy, include_ids=False)
            trace = conclusions.lookup(db, self.policy, self.sessions, summary, claim_id=claim_id)
            if "claim" not in trace:
                raise StructuredQueryError("CLAIM_UNAVAILABLE", "The claim is unavailable for verification.")

            def read(ref):
                origin = frames.resolve(db, ref)
                return conclusions.load(origin, self.policy, self.sessions), json.loads(origin["metadata"])

            return verification.verify(db, trace, verification_scope, read)

    def trace_value(self, trace_id=None, binding_id=None, claim_id=None, **filters):
        with self._transaction(write=False) as db:
            tid = conclusions.resolve_trace(db, normalize_id(trace_id) if trace_id else None, binding_id, claim_id,
                                            filters.get("artifact_id"))
            summary = _summary(db, _lookup(db, tid), self.policy, include_ids=False)
            return conclusions.lookup(db, self.policy, self.sessions, summary, binding_id=binding_id,
                                      claim_id=claim_id, **filters)

    def inspect(self, trace_id: str, view: str = "summary", **filters: Any) -> dict[str, Any]:
        if view not in {"summary", "timeline", "decisions", "calls", "errors", "queries", "lineage", "claims", "artifacts", "coverage"}:
            raise StructuredQueryError("INVALID_TRACE_VIEW", "Use summary, timeline, decisions, calls, errors, queries or lineage.")
        trace_id = normalize_id(trace_id)
        with self._transaction(write=False) as db:
            result = _summary(db, _lookup(db, trace_id), self.policy, include_ids=view == "summary")
            artifact_id = filters.pop("artifact_id", None)
            download, offset = filters.pop("download", False), filters.pop("offset", 0)
            if view == "coverage":
                history.coverage(db, self.policy, result, conclusions.items(db, self.policy, trace_id),
                                 self.sessions, check_files=True)
            elif view == "artifacts":
                result.update(files.inspect(db, self.policy, trace_id, artifact_id, offset, download))
            elif view == "claims":
                result.update(conclusions.items(db, self.policy, trace_id))
            elif view == "lineage":
                graph = transforms.expand(db, self.policy, trace_id)
                issues = transforms.availability(db, self.policy, self.sessions, transforms.frame_inputs(graph))
                graph["gaps"].extend(item["code"] for item in issues)
                result.update(graph)
                result.update(frames.inspect(db, self.policy, trace_id, **filters))
            elif view == "queries":
                result.update(queries.inspect(db, self.policy, trace_id, **filters))
            elif view in {"calls", "errors"}:
                result.update(calls.inspect(db, self.policy, trace_id, view, **filters))
            elif view != "summary":
                result.update(protocol.timeline(db, self.policy, trace_id, view, **filters))
            return result
