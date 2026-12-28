import shutil

import duckdb
import pytest
from fastapi.testclient import TestClient

from metrickite_studio.app import create_app


@pytest.fixture
def binding(monkeypatch, tmp_path, warehouse_db, model_yaml_path):
    monkeypatch.chdir(tmp_path)
    for key in ("METRICKITE_MODEL_PATH", "METRICKITE_DB_PATH", "METRICKITE_SESSIONS_DIR"):
        monkeypatch.delenv(key, raising=False)
    shutil.copy(warehouse_db, "sales.duckdb")
    shutil.copy(model_yaml_path, "sales.yaml")
    return {"name": "销售", "db_path": "sales.duckdb", "model_path": "sales.yaml"}


def test_saved_bindings_and_history(binding, tmp_path):
    with TestClient(create_app()) as client:
        assert not client.get("/api/sources").json()["workspace"]["ready"]
        test = client.post("/api/sources/test", json=binding).json()
        assert test["model_name"] == "commerce_ops_warehouse" and test["metric_count"]
        assert not client.get("/api/sources").json()["sources"]
        saved = client.post("/api/sources", json=binding).json()
        original = saved["active_id"]
        ws = client.app.state.sources.workspace
        result = ws.engine.query_metrics(
            metrics=["gross_sales"],
            start_date="2026-07-01",
            end_date="2026-08-01",
            session_id=ws.store.create_session(),
        )
        assert result["ok"]
        thread = client.post("/api/threads", json={"workspace_id": ws.id}).json()
        shutil.copy("sales.duckdb", "other.duckdb")
        (tmp_path / "new.yml").write_text(
            (tmp_path / "sales.yaml").read_text().replace("commerce_ops_warehouse", "updated_model")
        )
        other = {**binding, "name": "另一份", "db_path": "other.duckdb", "model_path": "new.yml"}
        second = client.post("/api/sources", json=other).json()
        assert len(second["sources"]) == 2 and second["active_id"] != original
        assert client.get("/api/model").json()["model_name"] == "updated_model"
        assert client.post("/api/threads", json={"workspace_id": ws.id}).status_code == 409
        assert (
            client.post(f"/api/threads/{thread['id']}/turns", json={"prompt": "指标"}).status_code
            == 409
        )
        assert client.post("/api/sources", json=binding).status_code == 409
        changed = client.post(f"/api/sources/{original}/activate", json={}).json()
        assert changed["workspace"]["id"] == ws.id

    with TestClient(create_app()) as client:
        assert client.get("/api/sources").json()["active_id"] == original
        assert client.get("/api/model").json()["model_name"] == test["model_name"]
        renamed = client.post(
            "/api/sources",
            json={**binding, "id": original, "name": "新名称", "model_path": "new.yml"},
        ).json()
        assert renamed["workspace"]["model_name"] == "updated_model"
        assert len(renamed["sources"]) == 2
        assert renamed["sources"][0]["name"] == "新名称"
        assert (
            client.post(f"/api/sources/{second['active_id']}/remove", json={}).json()["active_id"]
            == original
        )
        cleared = client.post(f"/api/sources/{original}/remove", json={}).json()
        assert not cleared["workspace"]["ready"] and not cleared["sources"]
        assert client.get("/api/threads").json()[0]["workspace_id"] == thread["workspace_id"]
        assert client.get(f"/api/threads/{thread['id']}/messages").status_code == 200
        assert (tmp_path / "sales.duckdb").exists() and (tmp_path / "new.yml").exists()
    with TestClient(create_app()) as client:
        assert not client.get("/api/workspace").json()["ready"]


def test_invalid_edits_do_not_switch_or_create_files(binding, tmp_path):
    with TestClient(create_app(model="sales.yaml", db="sales.duckdb")) as client:
        before = client.get("/api/sources").json()
        assert before["active_id"]
        (tmp_path / "broken.yml").write_text("name: [")
        (tmp_path / "bad.duckdb").write_text("bad")
        (tmp_path / ".env").write_text("SECRET=hidden")
        (tmp_path / "link.yaml").symlink_to(tmp_path / ".env")
        with duckdb.connect("empty.duckdb") as db:
            db.execute("CREATE TABLE sample(id INTEGER)")
        for edit in [
            {"model_path": "broken.yml"},
            {"model_path": "link.yaml"},
            {"model_path": ".env"},
            {"db_path": "missing.duckdb"},
            {"db_path": "bad.duckdb"},
            {"db_path": "empty.duckdb"},
        ]:
            payload = {**binding, **edit, "id": before["active_id"]}
            response = client.post("/api/sources", json=payload)
            assert response.status_code == 422 and "hidden" not in response.text
            if edit.get("db_path") == "empty.duckdb":
                assert "dim.dim_store" in response.text
            assert client.get("/api/sources").json() == before
        assert not (tmp_path / "missing.duckdb").exists()
        assert (
            client.post(
                "/api/sources", json=binding, headers={"origin": "https://example.org"}
            ).status_code
            == 403
        )
        assert client.post("/api/sources/unknown/remove", json={}).status_code == 404
        assert client.get("/api/sources/files?kind=model").json() == ["broken.yml", "sales.yaml"]
        assert "sales.duckdb" in client.get("/api/sources/files?kind=db").json()
    (tmp_path / "sales.duckdb").unlink()
    with TestClient(create_app()) as client:
        assert not client.get("/api/workspace").json()["ready"]
        assert client.get("/api/sources").json()["active_id"] == before["active_id"]
        assert not (tmp_path / "sales.duckdb").exists()


def test_launch_override_and_reload_saved_pair(binding, tmp_path):
    with TestClient(create_app()) as client:
        saved = client.post("/api/sources", json={**binding, "name": "sales"}).json()
        original = saved["active_id"]
    second = tmp_path / "second.yaml"
    second.write_text(
        (tmp_path / "sales.yaml").read_text().replace("commerce_ops_warehouse", "revised")
    )
    with TestClient(create_app(model=second, db="sales.duckdb")) as client:
        overridden = client.get("/api/sources").json()
        assert overridden["active_id"] != original
        assert overridden["workspace"]["model_name"] == "revised"
        assert {s["name"] for s in overridden["sources"]} == {"sales", "sales (2)"}
        switched = client.post(f"/api/sources/{original}/activate", json={}).json()
        assert switched["workspace"]["model_name"] == "commerce_ops_warehouse"
        shutil.copy(second, "sales.yaml")
        assert client.post("/api/model/reload").json()["model_name"] == "revised"
        assert client.get("/api/sources").json()["sources"][0]["model_name"] == "revised"
    with TestClient(create_app()) as client:
        assert client.get("/api/sources").json()["active_id"] == original
