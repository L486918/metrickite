# MetricKite（溯鸢）

> **让 AI Agent 理解业务指标，探索数据变化，追溯分析结论。**

**MetricKite（溯鸢）** 是一个面向 OpenAI Codex 等 AI Coding Agent 的本地 Apache Ossie 语义层与 MCP 插件工具，支持从本地 DuckDB / Parquet / CSV 数据构建、校验并查询可复现的语义模型。

## 启动本地 Studio

Core CLI 和 MCP 仍可独立使用。需要在浏览器里问数、点开数字复核证据时，在项目根目录安装 Studio 可选依赖。已打包 Web 资源，运行时无需 Node.js。

```bash
uv sync --extra studio
cp -n .env.example .env
chmod 600 .env
```

打开启动目录的 `.env`，在 `OPENAI_API_KEY=` 后填入自己的 [DeepSeek API 密钥](https://platform.deepseek.com/api_keys)。模板已配置 [DeepSeek 官方接口](https://api-docs.deepseek.com/zh-cn/) 和 `deepseek-flash`。请勿分享或提交 `.env`。

```bash
uv run --extra studio metrickite studio
```

也可在虚拟环境执行 `pip install '.[studio]'`，随后直接运行 `metrickite studio`。访问 [本地 Studio](http://127.0.0.1:8765)，用 `--port` 更换端口。启动仅监听本机。数据源配置、对话和执行步骤保存在启动目录下的 `.metrickite/studio.db`。提问时，模型网关会收到问题、近期对话和调用工具返回的指标信息、结果预览等内容，请使用获准处理这些数据的服务。

### 在页面配置数据源

1. 无需预先指定数据集。打开侧栏的[数据源](http://127.0.0.1:8765/#sources)，点击“添加数据源”，填写名称，选择本地 `.duckdb` 数据库和对应的 Apache Ossie 语义模型（`.yaml` 或 `.yml`）。浏览器可列出启动目录内的文件，也可以直接填绝对路径、相对路径或以 `~/` 开头的路径。
2. 点击“测试连接”，Studio 会在本机只读打开数据库、加载模型并检查它引用的表和视图。测试无需大模型密钥，不执行指标查询。点击“保存并使用”也会执行这些检查。
3. 在输入框左下角切换数据源，语义模型随之切换。历史会话保留原来的数据源关联，切回对应数据源即可继续。移除配置会保留数据库、YAML 和历史会话。
4. 从同一目录无参数启动会恢复上次选择。也可使用 `metrickite studio --model tests/fixtures/commerce_warehouse.yaml --db warehouse.duckdb` 显式选择已有的示例文件。有效的 DuckDB 与单文件 YAML 组合会自动加入列表。

### 配置与使用说明

- Studio 每次提问时优先读取进程环境变量，未设置时回退到启动目录的 `.env`。离线查看历史和语义模型无需密钥。
- 切换到其他支持工具调用的 OpenAI 兼容服务时，同时修改 `OPENAI_BASE_URL`、`METRICKITE_STUDIO_MODEL` 和 `OPENAI_API_KEY`。地址填写服务提供的 API 根地址，SDK 会自动追加 `/chat/completions`。
- 对话失败时，在回答、Trace 和启动终端查看错误类型和排查提示。
- 命令行参数优先于 `METRICKITE_MODEL_PATH`、`METRICKITE_DB_PATH`、`METRICKITE_SESSIONS_DIR`。显式提供模型或数据库路径时优先使用启动配置。首次启动未指定路径时，依次查找 `metrickite/model.yaml`、`models/model.yaml`、`model.yaml`。数据库优先使用 `warehouse.duckdb`，其次使用当前目录唯一的 DuckDB 文件，否则使用内存模式。`--db` 也接受本地 Parquet、CSV、JSON 或目录。
- 在模型或数据库下线后，从原目录启动，打开历史对话，点击数字查看冻结口径、明细与 SQL。保留 SQLite 和 `.metrickite/sessions/`（可用 `--sessions-dir` 指定），单独复制对话库无法恢复 Parquet 和证据。修改 YAML 后可用侧栏底部的刷新按钮重新加载工作区。
- 正式回答支持内联可点击数字绑定（`template` + `bindings`）以及由保存帧直接渲染的验证表格（`tables`，支持 `ranked=true` 降序排行）。
- “严格核验”会对未绑定的业务数字请求一次修正，仍未核实的数字单独标黄并显示降级提示。“直接标注”跳过修正。两种模式都会拦截无效证据引用。点击“技术 & Trace”查看单元格、派生链、哈希和本轮执行步骤。

### 只读核对语义模型

打开“语义模型”，在主体关系图中点击表查看主键、时间策略、关联键与字段。在指标公式树中选择根指标，点击依赖节点查看表达式、单位、可加性与来源。编辑本地 YAML 后点击“刷新 YAML”。服务只会重载文件，不会写回模型。

静态校验和业务验收状态直接由 Core `audit_model` 计算并分别显示。未声明验收范围或未完成独立对账时，不会标为已验收。

### 开发与验证

`uv run pytest -q` 验证默认安装，`uv run --extra studio pytest -q` 同时运行离线 Studio 测试。测试使用合成 DuckDB、真实 Core 和 PydanticAI FunctionModel，覆盖单帧、多帧、同比、贡献、重试和离线校验。可用 `uv run metrickite validate tests/fixtures/commerce_warehouse.yaml` 单独校验模型。

前端开发时在 `web/` 运行 `npm ci` 和 `npm run dev`，开发服务器将 API 请求转到本机 8765 端口。修改后执行 `npm run build` 完成类型检查和生产构建，并一并提交 `src/metrickite_studio/static/` 下的生成文件。

## 在 Codex 中安装与使用

环境要求：**Python >= 3.11** 与 **[`uv`](https://docs.astral.sh/uv/)**。

### 方式一：一句话让 Codex 自动安装（推荐）

直接把下面这句话发给 Codex：

> `Install MetricKite by following https://raw.githubusercontent.com/L486918/metrickite/main/agent-install.md`

Codex 会按 [`agent-install.md`](agent-install.md) 自动完成 CLI/MCP 工具安装、Skills 配置以及 `~/.codex/config.toml` 写入（零环境变量即可启动）。

### 方式二：作为 Codex 插件目录使用

仓库已内置原生 Codex 插件清单与市场索引：

- Marketplace 索引：[`.agents/plugins/marketplace.json`](.agents/plugins/marketplace.json)
- 插件包目录：[`plugins/metrickite/`](plugins/metrickite/.codex-plugin/plugin.json)（内含 `.codex-plugin/plugin.json`、`.mcp.json` 与 `skills/`）

先安装全局工具命令：

```bash
# 本地克隆后安装
uv tool install --force .

# 或直接从 GitHub 安装
uv tool install --force --from git+https://github.com/L486918/metrickite.git metrickite
```

然后在支持本地插件市场的 Codex 客户端中添加本仓库目录并启用 `metrickite` 插件；若需手动配置 MCP，只需在 `~/.codex/config.toml` 中加入：

```toml
[mcp_servers.metrickite]
command = "metrickite-mcp"
```

> `metrickite-mcp` 支持零配置待机启动，自动识别当前目录下的 `metrickite/model.yaml`（或 `models/model.yaml` / `model.yaml`），也可在对话中通过 `load_workspace` 工具热加载任意模型与数据源（仅查 Parquet / CSV 时传 `":memory:"`）。

### 开始对话

进入任意数据目录并启动 `codex`：

- **从数据构建语义模型**（`$metrickite-model`）：
  > `帮我给当前目录的数据建一个语义模型`
- **指标查询与波动排查**（`$metrickite-analyze`）：
  > `帮我分析最近指标波动的原因`

### 手动安装 Skills（可选）

如果未使用插件市场，可手动将 [`skills/`](skills/) 复制到 Codex 目录：

```bash
# 用户级（全局生效）
mkdir -p ~/.codex/skills
cp -r skills/metrickite-model skills/metrickite-analyze ~/.codex/skills/

# 或项目级（仅当前项目生效）
mkdir -p <your-project>/.agents/skills
cp -r skills/metrickite-model skills/metrickite-analyze <your-project>/.agents/skills/
```

## 其他 MCP 客户端（可选）

可通过 CLI 一键生成 `mcpServers` JSON 配置：

```bash
metrickite mcp-config --model /path/to/model.yaml --db /path/to/data.duckdb
# 仅查 Parquet / CSV 文件时：
metrickite mcp-config --model /path/to/model.yaml --db :memory:
```

> **提示**：在 macOS 桌面客户端中，若 GUI 环境未继承终端 `PATH` 导致找不到 `metrickite-mcp` 或 `uv`，请运行 `which metrickite-mcp` / `which uv` 并填入绝对路径。

## 离线口径复核与可选 OpenTelemetry 埋点

MetricKite 不在插件内自建 Tracing 数据库或 Web UI；会话级对话与工具调用轨迹直接由宿主侧的 Langfuse / 可观测平台采集，MetricKite 专注保存确定性的领域证据（Parquet 结果帧 + 冻结 SQL + 指标口径）：

- **`inspect_session(session_id, frame_id)` 离线复核**：即使原模型和数据库已下线（或处于待机模式），也能读取 `.meta.json` 返回当时冻结的 `compiled_sql`、`business_scope`（指标定义、公式、依赖、过滤与时间口径）、`catalog_version` 与截断标志（`frame_complete` / `limit_truncated`）。
- **结论末尾数据凭证**：内置 SOP 与 `metrickite-analyze` Skill 约定正式结论末尾附带 `session_id`、`frame_id`、指标、`catalog_version` 与截断标记，方便分析师和工程师在 Langfuse 或本地离线核查。
- **零依赖 OTel 埋点**：`src/metrickite/observability.py` 复用 FastMCP 自带的 `opentelemetry-api`（未配置 SDK 时为 No-Op）。配置 OTel/Langfuse 导出器后，会自动在工具 Span 上附加 `metrickite.*` 属性并记录 `metrickite.duckdb_query` 子 Span（含 `compiled_sql` 与 `db.statement`；设为 `METRICKITE_OTEL_RECORD_SQL=0` 可关闭 SQL 文本上报）。

## 通过 MCP 读取已保存的结果

`get_frame` 从当前 `--sessions-dir` 或 `METRICKITE_SESSIONS_DIR` 读取 Parquet。即使原模型和数据库离线，也能用 `session_id` 和 `frame_id` 读取。切换工作空间后可传回上次返回的 `store_id`，目录不一致时工具会拒绝读取。

- 默认预览 50 行。传入 `delivery_mode="full"` 请求整帧，用 `delivery_mode="page", page_size=100` 分页，或用 `delivery_mode="export"` 将筛选结果导出为当前 Session 目录下的受控本地 CSV（`exports/<frame_id>_<hash8>.csv`）。每次 JSON 返回最多 1,000 行，紧凑 JSON 上限为 1 MiB。若单行超出预算，请减少投影列。
- 有 `next_cursor` 时将它传给下一次请求的 `cursor`，保持筛选、排序、投影和格式不变。文件或条件变化会使旧游标失效。排序键完全相同的行按原始存储顺序返回。
- `format="raw"` 用字符串保留 Decimal 精度和末尾零。`format="display"` 默认将浮点和 Decimal 列按千分位、两位小数展示，也可用 `amount_columns` 指定金额列。筛选和排序均使用原值。

以下请求按销售额原值降序读取历史结果。筛选条件采用与 `query_metrics` 相同的 `field`、`op`、`value` 结构，多条条件须同时满足。

```json
{
  "session_id": "analysis",
  "frame_id": "f_001",
  "delivery_mode": "full",
  "columns": ["dim_store.city", "gross_sales"],
  "filters": [{"field": "gross_sales", "op": ">", "value": 0}],
  "order_by": [{"field": "gross_sales", "direction": "desc", "nulls": "last"}],
  "format": "display",
  "amount_columns": ["gross_sales"]
}
```

`row_count`、`matched_row_count` 和 `returned_row_count` 分别表示保存行数、匹配行数和本次返回行数。`selection_complete` 表示本次是否包含全部匹配行。`result_complete` 只有在本次返回全部已保存行列且原查询完整时才为真。原查询被截断时，即使读完所有分页，`frame_complete` 仍为假。历史记录缺少完整性证据时保留 `null`。

## 常用 CLI 命令速查

```bash
metrickite info
metrickite profile <data_path> --output /tmp/profile.json
metrickite verify-relationship <data_path> --from-table orders --from-columns store_id --to-table stores --to-columns id
metrickite scaffold <data_path> --output metrickite/model.yaml
metrickite validate metrickite/model.yaml
metrickite explain --model metrickite/model.yaml --metrics <m1>,<m2> --dimensions <dim.col>
metrickite query --model metrickite/model.yaml --db <db_or_:memory:> --metrics <m1>,<m2> --dimensions <dim.col>
metrickite mcp-config --model metrickite/model.yaml --db <db_or_:memory:>
metrickite serve --model metrickite/model.yaml --db <db_or_:memory:>
```

`explain` 和 `query` 共用路径和排序参数。以下示例采用电商测试库的字段和关系名，按收货城市统计销售额最高的 10 个地区。金额相同时按地区名称升序排列。

```bash
args=(--model model.yaml --metrics total_gross_amount --dimensions dim_cities.region
      --explicit-paths '{"fct_orders->dim_cities":["fct_orders_shipping_city_id_to_dim_cities"]}'
      --order-by '[{"field":"total_gross_amount","direction":"desc"},{"field":"dim_cities.region","direction":"asc"}]'
      --limit 10)
metrickite explain "${args[@]}"
metrickite query "${args[@]}" --db ecommerce.duckdb
```

## License

本项目采用 [MIT License](LICENSE) 开源协议。
