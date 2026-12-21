import asyncio

import duckdb
from fastmcp import Client

from tests.test_result_delivery import MODEL
from tests.test_trace_links import event
from tests.test_trace_policy import call, server, TracePolicy


def ledger(root):
    model, db = root / "model.yaml", root / "warehouse.duckdb"
    model.write_text(MODEL)
    with duckdb.connect(str(db)) as con:
        con.execute("""CREATE TABLE ledger AS SELECT i AS account, DATE '2024-01-01' AS booked_on,
                       12345.67::DECIMAL(20,2) AS credit FROM range(1,357) AS t(i)""")
    return server(root, TracePolicy(), model_path=model, db_path=db)


def amount(ref, key="a", account=51, value="12345.67"):
    return dict(claims=[dict(claim_id=key, claim_type="amount", value=value, unit="CNY")],
                evidence=[dict(claim_id=key, evidence_id="e"+key, frame_ref_id=ref,
                               columns=["receipts"], row_selector={"ledger.account": account})],
                bindings=[dict(binding_id="b"+key, claim_id=key, location_type="markdown",
                               location={"table_id": "sales", "row": account, "column": 2},
                               display_value="12,345.67", raw_value="12345.67",
                               format_spec={"decimals": 2, "grouping": True})])


async def query(c, **kwargs):
    tid = (await call(c, "start_trace", question="到账金额？"))["trace_id"]
    result = await call(c, "query_metrics", metrics=["receipts"], dimensions=["ledger.account"],
                        order_by=[{"field": "ledger.account"}], trace_context={"trace_id": tid}, **kwargs)
    return tid, result["frame_ref_id"]


def test_exact_offline_cell_and_ambiguous_display(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            args = amount(ref)
            done = await call(c, "finish_trace", trace_id=tid, status="completed", answer_event_id="v1",
                              answer="12,345.67", **args)
            assert done["unverified_claim_count"] == 1
            second = amount(ref, "b", 356)
            second["bindings"][0]["answer_event_id"] = "v2"
            events = [event("yes", "user.clarification", answer="到账"),
                      event("decision", "agent.decision", basis="user_confirmation",
                            confirmation_event_id="yes", choice="到账", rationale="已确认"),
                      event("v2", "agent.answer", answer="修订 12,345.67"), event("second", "agent.claim", **second)]
            assert (await call(c, "record_trace_events", trace_id=tid, events=events))["ok"]
        (tmp_path / "warehouse.duckdb").unlink()
        (tmp_path / "model.yaml").unlink()
        async with Client(server(tmp_path, TracePolicy())) as c:
            trace = await call(c, "trace_value", binding_id="ba")
            assert not trace["gaps"] and trace["verification_status"] == "unverified"
            src = trace["evidence"][0]
            assert src["cells"] == {"receipts": "12345.67"} and src["matched_rows"] == 1
            assert src["queries"][0]["executed_sql"] and src["queries"][0]["catalog_version"]
            assert trace["question"] and len(trace["context"]) == 2
            candidates = await call(c, "trace_value", trace_id=tid, value="12,345.67")
            assert candidates["ambiguous"] and len(candidates["candidates"]) == 2
            assert trace == await call(c, "trace_value", claim_id="a")
            assert trace == await call(c, "trace_value", trace_id=tid, location=args["bindings"][0]["location"])
            assert (await call(c, "trace_value", trace_id=tid, value=12345.67,
                               answer_event_id="v2"))["claim"]["claim_id"] == "b"
            assert len((await call(c, "inspect_trace", trace_id=tid, view="claims"))["claims"]) == 2
    asyncio.run(run())


def test_unverified_missing_ambiguous_and_forged(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            batch = amount(ref)
            batch.pop("bindings")
            batch["claims"].append({"claim_id": "rank", "claim_type": "rank"})
            batch["evidence"][0]["row_selector"] = {}
            assert (await call(c, "record_trace_events", trace_id=tid, events=[event("one", "agent.claim", **batch)]))["ok"]
            assert "missing_selector" in (await call(c, "trace_value", claim_id="a"))["gaps"]
            assert (await call(c, "trace_value", claim_id="rank"))["gaps"] == ["claim_evidence"]
            forged = event("two", "agent.claim", claim_id="forged", verification_status="verified")
            assert not (await call(c, "record_trace_events", trace_id=tid, events=[forged]))["ok"]
    asyncio.run(run())
