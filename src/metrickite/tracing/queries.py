"""Request-local observations at semantic compilation and SQL submission boundaries."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import sqlite3
from time import monotonic
from typing import Any, Callable, TYPE_CHECKING
from uuid import uuid4

from metrickite.tracing.events import timeline
from metrickite.tracing.policy import TracePolicy

if TYPE_CHECKING:
    from metrickite.tracing.calls import Call


SCHEMA = """
CREATE TABLE IF NOT EXISTS sql_executions (
    sql_id TEXT PRIMARY KEY,
    call_id TEXT NOT NULL REFERENCES calls(call_id),
    query_ref TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sql_call ON sql_executions(call_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _protect(policy: TracePolicy, record: dict[str, Any]) -> dict[str, Any]:
    result = dict(record)
    # Both rendered SQL and the plan may contain literal filters and expressions.
    sql_category = "arguments" if policy.arguments != "raw" and policy.sql == "raw" else "sql"
    for key in ("compiled_sql", "executed_sql", "bindings", "business_scope"):
        result[key] = policy.protect(sql_category, record.get(key))
    result["query"] = policy.protect("arguments", record.get("query"))
    return result


@dataclass
class QueryLog:
    statements: list[dict[str, Any]] = field(default_factory=list)
    catalog_version: str | None = None
    auditing: bool = False

    def compiled(
        self, sql: str, purpose: str, dialect: str, *, query: dict | None = None,
        scope: dict | None = None, query_ref: str | None = None,
    ) -> dict[str, Any]:
        statement = {
            "sql_id": uuid4().hex, "query_ref": query_ref or uuid4().hex,
            "statement_type": purpose, "dialect": dialect, "query": query, "business_scope": scope,
            "catalog_version": self.catalog_version, "data_version": None, "data_version_status": "unknown",
            "snapshot_available": False, "compiled_sql": sql, "executed_sql": None,
            "bindings": [], "execution_status": "not_executed", "duration_ms": None,
            "compiled_at": _now(), "started_at": None, "ended_at": None, "error": None,
        }
        self.statements.append(statement)
        return statement

    def confirm_version(self, version: str) -> None:
        # Only reconciliation checks the same fingerprint before and after its queries.
        for row in self.statements:
            if row["statement_type"] in {"audit_query", "limit_probe"}:
                row.update(data_version=version, data_version_status="known")

    def inventory(self, conn: Any, sql: str, parameters: list[Any] | None = None) -> Any:
        statement = self.compiled(sql, "audit_inventory", "duckdb")
        return submit(statement, conn.execute, sql, parameters=parameters)

    def save(self, db: sqlite3.Connection, call: Call, policy: TracePolicy, result: dict[str, Any]) -> None:
        for row in self.statements:
            if not result["ok"] and row["statement_type"] == "main" and not row["started_at"]:
                row["error"] = {"code": result["code"], "stage": result.get("failure_stage")}
            data = _protect(policy, row)
            db.execute(
                "INSERT INTO sql_executions(sql_id,call_id,query_ref,details) VALUES(?,?,?,?)",
                (row["sql_id"], call.call_id, row["query_ref"], json.dumps(data, default=str)),
            )
            refs = {k: row[k] for k in ("sql_id", "query_ref", "statement_type")}
            if row["query"] and row["statement_type"] != "limit_probe":
                for stage in ("validated", "planned"):
                    call.event(db, f"query.{stage}", row["compiled_at"], **refs)
            call.event(db, "query.compiled", row["compiled_at"], **refs)
            if row["started_at"]:
                kind = "query.failed" if row["error"] else "query.executed"
                call.event(db, kind, row["ended_at"], **refs, duration_ms=row["duration_ms"], error=row["error"])


def submit(
    statement: dict[str, Any] | None, execute: Callable, sql: str, *,
    parameters: list[Any] | None = None, **options: Any,
) -> Any:
    """Record only SQL actually passed to an executor, including failed attempts."""
    if statement is None:
        return execute(sql, **options) if parameters is None else execute(sql, parameters, **options)
    statement.update(started_at=_now(), executed_sql=sql, bindings=[
        {"type": type(value).__name__, "value": value} for value in parameters or []
    ])
    start = monotonic()
    try:
        result = execute(sql, **options) if parameters is None else execute(sql, parameters, **options)
        statement["execution_status"] = "completed"
        return result
    except Exception as exc:
        # Database messages can contain raw SQL, filesystem paths or rejected rows.
        statement.update(execution_status="failed", error={
            "code": getattr(exc, "code", "SQL_EXECUTION_FAILED"), "error_type": type(exc).__name__,
        })
        raise
    finally:
        statement.update(ended_at=_now(), duration_ms=round((monotonic() - start) * 1000, 3))


def inspect(db: sqlite3.Connection, policy: TracePolicy, trace_id: str, **filters: Any) -> dict[str, Any]:
    page = timeline(db, policy, trace_id, "queries", **filters)
    ids = [event["payload"]["sql_id"] for event in page["events"]]
    rows = {}
    if ids:
        params = ",".join("?" for _ in ids)
        for row in db.execute(
            f"""SELECT s.*, c.trace_id,c.root_span_id,c.tool_name,c.workspace_id FROM sql_executions s
                JOIN calls c USING(call_id) WHERE c.trace_id=? AND s.sql_id IN ({params})""", (trace_id, *ids),
        ):
            rows[row["sql_id"]] = {
                **_protect(policy, json.loads(row["details"])), "trace_id": trace_id,
                "span_id": row["root_span_id"], "call_id": row["call_id"],
                "tool_name": row["tool_name"], "workspace_id": row["workspace_id"],
            }
    return {"queries": [rows[key] for key in ids], "next_cursor": page["next_cursor"]}
