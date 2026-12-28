"""Real Core, DuckDB, SQLite, FastAPI and SSE. Only the model is simulated."""

import shutil

import duckdb
import pytest
from fastapi.testclient import TestClient

from metrickite_studio.app import create_app

from tests.fixtures.studio_helpers import binding
from tests.fixtures.studio_helpers import ask, scripted_model
from tests.fixtures.studio_helpers import DATES, QUERY


@pytest.mark.parametrize("multiple", [False, True])
def test_saved_answer_roundtrip(tmp_path, monkeypatch, model_yaml_path, warehouse_db, multiple):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "warehouse.duckdb"
    shutil.copy(warehouse_db, source)
    # The shared fixture contains only June and July. Supply a prior-year baseline on this copy.
    with duckdb.connect(str(source)) as db:
        db.execute("""INSERT INTO dws.dws_order_store_1d
            SELECT replace(dt,'2026','2025'), store_id, gross_sales * 0.8, order_cnt, fulfilled_cnt
            FROM dws.dws_order_store_1d""")
    yoy = {**DATES, "baseline_start": "2025-07-01", "baseline_end": "2025-08-01"}
    calls = [("query_metrics", QUERY)]
    answer = {"template": "7 月销售额 **{a}**", "bindings": [binding(display_format="amount")]}
    if multiple:
        calls += [
            ("compare_periods", {"metrics": ["gross_sales"], **yoy}),
            (
                "breakdown_contribution",
                {"metric": "gross_sales", "by_dimension": "dim_store.region", **yoy},
            ),
        ]
        answer["bindings"] += [
            binding("b", frame_id="f_004", column="gross_sales_rel_change", display_format="percent"),
            binding("c", frame_id="f_007", column="delta"),
        ]
        answer["template"] += "，同比 {b}，首个地区贡献 {c}。"
    app = create_app(model=model_yaml_path, db=source, agent_model=scripted_model(calls, answer))
    with TestClient(app) as client:
        assert "MetricKite Studio" in client.get("/").text
        thread, events = ask(client)
        name, result = events[-1]
        assert name == "answer_final" and not result["degraded"], events
        assert not any(e == "validation_retry" for e, _ in events)
        assert len(result["citations"]) == len(calls)
        if multiple:
            assert result["citations"][1]["display_value"] == "25.00%"
    source.unlink()
    with TestClient(create_app()) as offline:
        for citation, (operation, _) in zip(result["citations"], calls, strict=True):
            args = {key: citation[key] for key in ("frame_id", "column", "row")}
            cell = offline.get("/api/lineage/cell", params={"thread_id": thread["id"], **args}).json()
            assert cell["operation"] == operation and cell["cell_evidence_id"] == citation["evidence_id"]
            assert cell["raw_value"] == citation["raw_value"]
            assert cell["metric_definition"] and cell["compiled_sql"]
            assert cell["verified_at_read"] and cell["evidence_complete"]
            assert len(cell["parents"]) == (0 if operation == "query_metrics" else 2)
            for parent in cell["parents"]:
                assert parent["verified_at_read"] and parent["compiled_sql"] and parent["business_scope"]
