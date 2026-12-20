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
