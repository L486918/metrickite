"""Datasource discovery, identifier quoting, and DuckDB-to-Ossie type mapping."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Sequence

import duckdb

from metrickite.errors import ExecutionError


SUPPORTED_FILE_SUFFIXES = frozenset({".parquet", ".csv", ".json"})

_FK_CONSTRAINT_RE = re.compile(
    r"FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TableSpec:
    """Resolved physical table, view, or tabular file specification."""

    logical_name: str
    schema_name: str | None
    raw_name: str
    source: str
    query_ref: str
    is_file: bool


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_file(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def qualify_duckdb_table(schema_name: str, table_name: str) -> str:
    return f"{quote_ident(schema_name)}.{quote_ident(table_name)}"


def sanitize_dataset_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        return "dataset"
    if cleaned[0].isdigit():
        return f"ds_{cleaned}"
    return cleaned


def dedupe_logical_name(candidate: str, used: set[str]) -> str:
    name = candidate
    idx = 2
    while name in used:
        name = f"{candidate}_{idx}"
        idx += 1
    used.add(name)
    return name


def strip_quotes_ident(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "`"):
        return s[1:-1]
    return s


def map_duckdb_to_ossie_type(raw_type: str) -> str:
    """Map a DuckDB column type string to an Apache Ossie v0.3.0 datatype."""
    upper = raw_type.strip().upper()
    base = upper.split("(", 1)[0].strip()

    if base in {
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "INT",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
        "UHUGEINT",
        "INT1",
        "INT2",
        "INT4",
        "INT8",
    }:
        return "Integer"
    if base in {"DECIMAL", "NUMERIC", "DEC"}:
        return "Decimal"
    if base in {"FLOAT", "REAL", "DOUBLE", "FLOAT4", "FLOAT8"}:
        return "Float"
    if base in {"BOOLEAN", "BOOL", "LOGICAL"}:
        return "Boolean"
    if base == "DATE":
        return "Date"
    if base in {"TIME", "TIMETZ", "TIME WITH TIME ZONE"}:
        return "Time"
    if "WITH TIME ZONE" in upper or base in {"TIMESTAMPTZ"}:
        return "DateTimeTz"
    if base.startswith("TIMESTAMP") or base == "DATETIME":
        return "DateTime"
    if base in {"VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR", "UUID", "ENUM"}:
        return "String"
    return "Opaque"


def type_family(ossie_datatype: str) -> str | None:
    if ossie_datatype == "String":
        return "String"
    if ossie_datatype == "Integer":
        return "Integer"
    return None


def discover_sources(
    path: Path, schemas: Sequence[str] | None
) -> tuple[str, duckdb.DuckDBPyConnection, list[TableSpec], dict[str, dict[str, Any]]]:
    """Open DuckDB connection and collect table specs plus declared DuckDB constraints."""
    schema_filter = {s.strip() for s in schemas if s.strip()} if schemas else None

    if path.is_file() and path.suffix.lower() in {".duckdb", ".db"}:
        conn = duckdb.connect(str(path), read_only=True)
        raw_objs: list[tuple[str, str]] = []
        tbl_rows = conn.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() WHERE NOT internal ORDER BY 1, 2"
        ).fetchall()
        view_rows = conn.execute(
            "SELECT schema_name, view_name FROM duckdb_views() WHERE NOT internal ORDER BY 1, 2"
        ).fetchall()
        for schema_name, obj_name in [*tbl_rows, *view_rows]:
            if schema_filter is not None and schema_name not in schema_filter:
                continue
            raw_objs.append((str(schema_name), str(obj_name)))

        if not raw_objs:
            conn.close()
            raise ExecutionError(
                code="DATASOURCE_EMPTY_OR_NOT_FOUND",
                message=f"No user tables or views found in DuckDB database: {path}",
                received=str(path),
                repair_hint="Verify the DuckDB path or --schemas filter contains non-internal tables.",
            )

        name_counts: dict[str, int] = {}
        for _, tname in raw_objs:
            name_counts[tname] = name_counts.get(tname, 0) + 1

        used_names: set[str] = set()
        specs: list[TableSpec] = []
        raw_to_logical: dict[tuple[str, str], str] = {}
        for schema_name, obj_name in raw_objs:
            base = (
                f"{schema_name}_{obj_name}"
                if name_counts[obj_name] > 1
                else obj_name
            )
            logical = dedupe_logical_name(sanitize_dataset_name(base), used_names)
            raw_to_logical[(schema_name, obj_name)] = logical
            specs.append(
                TableSpec(
                    logical_name=logical,
                    schema_name=schema_name,
                    raw_name=obj_name,
                    source=f"{schema_name}.{obj_name}",
                    query_ref=qualify_duckdb_table(schema_name, obj_name),
                    is_file=False,
                )
            )

        declared_constraints: dict[str, dict[str, Any]] = {
            s.logical_name: {"primary_keys": [], "unique_keys": [], "foreign_keys": []}
            for s in specs
        }
        try:
            c_rows = conn.execute(
                "SELECT schema_name, table_name, constraint_type, constraint_text, constraint_column_names "
                "FROM duckdb_constraints()"
            ).fetchall()
        except duckdb.Error:
            c_rows = []

        for s_name, t_name, c_type, c_text, c_cols in c_rows:
            logical = raw_to_logical.get((str(s_name), str(t_name)))
            if logical is None:
                continue
            cols = [str(c) for c in (c_cols or [])]
            if c_type == "PRIMARY KEY" and cols:
                declared_constraints[logical]["primary_keys"].append(cols)
            elif c_type == "UNIQUE" and cols:
                declared_constraints[logical]["unique_keys"].append(cols)
            elif c_type == "FOREIGN KEY" and c_text:
                m = _FK_CONSTRAINT_RE.search(str(c_text))
                if m:
                    from_cols = [strip_quotes_ident(c) for c in m.group(1).split(",")]
                    target_raw = m.group(2).strip()
                    to_cols = [strip_quotes_ident(c) for c in m.group(3).split(",")]
                    if "." in target_raw:
                        ts, tt = (strip_quotes_ident(p) for p in target_raw.split(".", 1))
                    else:
                        ts, tt = str(s_name), strip_quotes_ident(target_raw)
                    to_logical = raw_to_logical.get((ts, tt))
                    if to_logical is None:
                        for (rs, rt), l_name in raw_to_logical.items():
                            if rt == tt:
                                to_logical = l_name
                                break
                    if to_logical is not None and len(from_cols) == len(to_cols):
                        declared_constraints[logical]["foreign_keys"].append(
                            {
                                "from_columns": from_cols,
                                "to_table": to_logical,
                                "to_columns": to_cols,
                            }
                        )

        return "duckdb", conn, specs, declared_constraints

    # File or directory of Parquet / CSV / JSON files
    files: list[Path] = []
    if path.is_file() and path.suffix.lower() in SUPPORTED_FILE_SUFFIXES:
        files = [path.resolve()]
    elif path.is_dir():
        files = sorted(
            [
                p.resolve()
                for p in path.rglob("*")
                if p.is_file() and p.suffix.lower() in SUPPORTED_FILE_SUFFIXES
            ],
            key=lambda p: p.relative_to(path.resolve()).as_posix(),
        )

    if not files:
        raise ExecutionError(
            code="DATASOURCE_EMPTY_OR_NOT_FOUND",
            message=f"Datasource not found or contains no DuckDB/Parquet/CSV/JSON files: {path}",
            received=str(path),
            repair_hint="Pass a .duckdb file, a .parquet/.csv/.json file, or a directory containing data files.",
        )

    conn = duckdb.connect(":memory:")
    used_names: set[str] = set()
    specs = []
    for f_path in files:
        logical = dedupe_logical_name(sanitize_dataset_name(f_path.stem), used_names)
        specs.append(
            TableSpec(
                logical_name=logical,
                schema_name=None,
                raw_name=f_path.name,
                source=f_path.as_posix(),
                query_ref=quote_file(f_path),
                is_file=True,
            )
        )
    declared = {
        s.logical_name: {"primary_keys": [], "unique_keys": [], "foreign_keys": []}
        for s in specs
    }
    return "files", conn, specs, declared
