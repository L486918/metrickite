"""Explicit local maintenance, opt-in per category. Never accept deletion requests through MCP."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json

from metrickite.errors import SemanticEngineError, StructuredQueryError
from metrickite.tracing import claims, frames

SCHEMA = """
CREATE TABLE IF NOT EXISTS expirations (
    category TEXT NOT NULL, id TEXT NOT NULL, expired_at TEXT NOT NULL,
    PRIMARY KEY(category,id)
);
"""


@dataclass(frozen=True)
class Retention:
    metadata_days: int | None = None
    conversation_days: int | None = None
    frame_days: int | None = None
    artifact_days: int | None = None

    def __post_init__(self):
        for value in vars(self).values():
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("Retention periods are nonnegative whole days or None.")


def expired(db, category, key):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='expirations'").fetchone()
                and db.execute("SELECT 1 FROM expirations WHERE category=? AND id=?", (category, key)).fetchone())


def require_active(db, category, key):
    if expired(db, category, key):
        raise StructuredQueryError(category.upper() + "_EXPIRED", "Historical resource expired.")


def purge(store, rules, *, now=None):
    """Forget only verified managed generations. Never follow paths provided by an event."""
    from metrickite.runtime.session import SessionStore

    now = now or datetime.now(timezone.utc)
    report = {"expired": [], "warnings": []}

    def due(at, days):
        return days is not None and at and datetime.fromisoformat(at) <= now - timedelta(days=days)

    with store._transaction(write=True) as db:
        def mark(category, key):
            db.execute("INSERT OR IGNORE INTO expirations VALUES (?,?,?)", (category, key, now.isoformat()))
            report["expired"].append([category, key])

        if rules.frame_days is not None:
            for ref, metadata in db.execute("SELECT frame_ref_id,metadata FROM frame_refs"):
                if expired(db, "frame", ref) or not due(json.loads(metadata).get("executed_at"), rules.frame_days):
                    continue
                origin = frames.resolve(db, ref)
                try:
                    claims.load(origin, store.policy, store.sessions)
                    directory = store.sessions if store.policy.restricted else origin["directory"] or store.sessions
                    sessions = SessionStore(directory, create=False, policy=store.policy)
                    folder = sessions._session_dir(origin["session_id"])
                    name = sessions._validate_id(origin["frame_id"], "frame")
                    # Leave the generation marker to prevent another frame reusing the same ID.
                    path = folder / (name + ".meta.json")
                    marker = {k: origin[k] for k in ("session_id", "frame_id", "frame_ref_id")}
                    marker["expired"] = True
                    path.write_text(json.dumps(marker), encoding="utf-8")
                    (folder / (name + ".parquet")).unlink()
                    db.execute("UPDATE frame_refs SET metadata=?,content_hash=NULL WHERE frame_ref_id=?",
                               (json.dumps({"expired": True}), ref))
                    mark("frame", ref)
                except (SemanticEngineError, ValueError, OSError, TypeError) as exc:
                    report["warnings"].append([ref, getattr(exc, "code", "FRAME_UNAVAILABLE")])

        for row in db.execute("SELECT artifact_id,details FROM artifacts WHERE content IS NOT NULL"):
            info = json.loads(row[1])
            if due(info.get("created_at"), rules.artifact_days) or due(info.get("expires_at"), 0):
                info["expires_at"] = now.isoformat()
                db.execute("UPDATE artifacts SET content=NULL, details=? WHERE artifact_id=?",
                           (json.dumps(info), row[0]))
                mark("artifact", row[0])

        for row in db.execute("SELECT trace_id,ended_at FROM traces WHERE ended_at IS NOT NULL"):
            tid, ended = row
            if expired(db, "metadata", tid):
                continue
            forget = due(ended, rules.metadata_days)
            if forget or due(ended, rules.conversation_days):
                db.execute("""UPDATE events SET payload=json_object('question',null),metadata=NULL
                              WHERE trace_id=? AND event_type='user.question'""", (tid,))
                db.execute("""UPDATE events SET payload=json_set(payload,'$.answer',NULL),metadata=NULL
                              WHERE trace_id=? AND event_type='agent.answer'""", (tid,))
                db.execute("""UPDATE events SET payload='{}',metadata=NULL WHERE trace_id=?
                              AND event_type IN ('user.clarification','agent.clarification','agent.assumption',
                              'agent.decision','agent.intent')""", (tid,))
                db.execute("UPDATE traces SET attributes=json_remove(attributes,'$.metadata') WHERE trace_id=?", (tid,))
                db.execute("UPDATE events SET metadata=NULL WHERE trace_id=?", (tid,))
                db.execute("""UPDATE claim_items SET details=json_remove(details,'$.statement','$.location',
                              '$.display_value','$.metadata') WHERE trace_id=?""", (tid,))
                db.execute("DELETE FROM verification_runs WHERE trace_id=?", (tid,))
                mark("conversation", tid)
            if forget:
                db.execute("DELETE FROM event_receipts WHERE event_id IN (SELECT event_id FROM events WHERE trace_id=?)",
                           (tid,))
                for table in ("events", "event_batches", "transformations", "claim_items", "verification_runs"):
                    db.execute(f"DELETE FROM {table} WHERE trace_id=?", (tid,))
                db.execute("DELETE FROM host_turns WHERE trace_id=?", (tid,))
                db.execute("DELETE FROM sql_executions WHERE call_id IN (SELECT call_id FROM calls WHERE trace_id=?)",
                           (tid,))
                db.execute("UPDATE traces SET attributes='{}',status='expired',started_at='',ended_at=NULL WHERE trace_id=?",
                           (tid,))
                db.execute("""UPDATE spans SET parent_span_id=NULL,operation='',status='expired',started_at='',
                              ended_at=NULL WHERE trace_id=?""", (tid,))
                db.execute("""UPDATE calls SET host_tool_call_id=NULL,turn_id=NULL,correlation_id=NULL,
                              arguments='{}',response_summary=NULL,error=NULL,tool_name='',workspace_id='',
                              started_at='',ended_at=NULL,duration_ms=NULL,status='expired',failure_stage=NULL
                              WHERE trace_id=?""", (tid,))
                mark("metadata", tid)
    return report
