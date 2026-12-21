"""Optional browser checks. Use playwright with Chrome or its bundled Chromium."""

import asyncio
from contextlib import contextmanager
import threading

from fastmcp import Client
import pytest

from metrickite.tracing.store import TraceStore
from metrickite.tracing.viewer import serve
from tests.test_trace_policy import call
from tests.test_trace_value import ledger


@contextmanager
def browser(store):
    playwright = pytest.importorskip("playwright.sync_api")
    httpd, url = serve(store)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with playwright.sync_playwright() as api:
            try:
                chrome = api.chromium.launch(channel="chrome", headless=True)
            except playwright.Error:
                chrome = api.chromium.launch(headless=True)
            page = chrome.new_page(viewport={"width": 1280, "height": 850})
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(url)
            yield page
            assert not errors
            chrome.close()
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()


def test_browser_retry_sql_and_preview_offline(tmp_path):
    store = TraceStore(tmp_path / "traces")
    for i in range(16):
        store.start(question=f"其他问题 {i}")

    async def setup():
        async with Client(ledger(tmp_path)) as c:
            tid = (await call(c, "start_trace", question="每个账户到账金额"))["trace_id"]
            for metric in ("unknown", "receipts"):
                await call(c, "query_metrics", metrics=[metric], dimensions=["ledger.account"],
                           trace_context={"trace_id": tid})
            await call(c, "finish_trace", status="completed", trace_id=tid)
    asyncio.run(setup())
    (tmp_path / "warehouse.duckdb").unlink()
    with browser(store) as page:
        page.locator("#more").click()
        page.get_by_text("其他问题 0", exact=False).wait_for()
        page.locator("input[name=keyword]").fill("到账")
        page.locator("select").select_option("completed")
        page.locator("form button").click()
        page.locator("#more").wait_for(state="hidden")
        page.locator("#detail summary").first.wait_for()
        assert page.locator("#history button").count() == 1
        page.get_by_text("工具调用", exact=True).click()
        page.locator("summary", has_text="validation").click()
        page.get_by_text("UNKNOWN_METRIC", exact=False).first.wait_for()
        page.locator("summary", has_text="已完成").click()
        page.get_by_text("查看关联 SQL").last.click()
        page.locator("pre", has_text="executed_sql").first.wait_for()
        page.get_by_text("查询与 SQL").click()
        page.locator("summary", has_text="已执行").first.click()
        page.get_by_text("历史指标口径").first.click()
        page.get_by_text("历史结果").click()
        page.locator("summary", has_text="实际交付 50 行 · 预览截断").wait_for()
        page.get_by_text("查看原始结果").click()
        page.get_by_text("已保存 356 行 · 本页 50 行").wait_for()
        assert page.locator("tbody tr").count() == 50
        assert not page.locator("#error").inner_text()
