"""Tests for unified `metrickite` CLI commands and unified `METRICKITE_*` MCP server config."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from metrickite import cli
from metrickite.mcp_server.server import create_mcp_server


ROOT_DIR = Path(__file__).resolve().parent.parent


def test_cli_info(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["info"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["engine"] == "metrickite"
    assert payload["cn_name"] == "溯鸢"
    assert payload["version"] == "0.3.0"
    assert payload["ossie_spec_version"] == "0.3.0"
    assert "additivity" in payload["supported_extension_keys"]


def test_cli_validate_valid_and_invalid(
    model_yaml_path: Path,
    pure_ossie_yaml_path: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for path in (model_yaml_path, pure_ossie_yaml_path):
        rc = cli.main(["validate", str(path)])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["strict_ossie"] is True
        assert payload["ossie_spec_version"] == "0.3.0"

    bad_yaml = tmp_path / "bad_model.yaml"
    bad_yaml.write_text("version: '0.3.0'\nname: bad\ndatasets: []\n", encoding="utf-8")
    rc_bad = cli.main(["validate", str(bad_yaml)])
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert bad_payload["code"] == "OSSIE_SCHEMA_VALIDATION_FAILED"


def test_cli_mcp_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(
        ["mcp-config", "--directory", str(tmp_path), "--db", ":memory:"]
    )
    assert rc == 0
    cfg = json.loads(capsys.readouterr().out)
    server_cfg: dict[str, Any] = cfg["mcpServers"]["metrickite"]
    assert server_cfg["command"] == "uv"
    assert server_cfg["args"] == ["run", "--directory", str(tmp_path.resolve()), "metrickite-mcp"]
    assert server_cfg["env"]["METRICKITE_MODEL_PATH"].endswith("metrickite/model.yaml")
    assert server_cfg["env"]["METRICKITE_DB_PATH"] == ":memory:"
    assert server_cfg["env"]["METRICKITE_SERVER_NAME"] == "metrickite"


def test_create_mcp_server_ignores_legacy_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    model_yaml_path: Path,
    warehouse_db: Path,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("METRICKITE_MODEL_PATH", str(model_yaml_path))
    monkeypatch.setenv("METRICKITE_DB_PATH", str(warehouse_db))
    monkeypatch.setenv("METRICKITE_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("METRICKITE_SERVER_NAME", "unified-metrickite")

    # Legacy env vars must not override or be read when unified METRICKITE_* are absent
    monkeypatch.setenv("SEMANTIC_SERVER_NAME", "legacy-semantic")
    monkeypatch.setenv("LEGACY_MODEL_PATH", "/nonexistent/legacy.yaml")

    mcp = create_mcp_server()
    assert mcp.name == "unified-metrickite"

    monkeypatch.delenv("METRICKITE_SERVER_NAME")
    monkeypatch.delenv("METRICKITE_MODEL_PATH")
    mcp_default = create_mcp_server(
        db_path=warehouse_db,
        sessions_dir=tmp_path / "sessions",
    )
    assert mcp_default.name == "metrickite"


def test_cli_profile_scaffold_explain_and_query(
    warehouse_db: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. metrickite profile
    rc_prof = cli.main(["profile", str(warehouse_db)])
    assert rc_prof == 0
    prof_payload = json.loads(capsys.readouterr().out)
    assert prof_payload["profiling_stats"]["tables_profiled"] == 4
    assert prof_payload["profiling_stats"]["recommended_relationships"] == 2

    # 2. metrickite scaffold (superset & --pure-ossie) + validate
    draft_superset = tmp_path / "draft_superset.yaml"
    rc_scaf1 = cli.main(["scaffold", str(warehouse_db), "--output", str(draft_superset)])
    assert rc_scaf1 == 0
    scaf1_summary = json.loads(capsys.readouterr().out)
    assert scaf1_summary["ok"] is True
    assert scaf1_summary["strict_ossie"] is True
    assert cli.main(["validate", str(draft_superset)]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["ok"] is True and validated["strict_ossie"] is True
    digest = hashlib.sha256(draft_superset.read_bytes()).digest()

    draft_pure = tmp_path / "draft_pure.yaml"
    rc_scaf2 = cli.main(
        ["scaffold", str(warehouse_db), "--pure-ossie", "--output", str(draft_pure)]
    )
    assert rc_scaf2 == 0
    scaf2_summary = json.loads(capsys.readouterr().out)
    assert scaf2_summary["ok"] is True
    assert scaf2_summary["pure_ossie"] is True
    assert cli.main(["validate", str(draft_pure)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 3. metrickite explain
    assert hashlib.sha256(draft_superset.read_bytes()).digest() == digest
    rc_exp = cli.main(
        [
            "explain",
            "--model",
            str(draft_superset),
            "--metrics",
            "total_gross_sales",
            "--dimensions",
            "dim_store.region",
            "--start",
            "2026-07-01",
            "--end",
            "2026-08-01",
        ]
    )
    assert rc_exp == 0
    exp_payload = json.loads(capsys.readouterr().out)
    assert exp_payload["ok"] is True
    assert exp_payload["catalog_version"] == validated["catalog_version"]
    assert "dws.dws_order_store_1d" in exp_payload["compiled_sql"]

    # 4. metrickite query
    assert hashlib.sha256(draft_superset.read_bytes()).digest() == digest
    rc_qry = cli.main(
        [
            "query",
            "--model",
            str(draft_superset),
            "--db",
            str(warehouse_db),
            "--sessions-dir",
            str(tmp_path / "cli_sessions"),
            "--metrics",
            "total_gross_sales",
            "--dimensions",
            "dim_store.region",
            "--start",
            "2026-07-01",
            "--end",
            "2026-08-01",
        ]
    )
    assert rc_qry == 0
    qry_payload = json.loads(capsys.readouterr().out)
    assert qry_payload["ok"] is True
    assert qry_payload["catalog_version"] == validated["catalog_version"]
    assert hashlib.sha256(draft_superset.read_bytes()).digest() == digest
    assert qry_payload["row_count"] >= 3
    assert any(r["dim_store.region"] == "APAC" for r in qry_payload["rows"])
