"""Read-only projections of semantic discovery and independent key checks."""

from __future__ import annotations

import json
from typing import Any, Literal

import duckdb

from metrickite.errors import ExecutionError, SemanticEngineError, suggest_candidates
from metrickite.mcp_server import inspection
from metrickite.modeling import profile_datasource, verify_relationship as check_relationship


_Record = dict[str, Any]
_MAX_EVIDENCE_BYTES = 64 * 1024
_MAX_ERROR_CANDIDATES = 20
_KEY_REPAIRS = {
    "RELATIONSHIP_TABLE_NOT_FOUND": "Use a name from inspect_datasource or an exact DuckDB schema.table.",
    "RELATIONSHIP_COLUMN_NOT_FOUND": "Use describe_table to check the exact column names on both tables.",
    "RELATIONSHIP_TYPE_MISMATCH": "Use describe_table to find matching types or two integer columns.",
    "INVALID_RELATIONSHIP_COLUMNS": "Pass a non-empty array of distinct column names on each side.",
    "RELATIONSHIP_KEY_MISMATCH": "Provide one target column per source column, in matching order.",
}
_ROLE_FIELDS = (
    "name", "row_count", "initial_role_hint", "initial_role_reasons",
    "role_hint", "role_reasons", "role_evidence",
)


def _resolve_table(profile: _Record, table: str | None) -> str | None:
    if table is None:
        return None
    matches = [
        t["name"] for t in profile["tables"]
        if table == t["name"] or (profile["source_type"] == "duckdb" and table == t["source"])
    ]
    if len(matches) != 1:
        raise ExecutionError(
            "DATASOURCE_TABLE_NOT_FOUND",
            "The table name does not identify one dataset in this source.",
            received=table,
            candidates=suggest_candidates(table, (t["name"] for t in profile["tables"])),
            repair_hint="Use a logical name from inspect_datasource or an exact DuckDB schema.table.",
        )
    return matches[0]


def _role(table: _Record) -> _Record:
    # Never expose the full table, columns, or clarification questions: they
    # can contain sample rows, min/max, enum values and example filters.
    role = {key: table[key] for key in _ROLE_FIELDS}
    if role["role_hint"] == "unknown":
        role["next_step"] = "核对每行代表的事件、快照或实体，补充键声明或关联 SQL 后复核角色。"
    return role


def _page(records: list[_Record], offset: int, limit: int) -> tuple[list[_Record], _Record]:
    # A single edge may carry both sample and full counts. Keep records intact
    # and advance by the actual page size, even if the byte cap is hit first.
    page = []
    remaining = _MAX_EVIDENCE_BYTES
    for record in records[offset : offset + limit]:
        remaining -= len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
        if remaining < 0:
            if not page:
                raise ExecutionError(
                    "DISCOVERY_RECORD_TOO_LARGE",
                    "One evidence record exceeds the MCP response budget.",
                    repair_hint="Run metrickite profile locally to inspect the complete record.",
                )
            break
        page.append(record)
    end = offset + len(page)
    return page, {"offset": offset, "limit": limit, "next_offset": end if end < len(records) else None}


def _discover(
    view: Literal["roles", "relationships", "metrics"],
    data_path: str,
    table: str | None,
    offset: int,
    limit: int,
    sample_limit: int,
    sql_dir: str | None,
    schemas: list[str] | None,
) -> _Record:
    try:
        path = inspection._validate_request(data_path, offset, limit)
        if sample_limit <= 0:
            raise ExecutionError(
                "PROFILE_FAILED", "sample_limit must be a positive integer.",
                repair_hint="Set sample_limit to a positive integer, e.g. 1000.",
            )
        # Filtering before profiling would discard competing targets, change
        # inferred roles and allow a different set of default aggregations.
        profile = profile_datasource(path, sample_limit=sample_limit, sql_dir=sql_dir, schemas=schemas)
        name = _resolve_table(profile, table)
        result = {
            "ok": True,
            "source_type": profile["source_type"],
            "tables_profiled": len(profile["tables"]),
            "table": name,
        }
        if view == "roles":
            roles = [_role(t) for t in profile["tables"] if name is None or t["name"] == name]
            page, paging = _page(roles, offset, limit)
            return {**result, "table_count": len(roles), "tables": page, **paging}

        # These profiler sections are aggregate-only, separate from raw tables.
        # Preserve the CLI evidence, ranking, adoption and next steps verbatim.
        if view == "relationships":
            edges = [
                edge for edge in profile["candidate_relationships"]
                if name is None or name in (edge["from_table"], edge["to_table"])
            ]
            page, paging = _page(edges, offset, limit)
            return {
                **result, "adoption_scope": "profile",
                "candidate_relationship_count": len(edges),
                "candidate_relationships": page, **paging,
            }

        candidates = [m for m in profile["metric_candidates"] if name is None or m["table"] == name]
        pending = [m for m in profile["pending_metrics"] if name is None or m["table"] == name]
        page, paging = _page(candidates + pending, offset, limit)
        split = max(0, len(candidates) - offset)
        return {
            **result,
            "metric_candidate_count": len(candidates), "pending_metric_count": len(pending),
            "metric_candidates": page[:split], "pending_metrics": page[split:], **paging,
        }
    except SemanticEngineError as exc:
        return exc.to_dict()
    except (duckdb.Error, OSError, ValueError, OverflowError, RuntimeError):
        return inspection._read_error()


def suggest_table_roles(
    data_path: str, table: str | None = None, offset: int = 0, limit: int = 50,
    sample_limit: int = 1000, sql_dir: str | None = None, schemas: list[str] | None = None,
) -> _Record:
    """Compare initial and cross-table roles, grain and reference evidence without row values.

    Profiles the whole source (or selected schemas) before filtering by logical table name
    or DuckDB schema.table. Optional sql_dir supplies SQL/dbt hints. Follow next_offset (limit 1-100).
    """
    return _discover("roles", data_path, table, offset, limit, sample_limit, sql_dir, schemas)


def discover_relationships(
    data_path: str, table: str | None = None, offset: int = 0, limit: int = 50,
    sample_limit: int = 1000, sql_dir: str | None = None, schemas: list[str] | None = None,
) -> _Record:
    """List incoming and outgoing candidates with sample evidence and full checks in verification.

    Adoption uses all candidates in the profile, including other pages and tables. Only verified
    edges are eligible for a draft. Optional sql_dir supplies SQL/dbt hints. Filter by logical
    name or DuckDB schema.table after profiling. Follow next_offset (limit 1-100).
    """
    return _discover("relationships", data_path, table, offset, limit, sample_limit, sql_dir, schemas)


def suggest_metrics(
    data_path: str, table: str | None = None, offset: int = 0, limit: int = 50,
    sample_limit: int = 1000, sql_dir: str | None = None, schemas: list[str] | None = None,
) -> _Record:
    """List additive metric_candidates followed by pending_metrics needing business review.

    Profiles the whole source (or selected schemas) before filtering by logical name or DuckDB
    schema.table. Optional sql_dir supplies SQL/dbt hints. Both lists share next_offset (limit 1-100).
    """
    return _discover("metrics", data_path, table, offset, limit, sample_limit, sql_dir, schemas)


def _review_step(check: _Record) -> str:
    reasons = check["reasons"]
    if "incomplete_target_key" in reasons:
        return "用 describe_table 核对目标主键或唯一键，补齐两侧对应列后重新验证。"
    if check["verification_status"] == "pending":
        return "检查两端是否有完整的非空键，补充数据后重新验证。"
    if "duplicate_target_key" in reasons or "null_target_key" in reasons:
        return "核对目标粒度，处理空键和重复键后重新验证唯一性和连接行数。"
    if "unmatched_source_keys" in reasons:
        return "检查非空孤儿键和缺失的目标记录，修复映射后重新验证。"
    return "用 suggest_table_roles 核对两端粒度，再用 discover_relationships 检查语义依据、互斥目标和采纳结论。"


def _verification_failure(exc: SemanticEngineError) -> _Record:
    # Database diagnostics can include data values, SQL, and view definitions.
    if exc.code == "RELATIONSHIP_VERIFICATION_FAILED":
        error = inspection._read_error()
        error["code"] = exc.code
    else:
        error = exc.to_dict()
        if exc.code == "RELATIONSHIP_TYPE_MISMATCH":
            # DuckDB ENUM type descriptions may contain literal values.
            error["received"] = ["ENUM" if "ENUM(" in t else t for t in exc.received]
        if len(exc.candidates) > _MAX_ERROR_CANDIDATES:
            error["candidate_count"] = len(exc.candidates)
            error["candidates"] = exc.candidates[:_MAX_ERROR_CANDIDATES]
        error["repair_hint"] = exc.repair_hint or _KEY_REPAIRS.get(exc.code, "Check the source and key columns.")
    return {
        **error, "verification_status": "pending", "adoption": "proposed",
        "adoption_scope": "standalone", "next_step": error["repair_hint"],
    }


def verify_relationship(
    data_path: str,
    from_table: str,
    from_columns: list[str],
    to_table: str,
    to_columns: list[str],
    schemas: list[str] | None = None,
) -> _Record:
    """Check one new or discovered candidate over all rows, pairing columns by position.

    Returns CLI verify-relationship evidence for uniqueness, key coverage, nulls, orphans and
    LEFT JOIN fanout. A standalone pass is only proposed. Use discover_relationships for
    profile-wide adoption. This tool never writes a model or changes the workspace.
    """
    try:
        path = inspection._validate_request(data_path, offset=0, limit=1)
        check = check_relationship(
            path, from_table=from_table, from_columns=from_columns,
            to_table=to_table, to_columns=to_columns, schemas=schemas,
        )
    except SemanticEngineError as exc:
        return _verification_failure(exc)
    return {**check, "adoption_scope": "standalone", "next_step": _review_step(check)}


TOOLS = (suggest_table_roles, discover_relationships, verify_relationship, suggest_metrics)
