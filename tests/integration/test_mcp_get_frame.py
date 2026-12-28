"""Read historical results through MCP with no loaded model or live database."""

import asyncio
from decimal import Decimal
import json

import duckdb
from fastmcp import Client
import pandas as pd
import pytest

from metrickite.mcp_server.server import create_mcp_server
from metrickite.runtime import frame_reader
from metrickite.runtime.session import SessionStore
from tests.integration.test_result_delivery import MODEL


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("METRICKITE_MODEL_PATH", raising=False)
    return tmp_path / "sessions"


async def get(client, **kwargs):
    return (await client.call_tool("get_frame", {"session_id": "analysis", "frame_id": "f_001", **kwargs})).data


def save(root, data):
    return SessionStore(root).save_frame(
        "analysis", pd.DataFrame(data), operation="query_metrics", catalog_version="old", limit_truncated=False,
    )


def test_read_full_and_filtered_after_database_removed(offline, tmp_path):
    model = tmp_path / "model.yaml"
    model.write_text(MODEL)
    db = tmp_path / "ledger.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE ledger AS
            SELECT i AS account, DATE '2024-01-01' AS booked_on,
                   (i + 0.123)::DECIMAL(30, 3) AS credit FROM range(1, 357) AS t(i)
        """)

    async def run():
        args = {
            "metrics": ["receipts"], "dimensions": ["ledger.account"],
            "session_id": "analysis", "order_by": [{"field": "ledger.account"}],
        }
        async with Client(create_mcp_server(model, db, offline)) as client:
            query = (await client.call_tool("query_metrics", args)).data
            assert query["row_count"] == 356 and query["returned_row_count"] == 50
            assert query["frame_complete"] and query["preview_truncated"]
            limited = (await client.call_tool("query_metrics", {**args, "limit": 100})).data
            assert limited["limit_truncated"]
            legacy = (await client.call_tool("inspect_session", {
                "session_id": "analysis", "frame_id": "f_001",
            })).data
            assert legacy["rows"] == query["rows"]

        model.unlink()
        db.unlink()
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            assert (await client.call_tool("query_metrics", args)).data["code"] == "NO_MODEL_LOADED"
            preview = await get(client)
            assert preview["row_count"] == 356 and preview["returned_row_count"] == 50
            assert preview["preview_truncated"] and not preview["result_complete"]
            assert preview["frame_complete"] and not preview["limit_truncated"]
            rest = await get(client, delivery_mode="full", cursor=preview["next_cursor"])
            assert rest["rows"][0] == {"ledger.account": 51, "receipts": "51.123"}
            assert rest["next_cursor"] is None and rest["result_complete"] is False
            full = await get(client, delivery_mode="full")
            assert full["rows"] == preview["rows"] + rest["rows"]
            assert full["returned_row_count"] == 356 and full["result_complete"]
            assert full["next_cursor"] is None and not full["preview_truncated"]
            subset = await get(
                client, columns=["receipts"], delivery_mode="full",
                filters=[{"field": "ledger.account", "op": "in", "value": [51, 52, 356]},
                         {"field": "receipts", "op": ">=", "value": "52.123"}],
                order_by=[{"field": "ledger.account", "direction": "desc"}],
            )
            assert subset["rows"] == [{"receipts": "356.123"}, {"receipts": "52.123"}]
            assert subset["row_count"] == 356 and subset["matched_row_count"] == 2
            assert subset["selection_complete"] and not subset["result_complete"]
            partial = await get(client, frame_id=limited["frame_id"], delivery_mode="full")
            assert partial["query_limit"] == partial["returned_row_count"] == 100
            assert partial["limit_truncated"] and not partial["preview_truncated"]
            assert partial["frame_complete"] is partial["result_complete"] is False

    asyncio.run(run())


def test_stable_ties_nulls_projection_and_cursor_scope(offline, tmp_path):
    data = {"id": list(range(20)), "key": [2, 1, None, 1, None] * 4, "group": ["a", "b"] * 10}
    save(offline, data)
    save(tmp_path / "other", data)
    selection = {
        "order_by": [{"field": "key", "nulls": "first"}, {"field": "group", "direction": "desc"}],
        "columns": ["id"], "page_size": 3, "delivery_mode": "page",
    }

    async def run():
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            first = await get(client, **selection)
            cursor = first["next_cursor"]
            page = first
            ids = []
            while True:
                assert page["offset"] == len(ids)
                ids.extend(row["id"] for row in page["rows"])
                if not page["next_cursor"]:
                    break
                page = await get(client, **selection, cursor=page["next_cursor"])
            assert ids == sorted(range(20), key=lambda i: (data["key"][i] or 0, -ord(data["group"][i])))
            for delta in ({"order_by": []}, {"columns": ["key"]}, {"format": "display"},
                          {"filters": [{"field": "key", "op": "=", "value": 1}]}):
                changed = await get(client, cursor=cursor, **{**selection, **delta})
                assert changed["code"] == "INVALID_FRAME_CURSOR"
            nulls = await get(client, filters=[{"field": "key", "op": "=", "value": None}])
            assert nulls["matched_row_count"] == 8
            assert all(row["key"] is None for row in nulls["rows"])

        async with Client(create_mcp_server(sessions_dir=tmp_path / "other")) as client:
            assert (await get(client, cursor=cursor, **selection))["code"] == "INVALID_FRAME_CURSOR"
            assert (await get(client, store_id=first["store_id"]))["code"] == "FRAME_STORE_MISMATCH"
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            assert (await get(client, cursor=cursor, store_id=first["store_id"], **selection))["offset"] == 3
            pd.DataFrame({**data, "id": list(reversed(data["id"]))}).to_parquet(offline / "analysis/f_001.parquet")
            changed = await get(client, cursor=cursor, **selection)
            assert changed["code"] == "FRAME_EVIDENCE_MISMATCH"

    asyncio.run(run())


def test_raw_decimal_and_presentation(offline):
    save(offline, {
        "account": [1, 2, 3, 4],
        "amount": [Decimal("9007199254740992.011"), Decimal("9007199254740992.012"), Decimal("1.200"), None],
    })

    async def run():
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            order_by = [{"field": "amount", "direction": "desc"}]
            display = await get(client, order_by=order_by, format="display")
            assert [r["account"] for r in display["rows"]] == [2, 1, 3, 4]
            assert [r["amount"] for r in display["rows"]] == [
                "9,007,199,254,740,992.01", "9,007,199,254,740,992.01", "1.20", None,
            ]
            raw = await get(client, order_by=order_by)
            assert [r["amount"] for r in raw["rows"]] == [
                "9007199254740992.012", "9007199254740992.011", "1.200", None,
            ]
            selected = await get(client, filters=[{"field": "amount", "op": "=", "value": "9007199254740992.011"}])
            assert selected["rows"] == [raw["rows"][1]]

    asyncio.run(run())


def test_capacity_limited_full_delivery(offline, monkeypatch):
    save(offline, {"i": list(range(1003)), "brand": ["品牌" * 20] * 1003})

    async def run():
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            page = await get(client, delivery_mode="full")
            assert page["returned_row_count"] == 1000 and page["next_cursor"]
            assert not page["result_complete"]
            tail = await get(client, delivery_mode="full", cursor=page["next_cursor"])
            assert [r["i"] for r in tail["rows"]] == [1000, 1001, 1002]
            assert not tail["next_cursor"] and not tail["result_complete"]
            monkeypatch.setattr(frame_reader, "MAX_RESPONSE_BYTES", 1600)
            small = await get(client, delivery_mode="full")
            assert 0 < small["returned_row_count"] < 50
            assert len(json.dumps(small, ensure_ascii=False, separators=(",", ":")).encode()) <= 1600
            following = await get(client, delivery_mode="full", cursor=small["next_cursor"])
            assert following["rows"][0]["i"] == small["returned_row_count"]
            monkeypatch.setattr(frame_reader, "MAX_RESPONSE_BYTES", 100)
            assert (await get(client))["code"] == "FRAME_RESPONSE_TOO_LARGE"

    asyncio.run(run())


def test_legacy_metadata_and_bad_inputs(offline):
    save(offline, {"id": [1, 2]})
    meta = offline / "analysis/f_001.meta.json"
    data = json.loads(meta.read_text())
    for key in ("frame_complete", "limit_truncated", "query_limit"):
        data.pop(key)
    meta.write_text(json.dumps(data))

    async def run():
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            frame = await get(client, delivery_mode="full")
            assert frame["result_complete"] is frame["frame_complete"] is frame["limit_truncated"] is None
            for params, code in [
                ({"columns": ["id", "id"]}, "INVALID_FRAME_COLUMN"),
                ({"columns": ["bad"]}, "INVALID_FRAME_COLUMN"),
                ({"filters": [{"field": "id", "op": "in", "value": 1}]}, "INVALID_FRAME_FILTER"),
                ({"order_by": [{"field": "bad"}]}, "INVALID_FRAME_COLUMN"),
                ({"page_size": 0}, "INVALID_PAGE_SIZE"),
                ({"delivery_mode": "invalid"}, "INVALID_DELIVERY_MODE"),
                ({"cursor": "3.fake"}, "INVALID_FRAME_CURSOR"),
                ({"format": "unknown"}, "INVALID_FRAME_FORMAT"),
                ({"session_id": "../"}, "INVALID_SESSION_ID"),
                ({"frame_id": "../../other"}, "INVALID_FRAME_ID"),
            ]:
                error = await get(client, **params)
                assert not error["ok"] and error["code"] == code, error

    asyncio.run(run())


def test_get_frame_does_not_create_stores_or_follow_links(offline, tmp_path):
    outside = tmp_path / "outside"
    save(outside, {"id": [1]})

    async def run():
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            assert (await get(client))["code"] == "SESSION_NOT_FOUND"
            assert not offline.exists()
            offline.mkdir()
            (offline / "analysis").symlink_to(outside / "analysis", target_is_directory=True)
            assert (await get(client))["code"] == "FRAME_NOT_FOUND"

    asyncio.run(run())


def test_get_frame_local_csv_export(offline):
    import hashlib
    from pathlib import Path

    save(offline, {"account": [1, 2, 3], "amount": [Decimal("10.50"), Decimal("20.00"), Decimal("30.25")]})

    async def run():
        async with Client(create_mcp_server(sessions_dir=offline)) as client:
            exported = await get(
                client,
                delivery_mode="export",
                filters=[{"field": "amount", "op": ">=", "value": "20.00"}],
                order_by=[{"field": "account", "direction": "desc"}],
            )
            assert exported["ok"] is True
            assert exported["returned_row_count"] == 2
            assert exported["matched_row_count"] == 2
            assert exported["row_count"] == 3
            assert exported["selection_complete"] is True
            assert exported["result_complete"] is False
            assert exported["export_file"].startswith("exports/f_001_")
            assert exported["export_file"].endswith(".csv")
            csv_path = Path(exported["export_path"])
            assert csv_path.is_file()
            raw_bytes = csv_path.read_bytes()
            assert exported["sha256"] == hashlib.sha256(raw_bytes).hexdigest()
            assert exported["size_bytes"] == len(raw_bytes)
            assert raw_bytes.decode("utf-8").splitlines() == ["account,amount", "3,30.25", "2,20.00"]
            assert (await get(client, delivery_mode="export", page_size=10))["code"] == "INVALID_EXPORT"

    asyncio.run(run())
