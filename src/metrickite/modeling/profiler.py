"""Deterministic read-only data profiler and multi-signal foreign-key discovery."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
import time
from typing import Any, Sequence

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from metrickite.errors import ExecutionError
from metrickite.modeling.adoption import assess_relationships
from metrickite.modeling.naming import NamingPatterns
from metrickite.runtime.executor import df_to_json_records, to_json_scalar


_SUPPORTED_FILE_SUFFIXES = frozenset({".parquet", ".csv", ".json"})

_STRING_PARTITION_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$"),
        "%Y%m%d",
        "string",
        "day",
    ),
    (
        re.compile(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$"),
        "%Y-%m-%d",
        "string",
        "day",
    ),
    (
        re.compile(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$"),
        "%Y-%m",
        "string",
        "month",
    ),
    (
        re.compile(r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])$"),
        "%Y%m",
        "string",
        "month",
    ),
)

_FK_CONSTRAINT_RE = re.compile(
    r"FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+([^\s(]+)\s*\(([^)]+)\)",
    re.IGNORECASE,
)
_STATUS_COL_RE = re.compile(
    r"(?:status|state|flag|type|reason|channel|stage|result|grade|tier)",
    re.IGNORECASE,
)
_STATUS_VAL_RE = re.compile(
    r"(?:cancel|refund|fail|pending|void|error|inactive|deleted|test|reject)",
    re.IGNORECASE,
)
_NON_ADDITIVE_COL_RE = re.compile(
    r"(?:^rate$|_rate$|_pct$|_percent$|_ratio$|^avg_|_avg$|^mean_|active_.*_cnt|^uv$|^dau$|^mau$|^wau$)",
    re.IGNORECASE,
)
_KEY_COL_RE = re.compile(r"(?:^id$|_(?:id|uid|key|code|no|pk|fk)$)", re.IGNORECASE)
_TIME_NAME_HINT_RE = re.compile(r"(?:^dt$|^ym$|^date$|_dt$|_date$|_at$|_time$|^month)", re.IGNORECASE)
_DBT_REF_RE = re.compile(r"\{\{\s*ref\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")
_DBT_SOURCE_RE = re.compile(
    r"\{\{\s*source\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}"
)

_ENTITY_SYNONYMS: tuple[frozenset[str], ...] = (
    frozenset({"user", "usr", "buyer", "member", "account", "acct"}),
    frozenset({"customer", "cust", "client"}),
    frozenset({"product", "prod", "item", "sku", "goods"}),
    frozenset({"order", "ord", "trade", "txn", "transaction"}),
    frozenset({"store", "shop", "branch", "site"}),
    frozenset({"device", "node", "asset", "endpoint"}),
)


@dataclass(frozen=True)
class _TableSpec:
    logical_name: str
    schema_name: str | None
    raw_name: str
    source: str
    query_ref: str
    is_file: bool


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_file(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _qualify_duckdb_table(schema_name: str, table_name: str) -> str:
    return f"{_quote_ident(schema_name)}.{_quote_ident(table_name)}"


def _sanitize_dataset_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        return "dataset"
    if cleaned[0].isdigit():
        return f"ds_{cleaned}"
    return cleaned


def _dedupe_logical_name(candidate: str, used: set[str]) -> str:
    name = candidate
    idx = 2
    while name in used:
        name = f"{candidate}_{idx}"
        idx += 1
    used.add(name)
    return name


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


def _type_family(ossie_datatype: str) -> str | None:
    if ossie_datatype == "String":
        return "String"
    if ossie_datatype == "Integer":
        return "Integer"
    return None


def _strip_table_stem(table_name: str) -> str:
    stem = table_name.lower()
    for prefix in ("dim_", "d_", "fct_", "fact_", "dws_", "dwd_", "ads_", "ods_", "tbl_", "t_"):
        if stem.startswith(prefix):
            stem = stem[len(prefix) :]
            break
    if stem.endswith("ies") and len(stem) > 4:
        return stem[:-3] + "y"
    if stem.endswith("s") and not stem.endswith("ss") and len(stem) > 3:
        return stem[:-1]
    return stem


def _col_stem(col_name: str) -> tuple[str, bool]:
    lower = col_name.lower()
    if lower == "id":
        return "", True
    for suffix in ("_uid", "_id", "_key", "_code", "_no", "_pk", "_fk"):
        if lower.endswith(suffix):
            return lower[: -len(suffix)], True
    return lower, False


def _stems_related(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)):
        return True
    for group in _ENTITY_SYNONYMS:
        if a in group and b in group:
            return True
    return False


def _compute_name_score(
    from_col: str, to_table: str, to_col: str
) -> float:
    fc = from_col.lower()
    tc = to_col.lower()
    t_stem = _strip_table_stem(to_table)

    if fc == tc and fc != "id":
        return 1.0

    f_stem, f_is_key = _col_stem(fc)
    t_col_stem, t_is_key = _col_stem(tc)

    if tc == "id" and f_is_key and f_stem == t_stem and f_stem:
        return 0.95
    if tc != "id" and fc.endswith(f"_{tc}"):
        return 0.78
    if f_is_key and t_is_key:
        if t_col_stem and f_stem and f_stem.endswith(f"_{t_col_stem}"):
            return 0.78
        if _stems_related(f_stem, t_stem) or _stems_related(f_stem, t_col_stem):
            return 0.55
    if fc == "id" and tc == "id":
        return 0.10
    return 0.0


def _literal_match(fc: str, tc: str, family: str, to_table: str) -> str | None:
    """Narrow exceptions to the learned entity + suffix rule. No fuzzy prefix scores."""
    if family == "String" and fc == tc and len(fc) >= 3 and fc.isalpha() and not _col_stem(fc)[1]:
        return "shared_string_attribute"
    source, source_key = _col_stem(fc)
    target, target_key = _col_stem(tc)
    if source_key and target_key and source != target and target == _strip_table_stem(to_table):
        if any(source in group and target in group for group in _ENTITY_SYNONYMS):
            return "entity_synonym"
    return None


def _strip_quotes_ident(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "`"):
        return s[1:-1]
    return s


_JoinHints = dict[tuple[str, str, str, str], set[str]]


def _extract_sql_join_hints(sql_dir: Path) -> _JoinHints:
    """Keep the provenance of each equi-join, including joins seen in both sources."""
    hints: _JoinHints = {}
    if not sql_dir.is_dir():
        return hints

    for sql_file in sorted(sql_dir.rglob("*.sql")):
        try:
            text = sql_file.read_text(encoding="utf-8")
        except OSError:
            continue
        # Tag template references before parsing. One file can contain both plain
        # SQL and dbt joins, even for the same pair of tables.
        dbt_tables: dict[str, str] = {}

        def tag_reference(match: re.Match[str]) -> str:
            tag = f"__mk_dbt_ref_{len(dbt_tables)}"
            dbt_tables[tag] = match.group(1).lower()
            return tag

        cleaned = _DBT_REF_RE.sub(tag_reference, text)
        cleaned = _DBT_SOURCE_RE.sub(tag_reference, cleaned)
        # Skip remaining Jinja blocks while still attempting SQL parsing when clean
        cleaned = re.sub(r"\{\%.*?\%\}", " ", cleaned, flags=re.DOTALL)
        cleaned = re.sub(r"\{\{.*?\}\}", " ", cleaned, flags=re.DOTALL)
        try:
            statements = sqlglot.parse(cleaned, read="duckdb")
        except ParseError:
            continue

        for stmt in statements:
            if stmt is None:
                continue
            alias_map: dict[str, tuple[str, bool]] = {}
            for tbl in stmt.find_all(exp.Table):
                t_name = tbl.name
                if not t_name:
                    continue
                raw = t_name.lower()
                name = dbt_tables.get(raw, raw)
                alias_map[tbl.alias_or_name.lower()] = (name, raw in dbt_tables)
                alias_map.setdefault(name, (name, raw in dbt_tables))

            for join in stmt.find_all(exp.Join):
                on_expr = join.args.get("on")
                if on_expr is None:
                    continue
                for eq in on_expr.find_all(exp.EQ):
                    left = eq.left
                    right = eq.right
                    if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                        continue
                    if not (left.table and right.table and left.name and right.name):
                        continue
                    l_alias, r_alias = left.table.lower(), right.table.lower()
                    lt, l_dbt = alias_map.get(l_alias, (l_alias, False))
                    rt, r_dbt = alias_map.get(r_alias, (r_alias, False))
                    lc = left.name.lower()
                    rc = right.name.lower()
                    if lt != rt:
                        source = "dbt" if l_dbt or r_dbt else "sql"
                        hints.setdefault((lt, lc, rt, rc), set()).add(source)
                        hints.setdefault((rt, rc, lt, lc), set()).add(source)
    return hints


def _discover_sources(
    path: Path, schemas: Sequence[str] | None
) -> tuple[str, duckdb.DuckDBPyConnection, list[_TableSpec], dict[str, dict[str, Any]]]:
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
        specs: list[_TableSpec] = []
        raw_to_logical: dict[tuple[str, str], str] = {}
        for schema_name, obj_name in raw_objs:
            base = (
                f"{schema_name}_{obj_name}"
                if name_counts[obj_name] > 1
                else obj_name
            )
            logical = _dedupe_logical_name(_sanitize_dataset_name(base), used_names)
            raw_to_logical[(schema_name, obj_name)] = logical
            specs.append(
                _TableSpec(
                    logical_name=logical,
                    schema_name=schema_name,
                    raw_name=obj_name,
                    source=f"{schema_name}.{obj_name}",
                    query_ref=_qualify_duckdb_table(schema_name, obj_name),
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
                    from_cols = [_strip_quotes_ident(c) for c in m.group(1).split(",")]
                    target_raw = m.group(2).strip()
                    to_cols = [_strip_quotes_ident(c) for c in m.group(3).split(",")]
                    if "." in target_raw:
                        ts, tt = (_strip_quotes_ident(p) for p in target_raw.split(".", 1))
                    else:
                        ts, tt = str(s_name), _strip_quotes_ident(target_raw)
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
    if path.is_file() and path.suffix.lower() in _SUPPORTED_FILE_SUFFIXES:
        files = [path.resolve()]
    elif path.is_dir():
        files = sorted(
            [
                p.resolve()
                for p in path.rglob("*")
                if p.is_file() and p.suffix.lower() in _SUPPORTED_FILE_SUFFIXES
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
        logical = _dedupe_logical_name(_sanitize_dataset_name(f_path.stem), used_names)
        specs.append(
            _TableSpec(
                logical_name=logical,
                schema_name=None,
                raw_name=f_path.name,
                source=f_path.as_posix(),
                query_ref=_quote_file(f_path),
                is_file=True,
            )
        )
    declared = {
        s.logical_name: {"primary_keys": [], "unique_keys": [], "foreign_keys": []}
        for s in specs
    }
    return "files", conn, specs, declared


def _detect_string_partition_format(values: list[str]) -> tuple[str, str, str] | None:
    if not values:
        return None
    sample_count = len(values)
    for pattern, fmt, t_type, grain in _STRING_PARTITION_PATTERNS:
        hits = sum(1 for v in values if pattern.match(v.strip()))
        if hits / sample_count >= 0.95:
            return fmt, t_type, grain
    return None


def _classify_table_role(
    table_name: str,
    row_count: int,
    columns: list[dict[str, Any]],
    candidate_pks: list[dict[str, Any]],
    has_fk_out: bool,
) -> tuple[str, list[str]]:
    lower = table_name.lower()
    reasons: list[str] = []
    dim_score = 0
    fact_score = 0

    if lower.startswith(("dim_", "d_")):
        dim_score += 5
        reasons.append("dim_prefix")
    elif lower.startswith(("fct_", "fact_", "dws_", "dwd_", "ads_", "ods_", "event_", "log_")):
        fact_score += 5
        reasons.append("fact_prefix")

    has_time = any(c["is_time_candidate"] for c in columns)
    if has_time:
        fact_score += 2
        reasons.append("has_time_column")

    numeric_measures = [
        c for c in columns
        if c["ossie_datatype"] in ("Integer", "Decimal", "Float")
        and not c["is_key_like"]
        and not c["is_time_candidate"]
    ]
    if numeric_measures:
        fact_score += 1
        reasons.append("has_numeric_measures")

    has_single_pk = any(len(pk["columns"]) == 1 for pk in candidate_pks)
    has_only_composite_pk = bool(candidate_pks) and not has_single_pk
    if has_only_composite_pk:
        fact_score += 2
        reasons.append("composite_primary_key")
    elif has_single_pk:
        dim_score += 1
        reasons.append("single_pk")
        if not has_time:
            dim_score += 2
            reasons.append("no_time_column")

    if has_fk_out:
        fact_score += 1
        reasons.append("outgoing_fk")

    if fact_score >= dim_score:
        return "fact", reasons or ["default_fact"]
    return "dim", reasons


def _refine_roles_from_edges(
    tables_by_name: dict[str, dict[str, Any]],
    raw_edges: list[dict[str, Any]],
) -> None:
    """Use verified many-to-one keys, even when only a small part of a lookup is used."""
    in_many_to_one: set[str] = set()
    for edge in raw_edges:
        verification = edge["verification"]
        # A calendar may cover decades while the source only covers a month.
        # Neither table size nor containment in a truncated sample proves a role.
        if (
            verification
            and verification["verification_status"] == "passed"
            and edge["cardinality"] == "ManyToOne"
            and (
                edge["name_score"] >= 0.55
                or edge["is_declared_fk"]
                or edge["has_sql_hint"]
            )
        ):
            in_many_to_one.add(edge["to_table"])

    for t_name in in_many_to_one:
        tbl = tables_by_name[t_name]
        lower = t_name.lower()
        if lower.startswith(("fct_", "fact_", "dws_", "dwd_", "ads_", "ods_")):
            continue
        has_single_pk = any(len(pk["columns"]) == 1 for pk in tbl["candidate_primary_keys"])
        if tbl["role_hint"] == "fact" and has_single_pk:
            tbl["role_hint"] = "dim"
            tbl["role_reasons"].append("targeted_by_many_to_one_fk")


def _discover_relationships(
    conn: duckdb.DuckDBPyConnection,
    specs_by_name: dict[str, _TableSpec],
    tables_by_name: dict[str, dict[str, Any]],
    declared_constraints: dict[str, dict[str, Any]],
    sql_hints: _JoinHints,
    sample_limit: int,
    exec_counter: list[int],
) -> tuple[list[dict[str, Any]], int]:
    """Run multi-signal candidate foreign-key discovery across all profiled tables."""
    from metrickite.modeling.verification import (
        compatible_key_types,
        covers_declared_key,
        verify_key_data,
    )

    # A column pair from a composite FK is a lead, never a single-column FK.
    declared_fk_lookup: set[tuple[str, str, str, str]] = set()
    composite_parts: set[tuple[str, str, str, str]] = set()
    for from_name, info in declared_constraints.items():
        for fk in info["foreign_keys"]:
            pairs = declared_fk_lookup if len(fk["from_columns"]) == 1 else composite_parts
            for source_col, target_col in zip(fk["from_columns"], fk["to_columns"]):
                pairs.add((from_name, source_col, fk["to_table"], target_col))

    patterns = NamingPatterns(tables_by_name, declared_constraints)
    # An unsafe target is still worth reporting when the pair has evidence.
    # Keep eligibility separate so we never probe arbitrary pairs of non-keys.
    target_keys: list[tuple[str, dict[str, Any], bool]] = []
    for t_name, tbl in tables_by_name.items():
        if tbl["row_count"] == 0:
            continue
        for col in tbl["columns"]:
            if col["ossie_datatype"] not in ("String", "Integer") or col["is_time_candidate"]:
                continue
            eligible = (
                col["non_null_count"] == col["distinct_count"] == tbl["row_count"]
                and covers_declared_key([col["name"]], declared_constraints[t_name]) is not False
            )
            target_keys.append((t_name, col, eligible))

    raw_candidates: list[dict[str, Any]] = []
    suppressed_collisions = 0
    samples: dict[tuple[str, str], set] = {}

    def sample_keys(spec: _TableSpec, column: str) -> set:
        key = (spec.logical_name, column)
        if key not in samples:
            col = _quote_ident(column)
            exec_counter[0] += 1
            samples[key] = {row[0] for row in conn.execute(
                f"SELECT DISTINCT {col} FROM {spec.query_ref} WHERE {col} IS NOT NULL "
                f"ORDER BY hash({col}), 1 LIMIT {sample_limit}"
            ).fetchall()}
        return samples[key]

    for from_name, from_tbl in tables_by_name.items():
        if from_tbl["row_count"] == 0:
            continue
        from_spec = specs_by_name[from_name]
        for from_col in from_tbl["columns"]:
            from_family = _type_family(from_col["ossie_datatype"])
            if from_family is None or from_col["non_null_count"] == 0 or from_col["is_time_candidate"]:
                continue

            for to_name, to_col, eligible in target_keys:
                if from_name == to_name:
                    continue
                to_spec = specs_by_name[to_name]
                if not compatible_key_types(from_col["duckdb_type"], to_col["duckdb_type"]):
                    continue

                pair = (from_name, from_col["name"], to_name, to_col["name"])
                is_declared_fk = pair in declared_fk_lookup
                fc, tc = from_col["name"].lower(), to_col["name"].lower()
                lineage = set(sql_hints.get((from_name.lower(), fc, to_name.lower(), tc), ()))
                lineage.update(sql_hints.get(
                    (from_spec.raw_name.lower(), fc, to_spec.raw_name.lower(), tc), ()
                ))
                has_sql_hint = bool(lineage)

                name_evidence = patterns.match(from_name, from_col["name"], to_name, to_col["name"])
                legacy_score = _compute_name_score(from_col["name"], to_name, to_col["name"])
                # A shared anonymous field (e.g. "x") cannot identify an entity.
                # Keep synonyms like buyer_uid -> user_id without counting one
                # observation twice when the literal and learned matches agree.
                if fc == tc and not re.search(r"[^\W\d_]{2,}", fc):
                    legacy_score = 0.0
                name_evidence["literal_or_synonym_score"] = legacy_score
                name_evidence["literal_match"] = _literal_match(fc, tc, from_family, to_name)
                name_score = max(legacy_score, name_evidence["score"])
                # Stripping table prefixes can make unrelated keys identical.
                # Let a declaration or actual join disambiguate those names.
                unresolved_name = "ambiguous_target" in name_evidence["conflicts"] and not (
                    is_declared_fk or has_sql_hint
                )
                if unresolved_name:
                    name_score = 0.0

                names = name_evidence["evidence"]
                # A partial composite key can have a zero name score precisely
                # because the other part is missing. Keep its entity evidence.
                plausible = bool(
                    is_declared_fk or has_sql_hint or pair in composite_parts
                    or name_evidence["literal_match"]
                    or (names.get("entity_match") and names.get("suffix_match")
                        and names["target_key"] != "undeclared_alternative")
                    or (fc == tc and fc != "id" and legacy_score and (
                        from_col["is_key_like"] or to_col["is_key_like"]
                        or names["target_key"] == "composite_part"
                    ))
                )
                # Retain anonymous overlaps and integer-key collisions as sample
                # evidence, but do not run full checks on such pairs.
                if not plausible and not (
                    eligible and (fc == tc or (from_col["is_key_like"] and to_col["is_key_like"]))
                ):
                    continue

                # Range pruning for Integer keys
                if from_family == "Integer" and not plausible:
                    f_min, f_max = from_col["min"], from_col["max"]
                    t_min, t_max = to_col["min"], to_col["max"]
                    if f_min is not None and f_max is not None and t_min is not None and t_max is not None:
                        if f_max < t_min or f_min > t_max:
                            continue

                # Tiny cardinality string noise pruning
                if (
                    from_family == "String"
                    and from_col["distinct_count"] <= 2
                    and not plausible
                ):
                    continue

                # Reuse bounded distinct domains across collision probes. A
                # truncated target sample must never stand in for the full key set.
                if from_family == "Integer" and to_col["distinct_count"] <= sample_limit:
                    source_keys = sample_keys(from_spec, from_col["name"])
                    target_keys_sample = sample_keys(to_spec, to_col["name"])
                    sampled_distinct = len(source_keys)
                    matched_distinct = len(source_keys & target_keys_sample)
                else:
                    f_qcol = _quote_ident(from_col["name"])
                    t_qcol = _quote_ident(to_col["name"])
                    sql = (
                        f"WITH src AS ("
                        f"SELECT DISTINCT {f_qcol} AS k FROM {from_spec.query_ref} "
                        f"WHERE {f_qcol} IS NOT NULL ORDER BY hash({f_qcol}), 1 LIMIT {sample_limit}"
                        f"), dst AS ("
                        f"SELECT DISTINCT {t_qcol} AS k FROM {to_spec.query_ref} "
                        f"WHERE {t_qcol} IS NOT NULL"
                        f") SELECT COUNT(*) AS sampled_distinct, COUNT(dst.k) AS matched_distinct "
                        f"FROM src LEFT JOIN dst ON src.k = dst.k"
                    )
                    exec_counter[0] += 1
                    sampled_distinct, matched_distinct = conn.execute(sql).fetchone()
                if sampled_distinct == 0:
                    continue

                containment = matched_distinct / sampled_distinct
                orphan_sampled = sampled_distinct - matched_distinct
                source_distinct = from_col["distinct_count"]
                target_distinct = to_col["distinct_count"]
                truncated = sampled_distinct < source_distinct

                # Recheck plausible links before a biased sample can remove or
                # promote one. Keep sample statistics separate from full counts.
                verification = None
                if plausible:
                    exec_counter[0] += 1
                    try:
                        verification = verify_key_data(
                            conn, from_spec, to_spec, [from_col["name"]], [to_col["name"]],
                            declared_constraints[to_name],
                        )
                    except duckdb.Error:
                        verification = {
                            "verification_status": "pending",
                            "adoption": "proposed",
                            "reasons": ["verification_incomplete"],
                        }

                if containment < 0.80 and verification is None:
                    continue

                cardinality = (
                    "OneToOne"
                    if source_distinct == from_col["non_null_count"] == from_tbl["row_count"]
                    else "ManyToOne"
                )

                raw_candidates.append(
                    {
                        "from_table": from_name,
                        "from_column": from_col["name"],
                        "to_table": to_name,
                        "to_column": to_col["name"],
                        "type_family": from_family,
                        "cardinality": cardinality,
                        "sample_limit": sample_limit,
                        "sample_truncated": truncated,
                        "source_distinct": source_distinct,
                        "target_distinct": target_distinct,
                        "sampled_distinct": sampled_distinct,
                        "matched_distinct": matched_distinct,
                        "orphan_distinct_sampled": orphan_sampled,
                        "containment": containment,
                        "containment_denominator": sampled_distinct,
                        "reverse_coverage": matched_distinct / target_distinct if target_distinct else None,
                        "reverse_coverage_denominator": target_distinct,
                        "reverse_coverage_kind": (
                            "undefined" if not target_distinct else "lower_bound" if truncated else "exact"
                        ),
                        "verification": verification,
                        "name_score": round(name_score, 4),
                        "name_evidence": name_evidence,
                        "unresolved_name": unresolved_name,
                        "is_declared_fk": is_declared_fk,
                        "is_composite_fk_part": pair in composite_parts,
                        "has_sql_hint": has_sql_hint,
                        "lineage_sources": sorted(lineage),
                    }
                )

    _refine_roles_from_edges(tables_by_name, raw_candidates)

    # Score every surviving candidate using updated table role hints
    scored: list[dict[str, Any]] = []
    for cand in raw_candidates:
        from_role = tables_by_name[cand["from_table"]]["role_hint"]
        to_role = tables_by_name[cand["to_table"]]["role_hint"]
        gate3_compatible = to_role == "dim"

        verification = cand["verification"] or {}
        full_containment = verification.get("containment")
        containment = full_containment if full_containment is not None else cand["containment"]
        signals: list[str] = [f"containment={cand['containment']:.4f}"]
        if cand["sample_truncated"]:
            signals.append("reverse_coverage_lower_bound")
        if full_containment is not None:
            signals.append(f"full_containment={full_containment:.4f}")
        if cand["is_declared_fk"]:
            signals.append("declared_foreign_key")
        if cand["name_score"] > 0:
            signals.append(f"name_match={cand['name_score']:.2f}")
        if cand["name_evidence"]["role"]:
            signals.append(f"role={cand['name_evidence']['role']}")
        if "ambiguous_target" in cand["name_evidence"]["conflicts"]:
            signals.append("competing_name_targets")
        if not (cand["is_declared_fk"] or cand["has_sql_hint"] or cand["name_score"]):
            signals.append("insufficient_semantic_evidence")
        if cand["has_sql_hint"]:
            signals.append("sql_lineage_join")
        if "dbt" in cand["lineage_sources"]:
            signals.append("dbt_lineage_join")
        if cand["orphan_distinct_sampled"] > 0:
            signals.append(f"orphan_keys_sampled={cand['orphan_distinct_sampled']}")
        if not gate3_compatible:
            signals.append("target_not_dim_gate3_incompatible")
        if full_containment is None or verification.get("adoption") == "rejected":
            gate3_compatible = False
        elif full_containment < 0.80:
            # Preserve the discovery floor even if a small sample matched in full.
            gate3_compatible = False
            signals.append("low_full_containment")
        signals.extend(verification.get("reasons", []))

        if cand["is_declared_fk"]:
            confidence = 1.0
        else:
            if from_role == "fact" and to_role == "dim":
                role_bonus = 1.0
            elif from_role == "dim" and to_role == "dim":
                role_bonus = 0.85
            else:
                role_bonus = 0.35

            score = (
                0.45 * containment
                + 0.35 * cand["name_score"]
                + 0.08 * role_bonus
            )
            if cand["has_sql_hint"]:
                score = min(1.0, score + 0.25)

            # A small sample cannot establish low coverage. Even the *maximum*
            # possible coverage must be low, and semantic evidence weak.
            max_coverage = cand["source_distinct"] / cand["target_distinct"] if cand["target_distinct"] else 0
            if (
                cand["type_family"] == "Integer"
                and cand["name_score"] < 0.20
                and max_coverage < 0.25
                and not cand["has_sql_hint"]
            ):
                score -= 0.30
                signals.append("surrogate_key_collision_penalty")
            elif cand["name_score"] == 0.0 and max_coverage < 0.15 and not cand["has_sql_hint"]:
                score -= 0.15
                signals.append("low_coverage_name_mismatch_penalty")

            confidence = max(0.0, min(1.0, score))

        entry = {
            **cand,
            "confidence": round(confidence, 4),
            "verification_status": verification.get("verification_status", "pending"),
            "gate3_compatible": gate3_compatible,
            "signals": signals,
            "status": "low_confidence",
        }
        scored.append(entry)

    # Group by (from_table, from_column) to classify recommended / ambiguous / low_confidence
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in scored:
        grouped.setdefault((entry["from_table"], entry["from_column"]), []).append(entry)

    final_candidates: list[dict[str, Any]] = []
    for _, group in sorted(grouped.items()):
        group.sort(key=lambda e: (-e["confidence"], e["to_table"], e["to_column"]))
        eligible_dim = [e for e in group if e["gate3_compatible"]]
        top_dim = eligible_dim[0] if eligible_dim else None
        second_dim = eligible_dim[1] if len(eligible_dim) > 1 else None

        is_ambiguous = bool(
            top_dim is not None
            and second_dim is not None
            and top_dim["confidence"] >= 0.65
            and second_dim["confidence"] >= 0.55
            and (top_dim["confidence"] - second_dim["confidence"]) <= 0.12
        )

        for entry in group:
            if entry["unresolved_name"]:
                entry["status"] = "ambiguous"
                final_candidates.append(entry)
            elif entry is top_dim and entry["confidence"] >= 0.70 and not is_ambiguous:
                entry["status"] = "recommended"
                final_candidates.append(entry)
            elif is_ambiguous and entry in (top_dim, second_dim):
                entry["status"] = "ambiguous"
                final_candidates.append(entry)
            elif "surrogate_key_collision_penalty" in entry["signals"]:
                entry["status"] = "low_confidence"
                suppressed_collisions += 1
                final_candidates.append(entry)
            elif entry["verification"] or entry["confidence"] >= 0.35 or (
                entry["containment"] >= 0.80 and "target_not_dim_gate3_incompatible" not in entry["signals"]
            ):
                if "low_coverage_name_mismatch_penalty" in entry["signals"]:
                    suppressed_collisions += 1
                entry["status"] = "low_confidence"
                final_candidates.append(entry)

    final_candidates.sort(
        key=lambda e: (
            0 if e["status"] == "recommended" else 1 if e["status"] == "ambiguous" else 2,
            -e["confidence"],
            e["from_table"],
            e["from_column"],
            e["to_table"],
        )
    )
    return assess_relationships(tables_by_name, final_candidates), suppressed_collisions


def _build_clarification_questions(
    tables: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Generate actionable multiple-choice clarification questions with recommended defaults."""
    questions: list[dict[str, Any]] = []
    q_idx = 1

    # 1. Status/dirty enum filter clarification
    for tbl in tables:
        if tbl["role_hint"] != "fact":
            continue
        for col in tbl["columns"]:
            if col.get("is_status_like") and col.get("top_values"):
                dirty_vals = [
                    str(v["value"])
                    for v in col["top_values"]
                    if v["value"] is not None and _STATUS_VAL_RE.search(str(v["value"]))
                ]
                if dirty_vals:
                    clean_vals = [
                        str(v["value"])
                        for v in col["top_values"]
                        if v["value"] is not None and not _STATUS_VAL_RE.search(str(v["value"]))
                    ]
                    rec = (
                        f"排除 {', '.join(dirty_vals)}（核心口径仅计入 {', '.join(clean_vals[:3]) or '有效状态'}）"
                        if clean_vals
                        else "全量口径均计入，另建比率指标拆分各状态"
                    )
                    questions.append(
                        {
                            "id": f"q_{q_idx}",
                            "category": "status_filter",
                            "table": tbl["name"],
                            "field": col["name"],
                            "question": (
                                f"表 `{tbl['name']}` 的 `{col['name']}` 字段包含状态值 "
                                f"{[v['value'] for v in col['top_values'][:6]]}，计算核心累计指标时是否应排除 `{', '.join(dirty_vals)}`？"
                            ),
                            "options": [
                                rec,
                                "保留全量记录不做过滤，另建指标级 filters 拆分成功/异常状态",
                            ],
                            "recommended_option": rec,
                            "evidence": col["top_values"][:6],
                        }
                    )
                    q_idx += 1

    # 2. Ambiguous candidate relationships or multiple role-playing FKs to same dim
    ambiguous_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    role_playing_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rel in relationships:
        if rel["adoption"] == "ambiguous":
            ambiguous_groups.setdefault((rel["from_table"], rel["from_column"]), []).append(rel)
        elif rel["adoption"] == "verified":
            role_playing_groups.setdefault((rel["from_table"], rel["to_table"]), []).append(rel)

    for (f_tbl, f_col), grp in ambiguous_groups.items():
        opts = [f"关联 `{r['to_table']}.{r['to_column']}` (score={r['confidence']})" for r in grp]
        opts.append("暂不建立外键关联")
        questions.append(
            {
                "id": f"q_{q_idx}",
                "category": "ambiguous_relationship",
                "table": f_tbl,
                "field": f_col,
                "question": f"列 `{f_tbl}.{f_col}` 的关联有歧义。请确认它指向哪个对象。",
                "options": opts,
                "recommended_option": opts[-1],
                "evidence": grp,
            }
        )
        q_idx += 1

    for (f_tbl, t_tbl), grp in role_playing_groups.items():
        if len(grp) > 1:
            cols = [r["from_column"] for r in grp]
            rec = f"保留全部角色外键 ({', '.join(cols)}) 并各自命名关系，查询时使用 explicit_paths 消歧"
            questions.append(
                {
                    "id": f"q_{q_idx}",
                    "category": "ambiguous_relationship",
                    "table": f_tbl,
                    "field": ", ".join(cols),
                    "question": f"表 `{f_tbl}` 存在多个字段 {cols} 同时指向维表 `{t_tbl}`（角色扮演维度），应如何建模？",
                    "options": [
                        rec,
                        f"仅保留主外键 `{cols[0]}` 关联 `{t_tbl}`",
                    ],
                    "recommended_option": rec,
                    "evidence": grp,
                }
            )
            q_idx += 1

    # 3. Multiple time candidates on fact table
    for tbl in tables:
        if tbl["role_hint"] != "fact":
            continue
        t_cols = [c["name"] for c in tbl["columns"] if c["is_time_candidate"]]
        if len(t_cols) > 1:
            rec = f"以 `{t_cols[0]}` 作为 default_time，保留其余时间列支持 time_dimension 切换"
            questions.append(
                {
                    "id": f"q_{q_idx}",
                    "category": "time_dimension",
                    "table": tbl["name"],
                    "field": ", ".join(t_cols),
                    "question": f"事实表 `{tbl['name']}` 存在多个时间列 {t_cols}，默认分析口径应以哪个字段为准？",
                    "options": [rec] + [f"改以 `{c}` 作为 default_time" for c in t_cols[1:]],
                    "recommended_option": rec,
                    "evidence": t_cols,
                }
            )
            q_idx += 1

    # 4. Pre-aggregated / suspected non-additive columns
    for tbl in tables:
        non_add_cols = [c["name"] for c in tbl["columns"] if c.get("suspected_non_additive")]
        if non_add_cols:
            rec = f"标记为 additivity: non_additive + requires: [additivity]，禁止跨期/跨主键非法上卷"
            questions.append(
                {
                    "id": f"q_{q_idx}",
                    "category": "non_additive_rollup",
                    "table": tbl["name"],
                    "field": ", ".join(non_add_cols),
                    "question": (
                        f"表 `{tbl['name']}` 中的字段 {non_add_cols} 疑似预聚合指标/比率/去重计数，"
                        "是否需要在 MetricKite 扩展中开启防上卷保护？"
                    ),
                    "options": [rec, "改为依赖底层明细/DWS 原子字段重新定义派生比率"],
                    "recommended_option": rec,
                    "evidence": non_add_cols,
                }
            )
            q_idx += 1

    return questions


def profile_datasource(
    data_path: str | Path,
    *,
    sample_limit: int = 1000,
    max_enum_values: int = 20,
    top_enum_values: int = 10,
    sql_dir: str | Path | None = None,
    schemas: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Deterministically inspect a DuckDB DB or Parquet/CSV/JSON path and discover PKs/FKs."""
    if type(sample_limit) is not int or sample_limit <= 0:
        raise ValueError("sample_limit must be a positive integer.")
    t_start = time.perf_counter()
    path = Path(data_path)
    source_type, conn, specs, declared_constraints = _discover_sources(path, schemas=schemas)
    sql_hints = _extract_sql_join_hints(Path(sql_dir)) if sql_dir else {}

    exec_counter = [0]
    tables_out: list[dict[str, Any]] = []
    tables_by_name: dict[str, dict[str, Any]] = {}
    specs_by_name: dict[str, _TableSpec] = {s.logical_name: s for s in specs}

    try:
        for spec in specs:
            exec_counter[0] += 1
            desc_rows = conn.execute(f"DESCRIBE SELECT * FROM {spec.query_ref}").fetchall()

            exec_counter[0] += 1
            row_count = int(conn.execute(f"SELECT COUNT(*) FROM {spec.query_ref}").fetchone()[0])

            declared_single_pks = {
                pk[0] for pk in declared_constraints[spec.logical_name]["primary_keys"] if len(pk) == 1
            }

            columns_out: list[dict[str, Any]] = []
            for col_name_raw, raw_type_raw, *_ in desc_rows:
                col_name = str(col_name_raw)
                raw_type = str(raw_type_raw)
                ossie_dt = map_duckdb_to_ossie_type(raw_type)
                q_col = _quote_ident(col_name)

                if row_count == 0:
                    non_null_cnt = 0
                    distinct_cnt = 0
                    min_val: Any = None
                    max_val: Any = None
                elif ossie_dt in ("Opaque", "Boolean"):
                    exec_counter[0] += 1
                    non_null_cnt, distinct_cnt = conn.execute(
                        f"SELECT COUNT({q_col}), COUNT(DISTINCT {q_col}) FROM {spec.query_ref}"
                    ).fetchone()
                    min_val, max_val = None, None
                else:
                    exec_counter[0] += 1
                    non_null_cnt, distinct_cnt, raw_min, raw_max = conn.execute(
                        f"SELECT COUNT({q_col}), COUNT(DISTINCT {q_col}), MIN({q_col}), MAX({q_col}) "
                        f"FROM {spec.query_ref}"
                    ).fetchone()
                    min_val = to_json_scalar(raw_min)
                    max_val = to_json_scalar(raw_max)

                non_null_cnt = int(non_null_cnt or 0)
                distinct_cnt = int(distinct_cnt or 0)
                null_ratio = (row_count - non_null_cnt) / row_count if row_count > 0 else 0.0
                distinct_ratio = distinct_cnt / non_null_cnt if non_null_cnt > 0 else 0.0

                is_time_candidate = False
                time_col_type: str | None = None
                partition_format: str | None = None
                suggested_grain: str | None = None

                if ossie_dt == "Date":
                    is_time_candidate = True
                    time_col_type = "date"
                    suggested_grain = "day"
                elif ossie_dt in ("DateTime", "DateTimeTz"):
                    is_time_candidate = True
                    time_col_type = "timestamp"
                    suggested_grain = "second"
                elif ossie_dt == "String" and distinct_cnt > 0:
                    exec_counter[0] += 1
                    sample_strs = [
                        str(r[0])
                        for r in conn.execute(
                            f"SELECT DISTINCT {q_col} FROM {spec.query_ref} "
                            f"WHERE {q_col} IS NOT NULL ORDER BY 1 LIMIT 100"
                        ).fetchall()
                    ]
                    part_match = _detect_string_partition_format(sample_strs)
                    if part_match is not None:
                        partition_format, time_col_type, suggested_grain = part_match
                        is_time_candidate = True

                is_key_like = bool(
                    _KEY_COL_RE.search(col_name) or col_name in declared_single_pks
                )

                top_values: list[dict[str, Any]] = []
                is_status_like = False
                if (
                    not is_time_candidate
                    and not (distinct_cnt == non_null_cnt and is_key_like and row_count > max_enum_values)
                    and ossie_dt in ("String", "Boolean")
                    and 1 <= distinct_cnt <= max_enum_values
                    and non_null_cnt > 0
                ):
                    exec_counter[0] += 1
                    enum_rows = conn.execute(
                        f"SELECT {q_col}, COUNT(*) AS cnt FROM {spec.query_ref} "
                        f"WHERE {q_col} IS NOT NULL GROUP BY 1 ORDER BY cnt DESC, 1 ASC LIMIT {top_enum_values}"
                    ).fetchall()
                    top_values = [
                        {
                            "value": to_json_scalar(val),
                            "count": int(cnt),
                            "ratio": round(int(cnt) / non_null_cnt, 4),
                        }
                        for val, cnt in enum_rows
                    ]
                    is_status_like = bool(
                        _STATUS_COL_RE.search(col_name)
                        or any(
                            v["value"] is not None and _STATUS_VAL_RE.search(str(v["value"]))
                            for v in top_values
                        )
                    )

                suspected_non_additive = bool(
                    ossie_dt in ("Integer", "Decimal", "Float")
                    and not is_key_like
                    and (
                        _NON_ADDITIVE_COL_RE.search(col_name)
                        or spec.logical_name.lower().startswith("ads_")
                    )
                )

                columns_out.append(
                    {
                        "name": col_name,
                        "duckdb_type": raw_type,
                        "ossie_datatype": ossie_dt,
                        "non_null_count": non_null_cnt,
                        "distinct_count": distinct_cnt,
                        "null_ratio": round(null_ratio, 6),
                        "distinct_ratio": round(distinct_ratio, 6),
                        "min": min_val,
                        "max": max_val,
                        "is_key_like": is_key_like,
                        "is_time_candidate": is_time_candidate,
                        "time_column_type": time_col_type,
                        "partition_format": partition_format,
                        "suggested_min_grain": suggested_grain,
                        "top_values": top_values,
                        "is_status_like": is_status_like,
                        "suspected_non_additive": suspected_non_additive,
                    }
                )

            # Candidate primary keys
            cand_pks: list[dict[str, Any]] = []
            seen_pk_tuples: set[tuple[str, ...]] = set()
            for pk_cols in declared_constraints[spec.logical_name]["primary_keys"]:
                key_t = tuple(pk_cols)
                if key_t not in seen_pk_tuples:
                    seen_pk_tuples.add(key_t)
                    cand_pks.append(
                        {"columns": list(key_t), "confidence": 1.0, "source": "declared_constraint"}
                    )
            for uk_cols in declared_constraints[spec.logical_name]["unique_keys"]:
                key_t = tuple(uk_cols)
                if key_t not in seen_pk_tuples:
                    seen_pk_tuples.add(key_t)
                    cand_pks.append(
                        {"columns": list(key_t), "confidence": 0.98, "source": "declared_unique"}
                    )

            single_col_pks: list[tuple[int, str]] = []
            for col in columns_out:
                if (
                    row_count > 0
                    and col["non_null_count"] == row_count
                    and col["distinct_count"] == row_count
                    and col["ossie_datatype"] in ("String", "Integer")
                    and not col["is_time_candidate"]
                ):
                    priority = 0 if col["is_key_like"] else 1
                    single_col_pks.append((priority, col["name"]))
            for priority, pk_name in sorted(single_col_pks):
                key_t = (pk_name,)
                if key_t not in seen_pk_tuples:
                    seen_pk_tuples.add(key_t)
                    cand_pks.append(
                        {
                            "columns": [pk_name],
                            "confidence": 0.95 if priority == 0 else 0.75,
                            "source": "inferred_unique_column",
                        }
                    )

            # Composite PK fallback when no declared PK or single-col ID PK exists
            if row_count > 0 and not any(pk["source"] in ("declared_constraint", "inferred_unique_column") and (pk["source"] == "declared_constraint" or pk["confidence"] >= 0.9) for pk in cand_pks):
                time_cands = [c["name"] for c in columns_out if c["is_time_candidate"] and c["non_null_count"] == row_count]
                key_cands = [
                    c["name"]
                    for c in columns_out
                    if not c["is_time_candidate"]
                    and c["non_null_count"] == row_count
                    and c["ossie_datatype"] in ("String", "Integer")
                    and not c["suspected_non_additive"]
                ]
                key_cands.sort(key=lambda n: (0 if _KEY_COL_RE.search(n) else 1, n))
                found_comp = False
                for t_col in time_cands[:2]:
                    for k_col in key_cands[:4]:
                        if t_col == k_col:
                            continue
                        exec_counter[0] += 1
                        uniq_cnt = int(
                            conn.execute(
                                f"SELECT COUNT(*) FROM (SELECT DISTINCT {_quote_ident(t_col)}, {_quote_ident(k_col)} "
                                f"FROM {spec.query_ref}) AS _pk_chk"
                            ).fetchone()[0]
                        )
                        if uniq_cnt == row_count:
                            key_t = (t_col, k_col)
                            if key_t not in seen_pk_tuples:
                                seen_pk_tuples.add(key_t)
                                cand_pks.append(
                                    {
                                        "columns": [t_col, k_col],
                                        "confidence": 0.85,
                                        "source": "inferred_composite_time_key",
                                    }
                                )
                            found_comp = True
                            break
                    if found_comp:
                        break

            exec_counter[0] += 1
            sample_df = conn.execute(f"SELECT * FROM {spec.query_ref} LIMIT 3").df()
            sample_rows = df_to_json_records(sample_df, max_rows=3)

            has_fk_out = bool(declared_constraints[spec.logical_name]["foreign_keys"])
            role_hint, role_reasons = _classify_table_role(
                spec.logical_name, row_count, columns_out, cand_pks, has_fk_out
            )

            tbl_entry = {
                "name": spec.logical_name,
                "source": spec.source,
                "row_count": row_count,
                "role_hint": role_hint,
                "role_reasons": role_reasons,
                "candidate_primary_keys": cand_pks,
                "columns": columns_out,
                "sample_rows": sample_rows,
            }
            tables_out.append(tbl_entry)
            tables_by_name[spec.logical_name] = tbl_entry

        candidate_relationships, suppressed_collisions = _discover_relationships(
            conn=conn,
            specs_by_name=specs_by_name,
            tables_by_name=tables_by_name,
            declared_constraints=declared_constraints,
            sql_hints=sql_hints,
            sample_limit=sample_limit,
            exec_counter=exec_counter,
        )
    finally:
        conn.close()

    clarification_questions = _build_clarification_questions(tables_out, candidate_relationships)
    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

    recommended_cnt = sum(1 for r in candidate_relationships if r["status"] == "recommended")
    ambiguous_cnt = sum(1 for r in candidate_relationships if r["status"] == "ambiguous")

    return {
        "datasource": path.resolve().as_posix(),
        "source_type": source_type,
        "tables": tables_out,
        "candidate_relationships": candidate_relationships,
        "clarification_questions": clarification_questions,
        "profiling_stats": {
            "sample_limit": sample_limit,
            "sample_method": "distinct_hash_order",
            "sql_queries_executed": exec_counter[0],
            "elapsed_ms": elapsed_ms,
            "tables_profiled": len(tables_out),
            "columns_profiled": sum(len(t["columns"]) for t in tables_out),
            "recommended_relationships": recommended_cnt,
            "ambiguous_relationships": ambiguous_cnt,
            "adoption_counts": {
                decision: sum(r["adoption"] == decision for r in candidate_relationships)
                for decision in ("verified", "proposed", "ambiguous", "rejected")
            },
            "suppressed_collisions": suppressed_collisions,
            "clarification_question_count": len(clarification_questions),
        },
    }
