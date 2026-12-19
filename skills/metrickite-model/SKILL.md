---
name: metrickite-model
description: >
  Guide AI coding agents through building, clarifying, validating, and cross-checking
  Apache Ossie v0.3.0 semantic models in MetricKite (溯鸢) from DuckDB, Parquet, or CSV sources.
  Use when a user asks to connect raw data and create or refine a semantic model.
---

# MetricKite (溯鸢) — Semantic Modeling Skill SOP

你正在帮助用户从原始数据（DuckDB 数仓、Parquet 或 CSV 文件目录）提取并构建严格符合 **Apache Ossie v0.3.0 协议超集** 的 MetricKite 语义模型。严格遵循以下 5 步闭环：

## Step 1 — 确定性数据探查（不要盲猜手写探查 SQL）

- 在项目根目录运行确定性探查器（严格只读，无需额外安装客户端 CLI）：
  ```bash
  metrickite profile <data_path>
  ```
  如果仓库中同时存在 SQL/dbt 模型目录，附加 `--sql-dir <sql_dir>` 抽取历史 `JOIN ... ON` 血缘线索。
- 重点读取探查 JSON 中的：
  1. `tables[]`：`name`、`row_count`、`role_hint`（`fact`/`dim`）、`candidate_primary_keys`、时间与字符串分区格式（`partition_format`）、低基数 `top_values`（枚举值占比）与 `sample_rows`；
  2. `candidate_relationships[]`：关注 `status`（`recommended` / `ambiguous` / `low_confidence`）、`containment`（值域包含度）、`reverse_coverage`（反向覆盖率）与 `signals`（是否命中 `surrogate_key_collision_penalty` 整数 ID 撞车惩罚）；
  3. `clarification_questions[]`：引擎自动识别出的脏状态、角色外键、多时间列、预聚合表防上卷问题。

## Step 2 — 带“推荐答案”的交互式业务口径澄清

- 将 `clarification_questions` 整理成 **2~5 个带推荐选项的选择题** 一次性询问用户（不要让用户翻长篇 YAML，允许用户直接回复 **“按推荐的来”**）：
  - **枚举状态过滤**：例如检测到 `order_status` 含 `CANCELLED` / `REFUNDED` 时，询问核心指标是否排除异常状态（给出基于占比的推荐选项）；
  - **歧义或角色扮演外键**：例如 `billing_city_id` 与 `shipping_city_id` 同时指向 `dim_cities`，确认关系命名及默认维度；
  - **多时间列口径**：例如同时存在 `order_date` 与 `paid_at` 时，确认哪个作为 `default_time`、其余保留支持 `time_dimension` 切换；
  - **预聚合宽表可加性**：疑似 `rate` / `avg` / `active_*_cnt` 字段确认是否开启 `additivity: non_additive` 与 `requires: ["additivity"]`。

## Step 3 — 生成严格 Ossie 基线并按确认口径精修

- 先一键生成严格通过 Apache Ossie v0.3.0 校验的草稿 YAML（建议默认写入 `metrickite/model.yaml`，以便 `metrickite-mcp` 自动发现；零扩展纯标准可加 `--pure-ossie`）：
  ```bash
  metrickite scaffold <data_path> --output metrickite/model.yaml
  ```
- 再根据用户确认结果编辑 `metrickite/model.yaml`：
  1. 清理测试/异常字段，补全中文业务 `description` 与 `ai_context`（`instructions`、`synonyms`、`examples`）；
  2. 添加派生业务指标与比率指标（例如成功率 `success_cnt / total_cnt`，在 `METRICKITE` 扩展中配置 `ratio_components` 以启用对称 Rate/Mix 归因拆解）；
  3. 如需默认排除取消/退款状态，在对应基础指标或模型中配置 `filters`；
  4. 为模型级 `METRICKITE` 扩展编写 3~4 条面向分析 Agent 的领域 `playbook`。

## Step 4 — 静态校验自修复闭环

- 每次修改 YAML 后运行严格校验：
  ```bash
  metrickite validate metrickite/model.yaml
  ```
- 若返回 `ok: false`，依据 `code`、`repair_hint` 和 `candidates` 修复（常见如：维表 `to_columns` 未覆盖 `primary_key`/`unique_keys`、禁止 `fact -> fact` 关联、`derived` 指标不能配置 `root_dataset` 等）直到返回 `"ok": true`。

## Step 5 — 热加载、原始表交叉对账与交付

- **热加载进当前 MCP 会话**（当 `metrickite-mcp` 处于 Standby Mode 或刚刚新建/更新模型时）：
  直接调用 MCP 工具 `load_workspace(model_path="metrickite/model.yaml", db_path="<db_path_or_:memory:>", strict_ossie=true)`，无需重启 Codex。
- **数字交叉对账（Reconciliation）**：对核心基础与派生指标分别运行 `metrickite query`（或 MCP `query_metrics`）与原始物理表直接 SQL 聚合，核验两者数值误差 `< 1e-9`（确保无 Join 扇出翻倍或孤儿行漏算）：
  ```bash
  metrickite query --model metrickite/model.yaml --db <db_path_or_:memory:> --metrics <m1>,<m2> --dimensions <dim.col>
  ```
- **生成接入配置（可选，供其他 MCP 客户端使用）**：
  ```bash
  metrickite mcp-config --model metrickite/model.yaml --db <db_path_or_:memory:>
  ```
- **向用户做简明交付汇报**：
  1. 建了哪些数据集、关系与指标（及 `validate` 严格通过状态）；
  2. 与原始表交叉对账过的关键数字；
  3. 本次建模中的口径取舍及建议人工复核的边界事项。
