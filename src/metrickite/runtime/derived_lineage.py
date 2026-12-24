"""Deterministic cell calculations for analytical frames."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pandas as pd


def _scalar(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _json_value(value: Any) -> Any:
    value = _scalar(value)
    if value is None:
        return None
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _input_cell(frame_id: str, frame: Any, row: Any, column: str) -> dict[str, Any] | None:
    if row is None or _scalar(row) is None:
        return None
    cell = frame["cells"][f"{int(row)}:{column}"]
    return {
        "frame_id": frame_id,
        "row": cell["row"],
        "column": cell["column"],
        "cell_evidence_id": cell["cell_evidence_id"],
        "evidence_id": cell["evidence_id"],
        "raw_value": cell["raw_value"],
    }


def compare_period_calculation(
    column: str,
    row: Any,
    current_row: Any,
    baseline_row: Any,
    current: Any,
    baseline: Any,
    current_frame_id: str,
    baseline_frame_id: str,
) -> dict[str, Any] | None:
    """Describe one comparison value and its direct upstream cell references."""
    if column in current.get("dimensions", []):
        expression = "按完整分组键对齐当期与基期；缺失一侧保留 NULL，并以来源标记区分缺行。"
        source = current if current_row is not None else baseline
        source_row = current_row if current_row is not None else baseline_row
        source_frame = current_frame_id if current_row is not None else baseline_frame_id
        inputs = [_input_cell(source_frame, source, source_row, column)]
    elif column == "present_current":
        expression = "当期保存帧的完整分组键中存在该行。"
        inputs = []
    elif column == "present_baseline":
        expression = "基期保存帧的完整分组键中存在该行。"
        inputs = []
    else:
        inputs = []
        for metric in current["metrics"]:
            if column == f"{metric}_current":
                expression = f"直接引用当期指标 {metric} 的保存单元格。"
                inputs = [_input_cell(current_frame_id, current, current_row, metric)]
                inputs = [item for item in inputs if item is not None]
                break
            if column == f"{metric}_baseline":
                expression = f"直接引用基期指标 {metric} 的保存单元格。"
                inputs = [_input_cell(baseline_frame_id, baseline, baseline_row, metric)]
                inputs = [item for item in inputs if item is not None]
                break
            if column in {f"{metric}_abs_change", f"{metric}_rel_change"}:
                current_value = _scalar(current["df"].iloc[int(current_row)][metric]) if current_row is not None else None
                baseline_value = _scalar(baseline["df"].iloc[int(baseline_row)][metric]) if baseline_row is not None else None
                inputs = [
                    _input_cell(current_frame_id, current, current_row, metric),
                    _input_cell(baseline_frame_id, baseline, baseline_row, metric),
                ]
                inputs = [item for item in inputs if item is not None]
                suffix = "abs_change" if column.endswith("_abs_change") else "rel_change"
                if current_value is None or baseline_value is None:
                    expression = "任一期缺行或指标值为 NULL，差额与相对变化均为 NULL，不填零。"
                elif suffix == "abs_change":
                    expression = f"当期 {metric} - 基期 {metric} = {_json_value(current_value)} - {_json_value(baseline_value)}"
                elif Decimal(str(baseline_value)) == 0:
                    expression = "基期为 0，相对变化为 NULL，不使用无穷大或人为填零。"
                else:
                    expression = f"(当期 {metric} - 基期 {metric}) / ABS(基期 {metric})"
                break
        else:
            return None
    return {
        "operator": "compare_periods",
        "expression": expression,
        "input_cells": [item for item in inputs if item is not None],
    }


def row_key(row: Any, dimensions: list[str]) -> tuple[Any, ...]:
    return tuple(_json_value(row[dimension]) for dimension in dimensions)


def frame_indexes(frame_id: str, df: Any, meta: Any, dimensions: list[str], metrics: list[str]) -> dict[str, Any]:
    """Freeze direct cell evidence used by comparison calculations."""
    from metrickite.runtime.evidence import cell_evidence

    keys = [row_key(row, dimensions) for row in df.to_dict("records")]
    if len(keys) != len(set(keys)):
        raise ValueError("Comparison dimensions must identify unique rows in each source frame.")
    cells = {}
    for row in range(len(df)):
        for column in df.columns:
            cell = cell_evidence(meta, df, row, column)
            cells[f"{row}:{column}"] = {
                "row": row,
                "column": column,
                "cell_evidence_id": cell["cell_evidence_id"],
                "evidence_id": cell["evidence_id"],
                "raw_value": cell["raw_value"],
            }
    return {
        "df": df,
        "dimensions": dimensions,
        "metrics": metrics,
        "key_to_row": dict(zip(keys, range(len(df)), strict=True)),
        "cells": cells,
    }


def attach_compare_cell_calculations(
    compared: Any,
    current_frame_id: str,
    baseline_frame_id: str,
    current: Any,
    baseline: Any,
) -> dict[str, dict[str, Any]]:
    """Attach one immutable, inspectable calculation record to each output cell."""
    result: dict[str, dict[str, Any]] = {}
    for row in range(len(compared)):
        key = row_key(compared.iloc[row], current["dimensions"])
        current_row = current["key_to_row"].get(key)
        baseline_row = baseline["key_to_row"].get(key)
        for column in compared.columns:
            calculation = compare_period_calculation(
                column, row, current_row, baseline_row, current, baseline,
                current_frame_id, baseline_frame_id,
            )
            if calculation is not None:
                result[f"{row}:{column}"] = calculation
    return result


def python_transform_cell_calculations(
    output: Any,
    loaded: dict[str, Any],
    input_records: list[dict[str, Any]],
    code: str,
) -> dict[str, dict[str, Any]]:
    """Bind transformed cells to all declared input cells for conservative lineage."""
    from metrickite.runtime.evidence import cell_evidence

    inputs = []
    for record in input_records:
        frame = loaded[record["alias"]]
        if len(frame) * len(frame.columns) > 2000:
            raise ValueError(
                "Python transform cell lineage supports at most 2000 input cells per frame. "
                "Use a built-in MetricKite aggregation before the transform."
            )
        inputs.append({
            "alias": record["alias"],
            "cells": [
                cell_evidence(record["_meta"], frame, row, column)
                for row in range(len(frame)) for column in frame.columns
            ],
        })

    result = {}
    for row in range(len(output)):
        row_inputs = [
            {
                "alias": source["alias"],
                "frame_id": cell["frame_id"],
                "row": cell["row_coordinate"]["value"],
                "column": cell["column"],
                "cell_evidence_id": cell["cell_evidence_id"],
                "evidence_id": cell["evidence_id"],
                "raw_value": cell["raw_value"],
            }
            for source in inputs for cell in source["cells"]
        ]
        for column in output.columns:
            result[f"{row}:{column}"] = {
                "operator": "python_transform",
                "expression": f"受控 Python 转换，代码哈希见 business_scope.code_hash；代码：{code}",
                "input_cells": row_inputs,
            }
    return result


def breakdown_cell_calculations(
    output: Any,
    result: Any,
    current: Any,
    baseline: Any,
    current_frame_id: str,
    baseline_frame_id: str,
    by_dimension: str,
    metric: str,
    numerator: str | None = None,
    denominator: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Attach deterministic contribution formulas and their direct source cells."""
    from metrickite.runtime.evidence import cell_evidence

    def source_index(frame_id: str, frame: Any, meta: Any, columns: list[str]) -> dict[Any, Any]:
        index = {}
        for row, record in enumerate(frame.to_dict("records")):
            key = _json_value(record[by_dimension])
            index[key] = {
                column: cell_evidence(meta, frame, row, column) for column in columns
            }
        return index

    source_columns = [by_dimension, metric] if result.method == "additive" else [
        by_dimension, numerator, denominator,
    ]
    current_cells = source_index(current_frame_id, current["df"], current["meta"], source_columns)
    baseline_cells = source_index(baseline_frame_id, baseline["df"], baseline["meta"], source_columns)
    calculations = {}
    output_records = output.to_dict("records")
    for row, record in enumerate(output_records):
        key = _json_value(record[by_dimension])
        direct = []
        for frame_id, cells in ((current_frame_id, current_cells), (baseline_frame_id, baseline_cells)):
            for cell in cells.get(key, {}).values():
                direct.append({
                    "frame_id": frame_id,
                    "row": cell["row_coordinate"]["value"],
                    "column": cell["column"],
                    "cell_evidence_id": cell["cell_evidence_id"],
                    "evidence_id": cell["evidence_id"],
                    "raw_value": cell["raw_value"],
                })
        formulas = {
            by_dimension: "按维度键对齐当期与基期输入。",
        }
        if result.method == "additive":
            formulas.update({
                "current_value": f"当期 {metric}，缺失分组按 0 参与贡献拆解。",
                "baseline_value": f"基期 {metric}，缺失分组按 0 参与贡献拆解。",
                "delta": "current_value - baseline_value",
                "contribution_share": "delta / total_delta；total_delta 为 0 时返回 NULL。",
            })
        else:
            formulas.update({
                "baseline_denominator": "基期分母；缺失分组按 0 参与拆解。",
                "current_denominator": "当期分母；缺失分组按 0 参与拆解。",
                "baseline_weight": "baseline_denominator / total_baseline_denominator",
                "current_weight": "current_denominator / total_current_denominator",
                "baseline_rate": "scale * baseline_numerator / baseline_denominator；分母为 0 时为 NULL。",
                "current_rate": "scale * current_numerator / current_denominator；分母为 0 时为 NULL。",
                "rate_effect": "对称 Rate/Mix 公式的 Rate 分量，见 result.method 与指标 ratio_components。",
                "mix_effect": "对称 Rate/Mix 公式的 Mix 分量，见 result.method 与指标 ratio_components。",
                "entry_exit_effect": "进入或退出分组的 Entry/Exit 分量。",
                "total_effect": "rate_effect + mix_effect + entry_exit_effect",
                "contribution_share": "total_effect / total_delta；total_delta 为 0 时返回 NULL。",
            })
        calculations[f"{row}:{by_dimension}"] = {
            "operator": "breakdown_contribution",
            "expression": formulas[by_dimension],
            "input_cells": direct,
        }
        for column, expression in formulas.items():
            if column != by_dimension and column in output.columns:
                calculations[f"{row}:{column}"] = {
                    "operator": "breakdown_contribution",
                    "expression": expression,
                    "input_cells": direct,
                }
    return calculations
