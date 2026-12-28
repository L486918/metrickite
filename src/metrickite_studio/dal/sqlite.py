"""Persistent SQLite store for Studio conversations and execution traces.

Frame data stays exclusively in the Core session directory.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY, model_path TEXT, db_path TEXT, sessions_dir TEXT NOT NULL,
    catalog_version TEXT
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    workspace_id TEXT NOT NULL UNIQUE REFERENCES workspaces,
    model_name TEXT NOT NULL, metric_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_selection (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    source_id TEXT REFERENCES sources ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspaces,
    metrickite_session_id TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads ON DELETE CASCADE,
    role TEXT NOT NULL, template TEXT NOT NULL, delivery_mode TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]', caveats_json TEXT NOT NULL DEFAULT '[]',
    tables_json TEXT NOT NULL DEFAULT '[]',
    degraded INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id);
CREATE TABLE IF NOT EXISTS trace_steps (
    message_id TEXT NOT NULL REFERENCES messages ON DELETE CASCADE,
    step INTEGER NOT NULL, tool TEXT NOT NULL, args_json TEXT NOT NULL,
    summary_json TEXT NOT NULL, frame_id TEXT, elapsed_ms INTEGER NOT NULL,
    status TEXT NOT NULL, PRIMARY KEY(message_id, step)
);
"""


def _decode(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        k.removesuffix("_json"): json.loads(v) if k.endswith("_json") else v
        for k, v in dict(row).items()
    }


class StudioDB:
    """Async SQLite repository backed by a single persistent connection."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def _connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.path)
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("PRAGMA journal_mode = WAL")
            self._conn = conn
        return self._conn

    async def initialize(self) -> None:
        async with self._lock:
            conn = await self._connection()
            await conn.executescript(_SCHEMA)
            columns = await conn.execute_fetchall("PRAGMA table_info(messages)")
            if not any(col["name"] == "tables_json" for col in columns):
                await conn.execute(
                    "ALTER TABLE messages ADD COLUMN tables_json TEXT NOT NULL DEFAULT '[]'"
                )
            await conn.commit()

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    async def _write(self, sql: str, params: Sequence[Any]) -> None:
        async with self._lock:
            conn = await self._connection()
            await conn.execute(sql, params)
            await conn.commit()

    async def _rows(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        async with self._lock:
            conn = await self._connection()
            rows = await conn.execute_fetchall(sql, params)
            return [_decode(r) for r in rows]

    async def sources(self) -> list[dict[str, Any]]:
        return await self._rows(
            """SELECT s.*, w.model_path, w.db_path FROM sources s
               JOIN workspaces w ON s.workspace_id=w.id ORDER BY s.rowid"""
        )

    async def selection(self) -> dict[str, Any] | None:
        rows = await self._rows("SELECT source_id FROM studio_selection")
        return rows[0] if rows else None

    async def save_workspace(
        self,
        status: dict[str, Any],
        *,
        source: dict[str, Any] | None = None,
        remove: str | None = None,
    ) -> None:
        # Keep old workspace rows so historical threads remain readable offline.
        async with self._lock:
            conn = await self._connection()
            await conn.execute(
                """INSERT INTO workspaces VALUES (:id, :model_path, :db_path, :sessions_dir, :catalog_version)
                   ON CONFLICT(id) DO UPDATE SET catalog_version=excluded.catalog_version""",
                status,
            )
            if remove:
                await conn.execute("DELETE FROM sources WHERE id=?", (remove,))
            if source:
                await conn.execute(
                    """INSERT INTO sources VALUES (:source_id, :name, :id, :model_name, :metric_count)
                       ON CONFLICT(id) DO UPDATE SET name=excluded.name, workspace_id=excluded.workspace_id,
                       model_name=excluded.model_name, metric_count=excluded.metric_count""",
                    {**status, "source_id": source["id"], "name": source["name"]},
                )
                await conn.execute(
                    "INSERT OR REPLACE INTO studio_selection VALUES (1, ?)", (source["id"],)
                )
            await conn.commit()

    async def create_thread(self, workspace_id: str, session_id: str, title: str) -> dict[str, Any]:
        tid = uuid4().hex
        await self._write(
            "INSERT INTO threads(id,workspace_id,metrickite_session_id,title) VALUES(?,?,?,?)",
            (tid, workspace_id, session_id, title),
        )
        thread = await self.thread(tid)
        assert thread is not None
        return thread

    async def threads(self) -> list[dict[str, Any]]:
        return await self._rows("SELECT * FROM threads ORDER BY rowid DESC")

    async def thread(self, tid: str) -> dict[str, Any] | None:
        rows = await self._rows(
            "SELECT t.*, w.sessions_dir, w.db_path FROM threads t "
            "JOIN workspaces w ON w.id=t.workspace_id WHERE t.id=?",
            tid,
        )
        return rows[0] if rows else None

    async def delete_thread(self, tid: str) -> None:
        await self._write("DELETE FROM threads WHERE id=?", (tid,))

    async def begin_turn(self, tid: str, prompt: str, mode: str) -> str:
        mid = uuid4().hex
        async with self._lock:
            conn = await self._connection()
            await conn.executemany(
                "INSERT INTO messages(id,thread_id,role,template,delivery_mode,status) "
                "VALUES(?,?,?,?,?,?)",
                [
                    (uuid4().hex, tid, "user", prompt, mode, "done"),
                    (mid, tid, "assistant", "", mode, "running"),
                ],
            )
            await conn.commit()
        return mid

    async def finish(
        self,
        mid: str,
        template: str,
        citations: Sequence[dict[str, Any]] = (),
        caveats: Sequence[str] = (),
        tables: Sequence[dict[str, Any]] = (),
        degraded: bool = False,
        status: str = "done",
    ) -> None:
        await self._write(
            """UPDATE messages SET template=?, citations_json=?, caveats_json=?, tables_json=?,
               degraded=?, status=? WHERE id=?""",
            (
                template,
                json.dumps(list(citations), ensure_ascii=False),
                json.dumps(list(caveats), ensure_ascii=False),
                json.dumps(list(tables), ensure_ascii=False),
                int(degraded),
                status,
                mid,
            ),
        )

    async def messages(self, tid: str) -> list[dict[str, Any]]:
        rows = await self._rows("SELECT * FROM messages WHERE thread_id=? ORDER BY rowid", tid)
        for row in rows:
            row["degraded"] = bool(row.get("degraded"))
        return rows

    async def message(self, mid: str) -> dict[str, Any] | None:
        rows = await self._rows("SELECT * FROM messages WHERE id=?", mid)
        if not rows:
            return None
        rows[0]["degraded"] = bool(rows[0].get("degraded"))
        return rows[0]

    async def add_step(
        self,
        mid: str,
        step: int,
        tool: str,
        args: dict[str, Any],
        summary: dict[str, Any],
        frame_id: str | None,
        elapsed_ms: int,
        status: str,
    ) -> None:
        await self._write(
            "INSERT INTO trace_steps VALUES (?,?,?,?,?,?,?,?)",
            (
                mid,
                step,
                tool,
                json.dumps(args, ensure_ascii=False),
                json.dumps(summary, ensure_ascii=False),
                frame_id,
                elapsed_ms,
                status,
            ),
        )

    async def trace(self, mid: str, offset: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        return await self._rows(
            "SELECT * FROM trace_steps WHERE message_id=? ORDER BY step LIMIT ? OFFSET ?",
            mid,
            limit,
            offset,
        )
