# MetricKite（溯鸢）

> **让 AI Agent 理解业务指标，探索数据变化，追溯分析结论。**
>
> 一个基于 **Apache Ossie v0.3.0 确定性语义层**与**单元格级数字血缘**的**垂直 Data Agent（数据分析智能体）**。以本地可审计的 **Studio 工作台（`metrickite-studio`）** 为核心载体，同时通过 **标准 MCP Server（`metrickite-mcp`）** 和 **统一 CLI（`metrickite`）** 赋能外部 Coding Agent 与自动化治理流程。

---

## 📖 目录

- [为什么需要垂直 Data Agent](#-为什么需要垂直-data-agent)
- [核心能力与技术亮点](#-核心能力与技术亮点)
- [仓库目录导航（一眼看懂每个文件夹）](#-仓库目录导航一眼看懂每个文件夹)
- [分支说明](#-分支说明)
- [快速开始](#-快速开始)
  - [1. 启动本地垂直 Data Agent Studio（推荐）](#1-启动本地垂直-data-agent-studio推荐)
  - [2. 作为 MCP Server / 插件接入 Codex 等外部 Agent](#2-作为-mcp-server--插件接入-codex-等外部-agent)
  - [3. 常用 CLI 命令速查](#3-常用-cli-命令速查)
- [学习路线与高频架构追问](#-学习路线与高频架构追问)
- [开发、测试与构建](#-开发测试与构建)
- [License](#-license)

---

## 🎯 为什么需要垂直 Data Agent？

通用 Text-to-SQL Agent 在真实业务分析里往往卡在“看起来能跑通，但数字不敢交付”。MetricKite 的核心设计原则是：**让大模型做它擅长的语义路由与语言组织，让确定性内核做口径编译、代数归因与证据签发**。

| 通用 Text-to-SQL 常见痛点 | MetricKite（溯鸢）的确定性解法 |
| --- | --- |
| **口径漂移**：同一个“GMV”在不同对话里被写出不同过滤条件 | 所有指标统一沉淀为 **Apache Ossie v0.3.0** YAML 语义模型，编译前强制通过 **5 道静态校验门禁** |
| **JOIN 扇出（Fan-out）**：多事实表直连或非主键关联导致金额翻倍 | 禁止事实表直连；目标维表必须声明主键/唯一键覆盖；跨事实表派生指标按各自根表独立聚合后外连接对齐 |
| **比率非法上卷**：对日均率/客单价/去重 UV 直接 `SUM` 或 `AVG` | 内建 `additivity`（`additive` / `semi_additive` / `non_additive`）与 `allowed_grains` / `min_grain` 护栏，拒绝非法跨层上卷 |
| **大模型心算与数字幻觉**：回答中混入模型自己估算的差值、占比或排名 | **双层防幻觉数字交付**：正文每个业务数字必须绑定到 Parquet 帧坐标 `{token}`，未绑定裸数字会被扫描拦截并触发 `ModelRetry` 修正 |
| **结论离线不可复查**：原库一更新或下线，历史报告就成“死账” | 每次查询落盘 **Parquet + `.meta.json` 冻结证据**（SQL + 口径快照 + SHA-256 哈希），支持离线点击任意单元格反查血缘 DAG，篡改直接返回 `HTTP 409` |

> 📖 完整的架构设计原理、模块契约、数据库表结构、三条核心数据流与源码精读路线，请参阅 [**DEV_SPEC.md**](DEV_SPEC.md)。

---

## 🏗️ 核心能力与技术亮点

### 核心服务一览（三服务解耦架构）

| 服务入口 | 启动命令 | 技术栈 | 定位与职责 |
| --- | --- | --- | --- |
| **Studio Data Agent**（主体） | `metrickite-studio` 或 `metrickite studio` | FastAPI + PydanticAI + React 19 + SQLite WAL | 本地垂直 Data Agent 问数工作台：自然语言对话、可点击数字血缘抽屉、只读语义模型关系图与公式树、数据源绑定管理 |
| **MCP Server** | `metrickite-mcp` 或 `metrickite serve` | FastMCP (`stdio`) + 零依赖 OTel API | 面向 Codex / Claude Desktop 等宿主 Agent 的 16 个标准化工具、分析 SOP Prompt 与离线只读资源，支持零配置待机热加载 |
| **Core CLI** | `metrickite` | Python 3.11+ + argparse | 覆盖探查（`profile`）、关系校验（`verify-relationship`）、建模脚手架（`scaffold`）、校验（`validate`）、审计对账（`audit` / `reconcile`）、查询（`query`）与离线读帧（`frame`） |

### 七大技术亮点

1. **🛡️ 双层防幻觉数字交付护栏**：`StudioAnswer` 强制要求正文中的业务数字使用唯一 `{token}` 占位符并绑定到 `(frame_id, row, column)`；`resolve_answer()` 二次扫描正文与 `caveats` 拦截裸数字，支持“严格核验（`strict`，自动触发 `ModelRetry` 纠偏）”与“直接标注（`normal`，醒目标黄降级）”双模式。
2. **🔒 Apache Ossie v0.3.0 五道静态门禁**：`semantic/gates.py` 串联 Schema 与唯一性校验、引用完整性、星型/雪花无环与主键覆盖、SQLGlot AST 预解析、Kahn DAG 拓扑排序，把错误拦在执行 SQL 之前。
3. **📊 确定性对比与对称 Rate/Mix 归因**：`analysis/operators.py` 内建期间外连接对齐与加性贡献 / 对称 Rate/Mix + Entry/Exit 拆解算子，严格区分“缺行”与“空值”，保证归因可对账。
4. **🧬 SHA-256 单元格级离线数字血缘**：每次执行把结果帧保存为 Parquet，元数据记录 `compiled_sql`、`business_scope`、`content_hash`、`metadata_hash`、`evidence_id` 与父帧血缘 `parent_frame_ids`。即使原模型和数据库下线，也能在 Studio 或 MCP 中离线逐单元格复查。
5. **🔌 可插拔 LLM 工厂与清晰分层**：`metrickite_studio/agent/llm.py` 统一封装 DeepSeek（含禁用思考模式配置）与任意 OpenAI 兼容网关，支持 `.env` 优先覆盖残留环境变量与可选 IPv4 传输。
6. **🔍 自动探查建模 + 独立对账治理闭环**：`modeling/` 只读探查 DuckDB/Parquet/CSV/JSON 的主键、外键、时间分区与枚举状态，生成严格合规的 Ossie 草稿；`governance/` 支持人工确认记录重放（`confirmation`）与独立 SQL 全量基准对账（`audit` / `reconcile`）。
7. **🧪 零 API Key 三层测试金字塔**：`tests/unit/`、`tests/integration/`、`tests/e2e/` 分层覆盖，Studio 使用 PydanticAI `FunctionModel` 离线驱动真实 Core、DuckDB、SQLite 与 SSE 链路；Core-only 安装无需 Studio 依赖即可通过全部内核测试。

---

## 🧭 仓库目录导航（一眼看懂每个文件夹）

重构后的仓库把**核心引擎（`metrickite`）**、**垂直 Data Agent 服务（`metrickite_studio`）**、**前端工作台（`web/`）**与**三层测试（`tests/`）**完全拆开，依赖严格单向流动：

```text
metrickite/
├── src/
│   ├── metrickite/              # 【内核 + MCP + CLI】确定性语义引擎、建模、治理与工具服务
│   │   ├── workspace.py         # 公共工作区自动发现与文件路径工具（供 Studio 与 MCP 共用）
│   │   ├── errors.py            # 统一结构化异常（带 code / candidates / repair_hint）
│   │   ├── semantic/            # Apache Ossie v0.3.0 模型解析、5 道静态门禁（gates.py）与编译目录
│   │   ├── compiler/            # MetricQuery 契约、QueryPlanner 护栏规划器、SQLGlot SQL 构建器
│   │   ├── analysis/            # 确定性统计归因算子（期间对比、加性贡献、Rate/Mix 拆解）
│   │   ├── runtime/             # DuckDB 执行器、Parquet SessionStore、多帧工作流、数字证据与受控 Python 转换
│   │   ├── modeling/            # 只读数据探查（数据源/SQL 线索/外键打分/澄清问题）、验证与 YAML 脚手架
│   │   ├── governance/          # 治理闭环：共享 Schema（models.py）、业务审计、独立基准对账与确认重放
│   │   ├── observability/       # 零依赖 OpenTelemetry Span 增强（spans.py）与可选 OTLP 导出（otlp.py）
│   │   ├── mcp_server/          # FastMCP 服务适配器：状态管理、5 组工具模块（tools/）与只读资源
│   │   └── cli/                 # 统一 CLI 适配器：参数解析（parser.py）与子命令分发（commands.py）
│   │
│   └── metrickite_studio/       # 【垂直 Data Agent 服务】独立可启动的本地 Web 智能体（metrickite-studio）
│       ├── __main__.py          # 独立启动入口（metrickite-studio / python -m metrickite_studio）
│       ├── app.py               # FastAPI 应用工厂、lifespan 与静态资源挂载
│       ├── agent/               # Data Agent 核心：LLM 工厂、双层防幻觉护栏、历史清洗、Trace 追踪与运行器
│       ├── dal/                 # 本地 SQLite WAL 仓储（数据源绑定、会话、消息与 trace_steps）
│       ├── services/            # 无框架业务服务：工作区快照、数据源校验、只读模型投影、离线血缘与 SSE 流
│       ├── api/                 # FastAPI 传输层：依赖注入、本地来源防护与 5 个路由模块
│       └── static/              # Vite 生产构建产物（运行时无需 Node.js）
│
├── web/                         # 【前端源码】React 19 + TypeScript + Tailwind v4 + Vite
│   └── src/
│       ├── types/studio.ts      # 共享 TypeScript 契约类型
│       ├── api/client.ts        # REST 请求与 SSE 流式问数客户端
│       ├── common/              # Icon 与 Sidebar 等通用组件
│       ├── features/            # 按业务页面拆分：chat / lineage / catalog / sources
│       └── styles/              # style.css 与 review.css
│
├── tests/                       # 【三层测试金字塔】
│   ├── fixtures/                # 合成电商数仓、纯 Ossie 模型与 Studio 离线测试辅助工具
│   ├── unit/                    # 单元测试（含 unit/studio/）
│   ├── integration/             # 集成测试（含 integration/studio/）
│   └── e2e/                     # 端到端测试（含 e2e/studio/）
│
├── benchmarks/                  # 离线评测基准（P0 关系发现、自动建模与业务对账基准）
├── skills/                      # 给 Coding Agent 使用的建模与分析 Skill 源文件
├── plugins/metrickite/          # 原生 Codex 插件包（skills/ 与源目录保持逐字节一致）
├── .agents/plugins/             # 本地插件市场索引
├── agent-install.md             # 面向 Coding Agent 的自动安装指引
├── DEV_SPEC.md                  # 深度架构设计与开发规格说明书
└── pyproject.toml               # uv / Hatchling 打包配置与 3 个命令入口定义
```

---

## 📂 分支说明

| 分支 | 用途 |
| --- | --- |
| `main` | 稳定的核心基线分支，已与 `dev` 对齐 |
| `dev` | 历史开发集成分支 |
| `refactor` | 当前重构分支（独立 worktree）：围绕垂直 Data Agent 主体完成内核/治理/服务/前端/测试分层重组，**不新增功能**，并补齐完整 `README.md` 与 `DEV_SPEC.md` |

---

## 🚀 快速开始

### 1. 启动本地垂直 Data Agent Studio（推荐）

运行时已内置打包好的 Web 前端资源，**无需 Node.js**。环境要求：**Python >= 3.11** 与 **[`uv`](https://docs.astral.sh/uv/)**。

```bash
uv sync --extra studio
cp -n .env.example .env
chmod 600 .env
```

编辑启动目录的 `.env`，在 `OPENAI_API_KEY=` 后填入你的 [DeepSeek API 密钥](https://platform.deepseek.com/api_keys)（模板默认配置 `deepseek-flash` 与 `https://api.deepseek.com`）。请勿分享或提交 `.env`。

```bash
# 方式 A：通过独立服务命令启动（推荐）
uv run --extra studio metrickite-studio

# 方式 B：通过统一 CLI 启动
uv run --extra studio metrickite studio
```

访问 `http://127.0.0.1:8765`（可用 `--port` 更换端口）。服务仅监听本机回环地址，数据源绑定、对话记录与工具追踪存储在启动目录的 `.metrickite/studio.db`，结果帧存储在 `.metrickite/sessions/`。

#### 配置数据源与体验核心流程

1. **添加数据源**：打开左侧「数据源」页面（`#sources`），填写名称，选择本地 `.duckdb` 数据库与对应的 Apache Ossie YAML 模型（`.yaml` / `.yml`）。
2. **只读连接检查**：点击「测试连接」会只读打开 DuckDB、校验模型引用的表和视图（无需 LLM 密钥、不执行指标查询）。
3. **问数与血缘复核**：回到会话页提问，正式回答支持内联可点击数字绑定（`{token}`）与确定性验证表格；点击任意数字或「技术 & Trace」即可展开单元格公式、父帧血缘树、冻结 SQL 与 SHA-256 哈希校验状态。
4. **只读语义模型视图**：打开「语义模型」页面（`#model`），查看表间关系图、主键与时间策略、指标公式依赖树及静态校验/业务验收状态。
5. **切换其他模型网关**：在 `.env` 中同步修改 `OPENAI_BASE_URL`（填根地址，不要带 `/chat/completions`）、`METRICKITE_STUDIO_MODEL` 和 `OPENAI_API_KEY`。

> **提示**：命令行参数优先于环境变量 `METRICKITE_MODEL_PATH`、`METRICKITE_DB_PATH`、`METRICKITE_SESSIONS_DIR`。如需离线回溯历史对话，保留 `.metrickite/studio.db` 与 `.metrickite/sessions/` 即可，无需原数据库在线。

### 2. 作为 MCP Server / 插件接入 Codex 等外部 Agent

#### 方式一：一句话让 Codex 自动安装

> `Install MetricKite by following https://raw.githubusercontent.com/L486918/metrickite/main/agent-install.md`

#### 方式二：手动安装命令与配置

```bash
uv tool install --force .
```

在 `~/.codex/config.toml` 中加入：

```toml
[mcp_servers.metrickite]
command = "metrickite-mcp"
```

`metrickite-mcp` 支持零配置待机启动，自动探测当前目录下的 `metrickite/model.yaml`（或 `models/model.yaml` / `model.yaml`），也可在对话中通过 `load_workspace` 热加载任意模型与数据源。仓库同时内置原生插件包 [`plugins/metrickite/`](plugins/metrickite/.codex-plugin/plugin.json) 与独立技能 [`skills/`](skills/)（`$metrickite-model` 与 `$metrickite-analyze`）。

其他 MCP 客户端可使用 CLI 生成配置片段：

```bash
metrickite mcp-config --model /path/to/model.yaml --db /path/to/data.duckdb
```

### 3. 常用 CLI 命令速查

```bash
metrickite info
metrickite profile <data_path> --output /tmp/profile.json
metrickite verify-relationship <data_path> --from-table orders --from-columns store_id --to-table stores --to-columns id
metrickite scaffold <data_path> --output metrickite/model.yaml
metrickite validate metrickite/model.yaml
metrickite explain --model metrickite/model.yaml --metrics <m1>,<m2> --dimensions <dim.col>
metrickite query --model metrickite/model.yaml --db <db_or_:memory:> --metrics <m1>,<m2> --dimensions <dim.col>
metrickite frame --session-id <sid> --frame-id <fid>
metrickite audit --model metrickite/model.yaml --scope scope.json --db <data_path>
metrickite reconcile --model metrickite/model.yaml --scope scope.json --db <data_path> --baseline baseline.json
python -m metrickite.governance.confirmation --help
```

---

## 📚 学习路线与高频架构追问

如果你想通过本项目系统学习**垂直 Data Agent + 确定性语义层**的工程设计，建议按以下顺序阅读代码（详见 [DEV_SPEC.md 第 6 章](DEV_SPEC.md#6-架构重构演进对照与源码学习路线)）：

1. **先看契约与门禁**：`src/metrickite/semantic/schema.py` → `gates.py` → `validator.py`（理解 5 道静态校验怎么拦住错误口径与 JOIN 扇出）
2. **再看编译与执行**：`src/metrickite/compiler/planner.py` → `sql_builder.py` → `runtime/engine.py` → `runtime/workflows.py`
3. **看证据与血缘**：`src/metrickite/runtime/session.py` → `evidence.py` → `derived_lineage.py`
4. **看垂直 Data Agent**：`src/metrickite_studio/agent/llm.py` → `runner.py` → `guardrails.py` → `tracing.py`
5. **看服务边界与 UI**：`src/metrickite_studio/services/` → `api/routes/` → `web/src/features/`

### 面试/评审高频追问速览

- **Q：为什么不直接让 LLM 写 SQL，而要多一层 Apache Ossie 语义层？**
  A：LLM 直接写 SQL 容易出现业务口径不一致、多表扇出重复聚合、比率指标错误加总。把指标、时间策略和合法关联固化进 YAML 并经 5 道门禁编译，可以让 SQL 生成完全确定、可静态检查、可对账。
- **Q：你们是怎么防止 LLM 在最终回答里“编数字”或心算出错的？**
  A：Studio Agent 输出的不是纯文本，而是带 `{token}` 占位符和单元格坐标 bindings 的 `StudioAnswer`。`resolve_answer()` 会先校验每条引用和父帧哈希，再用正则扫描正文和 `caveats` 中未绑定的裸数字；严格模式下触发 `ModelRetry` 让模型重做，仍未绑定则标黄降级并提示来源为大模型。
- **Q：为什么 Studio 服务不能反向依赖 `mcp_server`？**
  A：因为 `mcp_server` 和 `metrickite_studio` 是并列的上层服务适配器，都应该依赖下层的 `metrickite` 内核（如 `workspace.py`、`runtime/`、`governance/`）。重构前 Studio 从 `mcp_server.server` 导入默认路径发现函数，属于依赖倒置；重构后统一收敛到 `metrickite.workspace`。

---

## 🧪 开发、测试与构建

```bash
# 仅验证 Core（无需 Studio 可选依赖，对齐 CI test job）
uv sync --locked && uv run --locked pytest -q

# 运行全部三层测试（Core + Studio，全部离线、无需外部 LLM Key）
uv sync --locked --extra studio && uv run --locked --extra studio pytest -v

# 按测试金字塔分层执行
uv run --extra studio pytest tests/unit -q
uv run --extra studio pytest tests/integration -q
uv run --extra studio pytest tests/e2e -q

# 前端类型检查与生产构建（输出到 src/metrickite_studio/static/）
cd web && npm ci && npm run build
```

---

## License

本项目采用 [MIT License](LICENSE) 开源协议。
