# MetricKite（溯鸢）

> **让 AI Agent 理解业务指标，探索数据变化，追溯分析结论。**

**MetricKite（溯鸢）** 是一个面向 OpenAI Codex 等 AI Coding Agent 的本地 Apache Ossie 语义层与 MCP 插件工具，支持从本地 DuckDB / Parquet / CSV 数据构建、校验并查询可复现的语义模型。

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

## 通过 MCP 记录分析任务

`metrickite-mcp` 和 `metrickite serve` 使用 `.metrickite/traces/traces.sqlite3` 保存任务、Span 和事件。可通过 `--traces-dir` 或 `METRICKITE_TRACES_DIR` 指定独立目录。切换模型或 Session 目录不会切换追溯库。当前适合单用户本地运行，问题和元数据以原文写入，请勿将同一个目录共享给不受信任的客户端。

1. 调用 `start_trace(question="各品牌的销售额？", turn_id="1")`，保存返回的 `trace_id`。也可以传入 32 位非全零十六进制 ID。用相同 ID 和创建参数重试时返回已有任务。
2. 需要用户澄清时调用 `start_trace(trace_id=tid, action="wait")`。收到回复后调用 `start_trace(trace_id=tid, action="resume", turn_id="2")`。
3. 调用 `finish_trace(trace_id=tid, status="completed")` 结束任务。另有 `failed`、`cancelled` 和 `interrupted` 三种状态。其中只有 `interrupted` 允许恢复。
4. 在同一追溯库调用 `inspect_trace(trace_id=tid)` 获取摘要，或传入 `view="timeline"` 查看事件。未采集最终回答时，已完成任务的 `capture_completeness` 仍为 `partial`。

## 通过 MCP 读取已保存的结果

`get_frame` 从当前 `--sessions-dir` 或 `METRICKITE_SESSIONS_DIR` 读取 Parquet。即使原模型和数据库离线，也能用 `session_id` 和 `frame_id` 读取。切换工作空间后可传回上次返回的 `store_id`，目录不一致时工具会拒绝读取。

- 默认预览 50 行。传入 `delivery_mode="full"` 请求整帧，或用 `delivery_mode="page", page_size=100` 分页。每次最多 1,000 行，结果的紧凑 JSON 上限为 1 MiB。若单行超出预算，请减少投影列。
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
