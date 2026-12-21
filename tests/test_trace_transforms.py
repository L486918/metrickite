import asyncio

from fastmcp import Client

from tests.test_trace_links import event
from tests.test_trace_policy import call
from tests.test_trace_value import ledger, query


def step(key, op, inputs, **params):
    return event(key, "agent.transform", transform_id=key, operation=op, inputs=inputs, output_id="out-"+key,
                 parameters=params, executor="analyst", null_policy="exclude", duplicate_policy="first",
                 error_policy="stop", precision=2, rounding="half_up", replayable=True)


def test_batches_rank_and_upstream_outputs(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            pages = []
            cursor = None
            for _ in range(2):
                page = await call(c, "get_frame", frame_ref_id=ref, trace_context={"trace_id": tid},
                                  cursor=cursor, page_size=178)
                pages.append({"batch_id": page["call_id"]})
                cursor = page["next_cursor"]
            steps = [step("a", "concat", pages)]
            for key, op, parent in zip("bcdef", ["deduplicate", "sort", "rank", "select_top_n", "format"], "abcde"):
                steps.append(step(key, op, [{"output_id": "out-"+parent}], direction="desc", ties="dense", n=3))
            steps.append(event("rank", "agent.claim", claims=[{"claim_id": "r", "claim_type": "rank"}],
                               evidence=[dict(evidence_id="ev", claim_id="r", transform_id="f", scope="global")]))
            assert (await call(c, "record_trace_events", trace_id=tid, events=steps))["ok"]
            result = await call(c, "trace_value", claim_id="r")
            assert not result["gaps"]
            assert [t["transform_id"] for t in result["transformations"]] == list("abcdef")
            assert [b["delivery_spec"]["offset"] for b in result["batches"]] == [0, 178]
            assert result["transformations"][3]["parameters"]["ties"] == "dense"
    asyncio.run(run())


def test_forward_cycle_and_inert_custom(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            steps = [step("x", "custom", [{"transform_id": "y"}], sql="DROP TABLE ledger"),
                     step("y", "join", [{"frame_ref_id": ref}, {"output_id": "out-x"}])]
            assert (await call(c, "record_trace_events", trace_id=tid, events=steps))["code"] == "TRANSFORM_CYCLE"
            assert (await call(c, "record_trace_events", trace_id=tid, events=steps[:1]))["ok"]
            data = await call(c, "inspect_trace", trace_id=tid, view="lineage")
            assert "missing_transform:y" in data["gaps"] and "DROP TABLE" not in str(data)
            assert data["transformations"][0]["replayable"] is False
    asyncio.run(run())
