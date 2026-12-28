import asyncio
import shutil

from fastapi.testclient import TestClient

from metrickite_studio.app import create_app


def test_reload_and_history(tmp_path, monkeypatch, model_yaml_path, warehouse_db):
    monkeypatch.chdir(tmp_path)
    for key in ("METRICKITE_MODEL_PATH", "METRICKITE_DB_PATH", "METRICKITE_SESSIONS_DIR"):
        monkeypatch.delenv(key, raising=False)
    with TestClient(create_app()) as client:
        assert client.get("/api/health").json()["ok"]
        assert not client.get("/api/workspace").json()["ready"]
        shutil.copy(model_yaml_path, "model.yaml")
        shutil.copy(warehouse_db, "warehouse.duckdb")
        ws = client.post("/api/workspace/reload").json()
        assert ws["ready"] and ws["db_path"].endswith("warehouse.duckdb")
        assert ws["model_name"] == "commerce_ops_warehouse"
        assert (tmp_path / ".metrickite/studio.db").exists()
        (tmp_path / "model.yaml").write_text("name: [")
        assert client.post("/api/workspace/reload").json()["error"]["code"] == "YAML_PARSE_ERROR"

    async def exercise():
        db = client.app.state.db
        await db.initialize()
        try:
            t = await db.create_thread(ws["id"], "s_test", "测试")
            assert t["metrickite_session_id"] == "s_test"
            mid = await db.begin_turn(t["id"], "问题", "strict")
            await db.finish(mid, "回答", caveats=["限制"])
            await db.add_step(mid, 1, "query_metrics", {}, {"count": 1}, "f_001", 10, "ok")
            assert (await db.messages(t["id"]))[1]["caveats"] == ["限制"]
            assert (await db.trace(mid))[0]["frame_id"] == "f_001"
            await db.delete_thread(t["id"])
            assert not await db.threads() and not await db.trace(mid)
        finally:
            await db.close()

    asyncio.run(exercise())
