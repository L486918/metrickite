"""Immutable frame origins and per-call access and delivery records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, TYPE_CHECKING

from metrickite.errors import StructuredQueryError
from metrickite.tracing.events import timeline
from metrickite.tracing.policy import fingerprint, TracePolicy

if TYPE_CHECKING:
    from metrickite.tracing.calls import Call


SCHEMA = """
CREATE TABLE IF NOT EXISTS frame_refs (
    frame_ref_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    frame_id TEXT NOT NULL,
    content_hash TEXT,
    workspace_id TEXT NOT NULL,
    generation_call_id TEXT REFERENCES calls(call_id),
    generation_trace_id TEXT REFERENCES traces(trace_id),
    metadata TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS frame_origin ON frame_refs(store_id,session_id,frame_id);
CREATE TABLE IF NOT EXISTS frame_stores (
    store_id TEXT PRIMARY KEY,
    directory TEXT NOT NULL
);
"""

_FIELDS = ("operation", "columns", "row_count", "catalog_version", "frame_complete", "limit_truncated",
           "execution_source", "executed_at", "parent_frame_ids", "sql_refs")
_DELIVERY = ("row_count", "returned_row_count", "matched_row_count", "frame_complete", "selection_complete",
             "result_complete", "limit_truncated", "preview_truncated", "columns", "format", "amount_columns",
             "delivery_mode", "offset", "preview_limit", "next_cursor", "order_by", "filters")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def resolve(db: sqlite3.Connection, ref: str) -> sqlite3.Row:
    from metrickite.tracing.retention import require_active
    require_active(db, "frame", ref)
    row = db.execute(
        """SELECT f.*,s.directory FROM frame_refs f LEFT JOIN frame_stores s USING(store_id)
           WHERE f.frame_ref_id=?""", (ref,),
    ).fetchone()
    if not row:
        raise StructuredQueryError("FRAME_REF_NOT_FOUND", "Frame reference unavailable.")
    return row


def _delivery(result: dict[str, Any], call: Call, cursor: str | None) -> dict[str, Any]:
    spec = {key: result[key] for key in _DELIVERY if key in result}
    rows = result["returned_row_count"]
    offset = result.get("offset", 0)
    spec.update(batch_id=call.call_id, cursor=cursor, offset=offset, end_offset=offset + rows)
    spec.setdefault("delivery_mode", "preview")
    spec.setdefault("matched_row_count", result["row_count"])
    spec.setdefault("selection_complete", rows == spec["matched_row_count"])
    spec.setdefault("format", "raw")
    spec.setdefault("amount_columns", result.get("presentation", {}).get("amount_columns", []))
    query = result.get("query")
    if not isinstance(query, dict):
        query = {}
    spec.setdefault("order_by", result.get("presentation", {}).get("order_by") or query.get("order_by", []))
    spec.setdefault("filters", query.get("filters", []))
    return spec


@dataclass
class FrameLog:
    observations: list[tuple[str, str, str, Path, dict[str, Any]]] = field(default_factory=list)
    cursor: str | None = None
    expected_ref: str | None = None

    @staticmethod
    def reference(store_id: str, meta: dict[str, Any]) -> str:
        return fingerprint([store_id, meta.get("session_id"), meta.get("frame_id"),
                            meta.get("generation_id"), meta.get("content_hash")])

    def validate_reference(self, store_id: str, meta: dict[str, Any]) -> None:
        if self.expected_ref and self.reference(store_id, meta) != self.expected_ref:
            raise StructuredQueryError("FRAME_CONTENT_CHANGED", "The saved frame no longer matches this reference.")

    def observe(self, action: str, store_id: str, directory: Path, meta: dict[str, Any]) -> None:
        self.observations.append((action, _now(), store_id, directory, meta))

    def save(self, db: sqlite3.Connection, call: Call, policy: TracePolicy, result: dict[str, Any]) -> dict[str, str]:
        local = {}
        delivered = {}
        for action, at, store_id, directory, meta in self.observations:
            session, frame = meta["session_id"], meta["frame_id"]
            content_hash = meta.get("content_hash")
            ref = self.reference(store_id, meta)
            key = (store_id, session, frame)
            local[key] = ref
            parents = [local[(store_id, session, parent)] for parent in meta.get("parent_frame_ids", [])
                       if (store_id, session, parent) in local]
            details = {k: meta.get(k) for k in _FIELDS}
            details["sql_refs"] = meta.get("sql_refs", [])
            details["parent_frame_ref_ids"] = parents
            created = action == "created"
            if not policy.restricted:
                # Only trusted single-user mode can resolve a previously active store by path.
                db.execute("INSERT OR IGNORE INTO frame_stores VALUES (?,?)", (store_id, str(directory.resolve())))
            db.execute(
                """INSERT INTO frame_refs
                   (frame_ref_id,store_id,session_id,frame_id,content_hash,workspace_id,
                    generation_call_id,generation_trace_id,metadata) VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(frame_ref_id) DO UPDATE SET
                     generation_call_id=excluded.generation_call_id, generation_trace_id=excluded.generation_trace_id,
                     workspace_id=excluded.workspace_id, metadata=excluded.metadata
                   WHERE frame_refs.generation_call_id IS NULL AND excluded.generation_call_id IS NOT NULL""",
                (ref, store_id, session, frame, content_hash, call.workspace_id,
                 call.call_id if created else None, call.trace_id if created else None, json.dumps(details)),
            )
            if created:
                call.event(db, "frame.created", at, frame_ref_id=ref, relation="generated")
                if parents:
                    call.event(db, "frame.derived", at, frame_ref_id=ref, relation="derived",
                               parent_frame_ref_ids=parents)
            else:
                origin = resolve(db, ref)
                call.event(db, "frame.read", at, frame_ref_id=ref, relation="read")
                if origin["generation_call_id"] and origin["generation_call_id"] != call.call_id:
                    call.event(db, "frame.reused", at, frame_ref_id=ref, relation="reused")
            if (result["ok"] and "returned_row_count" in result
                    and (session, frame) == (result.get("session_id"), result.get("frame_id"))):
                delivered = {"frame_ref_id": ref, "store_id": store_id}
        if delivered:
            spec = policy.delivery(_delivery(result, call, self.cursor))
            call.event(db, "result.delivered", _now(), frame_ref_id=delivered["frame_ref_id"],
                       relation="delivered", delivery_spec=spec)
        return delivered


def inspect(db: sqlite3.Connection, policy: TracePolicy, trace_id: str, **filters: Any) -> dict[str, Any]:
    page = timeline(db, policy, trace_id, "lineage", **filters)
    relations = [
        {"event_id": e["event_id"], "event_type": e["event_type"], "call_id": e["call_id"],
         "span_id": e["span_id"], "occurred_at": e["occurred_at"], **e["payload"]}
        for e in page["events"]
    ]
    refs = list(dict.fromkeys(item["frame_ref_id"] for item in relations))
    frames = {}
    if refs:
        placeholders = ",".join("?" for _ in refs)
        for row in db.execute(f"SELECT * FROM frame_refs WHERE frame_ref_id IN ({placeholders})", refs):
            item = dict(row)
            item.update(json.loads(item.pop("metadata")))
            frames[item["frame_ref_id"]] = item
    return {"frames": [frames[ref] for ref in refs], "lineage": relations, "next_cursor": page["next_cursor"]}
