import asyncio

from fastmcp import Client

from metrickite.tracing.store import TraceStore
from tests.test_trace_artifacts import file
from tests.test_trace_links import event
from tests.test_trace_policy import call
from tests.test_trace_transforms import step
from tests.test_trace_value import amount, ledger, query
from tests.test_trace_viewer import browser


def test_browser_same_amount_different_sources(tmp_path):
    store = TraceStore(tmp_path / "traces")

    async def setup():
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            answer = "门店 12,345.67，网店 12,345.67"
            store.host_events(tid, [event("actual", "agent.answer", answer=answer, answer_status="delivered")])
            steps = [step("sorted", "sort", [{"frame_ref_id": ref}]),
                     step("format", "format", [{"transform_id": "sorted"}])]
            await call(c, "record_trace_events", events=steps, trace_id=tid)
            for key, row in [("first", 51), ("last", 356)]:
                data = amount(ref, key, row, value="12345.94" if row == 356 else "12345.67")
                data["evidence"][0].update(transform_id="format")
                start = answer.index("12,345") if row == 51 else answer.rindex("12,345")
                data["bindings"][0].update(location_type="text", location={"start": start, "end": start+9})
                if row == 51:
                    data["artifacts"] = [file("chart1", "chart")]
                    data["bindings"].append(dict(data["bindings"][0], binding_id="point", artifact_id="chart1",
                                                 location_type="chart", location=dict(chart_id="trend", series="A", point=0)))
                assert (await call(c, "finish_trace", trace_id=tid, status="completed",
                                   answer_event_id="actual", **data))["ok"]
                await call(c, "verify_claim", trace_id=tid, claim_id=key)
    asyncio.run(setup())
    with browser(store) as page:
        page.get_by_text("数字追溯", exact=True).click()
        links = page.locator("p .amount")
        links.first.click()
        proof = page.locator(".evidence")
        proof.get_by_text("已验证", exact=True).wait_for()
        assert proof.locator("td").all_inner_texts() == ["51", "12345.67"]
        proof.get_by_text("实际执行 SQL").click()
        proof.locator("pre", has_text="SELECT").first.wait_for()
        assert proof.locator("summary", has_text="加工 ·").count() == 2
        links.last.click()
        proof.locator("summary", has_text="0.27").wait_for()
        assert proof.locator("td").all_inner_texts() == ["356", "12345.67"]
        page.locator('[title="point"]').click()
        proof.get_by_text("已验证", exact=True).wait_for()
        for path in tmp_path.rglob("*.parquet"):
            path.unlink()
        links.first.click()
        proof.get_by_text("证据不可用", exact=False).wait_for()
        assert not proof.locator("td").count()
