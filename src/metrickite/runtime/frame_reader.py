"""Bounded, stable reads of a saved result. No semantic model or executor required."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import csv
import io
import hashlib
import json
import operator
import re
from typing import Any

import pandas as pd

from metrickite.compiler.query import FilterClause
from metrickite.errors import StructuredQueryError
from metrickite.runtime.evidence import cell_evidence_ids, metadata_payload
from metrickite.runtime.delivery import (
    MAX_PREVIEW_ROWS, format_amount, format_citation, parse_order_by, sort_frame, validate_frame_columns,
)
from metrickite.runtime.executor import to_json_scalar
from metrickite.runtime.session import SessionStore


MAX_PAGE_ROWS = 1_000
MAX_RESPONSE_BYTES = 1_048_576
_COMPARISONS = {"=": operator.eq, "!=": operator.ne, ">": operator.gt,
                ">=": operator.ge, "<": operator.lt, "<=": operator.le}


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _filter_value(sample: Any, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        raise ValueError
    if isinstance(sample, Decimal):
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError
        return number
    if isinstance(sample, datetime):
        return datetime.fromisoformat(value)
    if isinstance(sample, date):
        return date.fromisoformat(value)
    return value


def _filter_frame(df: pd.DataFrame, filters: list[dict[str, Any]]) -> pd.DataFrame:
    """Apply structured AND clauses to original typed columns, before projection and sorting."""
    for raw in filters:
        try:
            clause = FilterClause.model_validate(raw)
            validate_frame_columns(df, [clause.field])
            series = df[clause.field]
            present = series.notna()
            sample = series[present].iloc[0] if present.any() else None
            value = clause.value
            if clause.op == "in":
                if not isinstance(value, list):
                    raise ValueError
                values = [_filter_value(sample, item) for item in value]
                mask = (present & series.isin(values)) | (~present & (None in values))
            elif value is None:
                if clause.op not in {"=", "!="}:
                    raise ValueError
                mask = present if clause.op == "!=" else ~present
            else:
                target = _filter_value(sample, value)
                mask = present & _COMPARISONS[clause.op](series, target)
            df = df.loc[mask]
        except (TypeError, ValueError, InvalidOperation, OverflowError) as exc:
            raise StructuredQueryError(
                "INVALID_FRAME_FILTER", "Use a valid {field, op, value} with values matching the stored type.",
            ) from exc
    return df


def _cursor(scope: bytes, offset: int) -> str:
    # A consistency check, never an authorization token. The client must
    # reselect an accessible frame on every request, including continuations.
    checksum = hashlib.sha256(scope + str(offset).encode()).hexdigest()
    return f"{offset}.{checksum}"


def _offset(cursor: str | None, scope: bytes, count: int) -> int:
    if cursor is None:
        return 0
    if re.fullmatch(r"[1-9][0-9]{0,18}\.[0-9a-f]{64}", cursor):
        offset = int(cursor.split(".")[0])
        if offset < count and cursor == _cursor(scope, offset):
            return offset
    raise StructuredQueryError(
        "INVALID_FRAME_CURSOR", "Cursor is invalid or the saved frame or selection has changed.",
        repair_hint="Repeat the original columns, filters, order_by and format, or restart without a cursor.",
    )


def _cell(value: Any, column: str, amounts: set[str]) -> Any:
    if column in amounts:
        return format_amount(value, column)
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    return to_json_scalar(value)


def read_frame(
    store: SessionStore, session_id: str, frame_id: str, *,
    columns: list[str] | None = None, filters: list[dict[str, Any]] | None = None,
    order_by: list[dict[str, Any]] | None = None, cursor: str | None = None,
    page_size: int | None = None, delivery_mode: str = "preview", format: str = "raw",
    amount_columns: list[str] | None = None, store_id: str | None = None,
    response_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    active_store_id = store.store_id
    if store_id is not None and store_id != active_store_id:
        raise StructuredQueryError("FRAME_STORE_MISMATCH", "The requested session store is not active.")
    if delivery_mode not in {"preview", "page", "full", "export"}:
        raise StructuredQueryError("INVALID_DELIVERY_MODE", "Use preview, page, full or export.")
    if page_size is not None and page_size < 1:
        raise StructuredQueryError("INVALID_PAGE_SIZE", "page_size must be positive.")
    if format not in {"raw", "display"} or (format == "raw" and amount_columns):
        raise StructuredQueryError("INVALID_FRAME_FORMAT", "Use raw, or display with optional amount_columns.")

    saved, meta = store.load_frame(session_id, frame_id, preserve_decimal=True, include_content_hash=True)
    fields = list(saved.columns) if columns is None else columns
    if not fields or len(set(fields)) != len(fields):
        raise StructuredQueryError("INVALID_FRAME_COLUMN", "Select one or more distinct saved columns.")
    validate_frame_columns(saved, fields)
    amounts = set(amount_columns or [])
    if not amounts.issubset(fields):
        raise StructuredQueryError("INVALID_AMOUNT_COLUMN", "Amount columns must be included in the projection.")
    if format == "display" and amount_columns is None:
        for field in fields:
            values = saved[field].dropna()
            if not values.empty and (pd.api.types.is_float_dtype(values.dtype)
                                     or isinstance(values.iloc[0], (Decimal, float))):
                amounts.add(field)

    order = parse_order_by(order_by)
    selected = sort_frame(_filter_frame(saved, filters or []), order)
    selection = {
        "columns": fields, "filters": filters or [], "order_by": [c.model_dump() for c in order],
        "format": format, "amount_columns": sorted(amounts),
    }
    scope = hashlib.sha256(_encode([active_store_id, meta, selection])).digest()
    offset = _offset(cursor, scope, len(selected))
    requested = page_size if page_size is not None else (
        None if delivery_mode == "full" else MAX_PREVIEW_ROWS
    )
    limit = min(requested or MAX_PAGE_ROWS, MAX_PAGE_ROWS)
    page = selected.iloc[offset:offset + limit][fields]
    result = {
        "ok": True, "store_id": active_store_id, "session_id": session_id, "frame_id": frame_id,
        "catalog_version": meta.get("catalog_version"), "content_hash": meta["content_hash"],
        "row_count": len(saved), "matched_row_count": len(selected),
        "evidence": metadata_payload(meta),
        "cell_evidence_ids": cell_evidence_ids(meta, saved) if len(saved) <= 1000 else None,
        "query_limit": meta["query_limit"] if "query_limit" in meta else (meta.get("query") or {}).get("limit"),
        "limit_truncated": meta.get("limit_truncated"), "frame_complete": meta.get("frame_complete"),
        "delivery_mode": delivery_mode, "offset": offset, "preview_limit": requested,
        "max_page_rows": MAX_PAGE_ROWS, "max_response_bytes": MAX_RESPONSE_BYTES,
        **selection,
    }

    def completeness(count):
        if count != len(saved) or len(fields) != len(saved.columns):
            return False
        return meta.get("frame_complete")

    if delivery_mode == "export":
        if cursor or page_size is not None:
            raise StructuredQueryError("INVALID_EXPORT", "Export applies to the entire selection.")
        session_dir = store._session_dir(session_id)
        if not session_dir.is_dir():
            raise StructuredQueryError("SESSION_NOT_FOUND", "Session unavailable in this session store.")
        exports_dir = session_dir / "exports"
        if exports_dir.is_symlink():
            raise StructuredQueryError("EXPORT_FAILED", "Export directory must not be a symbolic link.")
        exports_dir.mkdir(mode=0o700, exist_ok=True)
        hash8 = hashlib.sha256(scope).hexdigest()[:8]
        filename = f"{frame_id}_{hash8}.csv"
        target = exports_dir / filename
        if target.is_symlink():
            raise StructuredQueryError("EXPORT_FAILED", "Export file must not be a symbolic link.")
        result.update(
            returned_row_count=len(selected),
            preview_limit=None,
            selection_complete=True,
            preview_truncated=False,
            result_complete=completeness(len(selected)),
            next_cursor=None,
            export_file=f"exports/{filename}",
            citation=format_citation(
                session_id=session_id,
                frame_id=frame_id,
                catalog_version=meta.get("catalog_version"),
                returned_rows=len(selected),
                total_rows=len(saved),
                preview_truncated=False,
                limit_truncated=meta.get("limit_truncated"),
            ),
        )
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(fields)
        for values in selected[fields].itertuples(index=False, name=None):
            writer.writerow([_cell(v, f, amounts) for f, v in zip(fields, values)])
        csv_bytes = output.getvalue().encode("utf-8")
        digest = hashlib.sha256(csv_bytes).hexdigest()
        tmp = exports_dir / f".{filename}.{digest[:8]}.tmp"
        try:
            tmp.write_bytes(csv_bytes)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        extra: dict[str, Any] = {
            "sha256": digest,
            "size_bytes": len(csv_bytes),
            "export_path": str(target.resolve()),
        }
        if len(_encode({**result, **extra, **(response_fields or {})})) > MAX_RESPONSE_BYTES:
            raise StructuredQueryError("FRAME_RESPONSE_TOO_LARGE", "Export metadata exceeds the response budget.")
        return {**result, **extra}

    # Reserve the largest possible footer so a full page, including the
    # continuation cursor, fits the response budget even with multibyte text.
    footer = {
        "returned_row_count": limit, "preview_truncated": False, "truncated": False,
        "result_complete": False, "selection_complete": False, "next_cursor": _cursor(scope, len(selected)),
        "citation": format_citation(
            session_id=session_id, frame_id=frame_id, catalog_version=meta.get("catalog_version"),
            returned_rows=limit, total_rows=len(saved), preview_truncated=False,
            limit_truncated=meta.get("limit_truncated"),
        ),
    }
    remaining = MAX_RESPONSE_BYTES - len(_encode({**result, **footer, **(response_fields or {}), "rows": []}))
    rows = []
    for values in page.itertuples(index=False, name=None):
        row = {field: _cell(value, field, amounts) for field, value in zip(fields, values)}
        size = len(_encode(row)) + int(bool(rows))
        if size > remaining:
            break
        remaining -= size
        rows.append(row)
    if remaining < 0 or (not rows and len(page)):
        raise StructuredQueryError(
            "FRAME_RESPONSE_TOO_LARGE", "The selected columns or one row exceed the response budget.",
            repair_hint="Request fewer columns or simplify the selection.",
        )

    end = offset + len(rows)
    truncated = len(rows) < len(selected)
    return {
        **result, "rows": rows, "returned_row_count": len(rows),
        "truncated": truncated, "preview_truncated": truncated,
        "result_complete": completeness(len(rows)),
        "selection_complete": not truncated,
        "next_cursor": _cursor(scope, end) if end < len(selected) else None,
        "citation": format_citation(
            session_id=session_id, frame_id=frame_id, catalog_version=meta.get("catalog_version"),
            returned_rows=len(rows), total_rows=len(saved), preview_truncated=truncated,
            limit_truncated=meta.get("limit_truncated"),
        ),
    }
