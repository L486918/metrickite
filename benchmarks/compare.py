"""Compare two engine-only runs from the same benchmark and input snapshots."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .p0 import summarize
from .references import REFERENCES
from .scoring import rate


CHECK_NAMES = {
    "raw_source": "无模板、历史线索、外键或人工干预",
    "strict_models": "两种草稿严格校验与冻结",
    "A1_physical_tables": "A1 物理表与 CLI 清单一致",
    "A1_candidates": "A1 六条关系可复核",
    "A2_roles": "A2 探查和草稿表角色",
    "A2_verified_links": "A2 两条关系有证据并入模",
    "A2_anonymous": "A2 匿名重叠保留待确认",
    "A3_dangerous_links": "A3 反例处置及证据",
    "no_incorrect_adoptions": "标注范围内两种草稿零误采",
    "A8_safe_sums": "A8 两种草稿无键或年份求和",
    "star_reconciled": "星型库直接跨表查询并逐组对账",
}
LABELS = {
    "passed": "通过", "failed": "失败", "incomplete": "缺场景", "unevaluated": "未评估",
    "verified": "已验证", "proposed": "未决", "ambiguous": "歧义未决", "rejected": "拒绝",
    "missing": "未发现", "conflict": "证据冲突", "not_run": "未运行",
}


def check_comparable(before, after):
    for key in ("benchmark_sha256", "python", "duckdb"):
        if not before["versions"].get(key) or before["versions"][key] != after["versions"].get(key):
            raise ValueError(f"Different or missing {key}")
    if not before["cases"] or before["cases"].keys() != after["cases"].keys():
        raise ValueError("Different or empty case sets")
    for report in (before, after):
        if report["mode"] != "engine_only" or not report["versions"]["engine_sha256"]:
            raise ValueError("Expected engine-only report with engine digest")
        if report["p0"] != summarize(report["cases"]):
            raise ValueError("P0 result does not match the case records")
        for name, case in report["cases"].items():
            source = case["source"]
            if not source.get("sha256") or source != before["cases"][name]["source"]:
                raise ValueError(f"Different or missing source or hints for {name}")
            if case["manual_interventions"] or case["clarifications_answered"] or any(
                source["hints"][key] is not False for key in ("template", "sql", "dbt")
            ):
                raise ValueError(f"Manual intervention in {name}")


def _metrics(case):
    rel = case.get("relationships", {})
    roles = case.get("table_roles", {})
    pure = case.get("pure_ossie", {})
    queries = case.get("queries", [])
    return {
        "方向与完整键对命中": rel.get("candidate_key_recall"),
        "候选召回（含角色）": rel.get("candidate_recall"),
        "限定角色命中": rel.get("required_role_recall"),
        "可复核候选": rel.get("reviewable_recall"),
        "采纳准确率": rel.get("adoption_precision"),
        "采纳覆盖率": rel.get("adoption_coverage"),
        "探查表角色正确率": roles.get("profile_accuracy"),
        "草稿表角色正确率": roles.get("accuracy"),
        "无选路维度可达率": case.get("dimension_reachability"),
        "自动查询逐组对账": rate(sum(q["status"] == "passed" for q in queries), len(queries)) if queries else None,
        "扩展版危险求和占比": case.get("aggregation", {}).get("unsafe_rate"),
        "纯标准危险求和占比": pure.get("aggregation", {}).get("unsafe_rate"),
    }


def _ratio(metric):
    if not metric:
        return "未评估"
    text = f'{metric["numerator"]}/{metric["denominator"]}'
    if metric.get("unevaluated"):
        return f'{text}（未评估 {metric["unevaluated"]}）'
    return f'{text}（{metric["value"]:.1%}）' if metric["denominator"] else "0/0（不可评估）"


def _delta(before, after):
    if any(not m or m["value"] is None or m.get("unevaluated") for m in (before, after)):
        return "—"
    return f'{100 * (after["value"] - before["value"]):+.2f}'


def _counts(case):
    rel = case.get("relationships", {})
    if not rel:
        return "未评估"
    targets = rel["targets"]
    undecided = sum(t["decision"] in ("verified", "ambiguous", "proposed") and not t["adopted"]
                    for t in targets)
    target_counts = (
        f'目标入模 {rel["adopted_targets"]}/{len(targets)}，未决 {undecided}，拒绝 {rel["rejected_targets"]}，'
        f'结论未评估 {rel["unevaluated_decisions"]}。'
    ) if targets else ""
    return (
        f'{target_counts}'
        f'全部候选 {rel["candidates"]}，采纳 {rel["adopted"]}，误采 {rel["incorrect_adoptions"]}，'
        f'标注外候选 {rel["unevaluated_candidates"]}、采纳 {rel["unevaluated_adoptions"]}。'
        f'提出澄清 {case["clarifications_asked"]} 次，回答 {case["clarifications_answered"]} 次，'
        f'人工改动 {case["manual_interventions"]} 次。'
    )


def _link(target):
    return (f'`{target["source"]}.{"+".join(target["source_keys"])}` → '
            f'`{target["target"]}.{"+".join(target["target_keys"])}`')


def _yes(value):
    return {True: "是", False: "否", None: "未评估"}[value]


def _evidence(target):
    rows = target["candidates"]
    if not rows:
        return "未发现候选"
    if len(rows) != 1:
        return "多条记录，请复核原始报告"
    row, = rows
    reasons = row["counter_evidence"] or row["supporting_evidence"]
    if not reasons:
        return "未评估"
    parts = [", ".join(reasons)]
    v = row["verification"]
    if v and all(k in v for k in ("source_non_null_rows", "matched_rows", "source_null_rows",
                                  "orphan_rows", "target_unique", "rows_before_join", "rows_after_join")):
        parts.append(f'非空命中 {v["matched_rows"]}/{v["source_non_null_rows"]}，空键 {v["source_null_rows"]}，'
                     f'孤儿 {v["orphan_rows"]}，目标唯一 {_yes(v["target_unique"])}，'
                     f'左连 {v["rows_before_join"]} → {v["rows_after_join"]}')
    sample = row["sample"]
    if sample.get("sample_truncated"):
        parts.append(f'抽样覆盖 {sample["matched_distinct"]}/{sample["target_distinct"]}'
                     f'（{sample["reverse_coverage_kind"]}）')
    if target["decision"] == "verified" and not target["adopted"]:
        parts.append("验证通过但草稿中未发现同键关系")
    elif target["decision"] != "verified" and row["next_step"]:
        parts.append(row["next_step"])
    return "。".join(parts)


def _relationships(lines, name, pair):
    lines += ["", "### 逐条关系", "",
              "| 关系 | 版本 | 实际角色 | 探查结论 | 入模（扩展 / 纯标准） | 证据核对 | 依据或复核建议 |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for label, case in zip(("改动前", "改动后"), pair):
        rel = case.get("relationships", {})
        for t in rel.get("targets", []) + rel.get("hazards", []):
            rows = t["candidates"]
            role = (rows[0]["role"] or "无") if len(rows) == 1 and rows[0]["role_reported"] else "未评估"
            lines.append(f'| {_link(t)} | {label} | {role} | {LABELS[t["decision"]]} | '
                         f'{_yes(t["adopted"])} / {_yes(t["pure_adopted"])} | '
                         f'{LABELS[t["evidence_status"]]} | {_evidence(t)} |')
    if name == "tpcds":
        lines += ["", "商品键不限定角色，三个售出日期键均要求 `sold`。已验证的关系还须核对实际入模。"
                  "范围外的关系缺少独立标注，不参与准确率计算。"]


def _query_summary(case):
    if not case.get("queries"):
        return "未运行"
    result = []
    for query in case["queries"]:
        detail = query.get("code", LABELS[query["status"]])
        if comp := query.get("comparison"):
            detail += (f'（{comp["actual_groups"]}/{comp["expected_groups"]} 组，漏 {len(comp["missing"])}，'
                       f'多 {len(comp["extra"])}，金额不符 {len(comp["differences"])} 组）')
        result.append(f'`{query["root"]}` {detail}')
    paths = case.get("dimension_reachability", {}).get("path_counts", {})
    details = "，".join(f"`{key}` {value}" for key, value in sorted(paths.items()))
    return "，".join(result) + (f"。维度路径为 {details}。" if details else "")


def render(before, after):
    check_comparable(before, after)
    versions = before["versions"]
    lines = [
        "# 自动建模 P0 前后对照", "",
        "| 检查范围 | 改动前 | 改动后 |", "| --- | --- | --- |",
        f'| P0 硬性条件 | {LABELS[before["p0"]["status"]]} | {LABELS[after["p0"]["status"]]} |',
        f'| 全部自动查询及原有检查 | {LABELS[before["status"]]} | {LABELS[after["status"]]} |',
        "", "只运行引擎。草稿冻结后再读标注与独立 SQL。全局检查保留自动查询和逐组对账的要求。"
        "TPC-DS 无显式路径时出现 `AMBIGUOUS_JOIN_PATH` 表示 P1 查询需要选路，"
        "`DIMENSION_UNREACHABLE` 表示缺少路径。两者均计自动查询失败，A1 单独检查候选与证据。",
        "", "## 评测条件", "",
        f'Python {versions["python"]}，DuckDB {versions["duckdb"]}，基准 SHA-256 为 `{versions["benchmark_sha256"]}`。',
    ]
    for label, report in (("改动前", before), ("改动后", after)):
        v = report["versions"]
        lines += ["", f'{label}运行于 {report["started_at"]}，MetricKite {v["metrickite"]}，'
                  f'引擎 SHA-256 为 `{v["engine_sha256"]}`。']
    lines += ["", "## 硬性条件", "", "| 场景 | 项目 | 改动前 | 改动后 |", "| --- | --- | --- | --- |"]
    for name in REFERENCES:
        if name not in before["cases"]:
            lines.append(f"| {name} | 整个场景 | 未运行 | 未运行 |")
            continue
        old, new = (r["p0"]["checks"][name] for r in (before, after))
        for key, value in old.items():
            lines.append(f"| {name} | {CHECK_NAMES[key]} | {LABELS[value]} | {LABELS[new[key]]} |")
    lines += ["", "## 校准参考", "",
              "采纳准确率 99%，候选召回、表角色和核心维度可达率各 95%，无业务意义指标占比上限 5%。"
              "这些比例不参与 P0 判定。危险求和只检查声明键、模型键、连接键和键或年份命名，"
              "未评估全部指标的业务意义。除注明纯标准外，采纳、角色与查询均以扩展草稿为准。"
              "缺失的采纳、角色与验证证据单列未评估。候选命中按完整标注分母计，可复核候选的分母只含已评估项。"
              "方向、键与角色正确的实际入模关系计入采纳准确率，未标注的入模关系不计入分母。"]
    for name, left in before["cases"].items():
        pair = left, after["cases"][name]
        source = left["source"]
        constraints = source["hints"]["constraints"]
        lines += ["", f"## {name}", "",
                  f'物理表 {len(source["physical_tables"])} 张，声明主键 {constraints.get("PRIMARY KEY", 0)} 个，'
                  f'外键 {constraints.get("FOREIGN KEY", 0)} 个。{source["version"]} 为 `{source["sha256"]}`。',
                  "", "| 指标 | 改动前 | 改动后 | 变化（百分点） |", "| --- | ---: | ---: | ---: |"]
        old, new = map(_metrics, pair)
        for key, value in old.items():
            lines.append(f"| {key} | {_ratio(value)} | {_ratio(new[key])} | {_delta(value, new[key])} |")
        for label, case in zip(("改动前", "改动后"), pair):
            lines += ["", f'**{label}**　{_counts(case)}', "", _query_summary(case)]
            if case.get("error") or case.get("pure_ossie", {}).get("error"):
                lines += ["", "执行中断，详见原始报告的命令记录。"]
        if name in ("tpcds", "ambiguous"):
            _relationships(lines, name, pair)
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="Markdown report (defaults to stdout)")
    parser.add_argument("--check-p0", action="store_true", help="Require a complete passing after-run")
    args = parser.parse_args(argv)
    try:
        paths = args.before, args.after
        if args.output and args.output.exists() and any(args.output.samefile(p) for p in paths):
            parser.error("Output must not overwrite either report")
        before, after = (json.loads(path.read_text(encoding="utf-8")) for path in paths)
        text = render(before, after)
        if args.output:
            args.output.write_text(text, encoding="utf-8")
        else:
            print(text, end="")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"Incomparable reports: {exc}")
    return int(args.check_p0 and after["p0"]["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
