"""Serialize an analysis frame without losing its execution context."""

from __future__ import annotations

from decimal import Decimal
from numbers import Real
from typing import Any

import pandas as pd
from pydantic import ValidationError

from metrickite.compiler.query import OrderClause
from metrickite.errors import StructuredQueryError
from metrickite.runtime.evidence import cell_evidence, metadata_payload
from metrickite.runtime.executor import df_to_json_records


MAX_PREVIEW_ROWS = 50


def parse_order_by(raw_order: list[dict[str, Any]] | None) -> list[OrderClause]:
    parsed: list[OrderClause] = []
    for item in raw_order or []:
        try:
            parsed.append(OrderClause.model_validate(item))
        except ValidationError as exc:
            raise StructuredQueryError(
                code="INVALID_ORDER_BY_CLAUSE",
                message=f"Invalid order_by clause {item}: {exc}",
                expected={"field": "<metric_or_dimension>", "direction": "asc|desc"},
                received=item,
                repair_hint="Each order_by clause must provide field and optional direction ('asc'/'desc').",
            ) from exc
    return parsed


def format_amount(value: Any, column: str) -> str | None:
    if pd.isna(value):
        return None
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        raise StructuredQueryError(
            code="INVALID_AMOUNT_COLUMN",
            message=f"Column '{column}' contains non-numeric values.",
            repair_hint="Select numeric amount columns from the saved frame.",
        )
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    return format(amount, ",.2f") if amount.is_finite() else None


def validate_frame_columns(df: pd.DataFrame, fields: list[str]) -> None:
    for field in fields:
        if field not in df.columns:
            raise StructuredQueryError(
                code="INVALID_FRAME_COLUMN",
                message=f"Column '{field}' was not saved in this frame.",
                received=field,
                expected=list(df.columns),
                repair_hint="Use the exact metric or qualified dimension from columns.",
            )


def sort_frame(df: pd.DataFrame, order: list[OrderClause]) -> pd.DataFrame:
    validate_frame_columns(df, [clause.field for clause in order])
    # Stable passes allow different null placement per key. Full ties keep
    # their original order in the frame, including explicit SQL tie-breakers.
    for clause in reversed(order):
        df = df.sort_values(
            clause.field, ascending=clause.direction == "asc", na_position=clause.nulls, kind="stable"
        )
    return df


def format_citation(
    *,
    session_id: str,
    frame_id: str,
    catalog_version: str | None,
    returned_rows: int,
    total_rows: int,
    preview_truncated: bool,
    limit_truncated: bool | None,
) -> str:
    lim = "unknown" if limit_truncated is None else str(limit_truncated).lower()
    return (
        f"session={session_id} / frame={frame_id}"
        f" | catalog={catalog_version or 'unknown'}"
        f" | rows={returned_rows}/{total_rows}"
        f" (preview_truncated={str(bool(preview_truncated)).lower()}, limit_truncated={lim})"
    )


def frame_payload(
    df: pd.DataFrame,
    meta: dict[str, Any],
    *,
    max_rows: int | None = MAX_PREVIEW_ROWS,
    order_by: list[dict[str, Any]] | None = None,
    amount_columns: list[str] | None = None,
) -> dict[str, Any]:
    """Sort the original values, then format only the delivered rows."""
    order = parse_order_by(order_by)
    amounts = amount_columns or []
    validate_frame_columns(df, amounts)
    df = sort_frame(df, order)
    rows = df_to_json_records(df, max_rows=max_rows)
    for column in amounts:
        for row, value in zip(rows, df[column]):
            row[column] = format_amount(value, column)

    truncated = len(rows) < len(df)
    source = meta.get("execution_source", "unknown")
    # Old frames lack overflow evidence. Never infer full coverage from
    # just a row count, or semantic success from the presence of SQL.
    return {
        "ok": True,
        "session_id": meta["session_id"],
        "frame_id": meta["frame_id"],
        "operation": meta["operation"],
        "execution_source": source,
        "semantic_success": source == "semantic",
        "catalog_version": meta["catalog_version"],
        "executed_at": meta["executed_at"],
        "query": meta.get("query", {}),
        "business_scope": meta.get("business_scope", {}),
        "compiled_sql": meta.get("compiled_sql"),
        "parent_frame_ids": meta.get("parent_frame_ids", []),
        "summary": meta.get("summary", {}),
        "evidence": metadata_payload(meta),
        "columns": meta["columns"],
        "row_count": len(df),
        "returned_row_count": len(rows),
        "preview_limit": max_rows,
        "truncated": truncated,
        "preview_truncated": truncated,
        "query_limit": meta["query_limit"] if "query_limit" in meta else (meta.get("query") or {}).get("limit"),
        "limit_probe_sql": meta.get("limit_probe_sql"),
        "limit_truncated": meta.get("limit_truncated"),
        "frame_complete": meta.get("frame_complete"),
        "result_complete": False if truncated else meta.get("frame_complete"),
        "citation": format_citation(
            session_id=meta["session_id"],
            frame_id=meta["frame_id"],
            catalog_version=meta.get("catalog_version"),
            returned_rows=len(rows),
            total_rows=len(df),
            preview_truncated=truncated,
            limit_truncated=meta.get("limit_truncated"),
        ),
        "presentation": {
            "order_by": [clause.model_dump() for clause in order],
            "amount_columns": amounts,
        },
        "cell_evidence_ids": {
            column: [
                cell_evidence(meta, df, index, column)["cell_evidence_id"]
                for index in range(len(df))
            ]
            for column in meta.get("columns", [])
            if column in df.columns and (amounts or True)
        },
        "rows": rows,
    }
