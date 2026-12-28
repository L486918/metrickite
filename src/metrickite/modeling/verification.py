"""Read-only checks for an explicit relationship, independent of discovery scores."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import duckdb

from metrickite.errors import ExecutionError
from metrickite.modeling.sources import (
    TableSpec as _TableSpec,
    discover_sources as _discover_sources,
    map_duckdb_to_ossie_type,
    quote_ident as _quote_ident,
)


def covers_declared_key(columns: Sequence[str], constraints: dict[str, Any]) -> bool | None:
    """Follow the model validator's rule: include every part of at least one key."""
    keys = constraints["primary_keys"] + constraints["unique_keys"]
    return any(set(key).issubset(columns) for key in keys) if keys else None


def compatible_key_types(left: str, right: str) -> bool:
    # Implicit casts can collapse distinct keys (e.g. '01' and '1').
    return left == right or (
        map_duckdb_to_ossie_type(left) == map_duckdb_to_ossie_type(right) == "Integer"
    )


def _key_groups(table: _TableSpec, columns: Sequence[str]) -> str:
    projection = ", ".join(f"{_quote_ident(col)} AS k{i}" for i, col in enumerate(columns))
    return f"SELECT {projection}, count(*) AS n FROM {table.query_ref} GROUP BY ALL"


def verify_key_data(
    conn: duckdb.DuckDBPyConnection,
    source: _TableSpec,
    target: _TableSpec,
    from_columns: Sequence[str],
    to_columns: Sequence[str],
    target_constraints: dict[str, Any],
) -> dict[str, Any]:
    """Count full, previously resolved keys without materializing a fanout join."""
    keys = [f"k{i}" for i in range(len(from_columns))]
    complete = " AND ".join(f"{key} IS NOT NULL" for key in keys)

    def totals(side: str) -> str:
        return f"""
            SELECT coalesce(sum(n), 0),
                   coalesce(sum(n) FILTER (WHERE {complete}), 0),
                   count(*) FILTER (WHERE {complete})
            FROM {side}
        """

    # An unmatched (including partially NULL) source row contributes one row to
    # a LEFT JOIN. A group with s rows and t matches adds s * (t - 1) more.
    sql = f"""
        WITH src AS ({_key_groups(source, from_columns)}),
             dst AS ({_key_groups(target, to_columns)})
        SELECT * FROM ({totals("src")})
        CROSS JOIN ({totals("dst")})
        CROSS JOIN (
            SELECT count(*), coalesce(sum(src.n), 0),
                   coalesce(sum(src.n::HUGEINT * (dst.n - 1)), 0)
            FROM src JOIN dst USING ({", ".join(keys)})
        )
    """
    (
        source_rows, non_null_rows, source_distinct,
        target_rows, target_non_null, target_distinct,
        matched_distinct, matched_rows, extra_rows,
    ) = conn.execute(sql).fetchone()

    target_null_rows = target_rows - target_non_null
    duplicates = target_non_null - target_distinct
    orphan_rows = non_null_rows - matched_rows
    covered = covers_declared_key(to_columns, target_constraints)
    reasons = []
    if not source_distinct:
        reasons.append("empty_source" if not source_rows else "no_non_null_source_keys")
    if not target_distinct:
        reasons.append("empty_target" if not target_rows else "no_non_null_target_keys")
    if covered is False:
        reasons.append("incomplete_target_key")
    if target_null_rows:
        reasons.append("null_target_key")
    if duplicates:
        reasons.append("duplicate_target_key")
    if extra_rows:
        reasons.append("join_fanout")
    if orphan_rows:
        reasons.append("unmatched_source_keys")

    # Passing data checks alone cannot establish business meaning or resolve
    # competing targets. Only hard structural failures warrant rejection.
    status, adoption = "passed", "proposed"
    if not source_distinct or not target_distinct:
        status = "pending"
    elif covered is False or target_null_rows or duplicates or extra_rows:
        status, adoption = "failed", "rejected"
    elif orphan_rows:
        status = "failed"

    return {
        "from_table": source.logical_name,
        "from_columns": list(from_columns),
        "to_table": target.logical_name,
        "to_columns": list(to_columns),
        "verification_status": status,
        "adoption": adoption,
        "reasons": reasons,
        "source_rows": source_rows,
        "source_null_rows": source_rows - non_null_rows,
        "source_non_null_rows": non_null_rows,
        "source_distinct": source_distinct,
        "target_rows": target_rows,
        "target_null_rows": target_null_rows,
        "target_distinct": target_distinct,
        "target_duplicate_rows": duplicates,
        "target_unique": target_rows == target_distinct if target_rows else None,
        "target_key_covered": covered,
        "matched_rows": matched_rows,
        "orphan_rows": orphan_rows,
        "matched_distinct": matched_distinct,
        "orphan_distinct": source_distinct - matched_distinct,
        "match_rate": matched_rows / non_null_rows if non_null_rows else None,
        "match_rate_denominator": non_null_rows,
        "containment": matched_distinct / source_distinct if source_distinct else None,
        "containment_denominator": source_distinct,
        "reverse_coverage": matched_distinct / target_distinct if target_distinct else None,
        "reverse_coverage_denominator": target_distinct,
        "reverse_coverage_kind": "exact" if target_distinct else "undefined",
        "join_type": "left",
        "rows_before_join": source_rows,
        "rows_after_join": source_rows + extra_rows,
        "row_count_delta": extra_rows,
    }


def _resolve_table(name: str, specs: list[_TableSpec]) -> _TableSpec:
    matches = [
        table for table in specs
        if name == table.logical_name or (not table.is_file and name == table.source)
    ]
    if len(matches) != 1:
        raise ExecutionError(
            "RELATIONSHIP_TABLE_NOT_FOUND",
            "Use a logical table name from profile or a schema-qualified DuckDB table.",
            received=name,
            candidates=[table.logical_name for table in specs],
        )
    return matches[0]


def _column_types(
    conn: duckdb.DuckDBPyConnection, table: _TableSpec, columns: Sequence[str]
) -> list[str]:
    schema = conn.execute(f"DESCRIBE SELECT * FROM {table.query_ref}").fetchall()
    types = {name: dtype for name, dtype, *_ in schema}
    missing = [col for col in columns if col not in types]
    if missing:
        raise ExecutionError(
            "RELATIONSHIP_COLUMN_NOT_FOUND",
            f"Unknown key columns in '{table.logical_name}'.",
            received=missing,
            candidates=list(types),
        )
    return [types[col] for col in columns]


def verify_relationship(
    data_path: str | Path,
    *,
    from_table: str,
    from_columns: Sequence[str],
    to_table: str,
    to_columns: Sequence[str],
    schemas: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Check one ordered tuple of column pairs without requiring a model or SQL history."""
    for columns in (from_columns, to_columns):
        if (
            not isinstance(columns, Sequence)
            or isinstance(columns, str)
            or not columns
            or any(not isinstance(col, str) or not col.strip() for col in columns)
            or len(set(columns)) != len(columns)
        ):
            raise ExecutionError(
                "INVALID_RELATIONSHIP_COLUMNS", "Provide a non-empty list of distinct column names."
            )
    if len(from_columns) != len(to_columns):
        raise ExecutionError("RELATIONSHIP_KEY_MISMATCH", "Provide one target column per source column.")

    try:
        source_type, conn, specs, constraints = _discover_sources(Path(data_path), schemas)
        try:
            source = _resolve_table(from_table, specs)
            target = _resolve_table(to_table, specs)
            from_types = _column_types(conn, source, from_columns)
            to_types = _column_types(conn, target, to_columns)
            for left, right in zip(from_types, to_types):
                if not compatible_key_types(left, right):
                    raise ExecutionError(
                        "RELATIONSHIP_TYPE_MISMATCH",
                        "Key types must match or both be integers.",
                        received=[left, right],
                    )
            result = verify_key_data(
                conn, source, target, from_columns, to_columns, constraints[target.logical_name]
            )
        finally:
            conn.close()
    except (duckdb.Error, OSError, ValueError) as exc:
        raise ExecutionError("RELATIONSHIP_VERIFICATION_FAILED", str(exc)) from exc

    return {
        "ok": True,
        "source_type": source_type,
        **result,
    }
