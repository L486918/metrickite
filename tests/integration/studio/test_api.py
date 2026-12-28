import json
import shutil

from fastapi.testclient import TestClient
from pydantic_ai.exceptions import ModelConnectionError, ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from metrickite_studio.app import create_app
from metrickite_studio.services.turns import _error_detail, build_history

from tests.fixtures.studio_helpers import binding
from tests.fixtures.studio_helpers import DATES


def scripted_model(calls, answer):
    remaining = iter(calls)

    def respond(messages, info):
        name, args = next(remaining, (info.output_tools[0].name, answer))
        return ModelResponse(parts=[ToolCallPart(name, args)])

    return FunctionModel(respond)


def ask(client, prompt="销售"):
    thread = client.post("/api/threads", json={"title": prompt}).json()
    response = client.post(f"/api/threads/{thread['id']}/turns", json={"prompt": prompt})
    assert response.headers["content-type"].startswith("text/event-stream"), response.text
    return thread, [
        (block.splitlines()[0][7:], json.loads(block.splitlines()[1][6:]))
        for block in response.text.strip().split("\n\n")
    ]


def test_sse_offline_and_tamper(monkeypatch, tmp_path, model_yaml_path, warehouse_db):
    monkeypatch.chdir(tmp_path)
    shutil.copy(model_yaml_path, "model.yaml")
    shutil.copy(warehouse_db, "warehouse.duckdb")
    model = scripted_model(
        [("compare_periods", {"metrics": ["gross_sales"], "dimensions": ["dim_store.region"], **DATES})],
        {
            "template": "本期 {a}，估计 88",
            "bindings": [binding(frame_id="f_003", column="gross_sales_current")],
        },
    )
    with TestClient(create_app(agent_model=model)) as client:
        thread, events = ask(client)
        assert [n for n, _ in events] == [
            "step_start",
            "tool_call",
            "tool_result",
            "validation_retry",
            "answer_final",
        ], events
        assert events[-1][1]["degraded"]
        mid = events[-1][1]["message_id"]
        tid = thread["id"]
        params = {"thread_id": tid, "frame_id": "f_003"}
        cell = {**params, "row": 0, "column": "gross_sales_current"}
        with (tmp_path / "warehouse.duckdb").open("ab") as f:
            f.write(b"edited")
        assert client.get("/api/lineage/cell", params=cell).json()["source_status"] == "changed"
    for path in ("model.yaml", "warehouse.duckdb"):
        (tmp_path / path).unlink()
    with TestClient(create_app()) as client:
        messages = client.get(f"/api/threads/{tid}/messages").json()
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[-1]["citations"] == events[-1][1]["citations"]
        history_msgs = build_history(messages)
        assert len(history_msgs) == 2
        assert "f_003[0, gross_sales_current]" in history_msgs[1].parts[0].content
        assert client.get(f"/api/messages/{mid}/trace?limit=1").json()["next_offset"] == 1
        assert (
            client.get(f"/api/messages/{mid}/trace?offset=0").json()["steps"][0]["frame_id"] == "f_003"
        )
        data = client.get("/api/lineage/cell", params=cell).json()
        assert data["verified_at_read"] and data["source_status"] == "unavailable"
        assert len(data["parents"]) == 2 and all(p["compiled_sql"] for p in data["parents"])
        page = client.get("/api/lineage/frame", params={**params, "page_size": 1}).json()
        assert len(page["rows"]) == 1 and page["next_cursor"]
        assert (
            client.get(
                "/api/lineage/frame", params={**params, "page_size": 1, "cursor": page["next_cursor"]}
            ).json()["offset"]
            == 1
        )
        base = tmp_path / ".metrickite/sessions" / thread["metrickite_session_id"]
        path = base / "f_001.meta.json"
        backup = path.read_text()
        # Changing an identity field (catalog_version / row_count) fails Core metadata_hash verification.
        path.write_text(json.dumps({**json.loads(backup), "catalog_version": "tampered"}))
        assert client.get("/api/lineage/cell", params=cell).status_code == 409
        path.write_text(backup)
        with (base / "f_003.parquet").open("ab") as f:
            f.write(b"corrupt")
        for endpoint, query in [("cell", cell), ("frame", params)]:
            response = client.get(f"/api/lineage/{endpoint}", params=query)
            assert response.status_code == 409 and not response.json()["detail"]["verified_at_read"]


def test_missing_config_is_stream_error(tmp_path, monkeypatch, model_yaml_path, warehouse_db):
    monkeypatch.chdir(tmp_path)
    for key in ("OPENAI_API_KEY", "METRICKITE_STUDIO_MODEL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    with TestClient(create_app(model=model_yaml_path, db=warehouse_db)) as client:
        thread, events = ask(client)
        error = events[-1][1]
        assert events[-1][0] == "error"
        assert "OPENAI_API_KEY" in error["message"]
        assert "reason" not in error
        assert client.get("/api/messages/missing/trace").status_code == 404
        tid = thread["id"]
        assert client.get(f"/api/threads/{tid}/messages").json()[-1]["template"] == error["message"]
        steps = client.get(f"/api/messages/{error['message_id']}/trace").json()["steps"]
        assert steps[0]["summary"] == {"message": error["message"], "code": "ConfigurationError"}
        assert client.delete(f"/api/threads/{tid}").status_code == 204
        assert client.get("/api/threads").json() == []
        assert client.delete(f"/api/threads/{tid}").status_code == 404


def test_model_errors_sanitize_credentials():
    error = ModelConnectionError("deepseek-flash", "Connection error.", phase="connect")
    detail = _error_detail(error)
    assert "OPENAI_BASE_URL" in detail["message"]
    assert "connect" in detail["reason"]
    detail = _error_detail(ModelHTTPError(401, "deepseek-flash", body={"message": "private"}))
    assert "401" in detail["reason"] and "OPENAI_API_KEY" in detail["message"]
    assert "private" not in str(detail)
