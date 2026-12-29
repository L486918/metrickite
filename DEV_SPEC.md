# MetricKite（溯鸢）Developer Specification (DEV_SPEC)

> 版本：0.3.0-refactor — 垂直 Data Agent 分层重构架构规格书
>
> 本文档面向希望彻底理解、学习或二次扩展 MetricKite 的开发者，完整记录系统的**设计哲学、服务拆分边界、核心子系统原理、存储表结构、数据流、三层测试体系**以及**本次 `refactor` 的结构演进对照**。

---

## 目录

- [1. 项目概述与设计哲学](#1-项目概述与设计哲学)
- [2. 核心架构特点与设计亮点](#2-核心架构特点与设计亮点)
- [3. 技术选型与子系统深度设计](#3-技术选型与子系统深度设计)
  - [3.1 多服务拆分与依赖边界铁律](#31-多服务拆分与依赖边界铁律)
  - [3.2 垂直 Data Agent 运行时设计](#32-垂直-data-agent-运行时设计)
  - [3.3 语义层五道静态门禁与 SQLGlot 编译流水线](#33-语义层五道静态门禁与-sqlglot-编译流水线)
  - [3.4 本地双存储架构设计](#34-本地双存储架构设计)
  - [3.5 自动探查建模与治理对账引擎](#35-自动探查建模与治理对账引擎)
  - [3.6 MCP 服务与零配置待机热加载](#36-mcp-服务与零配置待机热加载)
  - [3.7 白盒可观测性与可选 OpenTelemetry 集成](#37-白盒可观测性与可选-opentelemetry-集成)
- [4. 测试方案与基准评测体系](#4-测试方案与基准评测体系)
- [5. 系统架构、完整目录树与核心数据流](#5-系统架构完整目录树与核心数据流)
- [6. 架构重构演进对照与源码学习路线](#6-架构重构演进对照与源码学习路线)
- [7. 可扩展性与未来演进展望](#7-可扩展性与未来演进展望)

---

## 1. 项目概述与设计哲学

**MetricKite（溯鸢）** 是一个面向业务指标分析的**垂直 Data Agent（数据分析智能体）**。系统当前以本地 Web 工作台 **MetricKite Studio（`metrickite-studio`）** 为核心交互主体，同时将同一个确定性语义内核通过 **MCP Server（`metrickite-mcp`）** 和 **CLI（`metrickite`）** 暴露给外部 AI Coding Agent 与自动化 CI/对账脚本。

### 核心设计哲学：**LLM 管意图与表达，确定性内核管口径与证据**

在通用 Text-to-SQL 方案中，模型同时承担“理解问题、猜测表结构、手写复杂 JOIN、估算差值占比、渲染答案”五件事，任何一环漂移都会导致最终数字失真且无法复核。MetricKite 把这五件事严格拆开：

| 环节 | 执行者 | 类型 | 为什么这么分 |
| --- | --- | --- | --- |
| 理解自然语言、选择工具与探索路径 | `studio_agent`（LLM） | 概率推理 | 大模型擅长处理口语化提问、多轮指代和下钻决策 |
| 语义目录检索、指标口径与允许粒度查询 | `AnalysisEngine` | 确定性规则 | 保证模型只看到经过门禁校验的合法指标和维度 |
| SQL 规划、防扇出 JOIN 与 DuckDB 执行 | `QueryPlanner` + `SqlBuilder` + `DuckDBExecutor` | 确定性编译 | 同样的语义参数永远编译出同样的 SQL |
| 期间外连接对比、加性贡献与 Rate/Mix 拆解 | `analysis/operators.py` | 确定性代数 | 杜绝模型心算差值、环比、占比和排名错误 |
| 结果帧固化、SHA-256 哈希与单元格血缘签名 | `SessionStore` + `runtime/evidence.py` | 确定性密码学 | 让每一个数字都能在脱机环境下验真与反查 |
| 答案占位符绑定检查、裸数字扫描与纠偏重试 | `agent/guardrails.py` | 确定性护栏 + 一次 `ModelRetry` | 把“没证据的数字”拦在交付给用户之前 |
| 原始数据探查、主外键打分、YAML 草稿与独立对账 | `modeling/` + `governance/` | 确定性 SQL + 规则 | 建模型与验收不依赖 LLM 拍脑袋 |

---

## 2. 核心架构特点与设计亮点

### 2.1 双层防幻觉数字交付机制

Studio 的最终输出契约不是自由文本，而是严格的 Pydantic 模型 `StudioAnswer`（`src/metrickite_studio/agent/guardrails.py`）：

- **`template`**：Markdown 正文，每个业务数字必须写作唯一的 ASCII `{token}` 占位符。
- **`bindings`**：每条 binding 精确指向 `(frame_id, row, column, display_format, unit)`。
- **`tables`**：多行明细或排行表直接引用保存的 `frame_id` + `columns`（`ranked=true` 时后端强制验证保存帧已经按指标降序排列且未越界）。
- **`caveats`**：口径限制和截断说明，禁止包含 `{token}` 占位符。

`resolve_answer()` 执行**两层校验**：

1. **第一层（引用验真）**：核对 `template` 中 `{token}` 与 `bindings` 一一对应且无重复；调用 `verify_frame()` 递归验证当前帧及其所有 `parent_frame_ids` 的 `content_hash`、`metadata_hash`、`evidence_id` 和 `traceability`；校验坐标合法且值为有限数值；由引擎按 `display_format`（`amount` / `percent` / `signed_amount` / `signed_percent` / `raw`）确定性格式化显示值。
2. **第二层（裸数字扫描）**：对 `template` 和 `caveats` 扫描未被 `{token}` 覆盖的数字字面量。自动豁免：日期（如 `2026年7月`、`2026-07-01`）、列表序号（`1.`）、`Top 10` / `前 5 名`、以及模型中真实存在的指标/数据集名和“共有 N 个指标”等元信息。
   - **严格核验模式（`strict`）**：首次发现未绑定数字时抛出 `ValueError`，通过 PydanticAI `ModelRetry` 触发一次自动修正；若修正后仍存在裸数字，自动降级为 `llm` 来源并标黄提示。
   - **直接标注模式（`normal`）**：跳过修正，直接将未绑定数字替换为黄标警告。

### 2.2 Apache Ossie v0.3.0 标准兼容与厂商扩展

MetricKite 以开源语义层标准 **Apache Ossie v0.3.0** 为核心契约（JSON Schema 随包打包在 `src/metrickite/semantic/ossie_schema.json`），支持两种工作形态：

- **纯标准模式（`--pure-ossie`）**：零厂商扩展，基础指标挂在 `datasets[].metrics` 下，可直接跨语义引擎交换。
- **MetricKite 超集模式（默认）**：通过 `nonportable_extensions`（`vendor_name: "METRICKITE"`）补充方言、时间策略（`required` / `optional` / `none`）、最小/允许时间粒度、可加性（`additivity`）、比率分子分母（`ratio_components`）、指标级过滤、防上卷护栏和排查手册（`playbook`）。

### 2.3 多事实表防扇出与可加性护栏

- **禁止事实表直连**：Gate 3 强制要求所有关系的 `to_dataset` 必须是维度表（`dim`），且 `cardinality` 仅允许 `ManyToOne` 或 `OneToOne`。
- **主键覆盖验证**：关系的 `to_columns` 必须完整覆盖目标维表的 `primary_key` 或某个 `unique_keys`。
- **多根表先聚合再对齐**：引用不同事实表的派生指标编译为各自独立的子查询（`subqueries`），分别按公共维度聚合后再通过外连接对齐计算，彻底杜绝笛卡尔放大。

### 2.4 对称 Rate/Mix + Entry/Exit 维度贡献拆解

`src/metrickite/analysis/operators.py` 内建两类确定性归因：

- **可加指标（`additive`）**：按维度外连接计算各分组增量 `current - baseline` 与对总增量的贡献占比。
- **比率指标（带 `ratio_components`）**：使用对称 **Rate/Mix + Entry/Exit** 拆解，把总比率变化精确分解为组内效率变化（Rate Effect）、结构占比变化（Mix Effect）以及新进/退出分组效应（Entry/Exit Effect），并输出 `reconciliation_error` 供审计核验。

### 2.5 离线自包含单元格级数字血缘

每次查询在 `.metrickite/sessions/<session_id>/` 下成对写入：

- **`f_001.parquet`**：以精确类型（保留 `Decimal`）保存的完整结果帧。
- **`f_001.meta.json`**：冻结执行时刻的 `compiled_sql`、`business_scope`（含所有递归依赖指标的表达式快照）、`catalog_version`、`data_version`、`parent_frame_ids`、`cell_calculations`、`content_hash`、`metadata_hash` 与 `evidence_id`。

读取时逐级复算哈希；若任何元数据标识或 Parquet 内容被篡改，Studio Lineage API 直接返回 `HTTP 409` 且标记 `verified_at_read: false`。

### 2.6 自动探查建模、确认重放与独立对账闭环

1. **`profile`**：只读探查 DuckDB 或本地文件，收集列分布、候选主键、枚举状态值、字符串时间分区格式、SQL/dbt JOIN 线索与多信号外键包含度。
2. **`verify-relationship`**：脱离采样上限对指定键组合做全量 DuckDB 唯一性、空键、孤儿键与 `LEFT JOIN` 扇出验证。
3. **`scaffold`**：仅采纳 `adoption == "verified"` 的边，生成通过严格 Ossie 校验的草稿 YAML 和澄清问题列表。
4. **`governance.confirmation`**：按原始草稿 SHA-256 锁定，重放人工/宿主决策记录并校验新增关系，生成新候选 YAML 与审计范围 `scope.json`。
5. **`audit` / `reconcile`**：在独立快照上检查定义文档化、中文同义词检索歧义、查询计划可达性、源表覆盖率与聚合风险，并与外部独立导出的全量 SQL 基准逐组逐列核对数值与排名（仅 `scopes[].accepted == true` 视为已验收）。

---

## 3. 技术选型与子系统深度设计

### 3.1 多服务拆分与依赖边界铁律

借鉴 `auto-ontology` 的前后端/服务解耦思想和 `MODULAR-RAG-MCP-SERVER` 的分层模块设计，本项目划分为 **1 个核心库 + 3 个并行入口服务**：

```mermaid
flowchart LR
  subgraph clients["交互入口 / 客户端"]
    browser["浏览器 (React 19 SPA)"]
    host["外部 Coding Agent (Codex / Claude)"]
    shell["工程师 / CI 脚本"]
  end

  subgraph services["并行服务层（严格单向依赖内核）"]
    studio["metrickite-studio\nFastAPI + PydanticAI (port 8765)"]
    mcp["metrickite-mcp\nFastMCP (stdio)"]
    cli["metrickite CLI\nargparse"]
  end

  subgraph core["metrickite 确定性内核"]
    ws["workspace.py\n公共工作区发现"]
    sem["semantic/ + compiler/ + analysis/"]
    rt["runtime/\nDuckDB + Parquet 证据"]
    mod["modeling/\n探查 + 关系验证 + 脚手架"]
    gov["governance/\n确认 + 审计 + 独立对账"]
    obs["observability/\n零依赖 OTel API"]
  end

  subgraph storage["本地持久化"]
    sdb[("SQLite WAL\n.metrickite/studio.db")]
    frames[("Parquet + meta.json\n.metrickite/sessions/")]
    src[("用户 DuckDB / Parquet / CSV")]
    llm["OpenAI 兼容 LLM 网关\n(DeepSeek 等)"]
  end

  browser --> studio
  host --> mcp
  shell --> cli

  studio --> ws
  studio --> sem
  studio --> rt
  studio --> gov
  studio --> sdb
  studio --> llm

  mcp --> ws
  mcp --> sem
  mcp --> rt
  mcp --> mod
  mcp --> gov
  mcp --> obs

  cli --> sem
  cli --> rt
  cli --> mod
  cli --> gov
  cli -.->|"可选启动"| studio
  cli -.->|"可选启动"| mcp

  rt --> frames
  rt --> src
  mod --> src
  gov --> src
```

#### 依赖方向铁律

1. **`metrickite_studio` 绝不反向依赖 `metrickite.mcp_server`**：默认模型/数据库发现和会话目录解析统一沉淀在 `src/metrickite/workspace.py`。
2. **`governance/audit.py` 与 `governance/reconciliation.py` 消除循环依赖**：共享 Schema（`TimeRole`、`BusinessScope`、`AuditRequest`）与状态聚合函数统一抽取到 `governance/models.py`。
3. **可选依赖严格隔离**：`fastapi`、`uvicorn`、`pydantic-ai-slim[openai]`、`aiosqlite`、`python-dotenv` 均放在 `[project.optional-dependencies].studio` 下，Core-only 安装与测试零污染。
4. **FastAPI 路由极薄**：`api/routes/` 只负责参数校验、依赖注入、错误码映射与 SSE 响应；阻塞的 DuckDB / 磁盘 IO 统一经 `asyncio.to_thread()` 下沉线程池，避免阻塞事件循环。
5. **异常处理同步化**：`app.py` 中的 `SourceError` exception handler 使用普通 `def`，避免无异步 IO 的协程开销。

### 3.2 垂直 Data Agent 运行时设计

位于 `src/metrickite_studio/agent/`，核心组件如下：

#### 1. 可插拔 LLM 工厂（`agent/llm.py`）
- **配置优先级**：工作区 `.env` 优先于进程环境变量（防止旧的 shell `OPENAI_BASE_URL` 与 `.env` 中的密钥混配导致跨服务调用失败）。
- **Provider 自动路由**：当 `OPENAI_BASE_URL` 指向 `api.deepseek.com` 或模型名以 `deepseek:` 开头时自动启用 `DeepSeekProvider` 并附带 `thinking: disabled` 配置；其余地址统一走 `OpenAIProvider`。
- **安全校验**：显式拒绝携带用户名、查询参数、fragment 或误拼 `/chat/completions` 后缀的 `OPENAI_BASE_URL`。
- **网络兼容**：支持 `METRICKITE_STUDIO_IPV4=1`（无代理时绑定 `0.0.0.0` 强制走 IPv4）。

#### 2. 单例 Agent 与声明式工具（`agent/runner.py`）
- 使用单例 `studio_agent: Agent[StudioDeps, StudioAnswer]`，通过 `StudioDeps` 注入每轮隔离的 `engine`、`session_id`、`mode`、`observer`。
- 配置重试预算：`AgentRetries(tools=2, output=3)`。
- 注册 6 个强类型工具（所有核心工具调用均经 `_run_core()` 在线程中执行并转换结构化错误）：

| 工具名 | 作用 | 关键约束 |
| --- | --- | --- |
| `search_metrics` | 按关键词/层/标签搜索指标，留空返回完整目录 | 只读目录 |
| `describe_metric` | 查看公式、单位、可加性、允许粒度、可达维度与护栏 | 只读目录 |
| `query_metrics` | 执行确定性语义查询并落盘 Parquet 帧 | `limit` 限制 `1..10000` |
| `compare_periods` | 两期左闭右开 `[start, end)` 外连接对比并保留父帧血缘 | 单期不超过 366 天 |
| `breakdown_contribution` | 可加指标增量拆解或比率指标 Rate/Mix 拆解 | 必须可加或有 `ratio_components` |
| `read_frame_rows` | 分页读取已保存帧的明细行，无需重跑 SQL | `page_size` 限制 `1..1000` |

#### 3. 执行追踪能力与 SSE 事件流（`agent/tracing.py` + `services/turns.py`）
`TraceCapability` 继承 PydanticAI `AbstractCapability`，在每次工具调用前后自动：
- 剥离大字段（`cell_evidence_ids`、`compiled_sql`、`limit_probe_sql`）避免撑爆模型上下文；
- 将精简摘要写入 SQLite `trace_steps` 表；
- 通过 `asyncio.Queue` 推送 SSE 事件：`step_start` → `tool_call` → `tool_result` →（可选 `validation_retry`）→ `answer_final` / `error`。
- 提供 `sanitize_model_error()` 对 HTTP 401/403 响应体等敏感信息脱敏，防止密钥泄露到前端或终端。

#### 4. 多轮历史清洗（`agent/history.py`）
`build_history()` 取最近 12 条已完成消息，把历史助手消息中的 `{token}` 替换回**经核验的真实显示值**（`source != "llm"`，未核验值替换为 `[未验证数值]`），并附上已引用单元格坐标与已展示表格列表，保证多轮追问上下文干净可靠。

### 3.3 语义层五道静态门禁与 SQLGlot 编译流水线

`src/metrickite/semantic/validator.py` 编排 `gates.py` 中的 5 道校验门禁，通过后产出完全不可变的 `CompiledSemanticCatalog`：

```text
YAML 文件 / 目录
  │
  ▼
[Gate 1] Schema、唯一性与扩展门禁 (gate_1_schema_and_uniqueness)
  · JSON Schema / Pydantic 校验、数据集/字段/关系/指标唯一性、METRICKITE 扩展提取
  │
  ▼
[Gate 2] 引用完整性与时间策略 (gate_2_referential_integrity)
  · PK/UK、default_time、partition_key、min_grain/allowed_grains、关系表列与 ratio_components 存在性
  │
  ▼
[Gate 3] 星型/雪花约束与防扇出 (gate_3_star_and_snowflake_constraints)
  · 禁止事实表直连、仅允许 ManyToOne/OneToOne、目标维表主键覆盖、Kahn 检测维表环
  │
  ▼
[Gate 4] SQLGlot AST 预解析 (gate_4_parse_expressions)
  · 字段/指标表达式语法、基础指标必须含聚合且仅引用本表、派生指标禁止聚合与过滤
  │
  ▼
[Gate 5] 指标 DAG 拓扑排序 (gate_5_dag_topological_sort)
  · Kahn 检测循环依赖、推导 resolved_base_metrics 与 metric_root_datasets、预构建 path_cache
  │
  ▼
CompiledSemanticCatalog (冻结快照 + sha256 version_hash)
```

随后 `compiler/planner.py`（`QueryPlanner`）校验粒度、时间范围、维度可达性、路径歧义、半可加/非可加防上卷护栏；`compiler/sql_builder.py`（`SqlBuilder`）生成方言 SQL AST，当分组查询返回行数等于 `limit` 时，自动执行轻量 `LIMIT 1 OFFSET limit` 探针以准确判定 `limit_truncated`。

### 3.4 本地双存储架构设计

Studio 采用职责分离的**本地双存储**：

1. **SQLite WAL（`.metrickite/studio.db`，由 `metrickite_studio/dal/sqlite.py` 管理）**：仅存元数据、对话与执行步骤，**不存业务查询结果行**。

| 表名 | 用途 | 关键字段 |
| --- | --- | --- |
| `workspaces` | 工作区快照（保留历史记录支持离线复核） | `id`, `model_path`, `db_path`, `sessions_dir`, `catalog_version` |
| `sources` | 用户保存的数据源绑定 | `id`, `name`, `workspace_id`, `model_name`, `metric_count` |
| `studio_selection` | 启动默认恢复的当前数据源（单例行） | `singleton=1`, `source_id` |
| `threads` | 会话列表（绑定唯一 Core `session_id`） | `id`, `workspace_id`, `metrickite_session_id`, `title`, `created_at` |
| `messages` | 对话消息与结构化验证交付内容 | `id`, `thread_id`, `role`, `template`, `citations_json`, `tables_json`, `caveats_json`, `degraded`, `status` |
| `trace_steps` | 每次提问的工具调用与校验重试轨迹 | `message_id`, `step`, `tool`, `args_json`, `summary_json`, `frame_id`, `elapsed_ms`, `status` |

2. **Core Session 目录（`.metrickite/sessions/<session_id>/`，由 `metrickite/runtime/session.py` 管理）**：保存确定性 Parquet 结果帧、`.meta.json` 血缘清单、受控 CSV 导出（`exports/`）和离线 HTML 证据报告。

### 3.5 自动探查建模与治理对账引擎

- **`modeling/sources.py`**：公开的 `TableSpec`、`SUPPORTED_FILE_SUFFIXES`、`discover_sources()`、`map_duckdb_to_ossie_type()` 和标识符转义工具。
- **`modeling/sql_hints.py`**：解析 `--sql-dir` 下的普通 SQL 与 dbt `ref()` / `source()` 等值 JOIN 线索。
- **`modeling/relationships.py`**：结合声明外键、SQL/dbt 线索、命名规律（`naming.py`）、字段同义词和采样/全量包含度对候选关系打分，抑制整数代理键碰撞。
- **`modeling/questions.py`**：针对未知表角色、状态脏值、歧义关系、角色扮演外键、多时间列与疑似非可加字段生成可操作的澄清选择题。
- **`modeling/profiler.py`**：瘦身后的编排入口，串联表统计、候选主键推断、关系发现、字段角色标注与澄清问题生成。
- **`modeling/verification.py` & `adoption.py` & `scaffold.py`**：独立全量键检查、关系采纳判定（仅 `verified` 进入草稿）与 Apache Ossie v0.3.0 YAML 序列化。
- **`governance/`**：`models.py` 承载共享契约；`audit.py` 做静态+范围审计；`reconciliation.py` 执行并逐组比对独立基准；`confirmation.py` 重放冻结草稿的确认记录。

### 3.6 MCP 服务与零配置待机热加载

`src/metrickite/mcp_server/` 将原有 946 行巨型 `server.py` 拆分为职责清晰的模块：

- **`state.py`**：管理 Standby（零模型待机）/ Active 工作区状态，复用 `metrickite.workspace`。
- **`tools/`（16 个工具，按能力分为 5 组）**：
  - `datasource.py`：`inspect_datasource`, `describe_table`, `suggest_table_roles`, `discover_relationships`, `verify_relationship`, `suggest_metrics`
  - `workspace.py`：`load_workspace`, `validate_model`
  - `governance.py`：`audit_model`, `reconcile_metric`
  - `query.py`：`search_metrics`, `describe_metric`, `explain_query`, `query_metrics`, `compare_periods`, `breakdown_contribution`
  - `evidence.py`：`inspect_session`, `get_frame`, `get_cell_evidence`, `export_cell_evidence`, `deliver_frame_numbers`, `render_number_delivery`, `run_python_transform`（委托 `runtime/python_transform.py:run_authorized_transform()`）
- **`resources.py`**：注册 Prompt `metrickite_analyst_sop` 以及资源 `metrickite://catalog/overview`、`metrickite://capabilities`。

### 3.7 白盒可观测性与可选 OpenTelemetry 集成

- **Studio 内置白盒追踪**：每次问数的所有工具入参、摘要、耗时、关联 `frame_id` 与验证重试记录实时落入 `trace_steps`，并在右侧抽屉「技术 & Trace」页签分页展示。
- **Studio OTel / Langfuse 链路追踪（`src/metrickite_studio/agent/observability.py`）**：
  - 在 `app.py` 的 `lifespan` 中按 `.env` / 环境变量自动装配 OTLP/HTTP `TracerProvider`（兼容标准 `OTEL_EXPORTER_OTLP_*` 与 Langfuse `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` 快捷配置），未配置或缺少 SDK 时自动降级为 No-Op。
  - 通过 PydanticAI `Instrumentation` capability 置于 `capabilities` 最外层（`TraceCapability` 之前），原生输出符合 OTel GenAI 语义规范的 Span 树：`metrickite.studio.turn`（含 `langfuse.session.id`）→ `invoke_agent metrickite-studio` → `chat {model}` / `execute_tool {tool_name}`（复用 `enrich_tool_span` 附加 `frame_id`、`compiled_sql`、`evidence_id`）→ `metrickite.duckdb_query`，并为每次 `@output_validator` 补齐 `metrickite.studio.validate_answer` 子 Span（记录重试原因、`degraded`、`metrickite.has_llm_numbers`、`metrickite.delivery_verified`、`metrickite.evidence_ids`）。
- **Core / MCP 零依赖 OTel 埋点（`src/metrickite/observability/`）**：
  - `__init__.py` 与 `spans.py` 仅依赖 FastMCP 自带的 `opentelemetry-api`（未配置 SDK 时零开销 No-Op）。
  - `observed_tool` 装饰器自动在失败响应上标记 `failure_stage`（`workspace` / `validation` / `frame_read` / `execution`）并附加 `metrickite.*` 属性。
  - `duckdb_query_span` 记录 DuckDB 主查询与 limit 探针子 Span（设置 `METRICKITE_OTEL_RECORD_SQL=0` 可关闭 SQL 文本上报）。
  - `otlp.py` 按需延迟导入 `opentelemetry.sdk`，在 `OTEL_EXPORTER_OTLP_ENDPOINT` 配置后向 Langfuse 等 OTLP 后端导出。

---

## 4. 测试方案与基准评测体系

参考 `MODULAR-RAG-MCP-SERVER` 的测试金字塔，将全部 43 个测试文件重整为三层，并利用 `tests/conftest.py` 中的 `pytest_ignore_collect` 实现 Core-only 环境自动跳过 `studio/` 测试：

| 层级 | 目录 | 文件数 | 覆盖重点 |
| --- | --- | --- | --- |
| **Unit（单元测试）** | `tests/unit/` | 14（Core 11 + Studio 3） | YAML/Schema 校验、5 道门禁、SQLGlot 编译、命名/角色/字段信号、算子数学正确性、受控 Python 转换、OTel Span 注入、Studio 数字绑定护栏与模型投影 |
| **Integration（集成测试）** | `tests/integration/` | 21（Core 17 + Studio 4） | 泛型数仓查询、角色扮演日历、多事实表聚合、探查与关系验证、业务审计与对账、CLI 命令与排序、MCP 数据源/发现/审计/读帧、Studio 工作区/数据源/Agent 运行时/SSE 与篡改拦截 |
| **E2E（端到端测试）** | `tests/e2e/` | 8（Core 7 + Studio 1） | 完整建模确认工作流、MCP 全链路协议验收、Spec46 数字证据端到端验收、Codex 插件清单与 Skill 逐字节同步检查、三大评测基准自检、Studio 单帧/多帧/同比/贡献全链路闭环 |

### 离线零 Key 测试策略
- Studio 共享测试桩位于 `tests/fixtures/studio_helpers.py`。
- 使用 PydanticAI `FunctionModel` 模拟模型工具调用序列，驱动**真实的** DuckDB、AnalysisEngine、SessionStore、SQLite WAL、FastAPI `TestClient` 与 SSE 事件流，无需任何真实 API Key 即可完成端到端回归。

### `benchmarks/` 离线基准
- `p0.py`：关系发现 P0 门禁与可对比报告。
- `automatic_modeling.py`：端到端自动建模、哈希冻结与留出测试集评测。
- `business.py` / `business_tpcds.py` / `business_evaluation.py`：合成快照与 TPC-DS 业务口径对账基准。

---

## 5. 系统架构、完整目录树与核心数据流

### 5.1 完整仓库目录树

```text
metrickite/
├── .agents/plugins/marketplace.json        # Codex 本地插件市场索引
├── .github/workflows/ci.yml                # CI：Core (3.11/3.12) 与 Studio + 前端构建
├── .env.example                            # Studio 模型网关配置模板（无真实密钥）
├── agent-install.md                        # Coding Agent 自动安装脚本指引
├── AGENTS.md                               # 仓库 Issue Tracker 与协作标签规范
├── pyproject.toml                          # 包元数据、依赖组与 3 个入口命令
├── uv.lock                                 # 锁定依赖文件
├── README.md                               # 项目门面、目录地图与学习指南
├── DEV_SPEC.md                             # 本架构规格文档
│
├── src/
│   ├── metrickite/
│   │   ├── __init__.py                     # 保持 29 个公开导出符号不变
│   │   ├── errors.py                       # SemanticEngineError / StructuredQueryError / SemanticValidationError / ExecutionError
│   │   ├── workspace.py                    # 默认模型/库发现、sessions_dir 解析、文件源判断
│   │   ├── semantic/
│   │   │   ├── ossie_schema.json           # Apache Ossie v0.3.0 官方 JSON Schema
│   │   │   ├── ossie_validator.py          # Schema 与厂商扩展版本门禁
│   │   │   ├── schema.py                   # Pydantic 模型定义与兼容规范化
│   │   │   ├── time_grain.py               # 日历粒度与 ISO-8601 持续时间解析
│   │   │   ├── catalog.py                  # CompiledSemanticCatalog 冻结目录与指标搜索
│   │   │   ├── gates.py                    # 5 道静态校验门禁与 path_cache 构建
│   │   │   ├── validator.py                # 目录编译编排器
│   │   │   └── loader.py                   # YAML/目录加载与 sha256 计算
│   │   ├── compiler/
│   │   │   ├── query.py                    # MetricQuery / FilterClause / HavingClause / OrderClause
│   │   │   ├── planner.py                  # QueryPlanner 护栏校验与多子查询规划
│   │   │   └── sql_builder.py              # SQLGlot AST 构建与方言渲染
│   │   ├── analysis/
│   │   │   └── operators.py                # 期间对比、加性贡献与对称 Rate/Mix 算子
│   │   ├── runtime/
│   │   │   ├── executor.py                 # DuckDBExecutor 只读/快照执行器
│   │   │   ├── session.py                  # SessionStore（Parquet + meta.json 原子持久化）
│   │   │   ├── workflows.py                # compare_periods 与 breakdown_contribution 工作流
│   │   │   ├── engine.py                   # AnalysisEngine 统一分析门面
│   │   │   ├── evidence.py                 # 内容/元数据哈希、evidence_id 与单元格证据
│   │   │   ├── derived_lineage.py          # 派生计算单元格反查血缘
│   │   │   ├── evidence_report.py          # 离线 HTML 单元格血缘报告生成
│   │   │   ├── python_transform.py         # 受限子进程 Python 转换与授权入口
│   │   │   ├── delivery.py                 # 结果帧载荷包装与排序
│   │   │   ├── frame_reader.py             # get_frame 筛选/排序/分页/CSV 导出
│   │   │   ├── answer_delivery.py          # 结构化数字清单渲染与 llm 告警标注
│   │   │   └── frame_delivery.py           # deliver_frame_numbers 一步生成可点击报告
│   │   ├── modeling/
│   │   │   ├── sources.py                  # TableSpec、discover_sources、类型映射与转义
│   │   │   ├── sql_hints.py                # SQL/dbt JOIN 线索提取
│   │   │   ├── relationships.py            # 多信号外键发现、打分与碰撞抑制
│   │   │   ├── questions.py                # 澄清选择题生成
│   │   │   ├── profiler.py                 # profile_datasource 编排器
│   │   │   ├── naming.py                   # 命名模式学习与匹配
│   │   │   ├── fields.py                   # 字段语义角色与默认聚合建议
│   │   │   ├── roles.py                    # 表角色（fact/dim/unknown）图证据推断
│   │   │   ├── verification.py             # 全量只读关系键验证
│   │   │   ├── adoption.py                 # 关系采纳判定（verified/proposed/ambiguous/rejected）
│   │   │   └── scaffold.py                 # Apache Ossie v0.3.0 YAML 脚手架
│   │   ├── governance/
│   │   │   ├── models.py                   # 共享 AuditRequest / BusinessScope / TimeRole
│   │   │   ├── audit.py                    # 业务范围审计（静态 + 快照库存）
│   │   │   ├── reconciliation.py           # 独立 SQL 基准全量分组数值与排名对账
│   │   │   └── confirmation.py             # 确认记录重放 CLI（python -m metrickite.governance.confirmation）
│   │   ├── observability/
│   │   │   ├── __init__.py                 # 导出 trace 与零依赖 Span 装饰器
│   │   │   ├── spans.py                    # 失败阶段分类、Span 属性注入与 observed_tool
│   │   │   └── otlp.py                     # 可选 OTLP SDK 导出启动器
│   │   ├── mcp_server/
│   │   │   ├── state.py                    # MCPWorkspaceState（Standby / 热加载）
│   │   │   ├── resources.py                # SOP Prompt 与只读 Resource 注册
│   │   │   ├── server.py                   # FastMCP 启动入口（metrickite-mcp）
│   │   │   ├── inspection.py               # 有界只读数据源与单表探查投影
│   │   │   ├── discovery.py                # 角色/关系/指标候选 MCP 投影
│   │   │   ├── acceptance.py               # 审计/对账 MCP 响应预算投影
│   │   │   ├── sop.py                      # 内置分析师 SOP 渲染
│   │   │   └── tools/                      # 按能力拆分的 5 个 MCP 工具注册模块
│   │   └── cli/
│   │       ├── __init__.py                 # main() 入口
│   │       ├── __main__.py                 # python -m metrickite.cli 支持
│   │       ├── parser.py                   # 参数解析器与 JSON/CSV 解码校验
│   │       └── commands.py                 # 全部子命令处理器与分发
│   │
│   └── metrickite_studio/
│       ├── __init__.py                     # 导出 create_app, serve
│       ├── __main__.py                     # 独立服务入口（metrickite-studio）
│       ├── app.py                          # FastAPI 工厂、lifespan、静态 SPA 挂载
│       ├── agent/
│       │   ├── llm.py                      # 可插拔 LLM 工厂（DeepSeek / OpenAI 兼容）
│       │   ├── guardrails.py               # StudioAnswer 契约与双层防幻觉校验
│       │   ├── history.py                  # 已核验多轮历史构建
│       │   ├── tracing.py                  # TraceCapability（落盘 trace_steps + 推 SSE）
│       │   └── runner.py                   # 单例 studio_agent 与 6 个声明式工具
│       ├── dal/
│       │   └── sqlite.py                   # StudioDB 异步 SQLite WAL 仓储
│       ├── services/
│       │   ├── workspace.py                # 不可变 Workspace 快照加载
│       │   ├── sources.py                  # 数据源验证、文件列出与绑定管理
│       │   ├── catalog.py                  # 只读语义模型图谱与公式树投影
│       │   ├── lineage.py                  # 离线单元格血缘递归解析与帧分页
│       │   └── turns.py                    # SSE 轮次编排与模型错误脱敏
│       ├── api/
│       │   ├── deps.py                     # 依赖注入与 local_only 安全守卫
│       │   └── routes/                     # workspace / sources / catalog / threads / lineage
│       └── static/                         # Vite 构建产物（已提交，运行时免 Node.js）
│
├── web/src/
│   ├── main.tsx                            # React 入口
│   ├── App.tsx                             # 应用壳与hash路由状态管理
│   ├── types/studio.ts                     # TypeScript 契约类型
│   ├── api/client.ts                       # REST & SSE 客户端
│   ├── common/                             # Icon.tsx / Sidebar.tsx
│   ├── features/
│   │   ├── chat/                           # ChatView.tsx / AnswerDelivery.tsx
│   │   ├── lineage/                        # EvidenceDrawer.tsx
│   │   ├── catalog/                        # SemanticCatalog.tsx
│   │   └── sources/                        # SourceManager.tsx
│   └── styles/                             # style.css / review.css
│
├── tests/                                  # unit / integration / e2e 三层金字塔 + fixtures
├── benchmarks/                             # P0 / 自动建模 / 业务对账基准
├── skills/                                 # metrickite-model / metrickite-analyze
└── plugins/metrickite/                     # Codex 原生插件包
```

### 5.2 三条核心端到端数据流

#### 数据流 ①：Studio 在线问数与双层防幻觉校验流

```text
用户输入问题 (Browser)
  │  POST /api/threads/{id}/turns (SSE)
  ▼
api/routes/threads.py → services/turns.py (stream_turn)
  │  1. build_history() 清洗最近 12 条已核验消息
  │  2. 挂载 TraceCapability 与不可变 Workspace 快照
  ▼
agent/runner.py (studio_agent.run)
  │  LLM 决策调用 search_metrics / describe_metric / query_metrics /
  │  compare_periods / breakdown_contribution / read_frame_rows
  ├─→ Core AnalysisEngine → DuckDBExecutor → SessionStore (Parquet + meta.json)
  ├─→ TraceCapability 写入 SQLite trace_steps + 实时推送 SSE step_start/tool_result
  ▼
agent/guardrails.py (@output_validator → resolve_answer)
  │  1. 验证 {token} 与 bindings 一一对应，递归核验帧及父帧 SHA-256 哈希
  │  2. 扫描正文与 caveats 未绑定裸数字
  │  3. strict 首次失败 → ModelRetry；仍失败或 normal → 标黄降级 (source="llm")
  ▼
SQLite messages 落盘 → 推送 SSE answer_final → Browser 渲染可点击证据数字与验证表格
```

#### 数据流 ②：离线单元格点击血缘反查流

```text
用户点击回答中的数字 / 表格单元格（即使原模型与 DuckDB 已下线）
  │  GET /api/lineage/cell?thread_id=...&frame_id=...&row=...&column=...
  ▼
api/routes/lineage.py → services/lineage.py (Lineage.cell)
  │  1. 从 SQLite 读取历史 thread 关联的 sessions_dir 与 metrickite_session_id
  │  2. verify_frame() 递归校验当前帧与全部 parent_frame_ids 的哈希完整性
  │     · 哈希不符或 Parquet 损坏 → 立即返回 HTTP 409 (verified_at_read=false)
  │  3. 计算 cell_evidence_id 并检查源库状态 (verified / changed / unavailable / unknown)
  ▼
Browser EvidenceDrawer 展示：口径定义 · 派生公式 · 冻结 SQL · 父帧血缘链 · 原始值
```

#### 数据流 ③：原始数据探查 → 确认重放 → 独立对账验收流

```text
原始 DuckDB / Parquet / CSV
  │
  ▼  metrickite profile & scaffold (modeling/)
只读探查统计 + 全量关系验证 + 澄清选择题 + 严格合规 draft.yaml
  │
  ▼  业务方/宿主确认口径 → decisions.json
python -m metrickite.governance.confirmation (replay_confirmation)
  │  校验 draft_sha256、重放修改、复核新增边、验证查询计划 → candidate.yaml + scope.json
  │
  ▼  独立维护的只读 SQL 导出全量 baseline.json
metrickite audit --model candidate.yaml --scope review.json --db source.duckdb --baseline baseline.json
  │  逐范围校验 catalog_version、data_version、定义、检索歧义、可达路径、聚合风险与逐组数值/排名
  ▼
仅当对应 scopes[].accepted == true 时标记该业务范围已验收
```

---

## 6. 架构重构演进对照与源码学习路线

### 6.1 本次 `refactor` 解决的关键架构问题

| 重构前痛点 | 本次改造方案 | 可验证收益 |
| --- | --- | --- |
| `metrickite_studio/workspace.py` 反向导入 `mcp_server.server` | 抽离公共 `src/metrickite/workspace.py`，两边共同依赖内核 | `src/metrickite_studio/` 内 `mcp_server` 引用归零 |
| `audit.py` 与 `reconciliation.py` 循环依赖 | 新建 `src/metrickite/governance/`，共享契约与状态聚合抽入 `models.py` | 模块边界清晰，无顶部循环导入 |
| `profiler.py` (1334行)、`validator.py` (1318行)、`engine.py` (966行)、`mcp_server/server.py` (946行) 巨型单文件 | 按职责拆分为 `modeling/{sources,sql_hints,relationships,questions,profiler}`、`semantic/gates`、`runtime/workflows`、`mcp_server/{state,resources,tools/*}`、`cli/{parser,commands}` | 每个文件职责单一、可读性大幅提升 |
| `mcp_server/server.py` 直接内嵌 120 行 Python 转换编排 | 抽离 `runtime/python_transform.py:run_authorized_transform()` | MCP 工具层回归纯薄适配 |
| `metrickite_studio/` 与 `web/src/` 平铺文件难找入口 | 后端拆分为 `agent/` + `dal/` + `services/` + `api/routes/` 并新增 `metrickite-studio` 入口；前端拆分为 `types/` + `api/` + `common/` + `features/` + `styles/` | 目录结构一目了然，前后端契约清晰 |
| `tests/` 平铺 35 个文件与 `studio/` 分离，存在跨文件相对导入 | 统一重组为 `tests/{unit,integration,e2e}/` 三层金字塔，共享桩集中到 `tests/fixtures/studio_helpers.py` | 测试层次清晰，Core-only CI 自动隔离 Studio 测试 |
| 根目录遗留临时对比 txt、未引用旧 `prompts/`，且 `.gitignore` 屏蔽 `docs/` | 清理死文件并更新 `.gitignore`，补齐教科书级 `README.md` 与 `DEV_SPEC.md` | 仓库整洁，无本机路径泄漏 |

### 6.2 推荐源码精读路线（5 阶段）

1. **阶段 1 · 语义契约与静态门禁**：`semantic/schema.py` → `semantic/gates.py` → `semantic/validator.py` → `semantic/catalog.py`。
2. **阶段 2 · 确定性编译与执行**：`compiler/query.py` → `compiler/planner.py` → `compiler/sql_builder.py` → `runtime/executor.py` → `runtime/engine.py` → `runtime/workflows.py`。
3. **阶段 3 · 证据与血缘闭环**：`runtime/session.py` → `runtime/evidence.py` → `runtime/derived_lineage.py` → `runtime/frame_reader.py` → `runtime/evidence_report.py`。
4. **阶段 4 · 垂直 Data Agent 核心**：`metrickite_studio/agent/llm.py` → `agent/runner.py` → `agent/guardrails.py` → `agent/tracing.py` → `services/turns.py`。
5. **阶段 5 · 自动建模、治理与多端适配**：`modeling/profiler.py` → `governance/audit.py` → `governance/reconciliation.py` → `mcp_server/server.py` → `web/src/App.tsx`。

---

## 7. 可扩展性与未来演进展望

以下方向在当前架构中均已预留干净的扩展点（本次重构**不实现新功能**，仅列出清晰演进路径）：

1. **多数据源 Connector 抽象**：参考 `auto-ontology` 的连接器注册表模式，在 `runtime/executor.py` 与 `modeling/sources.py` 之上抽离统一 `DataSourceConnector` 协议，平滑接入 PostgreSQL、Snowflake、ClickHouse、BigQuery 等远端数仓。
2. **大规模指标目录混合检索**：当前 `catalog.search_metrics()` 使用确定性关键词/同义词匹配，适合中小规模模型。指标超过数百个后，可在 `semantic/catalog.py` 旁接入可插拔的向量 + BM25 混合召回（参考 `MODULAR-RAG-MCP-SERVER`）。
3. **确定性图表渲染契约**：在 `StudioAnswer` 中与 `tables` 并列扩展声明式 `charts` 契约，直接从已核验的 Parquet 帧确定性渲染折线/柱状图，避免大模型编造图表数值。
4. **企业级鉴权与远程部署**：当前 `metrickite-studio` 定位本地单用户（`TrustedHostMiddleware` + `local_only` 守卫）；未来如部署到内网多用户环境，可在 `api/deps.py` 前增加统一 SSO/RBAC 网关并把 `dal/sqlite.py` 替换为 PostgreSQL。
