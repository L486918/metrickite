"""Stable evidence identities, completeness gaps, and data source versions."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from metrickite.modeling.profiler import _SUPPORTED_FILE_SUFFIXES


UNKNOWN_DATA_VERSION = "unknown"
EVIDENCE_CONTRACT_VERSION = "1"
_REQUIRED_FIELDS = {
    "evidence_id",
    "evidence_contract_version",
    "content_hash",
    "metadata_hash",
    "catalog_version",
    "data_version",
    "traceability",
}


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode()


def evidence_gaps(meta: dict[str, Any]) -> list[dict[str, str]]:
    """Return explicit gaps instead of upgrading a legacy frame to new evidence."""
    return [
        {"field": field, "kind": "missing_field"}
        for field in sorted(_REQUIRED_FIELDS - meta.keys())
    ]


def make_evidence(
    *,
    store_id: str,
    session_id: str,
    frame_id: str,
    content_hash: str,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """Derive evidence identity only from persisted frame facts."""
    evidence_meta = {
        "session_id": session_id,
        "frame_id": frame_id,
        "store_id": store_id,
        "content_hash": content_hash,
        "operation": meta.get("operation", "unknown"),
        "catalog_version": meta.get("catalog_version"),
        "data_version": meta.get("data_version", UNKNOWN_DATA_VERSION),
        "execution_source": meta.get("execution_source", "unknown"),
        "row_count": meta.get("row_count"),
        "columns": meta.get("columns", []),
        "executed_at": meta.get("executed_at"),
    }
    metadata_hash = "sha256:" + hashlib.sha256(_json_bytes(evidence_meta)).hexdigest()
    identity = [store_id, session_id, frame_id, content_hash, metadata_hash]
    evidence_id = "ev_" + hashlib.sha256(_json_bytes(identity)).hexdigest()[:32]
    return {
        "evidence_id": evidence_id,
        "evidence_contract_version": EVIDENCE_CONTRACT_VERSION,
        "traceability": "metrickite",
        "content_hash": content_hash,
        "metadata_hash": metadata_hash,
        "data_version": evidence_meta["data_version"],
        "evidence_gaps": [],
    }


def file_digest(path: Path) -> str:
    """Hash a local file without loading it into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def data_version(source: str | Path) -> str:
    """Fingerprint a checkpointed DuckDB file or a supported local file set."""
    path = Path(source)
    if path.is_dir():
        files = [
            (item.relative_to(path).as_posix(), file_digest(item))
            for item in sorted(path.rglob("*"))
            if item.is_file() and item.suffix.lower() in _SUPPORTED_FILE_SUFFIXES
        ]
        if not files:
            raise ValueError("No data files to version.")
        return "sha256:" + hashlib.sha256(json.dumps(files).encode()).hexdigest()
    if path.suffix.lower() in {".duckdb", ".db"} and Path(f"{path}.wal").exists():
        raise ValueError("Use a checkpointed DuckDB snapshot without a WAL.")
    return "sha256:" + file_digest(path)


def metadata_payload(meta: dict[str, Any]) -> dict[str, Any]:
    """Return the immutable evidence summary used by MCP responses and JSON export."""
    gaps = evidence_gaps(meta)
    return {
        "evidence_id": meta.get("evidence_id"),
        "evidence_contract_version": meta.get("evidence_contract_version"),
        "traceability": meta.get("traceability"),
        "content_hash": meta.get("content_hash"),
        "metadata_hash": meta.get("metadata_hash"),
        "data_version": meta.get("data_version", UNKNOWN_DATA_VERSION),
        "engine_version": meta.get("engine_version"),
        "verified_at_read": bool(meta.get("evidence_verified_at_read")),
        "evidence_gaps": gaps,
        "evidence_complete": not gaps and bool(meta.get("evidence_verified_at_read")),
    }
