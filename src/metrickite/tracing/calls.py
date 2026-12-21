"""Per-invocation bookkeeping. No shared current trace or long-lived database lock."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import sqlite3
from time import monotonic
from typing import Any
from uuid import uuid4

from metrickite.errors import StructuredQueryError
from metrickite.tracing.context import TraceContext
from metrickite.tracing.events import timeline
from metrickite.tracing.policy import TracePolicy
from metrickite.tracing.queries import QueryLog
from metrickite.tracing.frames import FrameLog

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    call_id TEXT PRIMARY KEY,
    trace_id TEXT REFERENCES traces(trace_id),
    root_span_id TEXT NOT NULL UNIQUE REFERENCES spans(span_id),
    host_tool_call_id TEXT,
    turn_id TEXT,
    correlation_id TEXT,
    workspace_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    arguments TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    duration_ms REAL,
    response_summary TEXT,
    failure_stage TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS calls_trace_status ON calls(trace_id, status);
"""

# Deliberately exclude raw messages, rows, SQL, engine diagnostics and file paths.
_SUMMARY_FIELDS = ("ok", "code", "session_id", "frame_id", "row_count", "returned_row_count",
                   "result_complete", "limit_truncated", "catalog_version", "model_name", "count",
                   "table_count", "metric_count", "dataset_count", "candidate_relationship_count",
                   "accepted", "passed", "status", "data_version", "verification_status",
                   "metric_candidate_count", "pending_metric_count")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def resolve(db: sqlite3.Connection, context: TraceContext) -> str:
    trace = db.execute("SELECT root_span_id FROM traces WHERE trace_id = ?", (context.trace_id,)).fetchone()
    if not trace:
        raise StructuredQueryError("TRACE_NOT_FOUND", "Trace unavailable in this trace store.")
    parent = context.parent_span_id or trace[0]
    # External parents may be absent locally. A known span must belong to this trace.
    row = db.execute("SELECT trace_id FROM spans WHERE span_id = ?", (parent,)).fetchone()
    from metrickite.tracing.retention import require_active
    require_active(db, "metadata", context.trace_id)
    if row and row[0] != context.trace_id:
        raise StructuredQueryError("INVALID_PARENT_SPAN", "Parent span unavailable in this trace.")
    return parent


@dataclass
class Call:
    tool_name: str
    workspace_id: str
    call_id: str = field(default_factory=lambda: uuid4().hex)
    span_id: str = field(default_factory=lambda: uuid4().hex[:16])
    started_at: str = field(default_factory=_now)
    start_clock: float = field(default_factory=monotonic)
    context: TraceContext | None = None
    queries: QueryLog = field(default_factory=QueryLog)
    frames: FrameLog = field(default_factory=FrameLog)
    export: bytes | None = None

    @property
    def trace_id(self) -> str | None:
        return self.context.trace_id if self.context else None

    def event(self, db: sqlite3.Connection, kind: str, at: str, **payload: Any) -> None:
        db.execute(
            """INSERT INTO events (schema_version,event_id,trace_id,span_id,call_id,event_type,
               source,payload,occurred_at,recorded_at) VALUES ('1.0',?,?,?,?,?,'metrickite',?,?,?)""",
            (uuid4().hex, self.trace_id, self.span_id, self.call_id, kind,
             json.dumps({"tool_name": self.tool_name, **payload}), at, _now()),
        )

    def start(self, db: sqlite3.Connection, parent: str | None, arguments: Any) -> None:
        ctx = self.context
        db.execute(
            """INSERT INTO spans (span_id,trace_id,call_id,parent_span_id,operation,source,status,started_at)
               VALUES (?,?,?,?,?,'metrickite','running',?)""",
            (self.span_id, self.trace_id, self.call_id, parent, self.tool_name, self.started_at),
        )
        db.execute(
            """INSERT INTO calls (call_id,trace_id,root_span_id,host_tool_call_id,turn_id,correlation_id,
               workspace_id,tool_name,arguments,status,started_at) VALUES (?,?,?,?,?,?,?,?,?,'running',?)""",
            (self.call_id, self.trace_id, self.span_id, ctx and ctx.host_tool_call_id, ctx and ctx.turn_id,
             ctx and ctx.correlation_id, self.workspace_id, self.tool_name, json.dumps(arguments), self.started_at),
        )
        self.event(db, "tool.started", self.started_at, arguments=arguments)

    def finish(self, db: sqlite3.Connection, result: dict[str, Any], policy: TracePolicy) -> dict[str, str]:
        duration = round((monotonic() - self.start_clock) * 1000, 3)
        status = "completed" if result["ok"] else "failed"
        self.queries.save(db, self, policy, result)
        references = self.frames.save(db, self, policy, result)
        if self.export is not None:
            from metrickite.tracing import artifacts
            aid = uuid4().hex
            artifacts.save(db, policy, self.trace_id, {
                "artifact_id": aid, "name": "result.csv", "kind": "csv", "version": "1",
                "frame_ref_id": references["frame_ref_id"],
            }, self.call_id, self.export)
            references["artifact_id"] = aid
            self.event(db, "artifact.created", _now(), **references)
        ended_at = _now()
        summary = {k: result[k] for k in _SUMMARY_FIELDS if k in result}
        summary.update(references)
        if result["ok"] and self.tool_name == "load_workspace":
            self.event(db, "workspace.loaded", ended_at, workspace_id=self.workspace_id, **summary)
        elif result["ok"] and self.tool_name == "search_metrics":
            summary["candidates"] = [{k: m[k] for k in ("name", "description", "metric_type")}
                                     for m in result["metrics"]]
        elif result["ok"] and self.tool_name == "describe_metric":
            summary["metric_definition"] = result
        summary = policy.call_summary(summary)
        if result["ok"] and self.tool_name in {"search_metrics", "describe_metric"}:
            kind = "metric.searched" if self.tool_name == "search_metrics" else "metric.described"
            self.event(db, kind, ended_at, response_summary=summary)
        stage = result.get("failure_stage")
        error = None if result["ok"] else {
            "code": result["code"], "stage": stage, "error_type": result.get("error_type"),
        }
        db.execute(
            """UPDATE calls SET workspace_id=?,status=?,ended_at=?,duration_ms=?,response_summary=?,failure_stage=?,error=?
               WHERE call_id=?""",
            (self.workspace_id, status, ended_at, duration, json.dumps(summary), stage,
             json.dumps(error) if error else None, self.call_id),
        )
        db.execute("UPDATE spans SET status=?, ended_at=? WHERE span_id=?", (status, ended_at, self.span_id))
        self.event(db, f"tool.{status}", ended_at, duration_ms=duration, response_summary=summary,
                    failure_stage=stage, error=error)
        return references


def counts(db: sqlite3.Connection, trace_id: str) -> dict[str, Any]:
    # An existing trace can be inspected read-only before the first schema upgrade.
    stats = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='calls'").fetchone():
        for row in db.execute(
            """SELECT tool_name, count(*) AS call_count, sum(status='failed') AS failed_call_count,
                      sum(status='running') AS running_call_count, coalesce(round(sum(duration_ms),3),0) AS duration_ms
               FROM calls WHERE trace_id=? GROUP BY tool_name""", (trace_id,),
        ):
            values = dict(row)
            tool = values.pop("tool_name")
            stats[tool] = values
    return {"tool_stats": stats, "call_count": sum(t["call_count"] for t in stats.values()),
            "failed_call_count": sum(t["failed_call_count"] for t in stats.values())}


def inspect(
    db: sqlite3.Connection, policy: TracePolicy, trace_id: str | None, view: str, **filters: Any,
) -> dict[str, Any]:
    # Page by the unique start (or terminal) event, so call and timeline filters agree.
    page = timeline(db, policy, trace_id, view, **filters)
    ids = [event["call_id"] for event in page["events"]]
    items = {}
    if ids:
        placeholders = ",".join("?" for _ in ids)
        for row in db.execute(
            f"""SELECT c.*,s.parent_span_id FROM calls c JOIN spans s ON s.span_id=c.root_span_id
                WHERE c.trace_id IS ? AND c.call_id IN ({placeholders})""", (trace_id, *ids),
        ):
            item = dict(row)
            item["arguments"] = policy.call_arguments(item["tool_name"], json.loads(item["arguments"]))
            for key in ("response_summary", "error"):
                if item[key] is not None:
                    item[key] = json.loads(item[key])
            if item["response_summary"]:
                item["response_summary"] = policy.call_summary(item["response_summary"])
            items[item["call_id"]] = item
    return {view: [items[key] for key in ids], "next_cursor": page["next_cursor"]}


def link(db: sqlite3.Connection, event: dict[str, Any]) -> None:
    """Attach existing facts under the batch write lock. Never synthesize a second execution."""
    payload = event["payload"]
    tid, cid, host = event["trace_id"], payload["call_id"], payload.get("host_tool_call_id")
    row = db.execute("SELECT * FROM calls WHERE call_id=?", (cid,)).fetchone()
    if row is None:
        raise StructuredQueryError("CALL_NOT_FOUND", "Call unavailable.")
    if row["status"] == "running":
        raise StructuredQueryError("CALL_IN_PROGRESS", "Retry after the call has finished.")
    if (event.get("call_id", cid) != cid or row["trace_id"] not in (None, tid)
            or (host and row["host_tool_call_id"] not in (None, host))):
        raise StructuredQueryError("CALL_LINK_CONFLICT", "Call or host mapping already assigned.")
    event["call_id"] = cid
    event.setdefault("span_id", row["root_span_id"])
    db.execute("UPDATE calls SET trace_id=?,host_tool_call_id=coalesce(host_tool_call_id,?) WHERE call_id=?",
               (tid, host, cid))
    if row["trace_id"] is None:
        db.execute("""UPDATE spans SET trace_id=?,parent_span_id=coalesce(parent_span_id,
                      (SELECT root_span_id FROM traces WHERE trace_id=?)) WHERE call_id=?""", (tid, tid, cid))
        db.execute("UPDATE events SET trace_id=? WHERE call_id=?", (tid, cid))
        db.execute("UPDATE artifacts SET trace_id=? WHERE call_id=?", (tid, cid))
        db.execute("UPDATE frame_refs SET generation_trace_id=? WHERE generation_call_id=?", (tid, cid))
