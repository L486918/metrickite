import asyncio
from decimal import Decimal

from fastmcp import Client

from tests.test_trace_calculations import saved
from tests.test_trace_links import event
from tests.test_trace_policy import call, server, TracePolicy
from tests.test_trace_value import ledger, query


async def verify(c, tid, ref, key, value, *, kind="rank", target="B", columns=("brand", "amount"),
                 evidence_type="candidates", **options):
    params = dict(key=columns[0], metric=columns[1], direction="desc", ties="competition",
                  null_keys="exclude", null_values="last", n=2, boundary="include_ties")
    params.update(options)
    step = event(key, "agent.transform", transform_id=key, inputs=[{"frame_ref_id": ref}],
                 operation="rank" if kind == "rank" else "select_top_n", parameters=params)
    claim = event("claim-"+key, "agent.claim", claims=[dict(claim_id=key, claim_type=kind, value=value, target=target)],
                  evidence=[dict(evidence_id="e"+key, claim_id=key, evidence_type=evidence_type, scope="global",
                                 frame_ref_id=ref, transform_id=key, columns=list(columns))])
    assert (await call(c, "record_trace_events", trace_id=tid, events=[step, claim]))["ok"]
    return await call(c, "verify_claim", trace_id=tid, claim_id=key)


def test_unrounded_ties_and_top_boundary(tmp_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy())) as c:
            tid = (await call(c, "start_trace"))["trace_id"]
            ref = await saved(c, tmp_path, tid, "rank", {
                "brand": ["A", "B", "C", "D", None, "E"],
                "amount": [Decimal("100.011"), Decimal("100.012"), Decimal("100.011"), Decimal("99"), Decimal("101"), None],
            })
            assert (await verify(c, tid, ref, "raw", 1))["status"] == "verified"
            assert (await verify(c, tid, ref, "wrong", 1, target="A"))["difference"] == "-1"
            assert (await verify(c, tid, ref, "dense", 3, target="D", ties="dense"))["status"] == "verified"
            assert (await verify(c, tid, ref, "blank", 2, null_keys="include"))["status"] == "verified"
            assert (await verify(c, tid, ref, "null", 1, target="E", null_values="first"))["status"] == "verified"
            assert (await verify(c, tid, ref, "asc", 1, target="D", direction="asc"))["status"] == "verified"
            good = await verify(c, tid, ref, "members", ["B", "A", "C"], kind="top_n")
            assert good["status"] == "verified"
            bad = await verify(c, tid, ref, "bad", ["B", "D"], kind="top_n", boundary="exact")
            assert bad["status"] == "mismatch" and bad["difference"]["unexpected"] == ["D"]
    asyncio.run(run())


def test_preview_and_query_limits(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            for limit, status in [(500, "verified"), (100, "insufficient_evidence")]:
                tid, ref = await query(c, limit=limit)
                args = dict(target=51, ties="ordinal", columns=("ledger.account", "receipts"))
                result = await verify(c, tid, ref, str(limit), 51, **args)
                assert result["status"] == status
                cell = await verify(c, tid, ref, "cell"+str(limit), 1, evidence_type="cell", **args)
                assert cell["status"] == "insufficient_evidence"
    asyncio.run(run())
