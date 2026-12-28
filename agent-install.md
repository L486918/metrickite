# MetricKite（溯鸢）安装与验证

以下命令适用于 Unix 环境。安装前确认 `uv --version` 可用，Python 至少 3.11。保留其他工具、配置、用户自定义 Skill 和工作区模型。以下安装或升级操作仅在用户要求安装时执行。

## 1. 从同一版本安装命令和建模辅助模块

已有本地仓库时在仓库根目录执行。远程安装先把仓库取到新的目录并进入该目录。若稍后用作插件市场，保留该目录。

```bash
git clone --depth 1 https://github.com/L486918/metrickite.git metrickite-install
cd metrickite-install
```

在选定版本的仓库根目录中安装。确认 `metrickite` 和 `metrickite-mcp` 在 PATH 中，建模辅助模块使用该工具环境中的 Python。

```bash
uv tool install --force .
MK_PYTHON="$(uv tool dir)/metrickite/bin/python"
command -v metrickite
command -v metrickite-mcp
"$MK_PYTHON" -m metrickite.governance.confirmation --help
```

开发仓库已安装项目依赖时也可直接使用 `.venv/bin/python` 和同目录下的命令。若解释器或辅助模块缺失，核对安装目录和版本，先解决工具不一致再继续。不要向用户数据目录复制引擎源码。

## 2. 在两种入口中选一种

- **Codex 插件**。将仓库根目录注册为本地市场，按 `.agents/plugins/marketplace.json` 启用 `metrickite`。插件清单 `plugins/metrickite/.codex-plugin/plugin.json` 加载 `plugins/metrickite/skills/` 和 `plugins/metrickite/.mcp.json`。已注册插件的 MCP 服务无需再写同名配置。
- **独立 Skill**。从同一仓库复制建模和分析 Skill。源目录 `skills/` 与插件副本应逐字节一致。以下命令只新装缺失项，发现本地差异时先核对，升级时保留本地修改。

```bash
mkdir -p "$HOME/.codex/skills"
for name in metrickite-model metrickite-analyze; do
  cmp "skills/$name/SKILL.md" "plugins/metrickite/skills/$name/SKILL.md" || break
  dest="$HOME/.codex/skills/$name"
  if test -e "$dest"; then
    diff -u "$dest/SKILL.md" "skills/$name/SKILL.md" || break
  else
    cp -R "skills/$name" "$dest"
  fi
done
```

仅在独立 Skill 模式下检查 `~/.codex/config.toml`。保留已有表和键，缺少该服务时添加一次。若图形客户端找不到命令，使用 `command -v metrickite-mcp` 返回的绝对路径。

```toml
[mcp_servers.metrickite]
command = "metrickite-mcp"
```

## 3. 验证入口和工作流

```bash
metrickite info
metrickite-mcp --help
metrickite verify-relationship --help
metrickite audit --help
metrickite frame --help
"$MK_PYTHON" -m metrickite.governance.confirmation --help
```

检查退出状态和 `info` 的 `engine` 字段。确认重放支持 `--draft`、`--record`、`--output` 和 `--source`，完整业务复审还需要 `audit --baseline`。确认客户端能发现 `$metrickite-model` 和 `$metrickite-analyze`。在空目录中启动 MCP 可停留在待机状态，读取 `metrickite://capabilities` 核对实际工具。已自动加载工作区时核对模型版本。安装验证无需访问用户数据或替换工作区模型。

回报实际安装的工具、解释器、Skill 或插件位置、MCP 配置变化及未通过的检查。用户开始建模时使用以下入口。

- `$metrickite-model` 只读探查数据，保留原始草稿，复核影响结果的关系，向我说明选项并记录确认。重放到新候选，严格校验和热加载后用中文检索。通过 CLI 独立对账，按 `scopes[].accepted` 说明哪些范围已验收，列出未决项。
- `$metrickite-analyze` 在已核对版本和口径的模型上分析指标，保留可追溯的查询与完整帧。
