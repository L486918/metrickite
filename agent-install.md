# MetricKite（溯鸢）— Codex Agent Installation Guide

This document is a machine-readable, idempotent installation runbook for **OpenAI Codex** (and compatible coding agents). Follow every step in order without deleting or overwriting unrelated user settings.

## Prerequisites

1. Verify `uv` is installed and Python >= 3.11 is available:
   ```bash
   uv --version
   ```
   If `uv` is missing, inform the user and install it from https://docs.astral.sh/uv/ before continuing.

## Step 1 — Install `metrickite` CLI and `metrickite-mcp`

Install the `metrickite` tool globally so both `metrickite` and `metrickite-mcp` are available on `PATH` from any data workspace:

- If you are currently inside a local clone of the MetricKite repository:
  ```bash
  uv tool install --force .
  ```
- Otherwise, install from the GitHub repository:
  ```bash
  uv tool install --force --from git+https://github.com/L486918/metrickite.git metrickite
  ```

## Step 2 — Install Codex Skills (or Register Plugin Marketplace)

Choose whichever mode matches the user's Codex environment:

- **Option A — Global Skills (`~/.codex/skills/`)** (works across all Codex versions and directories):
  ```bash
  mkdir -p ~/.codex/skills
  cp -r plugins/metrickite/skills/metrickite-model ~/.codex/skills/
  cp -r plugins/metrickite/skills/metrickite-analyze ~/.codex/skills/
  ```
  If installing remotely without a local clone, clone to a temporary directory first:
  ```bash
  git clone --depth 1 https://github.com/L486918/metrickite.git /tmp/metrickite-install
  mkdir -p ~/.codex/skills
  cp -r /tmp/metrickite-install/plugins/metrickite/skills/metrickite-model ~/.codex/skills/
  cp -r /tmp/metrickite-install/plugins/metrickite/skills/metrickite-analyze ~/.codex/skills/
  rm -rf /tmp/metrickite-install
  ```

- **Option B — Codex Plugin Package (`.agents/plugins/marketplace.json`)**:
  The repository ships a native Codex plugin bundle at `plugins/metrickite/` with manifest `plugins/metrickite/.codex-plugin/plugin.json` and catalog `.agents/plugins/marketplace.json`. If the user's Codex client supports local plugin marketplaces, register the repository directory as a marketplace source and enable the `metrickite` plugin.

## Step 3 — Configure MCP Server in `~/.codex/config.toml`

Ensure the following table exists in `~/.codex/config.toml` (preserve all existing user tables and keys; do not duplicate if `[mcp_servers.metrickite]` is already configured):

```toml
[mcp_servers.metrickite]
command = "metrickite-mcp"
```

Notes:
- No environment variables are required: `metrickite-mcp` starts cleanly in **Standby Mode** in any directory, auto-discovers `metrickite/model.yaml` (or `models/model.yaml` / `model.yaml`) when present, and supports hot-loading any model and database via the `load_workspace` MCP tool.
- On macOS GUI environments where `metrickite-mcp` is not on the default `PATH`, run `which metrickite-mcp` and set `command` to the printed absolute path.

## Step 4 — Verify Installation

Run:

```bash
metrickite info
metrickite-mcp --help
```

Confirm both commands exit with status `0` (`metrickite info` prints valid JSON containing `"engine": "metrickite"`).

## Step 5 — Report Completion to the User

Summarize what was installed (tool binary path, skills/plugin location, `~/.codex/config.toml` status) and suggest these starter prompts inside any data folder:

- Build a semantic model (`$metrickite-model`):
  > `帮我给当前目录的数据建一个语义模型`
- Analyze metrics (`$metrickite-analyze`):
  > `帮我分析最近指标波动的原因`
