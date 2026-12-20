"""Tests for OpenAI Codex plugin manifests, agent-install.md, Standby Mode, and load_workspace."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import duckdb
from fastmcp import Client
import pytest

import metrickite
from metrickite import profile_datasource, scaffold_ossie_yaml
from metrickite.mcp_server.server import create_mcp_server


ROOT_DIR = Path(__file__).resolve().parent.parent


def test_codex_plugin_manifests_and_skill_sync() -> None:
    marketplace_path = ROOT_DIR / ".agents" / "plugins" / "marketplace.json"
    marketplace = json.loads(marketplace_path.read_text(encoding="utf-8"))
    assert marketplace["name"] == "metrickite"
    entry = marketplace["plugins"][0]
    rel_src = entry["source"]["path"]
    assert rel_src.startswith("./") and rel_src != "./"
    plugin_root = (ROOT_DIR / rel_src).resolve()
    assert plugin_root.is_dir()

    plugin_json_path = plugin_root / ".codex-plugin" / "plugin.json"
    plugin_meta = json.loads(plugin_json_path.read_text(encoding="utf-8"))
    assert plugin_meta["name"] == "metrickite"
    assert plugin_meta["version"] == metrickite.__version__
    assert (plugin_root / plugin_meta["skills"]).is_dir()
    mcp_cfg_path = plugin_root / plugin_meta["mcpServers"]
    assert mcp_cfg_path.is_file()

    mcp_cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["metrickite"]["command"] == "metrickite-mcp"

    for skill_name in ("metrickite-model", "metrickite-analyze"):
        src_skill = (ROOT_DIR / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        pkg_skill = (plugin_root / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert src_skill == pkg_skill
        for term in ("audit_tools", "audit_model", "reconcile_metric", "scopes[].accepted", "frame_id"):
            assert term in pkg_skill

    install_doc = ROOT_DIR / "agent-install.md"
    assert install_doc.is_file()
    install_text = install_doc.read_text(encoding="utf-8")
    assert "metrickite-mcp" in install_text and "/Users/" not in install_text
    modeling = (plugin_root / plugin_meta["skills"] / "metrickite-model" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for entry in (install_text, modeling):
        assert "metrickite.confirmation" in entry and "uv tool dir" in entry
        assert "metrickite audit --help" in entry and "--baseline" in entry
        assert "scopes[].accepted" in entry
        assert "project-notes/" not in entry
    for skill_name in ("metrickite-model", "metrickite-analyze"):
        assert f"${skill_name}" in install_text
    for term in (
        "verify-relationship", "load_workspace", "search_metrics", "describe_metric",
        "metrickite validate", "metrickite query", "metrickite frame", "independent_sql",
        "catalog_version", "data_version", "rank_by", "precision", "query_plan",
    ):
        assert term in modeling
    template = json.loads(modeling.split("```json\n", 1)[1].split("```", 1)[0])
    assert set(template) == {"draft_sha256", "discovery", "changes", "confirmed", "pending"}
    assert {"start_date", "end_date", "time_role", "time_dimension", "explicit_paths"} <= set(
        template["confirmed"][0]
    )


def test_mcp_standby_zero_model_and_hot_load_workspace(
    monkeypatch: pytest.MonkeyPatch,
    model_yaml_path: Path,
    pure_ossie_yaml_path: Path,
    warehouse_db: Path,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    for key in (
        "METRICKITE_MODEL_PATH",
        "METRICKITE_DB_PATH",
        "METRICKITE_SESSIONS_DIR",
        "METRICKITE_SERVER_NAME",
    ):
        monkeypatch.delenv(key, raising=False)

    mcp = create_mcp_server()
    pure_yaml = pure_ossie_yaml_path.read_text(encoding="utf-8")

    async def _run() -> None:
        async with Client(mcp) as client:
            # Standby Mode rejects catalog queries cleanly with repair hint
            s_err = (await client.call_tool("search_metrics", {"query": "成功率"})).data
            assert s_err["ok"] is False
            assert s_err["code"] == "NO_MODEL_LOADED"

            # validate_model still works offline in Standby Mode
            v_res = (
                await client.call_tool(
                    "validate_model", {"raw_yaml": pure_yaml, "strict_ossie": True}
                )
            ).data
            assert v_res["ok"] is True
            assert v_res["ossie_valid"] is True

            # SOP prompt & resources communicate standby status clearly
            sop = await client.get_prompt("metrickite_analyst_sop")
            sop_text = sop.messages[0].content.text
            assert "standby" in sop_text
            assert "load_workspace" in sop_text

            caps_standby = json.loads(
                (await client.read_resource("metrickite://capabilities"))[0].text
            )
            assert caps_standby["loaded"] is False
            assert caps_standby["engine"] == "metrickite"

            ov_standby = json.loads(
                (await client.read_resource("metrickite://catalog/overview"))[0].text
            )
            assert ov_standby["loaded"] is False

            # Hot-load workspace via load_workspace tool
            lw_res = (
                await client.call_tool(
                    "load_workspace",
                    {
                        "model_path": str(model_yaml_path),
                        "db_path": str(warehouse_db),
                        "sessions_dir": str(tmp_path / "sessions"),
                        "strict_ossie": True,
                    },
                )
            ).data
            assert lw_res["ok"] is True
            assert lw_res["model_name"] == "commerce_ops_warehouse"

            s_ok = (await client.call_tool("search_metrics", {"query": "履约成功率"})).data
            assert s_ok["ok"] is True
            assert any(m["name"] == "fulfillment_rate" for m in s_ok["metrics"])

            q_ok = (
                await client.call_tool(
                    "query_metrics",
                    {
                        "metrics": ["gross_sales"],
                        "start_date": "2026-07-01",
                        "end_date": "2026-08-01",
                    },
                )
            ).data
            assert q_ok["ok"] is True

            ov_loaded = json.loads(
                (await client.read_resource("metrickite://catalog/overview"))[0].text
            )
            assert ov_loaded["loaded"] is True
            assert ov_loaded["model_name"] == "commerce_ops_warehouse"

            caps_loaded = json.loads(
                (await client.read_resource("metrickite://capabilities"))[0].text
            )
            assert caps_loaded["loaded"] is True

    asyncio.run(_run())


def test_mcp_cwd_auto_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "sales_dw.duckdb"
    conn = duckdb.connect(str(db_file))
    try:
        conn.execute("CREATE TABLE fct_sales (sale_id VARCHAR, amount DOUBLE)")
        conn.executemany(
            "INSERT INTO fct_sales VALUES (?, ?)",
            [("S1", 100.0), ("S2", 250.5)],
        )
    finally:
        conn.close()

    model_dir = tmp_path / "metrickite"
    model_dir.mkdir()
    profile = profile_datasource(db_file)
    (model_dir / "model.yaml").write_text(
        scaffold_ossie_yaml(profile, model_name="sales_auto", pure_ossie=False),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    for key in (
        "METRICKITE_MODEL_PATH",
        "METRICKITE_DB_PATH",
        "METRICKITE_SESSIONS_DIR",
        "METRICKITE_SERVER_NAME",
    ):
        monkeypatch.delenv(key, raising=False)

    mcp = create_mcp_server()

    async def _run() -> None:
        async with Client(mcp) as client:
            res = (
                await client.call_tool("query_metrics", {"metrics": ["total_amount"]})
            ).data
            assert res["ok"] is True
            assert res["rows"][0]["total_amount"] == pytest.approx(350.5)
            assert res["session_id"] and res["frame_id"] and res["catalog_version"]

    asyncio.run(_run())
