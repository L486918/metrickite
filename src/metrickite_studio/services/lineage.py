"""Offline evidence resolution directly from Core's SessionStore."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from metrickite.errors import ExecutionError
from metrickite.runtime.evidence import (
    UNKNOWN_DATA_VERSION,
    cell_evidence,
    data_version,
    metadata_payload,
)
from metrickite.runtime.frame_reader import read_frame
from metrickite.runtime.session import SessionStore

from metrickite_studio.agent.guardrails import verify_frame


class Lineage:
    """Resolve cell lineage trees and paginated frame previews without the live DB."""

    def __init__(self, thread: dict[str, Any]) -> None:
        self.store = SessionStore(thread["sessions_dir"], create=False)
        self.sid: str = thread["metrickite_session_id"]
        self.path = Path(thread["db_path"])

    def source_state(self, version: str) -> str:
        if version == UNKNOWN_DATA_VERSION:
            return "unknown"
        try:
            return "verified" if data_version(self.path) == version else "changed"
        except (ValueError, OSError):
            return "unavailable"

    def cell(self, frame_id: str, row: int, column: str) -> dict[str, Any]:
        def visit(fid: str, ancestors: frozenset[str]) -> dict[str, Any]:
            if fid in ancestors or len(ancestors) >= 64:
                raise ExecutionError("INVALID_LINEAGE", "血缘存在循环或深度异常。")
            df, meta = verify_frame(self.store, self.sid, fid)
            next_ancestors = ancestors | {fid}
            parents = [visit(parent, next_ancestors) for parent in meta.get("parent_frame_ids", [])]
            node: dict[str, Any] = {
                k: meta.get(k)
                for k in (
                    "frame_id",
                    "operation",
                    "parent_frame_ids",
                    "compiled_sql",
                    "query",
                    "business_scope",
                    "row_count",
                    "catalog_version",
                    "executed_at",
                )
            }
            node.update(metadata_payload(meta), parents=parents)
            if not ancestors:
                if row < 0 or row >= len(df) or column not in df.columns:
                    raise ExecutionError("INVALID_CELL", "行号或列名无效。")
                node.update(cell_evidence(meta, df, row, column))
                node["source_status"] = self.source_state(meta["data_version"])
            return node

        return visit(frame_id, frozenset())

    def page(self, frame_id: str, cursor: str | None, page_size: int) -> dict[str, Any]:
        result = read_frame(
            self.store, self.sid, frame_id, cursor=cursor, page_size=page_size, delivery_mode="page"
        )
        if not result["evidence"]["evidence_complete"]:
            raise ExecutionError("FRAME_EVIDENCE_INCOMPLETE", "证据不完整。")
        result.pop("cell_evidence_ids", None)
        result["source_status"] = self.source_state(result["evidence"]["data_version"])
        return result
