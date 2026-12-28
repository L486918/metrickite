"""Deterministic read-only data profiler orchestrating discovery, stats, FK scoring, and questions."""

from __future__ import annotations

from pathlib import Path
import re
import time
from typing import Any, Sequence

from metrickite.errors import ExecutionError, suggest_candidates
from metrickite.modeling.fields import annotate_fields
from metrickite.modeling.questions import STATUS_VAL_RE, build_clarification_questions
from metrickite.modeling.relationships import discover_relationships
from metrickite.modeling.sources import (
    SUPPORTED_FILE_SUFFIXES,
    TableSpec,
    discover_sources,
    map_duckdb_to_ossie_type,
    quote_ident,
)
from metrickite.modeling.sql_hints import extract_sql_join_hints
from metrickite.runtime.executor import df_to_json_records, to_json_scalar


_SUPPORTED_FILE_SUFFIXES = SUPPORTED_FILE_SUFFIXES
_TableSpec = TableSpec
_quote_ident = quote_ident
_discover_sources = discover_sources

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

_STATUS_COL_RE = re.compile(
    r"(?:status|state|flag|type|reason|channel|stage|result|grade|tier)",
    re.IGNORECASE,
)
_NON_ADDITIVE_COL_RE = re.compile(
    r"(?:^rate$|_rate$|_pct$|_percent$|_ratio$|^avg_|_avg$|^mean_|active_.*_cnt|^uv$|^dau$|^mau$|^wau$)",
    re.IGNORECASE,
)
_KEY_COL_RE = re.compile(r"(?:^id$|_(?:id|uid|key|code|no|pk|fk)$)", re.IGNORECASE)


def _detect_string_partition_format(values: list[str]) -> tuple[str, str, str] | None:
    if not values:
        return None
    sample_count = len(values)
    for pattern, fmt, t_type, grain in _STRING_PARTITION_PATTERNS:
        hits = sum(1 for v in values if pattern.match(v.strip()))
        if hits / sample_count >= 0.95:
            return fmt, t_type, grain
    return None


def profile_datasource(
    data_path: str | Path,
    *,
    sample_limit: int = 1000,
    max_enum_values: int = 20,
    top_enum_values: int = 10,
    sql_dir: str | Path | None = None,
    schemas: Sequence[str] | None = None,
    table: str | None = None,
) -> dict[str, Any]:
    """Profile a source, or inspect one table without scanning its neighbours.

    Resolve names against the full inventory so a name shared across schemas
    keeps its usual prefix. A one-table profile has no cross-table evidence.
    """
    if type(sample_limit) is not int or sample_limit <= 0:
        raise ValueError("sample_limit must be a positive integer.")
    t_start = time.perf_counter()
    path = Path(data_path)
    source_type, conn, specs, declared_constraints = discover_sources(path, schemas=schemas)
    sql_hints = extract_sql_join_hints(Path(sql_dir)) if sql_dir else {}

    exec_counter = [0]
    tables_out: list[dict[str, Any]] = []
    tables_by_name: dict[str, dict[str, Any]] = {}
    try:
        if table is not None:
            matches = [
                spec for spec in specs
                if table == spec.logical_name or (not spec.is_file and table == spec.source)
            ]
            if len(matches) != 1:
                raise ExecutionError(
                    "DATASOURCE_TABLE_NOT_FOUND",
                    "The table name does not identify one dataset in this source.",
                    received=table,
                    candidates=suggest_candidates(table, (s.logical_name for s in specs)),
                    repair_hint="Use a logical name from the inventory or a DuckDB schema.table name.",
                )
            specs = matches
            declared_constraints = {s.logical_name: declared_constraints[s.logical_name] for s in specs}
        specs_by_name = {s.logical_name: s for s in specs}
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
                q_col = quote_ident(col_name)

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
                            v["value"] is not None and STATUS_VAL_RE.search(str(v["value"]))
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
            if row_count > 0 and not any(
                pk["source"] in ("declared_constraint", "inferred_unique_column")
                and (pk["source"] == "declared_constraint" or pk["confidence"] >= 0.9)
                for pk in cand_pks
            ):
                time_cands = [
                    c["name"] for c in columns_out if c["is_time_candidate"] and c["non_null_count"] == row_count
                ]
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
                                f"SELECT COUNT(*) FROM (SELECT DISTINCT {quote_ident(t_col)}, {quote_ident(k_col)} "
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

            tbl_entry = {
                "name": spec.logical_name,
                "source": spec.source,
                "row_count": row_count,
                "candidate_primary_keys": cand_pks,
                "declared_constraints": declared_constraints[spec.logical_name],
                "columns": columns_out,
                "sample_rows": sample_rows,
            }
            tables_out.append(tbl_entry)
            tables_by_name[spec.logical_name] = tbl_entry

        candidate_relationships, suppressed_collisions = discover_relationships(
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

    # Metric suggestions use the resolved table roles and key evidence.
    field_report = annotate_fields(tables_out, candidate_relationships)
    clarification_questions = build_clarification_questions(tables_out, candidate_relationships)
    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

    recommended_cnt = sum(1 for r in candidate_relationships if r["status"] == "recommended")
    ambiguous_cnt = sum(1 for r in candidate_relationships if r["status"] == "ambiguous")

    return {
        "datasource": path.resolve().as_posix(),
        "source_type": source_type,
        "tables": tables_out,
        "candidate_relationships": candidate_relationships,
        **field_report,
        "clarification_questions": clarification_questions,
        "profiling_stats": {
            "sample_limit": sample_limit,
            "sample_method": "distinct_hash_order",
            "sql_queries_executed": exec_counter[0],
            "elapsed_ms": elapsed_ms,
            "tables_profiled": len(tables_out),
            "columns_profiled": sum(len(t["columns"]) for t in tables_out),
            "metric_candidate_count": len(field_report["metric_candidates"]),
            "pending_metric_count": len(field_report["pending_metrics"]),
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
