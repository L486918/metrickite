"""Local session management and Parquet + JSON lineage snapshot persistence."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterator, Literal
import uuid

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from metrickite.errors import ExecutionError
from metrickite.runtime.executor import to_json_scalar
from metrickite.tracing.policy import MASK, TracePolicy
from metrickite.tracing.frames import FrameLog


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _json_sanitize(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _json_sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_sanitize(v) for v in obj]
    return to_json_scalar(obj)


class SessionStore:
    """Persist and cold-restore analysis frames as Parquet + metadata JSON."""

    def __init__(
        self, base_dir: Path | str = Path(".metrickite/sessions"), *, create: bool = True,
        policy: TracePolicy | None = None, frames: FrameLog | None = None,
    ) -> None:
        self.policy = policy or TracePolicy()
        self.frames = frames
        self.base_dir = self.policy.directory(Path(base_dir))
        if create:
            self.base_dir.mkdir(parents=True, exist_ok=True)

    @property
    def store_id(self) -> str:
        """Stable across restarts without exposing the configured filesystem path."""
        return hashlib.sha256(str(self.base_dir.resolve()).encode()).hexdigest()

    def _validate_id(self, value: str, kind: str) -> str:
        if not _SAFE_ID_RE.fullmatch(value):
            raise ExecutionError(
                code=f"INVALID_{kind.upper()}_ID",
                message=f"Invalid {kind}_id '{value}'. Only [A-Za-z0-9_-] up to 64 chars allowed.",
                received=value,
                repair_hint=f"Provide a valid alphanumeric {kind}_id.",
            )
        return value

    def _session_dir(self, session_id: str) -> Path:
        self._validate_id(session_id, "session")
        path = self.base_dir / session_id
        if path.is_symlink():
            raise ExecutionError("FRAME_NOT_FOUND", "Frame unavailable in this session store.")
        return path

    def create_session(self, session_id: str | None = None) -> str:
        if session_id is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            session_id = f"s_{stamp}_{uuid.uuid4().hex[:6]}"
        s_dir = self._session_dir(session_id)
        s_dir.mkdir(parents=True, exist_ok=True)
        return session_id

    def ensure_session(self, session_id: str | None = None) -> str:
        if session_id is None:
            return self.create_session()
        s_dir = self._session_dir(session_id)
        s_dir.mkdir(parents=True, exist_ok=True)
        return session_id

    @contextmanager
    def _reserve_frame(self, s_dir: Path) -> Iterator[tuple[str, Path]]:
        """Reserve an ID across server processes and publish metadata only when complete."""
        max_num = 0
        for meta_path in s_dir.glob("f_*.meta.json"):
            stem = meta_path.name.removesuffix(".meta.json")
            suffix = stem[2:]
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))
        while True:
            max_num += 1
            frame_id = f"f_{max_num:03d}"
            pending = s_dir / f".{frame_id}.pending"
            try:
                pending.touch(exist_ok=False)
            except FileExistsError:
                continue
            published = False
            try:
                meta = s_dir / f"{frame_id}.meta.json"
                parquet = s_dir / f"{frame_id}.parquet"
                if meta.is_symlink() or parquet.is_symlink():
                    raise ExecutionError("FRAME_NOT_FOUND", "Frame unavailable in this session store.")
                if meta.exists() or parquet.exists():
                    continue  # another writer finished between the scan and the reservation
                yield frame_id, pending
                pending.replace(meta)
                published = True
                return
            finally:
                if not published:
                    pending.unlink(missing_ok=True)

    def save_frame(
        self,
        session_id: str,
        df: pd.DataFrame,
        *,
        operation: str,
        catalog_version: str,
        query: dict[str, Any] | None = None,
        compiled_sql: str | None = None,
        parent_frame_ids: list[str] | None = None,
        summary: dict[str, Any] | None = None,
        execution_source: Literal["semantic", "independent_sql", "analysis"] | None = None,
        business_scope: dict[str, Any] | None = None,
        limit_truncated: bool | None = None,
        limit_probe_sql: str | None = None,
        sql_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        sid = self.ensure_session(session_id)
        s_dir = self._session_dir(sid)
        with self._reserve_frame(s_dir) as (frame_id, pending):
            parquet_path = s_dir / f"{frame_id}.parquet"
            if self.policy.results in {"raw", "redacted"}:
                stored = df if self.policy.results == "raw" else pd.DataFrame(MASK, index=df.index, columns=df.columns)
                table = pa.Table.from_pandas(stored, preserve_index=False)
                pq.write_table(table, parquet_path)

            meta: dict[str, Any] = {
                "frame_id": frame_id,
                "session_id": sid,
                "operation": operation,
                "catalog_version": catalog_version,
                "query": _json_sanitize(query or {}),
                "compiled_sql": compiled_sql,
                "execution_source": execution_source or ("independent_sql" if compiled_sql else "unknown"),
                "business_scope": _json_sanitize(business_scope or {}),
                "query_limit": (query or {}).get("limit"),
                "limit_probe_sql": limit_probe_sql,
                "limit_truncated": limit_truncated,
                "frame_complete": None if limit_truncated is None else not limit_truncated,
                "parent_frame_ids": list(parent_frame_ids or []),
                "summary": _json_sanitize(summary or {}),
                "columns": [str(c) for c in df.columns],
                "row_count": int(len(df)),
                "parquet_path": str(parquet_path),
                "executed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if sql_refs:
                meta["sql_refs"] = sql_refs
            if self.frames:
                meta["generation_id"] = uuid.uuid4().hex
            if self.frames and parquet_path.is_file():
                with parquet_path.open("rb") as stream:
                    meta["content_hash"] = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            meta = self.policy.frame_metadata(meta)
            pending.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if self.frames:
            self.frames.observe("created", self.store_id, self.base_dir, meta)
        return meta

    def load_frame(
        self, session_id: str, frame_id: str, *, preserve_decimal: bool = False,
        include_content_hash: bool = False,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        s_dir = self._session_dir(session_id)
        if not s_dir.is_dir():
            raise ExecutionError(
                code="SESSION_NOT_FOUND",
                message=f"Session '{session_id}' not found on disk.",
                received=session_id,
                repair_hint="Verify session_id or start a new query without session_id.",
            )

        self._validate_id(frame_id, "frame")
        parquet_path = s_dir / f"{frame_id}.parquet"
        meta_path = s_dir / f"{frame_id}.meta.json"
        if any(path.is_symlink() for path in (s_dir, parquet_path, meta_path)):
            raise ExecutionError("FRAME_NOT_FOUND", "Frame unavailable in this session store.")
        if not parquet_path.is_file() or not meta_path.is_file():
            existing = [m["frame_id"] for m in self.list_frames(session_id)]
            raise ExecutionError(
                code="FRAME_NOT_FOUND",
                message=f"Frame '{frame_id}' not found in session '{session_id}'.",
                received=frame_id,
                candidates=existing,
                repair_hint="Call inspect_session(session_id) to list available frame_ids.",
            )

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ExecutionError("FRAME_METADATA_MISMATCH", "Invalid stored frame metadata.")
        if self.policy.results in {"summary", "none"}:
            raise ExecutionError("FRAME_UNAVAILABLE", "Saved rows unavailable under this policy.")
        meta = self.policy.frame_metadata(meta)
        with parquet_path.open("rb") as stream:
            if include_content_hash or self.frames:
                meta["content_hash"] = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
                if self.frames:
                    self.frames.validate_reference(self.store_id, meta)
                stream.seek(0)
            df = pq.read_table(stream).to_pandas(integer_object_nulls=True)
        if (
            meta.get("session_id") != session_id or meta.get("frame_id") != frame_id
            or meta.get("row_count") != len(df) or meta.get("columns") != list(df.columns)
        ):
            raise ExecutionError(
                code="FRAME_METADATA_MISMATCH",
                message="Stored frame does not match its session metadata.",
                repair_hint="Restore the matching Parquet and metadata files or rerun the query.",
            )
        if self.policy.results == "redacted":
            df = pd.DataFrame(MASK, index=df.index, columns=df.columns)
        # Keep legacy callers' numeric DataFrames for ordinary decimals. Delivery
        # always reads the native values, including trailing fractional zeros.
        if not preserve_decimal:
            for col, dtype in df.dtypes.items():
                if dtype != object:
                    continue
                values = df[col].dropna()
                if not values.empty and isinstance(values.iloc[0], Decimal):
                    if all(Decimal(str(float(v))) == v for v in values):
                        df[col] = df[col].astype(float)
        if self.frames:
            self.frames.observe("read", self.store_id, self.base_dir, meta)
        return df, meta

    def expire_frame(self, origin) -> None:
        """Match a managed generation without decoding or returning protected rows."""
        if origin["store_id"] != self.store_id:
            raise ExecutionError("FRAME_STORE_MISMATCH", "Session store mismatch.")
        folder = self._session_dir(origin["session_id"])
        name = self._validate_id(origin["frame_id"], "frame")
        path = folder / (name + ".meta.json")
        parquet = folder / (name + ".parquet")
        if path.is_symlink() or parquet.is_symlink():
            raise ExecutionError("FRAME_NOT_FOUND", "Frame unavailable.")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("expired") and data.get("frame_ref_id") == origin["frame_ref_id"] and not parquet.exists():
            return
        with parquet.open("rb") as stream:
            data["content_hash"] = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        FrameLog(expected_ref=origin["frame_ref_id"]).validate_reference(self.store_id, data)
        # Keep an ID reservation and an explicit unavailable item in inspect_session.
        marker = {k: origin[k] for k in ("session_id", "frame_id", "frame_ref_id")}
        marker.update(expired=True, operation="expired", catalog_version=None, row_count=None, executed_at=None)
        temporary = folder / (name + "." + uuid.uuid4().hex + ".pending")
        with temporary.open("x", encoding="utf-8") as target:
            json.dump(marker, target)
        try:
            parquet.unlink()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def list_frames(self, session_id: str) -> list[dict[str, Any]]:
        s_dir = self._session_dir(session_id)
        if not s_dir.is_dir():
            raise ExecutionError(
                code="SESSION_NOT_FOUND",
                message=f"Session '{session_id}' not found on disk.",
                received=session_id,
                repair_hint="Verify session_id or run a query first.",
            )

        frames: list[dict[str, Any]] = []
        for meta_path in sorted(s_dir.glob("f_*.meta.json")):
            if not meta_path.is_symlink():
                frames.append(self.policy.frame_metadata(json.loads(meta_path.read_text(encoding="utf-8"))))
        frames.sort(key=lambda item: item["frame_id"])
        return frames
