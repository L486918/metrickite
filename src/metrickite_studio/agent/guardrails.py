"""Verified delivery schema and two-layer answer validation backed by Core evidence."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from metrickite.errors import ExecutionError
from metrickite.runtime.answer_delivery import LLM_WARNING
from metrickite.runtime.evidence import cell_evidence, make_evidence
from metrickite.runtime.frame_delivery import format_cell_display
from metrickite.runtime.session import SessionStore
from metrickite.semantic.catalog import CompiledSemanticCatalog

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*")
_METRIC_TOTAL = re.compile(r"(?:共有?|合计|包含)\s*\*{0,2}(\d+)\s*\*{0,2}\s*[个项]\s*(?:可用)?指标")
_MONTH = r"(?:0?[1-9]|1[0-2])\s*月"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
_PERIOD = _MONTH + rf"(?:\s*{_DAY}(?:\s*[-—至到]\s*{_DAY})?\s*日)?"
# Preserve exempt spans in place so tokens containing digits or ISO dates are not flagged.
_LITERAL = re.compile(
    r"(?P<exempt>\{[A-Za-z_][A-Za-z0-9_]*\}|^[ \t]*\d+[.)、](?=\s)|"
    r"(?<![a-z0-9_])(?:nl2sql|text2sql|b2b|b2c)(?![a-z0-9_])|前\s*\d+\s*名|"
    r"(?<![a-z])top\s*\d+(?![\d.%,])|"
    r"(?<![\d.,])(?:(?:19|20)\d{2}(?:[-/]\d{1,2}(?:[-/]\d{1,2})?|\s*年"
    rf"(?:\s*{_PERIOD})?)|{_PERIOD})(?!\d|[.,]\d|[%％元万亿件单人个]))"
    r"|(?P<value>[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:e[+-]?\d+)?[%％]?)",
    re.IGNORECASE | re.MULTILINE,
)

DisplayFormat = Literal["raw", "amount", "percent", "signed_amount", "signed_percent"]


class NumberBinding(BaseModel):
    """Exact binding between an inline `{token}` placeholder and one saved frame cell."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Unique placeholder name without braces, e.g. 'sales_july'.",
    )
    frame_id: str = Field(min_length=1, description="Saved frame_id returned in this session.")
    row: int = Field(ge=0, strict=True, description="Zero-based row index in the saved frame.")
    column: str = Field(min_length=1, description="Column name in the saved frame.")
    display_format: DisplayFormat = "raw"
    unit: str = Field(default="", max_length=24, pattern=r"^[^\d{}\n]*$")


class TableAttachment(BaseModel):
    """Request to render a verified data table directly from a saved frame."""

    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(min_length=1, description="Saved frame_id to render as a verified data table.")
    columns: list[str] = Field(min_length=1, max_length=12, description="Unique column names from the frame.")
    limit: int = Field(default=20, ge=1, le=100, strict=True, description="Maximum rows to display.")
    ranked: bool = Field(
        default=False,
        description="Prepend a 1-based rank column when the saved frame is sorted descending.",
    )


class StudioAnswer(BaseModel):
    """Structured final response whose numeric claims are bound to verified Core frames."""

    model_config = ConfigDict(extra="forbid")

    template: str = Field(
        min_length=1,
        description="Markdown answer using unique {token} placeholders for every inline number.",
    )
    bindings: list[NumberBinding] = Field(
        default_factory=list,
        description="Exact cell bindings for every {token} placeholder in template.",
    )
    tables: list[TableAttachment] = Field(
        default_factory=list,
        max_length=5,
        description="Optional verified result tables rendered directly from saved frames.",
    )
    caveats: list[str] = Field(
        default_factory=list,
        description="Scope, filter, or truncation notes without {token} placeholders.",
    )


def verify_frame(
    store: SessionStore,
    session_id: str,
    frame_id: str,
    *,
    _ancestors: frozenset[str] = frozenset(),
) -> tuple[Any, dict[str, Any]]:
    """Load a frame via Core and verify its evidence identity and parent lineage."""
    if frame_id in _ancestors or len(_ancestors) >= 64:
        raise ExecutionError("INVALID_LINEAGE", "血缘存在循环或深度异常。")
    df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
    if not meta.get("evidence_complete"):
        raise ValueError(f"{frame_id} 证据不完整，请重新查询。")
    expected = make_evidence(
        store_id=store.store_id,
        session_id=session_id,
        frame_id=frame_id,
        content_hash=meta["content_hash"],
        meta=meta,
    )
    if any(meta.get(k) != expected[k] for k in ("metadata_hash", "evidence_id", "traceability")):
        raise ValueError(f"{frame_id} 证据标识不匹配，请重新查询。")
    next_ancestors = _ancestors | {frame_id}
    for parent in meta.get("parent_frame_ids", []):
        verify_frame(store, session_id, parent, _ancestors=next_ancestors)
    return df, meta


def _require_finite_number(raw: Any, label: str) -> None:
    if isinstance(raw, bool):
        raise ValueError(f"{label} 不是数值，请引用数值单元格。")
    try:
        if not Decimal(str(raw)).is_finite():
            raise ValueError(f"{label} 必须引用有限数值。")
    except InvalidOperation as exc:
        raise ValueError(f"{label} 不是数字，请引用数值单元格。") from exc


def _cell_kind(meta: dict[str, Any], column: str, raw: Any) -> str:
    query = meta.get("query") or {}
    if column == "time_bucket" or column == query.get("time_dimension"):
        return "date"
    if column in query.get("dimensions", []) or column == query.get("by_dimension"):
        if isinstance(raw, str):
            try:
                date.fromisoformat(raw)
                return "date"
            except ValueError:
                pass
        return "dimension"
    metric = (meta.get("business_scope") or {}).get("metrics", {}).get(column, {})
    if metric.get("dependencies") or meta.get("execution_source") in {"analysis", "python_transform"}:
        return "derived"
    if column in query.get("metrics", []) or metric:
        return "metric"
    return "dimension"


def _infer_display_format(meta: dict[str, Any], column: str, cell: dict[str, Any]) -> str:
    metric_def = cell.get("metric_definition") or {}
    unit = metric_def.get("unit")
    if unit in {"currency", "金额"}:
        return "amount"
    if unit == "ratio" or column.endswith("_rel_change"):
        return "percent"
    return "raw"


def _catalog_exempt_spans(text: str, catalog: CompiledSemanticCatalog) -> set[tuple[int, int]]:
    spans: set[tuple[int, int]] = set()
    for match in _IDENTIFIER.finditer(text):
        name = match.group(0)
        if name in catalog.metrics or name in catalog.datasets or name == catalog.model_name:
            spans.update(m.span() for m in _LITERAL.finditer(text, *match.span()))
    for total in _METRIC_TOTAL.finditer(text):
        if total.group(1) == str(len(catalog.metrics)):
            spans.add(total.span(1))
    return spans


def _build_table(
    spec: TableAttachment,
    df: Any,
    meta: dict[str, Any],
) -> dict[str, Any]:
    if len(set(spec.columns)) != len(spec.columns):
        raise ValueError(f"{spec.frame_id} 表格列名不能重复。")
    if not set(spec.columns).issubset(df.columns):
        raise ValueError(f"{spec.frame_id} 表格列名不存在，请使用查询结果实际返回的列名。")

    row_count = len(df)
    limit = spec.limit
    if spec.ranked:
        order = (meta.get("query") or {}).get("order_by") or []
        if not order or order[0].get("direction") != "desc":
            raise ValueError("ranked 表格需要在查询时通过 order_by 按指标降序排列。")
        sort_col = order[0]["field"]
        if sort_col not in spec.columns:
            raise ValueError(f"ranked 表格需要包含排序列 {sort_col}。")
        if sort_col not in (meta.get("query") or {}).get("metrics", []) and meta.get("operation") != "compare_periods":
            raise ValueError(f"排序列 {sort_col} 不是查询指标。")
        values = df[sort_col]
        valid = values.dropna()
        if (len(valid) and not valid.is_monotonic_decreasing) or values.iloc[: len(valid)].isna().any():
            raise ValueError("保存结果未按指标降序排列，无法生成排行。")
        if limit > row_count and meta.get("frame_complete") is not True:
            raise ValueError("排行请求超出已保存范围，请提高查询 limit 后重试。")
        indices = range(min(len(valid), limit))
    else:
        indices = range(min(row_count, limit))

    rows: list[list[dict[str, Any]]] = []
    for row_idx in indices:
        cells: list[dict[str, Any]] = []
        for col in spec.columns:
            cell = cell_evidence(meta, df, row_idx, col)
            raw = cell["raw_value"]
            kind = _cell_kind(meta, col, raw)
            if raw is None:
                display = "—"
            elif kind in {"dimension", "date"} or isinstance(raw, bool):
                display = str(raw)
            else:
                fmt = _infer_display_format(meta, col, cell)
                display = str(raw) if fmt == "raw" else format_cell_display({"display_format": fmt}, cell)
            cells.append(
                {
                    "row": row_idx,
                    "column": col,
                    "raw_value": raw,
                    "display_value": display,
                    "kind": kind,
                    "source": cell["traceability"],
                    "evidence_id": cell["cell_evidence_id"],
                }
            )
        rows.append(cells)

    query = meta.get("query") or {}
    return {
        "frame_id": spec.frame_id,
        "frame_evidence_id": meta["evidence_id"],
        "columns": list(spec.columns),
        "ranked": spec.ranked,
        "rows": rows,
        "row_count": row_count,
        "complete": meta.get("frame_complete") is True and meta.get("limit_truncated") is False,
        "time_range": query.get("time_range"),
    }


def resolve_answer(
    answer: StudioAnswer,
    store: SessionStore,
    session_id: str,
    *,
    allow_literals: bool,
    catalog: CompiledSemanticCatalog | None = None,
) -> dict[str, Any]:
    """Validate cell references strictly and scan prose for unbound numeric literals."""
    tokens = _TOKEN.findall(answer.template)
    if (
        len(set(tokens)) != len(tokens)
        or Counter(tokens) != Counter(b.token for b in answer.bindings)
        or re.search(r"[{}]", _TOKEN.sub("", answer.template))
        or any(re.search(r"[{}]", c) for c in answer.caveats)
    ):
        raise ValueError("正文的 {token} 必须与 bindings 中的 token 一一对应，每个只使用一次。")

    frames: dict[str, tuple[Any, dict[str, Any]]] = {}

    def load(frame_id: str) -> tuple[Any, dict[str, Any]]:
        if frame_id not in frames:
            frames[frame_id] = verify_frame(store, session_id, frame_id)
        return frames[frame_id]

    citations: list[dict[str, Any]] = []
    for binding in answer.bindings:
        df, meta = load(binding.frame_id)
        if not 0 <= binding.row < len(df) or binding.column not in df.columns:
            raise ValueError(
                f"{binding.token} 坐标无效，请用 read_frame_rows 核对从零开始的行号与列名。"
            )
        cell = cell_evidence(meta, df, binding.row, binding.column)
        raw = cell["raw_value"]
        _require_finite_number(raw, binding.token)
        display = (
            str(raw)
            if binding.display_format == "raw"
            else format_cell_display({"display_format": binding.display_format}, cell)
        )
        citations.append(
            {
                **binding.model_dump(),
                "display_value": str(display),
                "raw_value": raw,
                "source": cell["traceability"],
                "evidence_id": cell["cell_evidence_id"],
                "frame_evidence_id": cell["evidence_id"],
            }
        )

    tables = [_build_table(spec, *load(spec.frame_id)) for spec in answer.tables]

    used_tokens = set(tokens)

    def scan_text(text: str) -> str:
        exempt_spans = _catalog_exempt_spans(text, catalog) if catalog is not None else set()

        def replace(match: re.Match[str]) -> str:
            if match.group("exempt") or match.span() in exempt_spans:
                return match.group(0)
            literal = match.group(0)
            if not allow_literals:
                raise ValueError(
                    f"未绑定数字 {literal}，请改用 {{token}} 绑定到 Frame 单元格（或用 tables 展示多行结果），"
                    "或删除未经计算的数值。"
                )
            token = f"_unverified_{len(citations)}"
            while token in used_tokens:
                token += "_"
            used_tokens.add(token)
            citations.append(
                {
                    "token": token,
                    "source": "llm",
                    "warning": LLM_WARNING,
                    "raw_value": literal,
                    "display_value": literal,
                }
            )
            return "{" + token + "}"

        return _LITERAL.sub(replace, text)

    template = scan_text(answer.template)
    caveats = [scan_text(c) for c in answer.caveats]
    return {
        "template": template,
        "citations": citations,
        "tables": tables,
        "caveats": caveats,
        "degraded": any(c["source"] == "llm" for c in citations),
    }
