"""Cross-session lineage, verified references and delivered pages over real MCP."""

import asyncio
import json

import duckdb
from fastmcp import Client
import pandas as pd

from metrickite.runtime.session import SessionStore
from metrickite.tracing.policy import TracePolicy
from tests.test_result_delivery import MODEL
from tests.test_trace_calls import QUERY
from tests.test_trace_policy import call, server


async def history(client, tid, **kwargs):
    result = await call(client, "inspect_trace", trace_id=tid, view="lineage", **kwargs)
    assert result["ok"], result
    return result


def test_compare_three_frames_and_multiple_sessions(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        app = server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            ctx = {"trace_id": tid}
            compare = await call(client, "compare_periods", metrics=["gross_sales"], dimensions=["dim_store.city"],
                                 current_start="2026-07-01", current_end="2026-08-01",
                                 baseline_start="2026-06-01", baseline_end="2026-07-01",
                                 session_id="first", trace_context=ctx)
            assert compare["ok"] and compare["recording_status"] == "recorded"
            other = await call(client, "query_metrics", **QUERY, session_id="second", trace_context=ctx)
            assert other["frame_id"] == "f_001"
            info = await history(client, tid)
            assert {r["session_id"] for r in info["frames"]} == {"first", "second"}
            first = await history(client, tid, call_id=compare["call_id"])
            current, baseline, derived = first["frames"]
            assert [r["operation"] for r in first["frames"]] == [
                "compare_periods_current", "compare_periods_baseline", "compare_periods",
            ]
            assert current["frame_ref_id"] != other["frame_ref_id"]
            assert derived["frame_ref_id"] == compare["frame_ref_id"]
            assert derived["parent_frame_ref_ids"] == [current["frame_ref_id"], baseline["frame_ref_id"]]
            assert all(r["generation_call_id"] == compare["call_id"] for r in first["frames"])
            assert [r["relation"] for r in first["lineage"]] == ["generated"] * 3 + ["derived", "delivered"]
            queries = await call(client, "inspect_trace", trace_id=tid, view="queries", call_id=compare["call_id"])
            assert current["sql_refs"] + baseline["sql_refs"] == [r["sql_id"] for r in queries["queries"]]
            read = await call(client, "inspect_session", session_id="first", frame_id=derived["frame_id"], trace_context=ctx)
            assert read["frame_ref_id"] == compare["frame_ref_id"]
            access = await history(client, tid, span_id=read["span_id"])
            assert [item["relation"] for item in access["lineage"]] == ["read", "reused", "delivered"]

    asyncio.run(run())


def test_preview_and_actual_delivery_across_traces(tmp_path):
    model, db = tmp_path / "ledger.yaml", tmp_path / "ledger.duckdb"
    model.write_text(MODEL)
    with duckdb.connect(str(db)) as conn:
        conn.execute("""CREATE TABLE ledger AS SELECT i AS account, DATE '2024-01-01' AS booked_on,
                        (i + 0.123)::DECIMAL(30,3) AS credit FROM range(1,357) AS t(i)""")

    async def run():
        async with Client(server(tmp_path, TracePolicy(), model_path=model, db_path=db)) as client:
            first = (await call(client, "start_trace"))["trace_id"]
            query = await call(client, "query_metrics", metrics=["receipts"], dimensions=["ledger.account"],
                               order_by=[{"field": "ledger.account"}], trace_context={"trace_id": first})
            ref = query["frame_ref_id"]
            before = await history(client, first)
            origin, = before["frames"]
            preview = before["lineage"][-1]["delivery_spec"]
            assert origin["row_count"] == 356 and origin["frame_complete"] is True
            assert preview["returned_row_count"] == 50 and preview["result_complete"] is False
            assert preview["end_offset"] == 50 and preview["preview_truncated"]
        model.unlink()
        db.unlink()
        async with Client(server(tmp_path, TracePolicy())) as client:
            second = (await call(client, "start_trace"))["trace_id"]
            args = dict(frame_ref_id=ref, trace_context={"trace_id": second}, columns=["receipts"],
                        filters=[{"field": "ledger.account", "op": ">=", "value": 351}],
                        order_by=[{"field": "ledger.account", "direction": "desc"}],
                        delivery_mode="page", format="display", amount_columns=["receipts"], page_size=4)
            page = await call(client, "get_frame", **args)
            assert page["rows"][0] == {"receipts": "356.12"} and page["matched_row_count"] == 6
            rest = await call(client, "get_frame", cursor=page["next_cursor"], **args)
            assert rest["frame_ref_id"] == page["frame_ref_id"] == ref
            info = await history(client, second)
            assert info["frames"] == [origin] and origin["generation_trace_id"] == first
            assert [r["relation"] for r in info["lineage"]] == ["read", "reused", "delivered"] * 2
            deliveries = await history(client, second, event_type="result.delivered", page_size=1)
            d1 = deliveries["lineage"][0]["delivery_spec"]
            next_page = await history(client, second, event_type="result.delivered", cursor=deliveries["next_cursor"])
            d2 = next_page["lineage"][0]["delivery_spec"]
            assert (d1["offset"], d1["end_offset"], d2["offset"], d2["end_offset"]) == (0, 4, 4, 6)
            assert d1["next_cursor"] == d2["cursor"] == page["next_cursor"]
            assert d1["batch_id"] != d2["batch_id"] and d1["returned_row_count"] == 4
            for key in ("filters", "order_by", "columns", "format", "amount_columns", "delivery_mode"):
                assert d1[key] == page[key] and d2[key] == rest[key]
            assert await history(client, first) == before

    asyncio.run(run())


def test_reference_survives_store_switch_but_not_content_change(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        async with Client(server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            args = dict(session_id="same", trace_context={"trace_id": tid}, **QUERY)
            first = await call(client, "query_metrics", **args, limit=1)
            await call(client, "load_workspace", model_path=str(model_yaml_path), db_path=str(warehouse_db),
                       sessions_dir=str(tmp_path / "different"))
            second = await call(client, "query_metrics", **args, limit=2)
            assert first["frame_id"] == second["frame_id"] and first["store_id"] != second["store_id"]
            assert first["frame_ref_id"] != second["frame_ref_id"]
            assert (await call(client, "get_frame", frame_ref_id=first["frame_ref_id"]))["row_count"] == 1
            assert (await call(client, "get_frame", frame_ref_id=second["frame_ref_id"]))["row_count"] == 2
            both = await call(client, "get_frame", frame_ref_id=first["frame_ref_id"], session_id="same")
            assert both["code"] == "INVALID_FRAME_REFERENCE"
            old = tmp_path / "sessions/same/f_001.parquet"
            old.write_bytes((tmp_path / "different/same/f_001.parquet").read_bytes())
            changed = await call(client, "get_frame", frame_ref_id=first["frame_ref_id"], trace_context={"trace_id": tid})
            assert changed["code"] == "FRAME_CONTENT_CHANGED" and "rows" not in changed
            assert not (await history(client, tid, call_id=changed["call_id"]))["lineage"]

    asyncio.run(run())


def test_same_store_regeneration_keeps_distinct_origins(tmp_path, model_yaml_path, warehouse_db):
    async def run():
        app = server(tmp_path, TracePolicy(), model_path=model_yaml_path, db_path=warehouse_db)
        async with Client(app) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            args = dict(session_id="replace", trace_context={"trace_id": tid}, **QUERY,
                        order_by=[{"field": "dim_store.city"}])
            first = await call(client, "query_metrics", **args)
            folder = tmp_path / "sessions/replace"
            (folder / "f_001.meta.json").unlink()
            (folder / "f_001.parquet").unlink()
            second = await call(client, "query_metrics", **args)
            assert first["rows"] == second["rows"] and first["frame_id"] == second["frame_id"]
            assert first["frame_ref_id"] != second["frame_ref_id"]
            error = await call(client, "get_frame", frame_ref_id=first["frame_ref_id"])
            assert error["code"] == "FRAME_CONTENT_CHANGED"
            origins = (await history(client, tid))["frames"]
            assert [f["generation_call_id"] for f in origins] == [first["call_id"], second["call_id"]]

    asyncio.run(run())


def test_legacy_unknown_completeness_and_authorization(tmp_path):
    owner = TracePolicy("alice", "sales")
    SessionStore(tmp_path / "sessions", policy=owner).save_frame(
        "same", pd.DataFrame({"city": ["sensitive-city"]}), operation="legacy", catalog_version="old",
    )

    async def run():
        async with Client(server(tmp_path, owner)) as client:
            tid = (await call(client, "start_trace"))["trace_id"]
            read = await call(client, "get_frame", session_id="same", frame_id="f_001", trace_context={"trace_id": tid},
                              filters=[{"field": "city", "op": "=", "value": "sensitive-city"}])
            ref = read["frame_ref_id"]
            info = await history(client, tid)
            frame, = info["frames"]
            assert frame["generation_call_id"] is None and frame["frame_complete"] is None
            assert info["lineage"][-1]["delivery_spec"]["result_complete"] is None
            assert (await call(client, "get_frame", frame_ref_id=ref))["rows"] == read["rows"]
        for policy in (TracePolicy("bob", "sales"), TracePolicy("alice", "ops")):
            async with Client(server(tmp_path, policy)) as client:
                error = await call(client, "get_frame", frame_ref_id=ref)
                assert error["code"] == "FRAME_REF_NOT_FOUND" and "sensitive-city" not in json.dumps(error)
        async with Client(server(tmp_path, TracePolicy("alice", "sales", arguments="none"))) as client:
            for view in ("lineage", "timeline", "calls"):
                info = await call(client, "inspect_trace", trace_id=tid, view=view)
                assert info["ok"] and "sensitive-city" not in json.dumps(info)

    asyncio.run(run())
