import asyncio

from fastmcp import Client

from metrickite.tracing import verification
from tests.test_trace_policy import call
from tests.test_trace_value import ledger, query, amount


def test_decimal_checks_audit_and_evidence_loss(tmp_path, monkeypatch):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            for key, value in (("a", "12345.67"), ("b", "12345.94"), ("c", "12345.67")):
                data = amount(ref, key, value=value)
                if key == "c":
                    data["bindings"][0]["display_value"] = "12,345.66"
                assert (await call(c, "finish_trace", trace_id=tid, status="completed",
                                   answer=data["bindings"][0]["display_value"], **data))["ok"]
            verified = await call(c, "verify_claim", trace_id=tid, claim_id="a")
            assert verified["status"] == "verified" and verified["computed_value"] == "12345.67"
            assert verified["checks"][-1]["expected"] == "12,345.67"
            wrong = await call(c, "verify_claim", trace_id=tid, claim_id="b")
            assert wrong["status"] == "mismatch" and wrong["difference"] == "0.27"
            assert (await call(c, "verify_claim", trace_id=tid, claim_id="c",
                               verification_scope="display"))["status"] == "mismatch"
            assert (await call(c, "list_traces", verification_status="verified"))["traces"]
            with monkeypatch.context() as patch:
                patch.setattr(verification, "calculate", lambda *args: 1 / 0)
                failed = await call(c, "verify_claim", trace_id=tid, claim_id="a")
                assert failed["status"] == "error" and failed["reason"] == "ZeroDivisionError"
            for file in tmp_path.rglob("*.parquet"):
                file.unlink()
            missing = await call(c, "verify_claim", trace_id=tid, claim_id="a")
            assert missing["status"] == "insufficient_evidence" and missing["evidence"] == ["ea"]
            trace = await call(c, "trace_value", claim_id="a")
            assert [r["run_id"] for r in trace["claim"]["verification_runs"]] == [
                verified["run_id"], failed["run_id"], missing["run_id"]]
    asyncio.run(run())


def test_unsupported_format(tmp_path):
    async def run():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            data = amount(ref)
            data["bindings"][0]["format_spec"] = {"rounding": "unknown"}
            await call(c, "finish_trace", trace_id=tid, status="completed", answer="12,345.67", **data)
            result = await call(c, "verify_claim", trace_id=tid, claim_id="a")
            assert result["status"] == "unsupported"
    asyncio.run(run())
