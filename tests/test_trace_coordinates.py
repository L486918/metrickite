import asyncio
import sqlite3

from fastmcp import Client

from tests.test_trace_artifacts import file
from tests.test_trace_policy import call, TracePolicy, server
from tests.test_trace_value import amount, ledger, query


def test_artifact_version_positions_and_tampering(tmp_path):
    async def run():
        coordinates = [("excel", dict(sheet="Q1", cell="B2")), ("excel", dict(sheet="Q1", cell="B2")),
                       ("csv", dict(row_id=51, field="sales")), ("chart", dict(chart_id="q", series="A", point=0)),
                       ("html", dict(element_id="total")), ("html", dict(evidence_id="e5"))]
        async with Client(ledger(tmp_path)) as c:
            tid, ref = await query(c)
            for index, (kind, loc) in enumerate(coordinates):
                key = str(index)
                data = amount(ref, key, 51 + index)
                data["bindings"][0].update(location_type=kind, location=loc, artifact_id=key)
                saved = await call(c, "finish_trace", status="completed", trace_id=tid,
                                   artifacts=[file(key, kind)], **data)
                assert saved["ok"]
                resolved = await call(c, "trace_value", artifact_id=key, artifact_version=key, location=loc)
                assert resolved["claim"]["claim_id"] == key and resolved["artifacts"][0]["version"] == key
                assert resolved["evidence"][0]["cells"]["receipts"] == "12345.67"
            wrong = await call(c, "trace_value", artifact_id="0", artifact_version="1", location=coordinates[0][1])
            assert wrong["code"] == "ARTIFACT_VERSION_MISMATCH"
            with sqlite3.connect(tmp_path / "traces/traces.sqlite3") as db:
                db.execute("UPDATE artifacts SET content=NULL WHERE artifact_id='0'")
            missing = await call(c, "trace_value", binding_id="b0")
            assert missing["gaps"] == ["artifact_missing"] and "claim" not in missing
        for policy in (TracePolicy(results="none"), TracePolicy(artifacts="none"), TracePolicy("other", "w")):
            async with Client(server(tmp_path, policy)) as c:
                blocked = await call(c, "trace_value", artifact_id="1", location=coordinates[1][1])
                assert not blocked["ok"] and "12345" not in str(blocked)
    asyncio.run(run())
