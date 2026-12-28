"""Bounded, read-only MCP projections of the modeling profiler."""

from __future__ import annotations

from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from typing import Any

import duckdb

from metrickite.errors import ExecutionError
from metrickite.modeling.profiler import profile_datasource
from metrickite.modeling.sources import discover_sources as _discover_sources
from metrickite.semantic.catalog import CompiledSemanticCatalog


_MAX_KEYS = 20
_MAX_DATASETS_PER_TABLE = 10
_FOLD_IDENTIFIER = str.maketrans(ascii_uppercase, ascii_lowercase)


def _validate_request(data_path: str, offset: int, limit: int) -> Path:
    if not data_path.strip():
        # Path("") would silently inspect the server's working directory.
        raise ExecutionError(
            "DATASOURCE_EMPTY_OR_NOT_FOUND",
            "A data source path is required.",
            repair_hint="Pass the path to a DuckDB database, data file or directory.",
        )
    if offset < 0 or not 1 <= limit <= 100:
        raise ExecutionError(
            "INVALID_INSPECTION_PAGE",
            "Invalid inspection page.",
            repair_hint="Use offset >= 0 and a limit between 1 and 100.",
        )
    return Path(data_path)


def _page(total: int, offset: int, limit: int) -> dict[str, int | None]:
    end = offset + limit
    return {"offset": offset, "limit": limit, "next_offset": end if end < total else None}


def _read_error() -> dict[str, Any]:
    # DuckDB diagnostics may include the offending row, SQL or view definition.
    return ExecutionError(
        "DATASOURCE_READ_FAILED",
        "Could not read the specified data source or table.",
        repair_hint="Check file permissions, file format, database locks and view dependencies.",
    ).to_dict()


def inspect_datasource(
    data_path: str,
    offset: int,
    limit: int,
    *,
    catalog: CompiledSemanticCatalog | None,
    db_path: str | None,
) -> dict[str, Any]:
    """List sources without evaluating DuckDB views or profiling any table."""
    try:
        path = _validate_request(data_path, offset, limit)
        source_type, conn, specs, _ = _discover_sources(path, schemas=None)
        try:
            # A directory is an inventory. For a single file, also check that
            # the reader can bind it without returning any rows.
            if source_type == "files" and path.is_file():
                conn.execute(f"DESCRIBE SELECT * FROM {specs[0].query_ref}")
        finally:
            conn.close()

        scope: dict[str, Any] = {"loaded": catalog is not None, "dataset_count": 0}
        datasets: dict[str, list[str]] = {}
        reason = "no_model_loaded"
        if catalog is not None:
            scope.update(
                model_name=catalog.model_name,
                catalog_version=catalog.version_hash,
                dataset_count=len(catalog.datasets),
            )
            reason = "no_matching_source"
            if source_type == "duckdb" and (not db_path or Path(db_path).resolve() != path.resolve()):
                reason = "different_database"
            else:
                for ds in catalog.datasets.values():
                    source = ds.source
                    if source_type == "files":
                        source = Path(source).resolve().as_posix()
                    elif "." not in source:
                        source = f"main.{source}"
                    datasets.setdefault(source, []).append(ds.name)
    except ExecutionError as exc:
        return exc.to_dict()
    except (duckdb.Error, OSError, ValueError, RuntimeError):
        return _read_error()

    scope["matched_table_count"] = sum(spec.source in datasets for spec in specs)
    tables = []
    for spec in specs[offset : offset + limit]:
        names = datasets.get(spec.source, [])
        tables.append({
            "name": spec.logical_name,
            "source": spec.source,
            "datasets": names[:_MAX_DATASETS_PER_TABLE],
            "dataset_count": len(names),
            "unmodeled_reason": None if names else reason,
        })
    return {
        "ok": True,
        "source_type": source_type,
        "semantic_model": scope,
        "table_count": len(specs),
        "tables": tables,
        **_page(len(specs), offset, limit),
    }


def _unique_non_null(parts: list[dict[str, Any]], source: str, rows: int) -> bool | None:
    # A UNIQUE constraint may allow NULLs. Composite uniqueness comes from
    # the complete constraint or the profiler's full DISTINCT tuple check.
    if not rows:
        return None
    if any(col["non_null_count"] < rows for col in parts):
        return False
    if len(parts) == 1:
        return parts[0]["distinct_count"] == rows
    if source in {"declared_constraint", "declared_unique", "inferred_composite_time_key"}:
        return True
    return None


def _key_evidence(selected: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = selected["row_count"]
    # DuckDB may retain a constraint's spelling even when it differs from
    # DESCRIBE. Match ASCII case-insensitively and report actual field names.
    columns = {c["name"].translate(_FOLD_IDENTIFIER): c for c in selected["columns"]}
    keys: dict[tuple[str, ...], dict[str, Any]] = {}
    grain = {
        "status": "unknown",
        "columns": [],
        "basis": "empty_table" if not rows else "insufficient_key_evidence",
    }
    for key in selected["candidate_primary_keys"]:
        parts = [columns[name.translate(_FOLD_IDENTIFIER)] for name in key["columns"]]
        names = tuple(col["name"] for col in parts)
        if names in keys:
            continue
        source = key["source"]
        unique = _unique_non_null(parts, source, rows)
        keys[names] = {
            "columns": list(names),
            "source": source,
            "confidence": key["confidence"],
            "unique_non_null": unique,
        }
        # An incidental unique attribute is not sufficient evidence of grain.
        if key["columns"] == selected["role_evidence"]["grain"]:
            if source == "declared_constraint" or unique:
                grain = {
                    "status": "declared" if source == "declared_constraint" else "candidate",
                    "columns": list(names),
                    "basis": source,
                }
    return list(keys.values()), grain


def describe_table(data_path: str, table: str, offset: int, limit: int) -> dict[str, Any]:
    """Return only aggregate evidence from the selected table, never row values."""
    try:
        path = _validate_request(data_path, offset, limit)
        profile = profile_datasource(path, table=table)
    except ExecutionError as exc:
        return exc.to_dict()
    except (duckdb.Error, OSError, ValueError, OverflowError, RuntimeError):
        return _read_error()

    selected = profile["tables"][0]
    rows = selected["row_count"]
    columns = selected["columns"]
    keys, grain = _key_evidence(selected)

    return {
        "ok": True,
        "source_type": profile["source_type"],
        "name": selected["name"],
        "source": selected["source"],
        "row_count": rows,
        "role_hint": selected["role_hint"],
        "grain": grain,
        "candidate_primary_key_count": len(keys),
        "candidate_primary_keys": keys[:_MAX_KEYS],
        "column_count": len(columns),
        "columns": [
            {
                "name": col["name"],
                "ossie_datatype": col["ossie_datatype"],
                "semantic_role": col["semantic_role"],
                "non_null_count": col["non_null_count"],
                "null_count": rows - col["non_null_count"],
                "distinct_count": col["distinct_count"],
                "unique_non_null": col["distinct_count"] == rows if rows else None,
                "is_key_like": col["is_key_like"],
                "is_time_candidate": col["is_time_candidate"],
            }
            for col in columns[offset : offset + limit]
        ],
        **_page(len(columns), offset, limit),
    }
