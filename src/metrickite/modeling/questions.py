"""Actionable business clarification question generator for data profiling reports."""

from __future__ import annotations

import re
from typing import Any


STATUS_VAL_RE = re.compile(
    r"(?:cancel|refund|fail|pending|void|error|inactive|deleted|test|reject)",
    re.IGNORECASE,
)


def build_clarification_questions(
    tables: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Generate actionable multiple-choice clarification questions with recommended defaults."""
    questions: list[dict[str, Any]] = []
    q_idx = 1

    for tbl in tables:
        if tbl["role_hint"] == "unknown":
            defer = "暂不纳入草稿，先核对每一行代表什么"
            questions.append(
                {
                    "id": f"q_{q_idx}",
                    "category": "table_role",
                    "table": tbl["name"],
                    "field": None,
                    "question": f"表 `{tbl['name']}` 的角色尚未确定。每行代表一笔事件、一次快照，还是一个实体？",
                    "options": [defer, "事实表，记录事件或快照", "维表，描述实体"],
                    "recommended_option": defer,
                    "evidence": tbl["role_reasons"],
                }
            )
            q_idx += 1

    # 1. Status/dirty enum filter clarification
    for tbl in tables:
        if tbl["role_hint"] != "fact":
            continue
        for col in tbl["columns"]:
            if col.get("is_status_like") and col.get("top_values"):
                dirty_vals = [
                    str(v["value"])
                    for v in col["top_values"]
                    if v["value"] is not None and STATUS_VAL_RE.search(str(v["value"]))
                ]
                if dirty_vals:
                    clean_vals = [
                        str(v["value"])
                        for v in col["top_values"]
                        if v["value"] is not None and not STATUS_VAL_RE.search(str(v["value"]))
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
            rec = "标记为 additivity: non_additive + requires: [additivity]，禁止跨期/跨主键非法上卷"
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
