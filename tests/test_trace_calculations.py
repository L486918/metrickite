import asyncio
from decimal import Decimal

from fastmcp import Client
import pandas as pd

from metrickite.runtime.session import SessionStore
from tests.test_trace_links import event
from tests.test_trace_policy import call, server, TracePolicy


async def saved(c, tmp_path, tid, name, data, truncated=False):
    SessionStore(tmp_path / "sessions").save_frame(
        name, pd.DataFrame(data), operation="query_metrics", catalog_version="v1", limit_truncated=truncated)
    result = await call(c, "get_frame", trace_context={"trace_id": tid}, session_id=name, frame_id="f_001")
    return result["frame_ref_id"]


def test_multi_input_calculation_and_rule_boundaries(tmp_path):
    async def run():
        async with Client(server(tmp_path, TracePolicy())) as c:
            tid = (await call(c, "start_trace"))["trace_id"]
            refs = [await saved(c, tmp_path, tid, "source"+str(i), {"id": [1], "v": [v]})
                    for i, v in enumerate([Decimal("120.55"), Decimal("100.00"), Decimal("0"), None])]

            async def check(key, op, params, value, unit="CNY", inputs=(0, 1), expected="verified", claim_type="derived", **fields):
                step = event(key, "agent.transform", transform_id=key, operation=op, parameters=params,
                             inputs=[{"frame_ref_id": refs[i]} for i in inputs], **fields)
                claim = event("claim"+key, "agent.claim", claims=[
                    {"claim_id": key, "claim_type": claim_type, "value": value, "unit": unit}],
                    evidence=[dict(claim_id=key, evidence_id=key+str(i), columns=["v"], row_selector={"id": 1},
                                   unit="CNY", transform_id=key, frame_ref_id=refs[i]) for i in inputs])
                assert (await call(c, "record_trace_events", trace_id=tid, events=[step, claim]))["ok"]
                result = await call(c, "verify_claim", trace_id=tid, claim_id=key)
                assert result["status"] == expected, result
                return result
            await check("sum", "aggregate", {"function": "sum"}, "220.55")
            wrong = await check("subtract", "arithmetic", {"formula": "-"}, "20.56", expected="mismatch")
            assert wrong["difference"] == "0.01"
            await check("share", "ratio", {"formula": "numerator/denominator"}, "1.2055", "ratio")
            await check("wrong_formula", "ratio", {"formula": "numerator/denominator"}, "1.2055", "ratio",
                        claim_type="yoy", expected="insufficient_evidence")
            dates = dict(current_period="2026-01-01", baseline_period="2025-01-01", grain="month")
            for rule in ("yoy", "growth"):
                await check(rule, "compare", dict(formula=rule, **dates), "0.2055", "ratio")
            await check("no_dates", "compare", {"formula": "growth"}, "0", "ratio", expected="insufficient_evidence")
            await check("convert", "unit_convert", {"target_unit": "万元"}, "0.012055", "万元", inputs=(0,))
            await check("badunit", "unit_convert", {"target_unit": "万元"}, "0.012055", inputs=(0,), expected="mismatch")
            await check("precision", "round", {}, "120.5", inputs=(0,), precision=1, rounding="half_up", expected="mismatch")
            await check("zero", "ratio", {"formula": "numerator/denominator"}, "0", "ratio",
                        inputs=(0, 2), expected="insufficient_evidence")
            await check("null", "aggregate", {"function": "sum"}, "0", inputs=(0, 3), expected="insufficient_evidence")
            await check("custom", "custom", {}, "0", expected="unsupported")
    asyncio.run(run())
