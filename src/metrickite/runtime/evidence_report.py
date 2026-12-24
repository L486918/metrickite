"""Export immutable cell lineage as a self-contained local HTML report."""

from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
from typing import Any

from metrickite.errors import ExecutionError, StructuredQueryError
from metrickite.runtime.evidence import cell_evidence, metadata_payload
from metrickite.runtime.session import SessionStore


MAX_REPORT_CELLS = 10_000


def manifest_path(store: SessionStore, session_id: str, frame_id: str) -> Path:
    """Return the integrity manifest paired with an exported HTML report."""
    return report_path(store, session_id, frame_id).with_suffix(".json")


def report_path(store: SessionStore, session_id: str, frame_id: str) -> Path:
    """Return the only report location accepted by number delivery links."""
    session_dir = store._session_dir(session_id)
    store._validate_id(frame_id, "frame")
    return session_dir / "evidence" / f"{frame_id}_evidence.html"


def _json_block(value: Any) -> str:
    return html.escape(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def export_evidence_report(
    store: SessionStore, session_id: str, frame_id: str, rows: list[int] | None = None,
) -> dict[str, Any]:
    """Write a read-only, offline view of cell evidence without exposing new transports."""
    df, meta = store.load_frame(session_id, frame_id, preserve_decimal=True)
    if not meta.get("evidence_complete"):
        raise StructuredQueryError(
            "EVIDENCE_REPORT_INCOMPLETE", "The saved frame does not have complete evidence.",
        )
    selected_rows = list(range(len(df))) if rows is None else rows
    if not selected_rows or len(set(selected_rows)) != len(selected_rows):
        raise StructuredQueryError(
            "INVALID_EVIDENCE_ROWS", "Select one or more distinct saved row ordinals.",
        )
    if any(not isinstance(row, int) or isinstance(row, bool) or row < 0 or row >= len(df)
           for row in selected_rows):
        raise StructuredQueryError(
            "INVALID_EVIDENCE_ROWS", "Every row must be a zero-based saved row ordinal.",
        )
    if len(selected_rows) * len(df.columns) > MAX_REPORT_CELLS:
        raise StructuredQueryError(
            "EVIDENCE_REPORT_TOO_LARGE", f"Select at most {MAX_REPORT_CELLS} cells per report.",
        )

    cells = [
        cell_evidence(meta, df, row, column)
        for row in selected_rows for column in df.columns
    ]
    sections = []
    for cell in cells:
        anchor = f"cell-{cell['cell_evidence_id']}"
        sections.append(f"""
<section class="cell" id="{html.escape(anchor)}">
  <h2>{html.escape(str(cell['column']))} · 保存行 {cell['row_coordinate']['value']}</h2>
  <p class="value">{html.escape(str(cell['raw_value']))}</p>
  <p><code>{html.escape(cell['cell_evidence_id'])}</code></p>
  <dl>
    <dt>指标</dt><dd>{html.escape(str(cell['metric']))}</dd>
    <dt>计算公式</dt><dd>{html.escape(str((cell.get('metric_definition') or {}).get('expression', '不适用')))}</dd>
    <dt>单元格计算</dt><dd>{html.escape(str(cell['calculation'].get('expression', '直接保存的语义查询结果')))}</dd>
    <dt>执行来源</dt><dd>{html.escape(str(cell['traceability']))}</dd>
    <dt>父级 Frame</dt><dd>{html.escape(', '.join(cell['calculation']['parent_frame_ids']) or '无')}</dd>
  </dl>
  <details open><summary>直接输入单元格</summary><pre>{_json_block(cell['calculation'].get('input_cells', []))}</pre></details>
  <details><summary>单元格血缘 JSON</summary><pre>{_json_block({key: value for key, value in cell.items() if key not in {'calculation', 'completeness'}})}</pre></details>
  <p><a href="#top">返回顶部</a></p>
</section>""")
    summary = {
        "session_id": session_id,
        "frame_id": frame_id,
        "catalog_version": meta.get("catalog_version"),
        "evidence": metadata_payload(meta),
        "parent_frame_ids": meta.get("parent_frame_ids", []),
        "saved_row_count": len(df),
        "exported_row_ordinals": selected_rows,
        "completeness": {
            "frame_complete": meta.get("frame_complete"),
            "limit_truncated": meta.get("limit_truncated"),
        },
        "query": meta.get("query", {}),
        "business_scope": meta.get("business_scope", {}),
        "compiled_sql": meta.get("compiled_sql"),
        "execution_source": meta.get("execution_source"),
        "summary": meta.get("summary", {}),
    }
    document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>MetricKite 单元格证据 · {html.escape(frame_id)}</title>
<style>
body {{ max-width: 1100px; margin: 2rem auto; padding: 0 1rem; font: 16px/1.6 system-ui, sans-serif; color: #17202a; }}
main {{ overflow-wrap: anywhere; }} code, pre {{ font-family: ui-monospace, monospace; }}
.cell {{ border-top: 2px solid #345995; margin-top: 2rem; padding-top: 1rem; }}
.value {{ font-size: 1.8rem; font-weight: 650; }} dt {{ font-weight: 650; float: left; clear: left; width: 8rem; }}
dd {{ margin-left: 9rem; }} pre {{ white-space: pre-wrap; background: #f4f6f8; padding: 1rem; }}
a {{ color: #185abd; }} .notice {{ background: #fff5cc; padding: 1rem; }}
</style></head><body id="top"><main>
<h1>MetricKite 单元格证据</h1>
<p>此报告由本机保存的 Frame 离线生成。坐标采用从 0 开始的保存行序号，不代表界面展示排名。</p>
<p class="notice">报告含查询口径、计算 SQL 和结果值。请按本地敏感数据要求保管，不要直接公开分享。</p>
<details open><summary>Frame 摘要</summary><pre>{_json_block(summary)}</pre></details>
{''.join(sections)}
</main></body></html>"""
    target = report_path(store, session_id, frame_id)
    if target.parent.is_symlink() or target.is_symlink():
        raise ExecutionError("EVIDENCE_REPORT_FAILED", "Evidence report path must not be a symbolic link.")
    target.parent.mkdir(mode=0o700, exist_ok=True)
    report_bytes = document.encode("utf-8")
    digest = hashlib.sha256(report_bytes).hexdigest()
    result = {
        "ok": True,
        "session_id": session_id,
        "frame_id": frame_id,
        "evidence_id": meta.get("evidence_id"),
        "evidence": metadata_payload(meta),
        "report_path": str(target.resolve()),
        "report_file": target.relative_to(store.base_dir).as_posix(),
        "sha256": digest,
        "size_bytes": len(report_bytes),
        "row_count": len(selected_rows),
        "cell_count": len(cells),
        "cell_evidence_ids": [cell["cell_evidence_id"] for cell in cells],
        "row_coordinate_basis": "saved_row_ordinal_zero_based",
    }
    temporary = target.parent / f".{target.name}.{digest[:8]}.tmp"
    try:
        temporary.write_bytes(report_bytes)
        temporary.replace(target)
        manifest_path(store, session_id, frame_id).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    finally:
        temporary.unlink(missing_ok=True)
    return result
