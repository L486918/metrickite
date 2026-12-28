"""Business audit and independent exports over the real FastMCP transport."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path

import duckdb
from fastmcp import Client
import pytest
import yaml

from metrickite.mcp_server.server import create_mcp_server
from metrickite.governance.reconciliation import data_version
from tests.integration.test_audit import _STORE, build_demo, checks


_TOOLS = {"audit_model", "reconcile_metric"}
_SCOPE = {"scopes": [{**_STORE, "reconciliation": {"precision": {"revenue": "money"}}}]}
_SQL = """
    SELECT s.label, sum(c.amount) FROM countersales c
    JOIN sellers s ON s.uid = c.seller_sk JOIN calendar d ON d.uid = c.sold
    WHERE d.stamp >= '2025-01-01' AND d.stamp < '2026-01-01'
    GROUP BY s.label ORDER BY s.label
"""


@pytest.fixture
def standby(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Client:
    monkeypatch.chdir(tmp_path)
    for key in ("METRICKITE_MODEL_PATH", "METRICKITE_DB_PATH", "METRICKITE_SESSIONS_DIR"):
        monkeypatch.delenv(key, raising=False)
    client = Client(create_mcp_server())
    build_demo(tmp_path)
    with duckdb.connect("shop.duckdb") as conn:
        conn.execute("""
            UPDATE sellers SET label = 'private-desk-a';
            INSERT INTO sellers VALUES (5, 'private-desk-b');
            INSERT INTO countersales VALUES (2, 5, 3, 4, 5.00);
        """)
    return client


async def _load(client, db="shop.duckdb", model="model.yaml", sessions="sessions"):
    result = (await client.call_tool("load_workspace", {
        "model_path": model, "db_path": db, "sessions_dir": sessions, "strict_ossie": True,
    })).data
    assert result["ok"], result
    return result["catalog_version"]


async def _caps(client):
    return json.loads((await client.read_resource("metrickite://capabilities"))[0].text)


async def _call(client, name, **args):
    result = await client.call_tool(name, args)
    wire = json.dumps(result.data) + "".join(block.text for block in result.content)
    for secret in ("private-", '"rows"', "sample_rows", "compiled_sql", str(Path.cwd())):
        assert secret not in wire
    return result.data


async def _export(client, sql=_SQL, db="shop.duckdb", scope=_SCOPE):
    report = await _call(client, "audit_model", scope=scope)
    item, = report["scopes"]
    assert not item["accepted"]
    plan, = checks(item, "query_plan")
    assert plan["status"] == "passed"
    evidence = plan["evidence"]
    version = data_version(db)
    with duckdb.connect(db, read_only=True) as conn:
        rows = [dict(zip(evidence["expected_columns"], (label, str(value)), strict=True))
                for label, value in conn.execute(sql).fetchall()]
    assert version == data_version(db)
    return {
        "source": "independent_sql", "catalog_version": report["catalog_version"], "data_version": version,
        "cases": [{
            "scope": item["name"], "query": evidence["query"], "time_role": evidence["time_role"],
            "sql": sql, "row_count": len(rows), "rows": rows,
        }],
    }


def test_standby_draft_and_missing_evidence(standby):
    draft = yaml.safe_load(Path("model.yaml").read_text())
    del draft["relationships"]
    draft["datasets"][0]["metrics"][0].pop("description")
    Path("draft.yaml").write_text(yaml.safe_dump(draft))

    async def run():
        async with standby as client:
            caps = await _caps(client)
            assert not caps["loaded"] and set(caps["audit_tools"]) == _TOOLS
            tools = {tool.name: tool for tool in await client.list_tools()}
            prompt = (await client.get_prompt("metrickite_analyst_sop")).messages[0].content.text
            for name in _TOOLS:
                assert name in prompt
                tool = tools[name]
                schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
                assert set(schema["properties"]) == {"scope", "baseline"}
                for prop in schema["properties"].values():
                    assert any(t.get("type") == "object" for t in prop.get("anyOf", [prop]))
                error = await _call(client, name, scope=_SCOPE)
                assert not error["ok"] and error["code"] == "NO_MODEL_LOADED"
                assert "load_workspace" in error["repair_hint"]

            version = await _load(client, model="draft.yaml")
            report = await _call(client, "audit_model", scope=_SCOPE)
            assert report["catalog_version"] == version and not report["accepted"]
            item, = report["scopes"]
            assert item["status"] == "failed" and not item["accepted"]
            assert checks(item, "definition")[0]["status"] == "needs_review"
            assert {c["evidence"]["field"] for c in item["checks"]
                    if c["evidence"].get("code") == "DIMENSION_UNREACHABLE"} == {"makers.label", "days.stamp"}
            assert "seller_sk" in {f["column"] for f in report["aggregation"]["evidence"]["findings"]}
            assert all(c["next_step"] for c in item["checks"])
            assert checks(item, "query_plan")[0]["evidence"]["error"]["code"]

            loaded = await _load(client)
            caps = await _caps(client)
            assert loaded != version and caps["loaded"] and loaded == caps["catalog_version"]
            assert set(caps["audit_tools"]) == _TOOLS
            empty = await _call(client, "audit_model")
            assert not empty["accepted"] and empty["status"] == "not_checked"
            report = await _call(client, "reconcile_metric", scope=_SCOPE)
            assert not report["passed"] and report["status"] == "not_checked"
            assert report["scopes"][0]["code"] == "RECONCILIATION_NOT_RUN"
            baseline = await _export(client)
            await _load(client, db=":memory:")
            missing = await _call(client, "audit_model", scope=_SCOPE, baseline=baseline)
            assert not missing["accepted"] and missing["status"] == "not_checked"
            assert missing["inventory"]["evidence"]["code"] == "NO_DATASOURCE"
            result = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline)
            assert not result["passed"] and result["scopes"][0]["code"] == "NO_DATASOURCE"
            assert result["cases"] == [] and not list(Path("sessions").iterdir())

    asyncio.run(run())


def test_full_reconciliation_mismatch_and_session_lineage(standby):
    async def run():
        async with standby as client:
            version = await _load(client)
            baseline = await _export(client)
            wrong = deepcopy(baseline)
            a, b = wrong["cases"][0]["rows"]
            a["revenue"], b["revenue"] = b["revenue"], a["revenue"]
            mismatch = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=wrong)
            assert mismatch["ok"] and not mismatch["passed"] and mismatch["status"] == "failed"
            case, = mismatch["cases"]
            assert case["code"] == "GROUP_MISMATCH" and case["next_step"]
            assert case["difference_counts"] == {"value": 2, "rank": 2}
            assert len({d["group"] for d in case["differences"]}) == 2
            assert {d["delta"] for d in case["differences"] if d["kind"] == "value"} == {"3.00", "-3.00"}
            failed = await _call(client, "audit_model", scope=_SCOPE, baseline=wrong)
            assert not failed["accepted"]
            comparison, = checks(failed["scopes"][0], "reconciliation")
            assert comparison["status"] == "failed"
            assert comparison["evidence"]["cases"][0]["differences"] == case["differences"]

            matched = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline)
            assert matched["passed"] and "accepted" not in matched
            assert matched["scopes"][0]["baseline_version"].startswith("sha256:")
            report = await _call(client, "audit_model", scope=_SCOPE, baseline=baseline)
            assert report["accepted"] and report["scopes"][0]["accepted"]
            check, = checks(report["scopes"][0], "reconciliation")
            case, = check["evidence"]["cases"]
            assert case["session_id"] != matched["cases"][0]["session_id"]
            assert case["code"] == "MATCHED" and case["frame_complete"] and not case["limit_truncated"]
            assert case["execution_source"] == "semantic" and case["differences"] == []
            assert case["catalog_version"] == report["catalog_version"] == version
            assert case["data_version"] == report["data_version"] == baseline["data_version"]
            frame = (await client.call_tool("inspect_session", {
                "session_id": case["session_id"], "frame_id": case["frame_id"],
            })).data
            assert frame["ok"] and frame["compiled_sql"] and frame["catalog_version"] == version
            assert frame["query"] == case["executed_query"] and frame["row_count"] == case["row_count"]

    asyncio.run(run())


def test_workspace_snapshot_and_version_mismatches(standby):
    async def run():
        async with standby as client:
            version = await _load(client)
            baseline = await _export(client)
            # Replacing a file cannot change the already loaded catalog.
            model = Path("model.yaml")
            candidate = yaml.safe_load(model.read_text())
            candidate["datasets"][0]["metrics"][0]["description"] = "待确认"
            model.write_text(yaml.safe_dump(candidate))
            pinned = await _call(client, "audit_model", scope=_SCOPE)
            assert pinned["catalog_version"] == version
            assert checks(pinned["scopes"][0], "definition")[0]["status"] == "passed"

            updated = await _load(client, sessions="new_sessions")
            assert updated != version
            result = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline)
            assert not result["passed"] and result["cases"] == []
            assert result["scopes"][0]["code"] == "CATALOG_VERSION_MISMATCH"
            assert result["scopes"][0]["baseline_catalog_version"] == version

            fresh = await _export(client)
            with duckdb.connect("shop.duckdb") as conn:
                conn.execute("INSERT INTO sellers VALUES (10, 'private-change')")
            changed = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=fresh)
            assert changed["scopes"][0]["code"] == "DATA_VERSION_MISMATCH"
            assert changed["data_version"] == data_version("shop.duckdb") != fresh["data_version"]
            assert not list(Path("new_sessions").iterdir())

            fresh = await _export(client)
            report = await _call(client, "audit_model", scope=_SCOPE, baseline=fresh)
            assert report["status"] == "needs_review" and not report["accepted"]
            check, = checks(report["scopes"][0], "reconciliation")
            assert check["status"] == "passed"
            case, = check["evidence"]["cases"]
            assert case["catalog_version"] == updated
            assert (Path("new_sessions") / case["session_id"]).is_dir()
            assert not list(Path("sessions").iterdir())
            assert (await client.call_tool("search_metrics", {"query": "revenue"})).data["ok"]

    asyncio.run(run())


def test_invalid_arguments_and_untrusted_references(standby):
    async def run():
        async with standby as client:
            version = await _load(client)
            baseline = await _export(client)
            Path("export.json").write_text(json.dumps(baseline))
            for name in _TOOLS:
                for field, value, code in (
                    ("scope", {"scopes": [{"name": "x", "sql": "private-input"}]}, "INVALID_AUDIT_SCOPE"),
                    ("scope", {"scopes": [{"name": "x"}, {"name": "x"}]}, "INVALID_AUDIT_SCOPE"),
                    ("baseline", {"source": "private-export", "passed": True}, "INVALID_BASELINE"),
                ):
                    args = {"scope": _SCOPE, "baseline": baseline, field: value}
                    error = await _call(client, name, **args)
                    assert not error["ok"] and error["code"] == code and error["repair_hint"]
                    assert error["catalog_version"] == version and error["status"] == "failed"
                for field in ("scope", "baseline"):
                    args = {"scope": _SCOPE, "baseline": baseline, field: "export.json"}
                    invalid = await client.call_tool(name, args, raise_on_error=False)
                    assert invalid.is_error or not invalid.data["ok"]

            attack = "COPY countersales TO 'private-side-effect.csv'"
            for untrusted in ("export.json", {"passed": True, "reference": "export.json", "sql": attack}):
                scope = {"scopes": [{**_STORE, "reconciliation": untrusted}]}
                report = await _call(client, "audit_model", scope=scope)
                assert not report["accepted"]
                assert checks(report["scopes"][0], "reconciliation")[0]["status"] == "not_checked"
                result = await _call(client, "reconcile_metric", scope=scope, baseline=baseline)
                assert result["scopes"][0]["code"] == "INVALID_RECONCILIATION_RULES"
                assert result["cases"] == []
            for change, code in (
                ({"sql": f"{_SQL}; {attack}"}, "INVALID_BASELINE_SQL"),
                ({"rows": []}, "BASELINE_ROW_COUNT_MISMATCH"),
                ({"query": {"sql": attack}}, "MISSING_BASELINE_CASE"),
            ):
                export = {**baseline, "cases": [{**baseline["cases"][0], **change}]}
                result = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=export)
                case, = result["cases"]
                assert not result["passed"] and case["code"] == code and case["next_step"]
                assert "frame_id" not in case
            assert not Path("private-side-effect.csv").exists() and not list(Path("sessions").iterdir())

    asyncio.run(run())


def test_bounded_differences_and_incomplete_semantic_frame(standby):
    async def run():
        async with standby as client:
            await _load(client)
            limits = (await _caps(client))["audit_limits"]
            too_many = {"scopes": [{**_STORE, "dimension_combinations": [[]] * (limits["plans"] + 1)}]}
            oversized = await _call(client, "audit_model", scope=too_many)
            assert not oversized["ok"] and oversized["code"] == "AUDIT_REQUEST_TOO_LARGE"
            terms = {"revenue": ["revenue"] * 700}
            large = await _call(client, "audit_model", scope={"scopes": [{**_STORE, "search_terms": terms}]})
            assert not large["ok"] and large["code"] == "AUDIT_REPORT_TOO_LARGE" and large["repair_hint"]
            with duckdb.connect("shop.duckdb") as conn:
                conn.execute("""
                    INSERT INTO sellers SELECT i, 'private-' || i FROM range(10, 80) t(i);
                    INSERT INTO countersales SELECT i, i, 3, 4, i FROM range(10, 80) t(i);
                """)
            baseline = await _export(client)
            complete = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline)
            assert complete["passed"] and complete["cases"][0]["row_count"] > 50
            rows = baseline["cases"][0]["rows"]
            for row in rows:
                row["revenue"] = None
            mismatch = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline)
            case, = mismatch["cases"]
            assert not mismatch["passed"] and case["frame_complete"]
            assert case["difference_counts"]["value"] == len(rows)
            assert case["difference_count"] > len(case["differences"]) == limits["differences_per_case"]
            assert case["differences_truncated"] and len(json.dumps(mismatch).encode()) < limits["report_bytes"]

            with duckdb.connect("shop.duckdb") as conn:
                conn.execute("""
                    INSERT INTO sellers SELECT i, 'private-' || i FROM range(80, 10010) t(i);
                    INSERT INTO countersales SELECT i, i, 3, 4, i FROM range(80, 10010) t(i);
                """)
            export = await _export(client)
            failed = await _call(client, "audit_model", scope=_SCOPE, baseline=export)
            assert failed["status"] == "failed" and not failed["accepted"]
            check, = checks(failed["scopes"][0], "reconciliation")
            case, = check["evidence"]["cases"]
            assert case["code"] == "INCOMPLETE_SEMANTIC_FRAME"
            assert case["limit_truncated"] and not case["frame_complete"] and "differences" not in case
            assert case["session_id"] and case["frame_id"] and case["next_step"]

    asyncio.run(run())


def test_file_workspace_preserves_analysis_and_snapshot_identity(standby):
    source = Path("private-input").resolve()
    source.mkdir()
    csv = source / "entries.csv"
    csv.write_text("desk,amount\nprivate-a,1.25\nprivate-b,5.25\n")
    model = yaml.safe_load(Path("model.yaml").read_text())
    model.pop("relationships")
    model.pop("metrics")
    entries = model["datasets"][0]
    entries.update(name="entries", source=str(csv), fields=entries["fields"][-1:], metrics=entries["metrics"][:1])
    model["datasets"] = [entries]
    Path("file.yaml").write_text(yaml.safe_dump(model))
    scope = {"scopes": [{"name": "fees", "metrics": ["revenue"], "reconciliation": {
        "precision": {"revenue": "money"},
    }}]}

    async def run():
        async with standby as client:
            version = await _load(client, db=str(source), model="file.yaml")
            static = await _call(client, "audit_model", scope=scope)
            assert static["inventory"]["evidence"]["source_type"] == "files"
            plan, = checks(static["scopes"][0], "query_plan")
            sql = f"SELECT SUM(amount) FROM '{csv.as_posix()}'"
            with duckdb.connect(":memory:") as conn:
                rows = [{"revenue": str(value)} for value, in conn.execute(sql).fetchall()]
            baseline = {
                "source": "independent_sql", "catalog_version": version, "data_version": data_version(source),
                "cases": [{
                    "scope": "fees", "time_role": None, "query": plan["evidence"]["query"],
                    "sql": sql, "row_count": len(rows), "rows": rows,
                }],
            }
            comparison = await _call(client, "reconcile_metric", scope=scope, baseline=baseline)
            assert comparison["passed"] and comparison["data_version"] == baseline["data_version"]
            original = (await client.call_tool("query_metrics", {"metrics": ["revenue"]})).data
            assert original["ok"] and original["catalog_version"] == version

    asyncio.run(run())


def test_compatibility_and_failed_reload_do_not_bypass_strict_audit(standby):
    legacy = yaml.safe_load(Path("model.yaml").read_text())
    legacy["datasets"][0]["fields"][0]["expression"] = "ticket"
    Path("legacy.yaml").write_text(yaml.safe_dump(legacy))

    async def run():
        async with standby as client:
            args = {"model_path": "legacy.yaml", "db_path": "shop.duckdb"}
            loaded = (await client.call_tool("load_workspace", args)).data
            assert loaded["ok"]
            assert (await client.call_tool("describe_metric", {"metric_name": "revenue"})).data["ok"]
            error = await _call(client, "audit_model", scope=_SCOPE)
            assert not error["ok"] and not error["accepted"] and error["repair_hint"]
            assert error["code"] == "OSSIE_SCHEMA_VALIDATION_FAILED"

            version = await _load(client)
            failed = (await client.call_tool("load_workspace", {**args, "strict_ossie": True})).data
            assert not failed["ok"] and failed["code"] == error["code"]
            assert (await _call(client, "audit_model", scope=_SCOPE))["catalog_version"] == version

    asyncio.run(run())


def test_execution_diagnostic_does_not_echo_the_offending_row(standby):
    with duckdb.connect("shop.duckdb") as conn:
        conn.execute("ALTER TABLE countersales ALTER amount TYPE VARCHAR")
        conn.execute("UPDATE countersales SET amount = 'private-invalid-money' WHERE ticket = 1")
    model = yaml.safe_load(Path("model.yaml").read_text())
    model["datasets"][0]["fields"][-1]["expression"]["sql"] = "CAST(amount AS DECIMAL)"
    Path("model.yaml").write_text(yaml.safe_dump(model))

    async def run():
        async with standby as client:
            await _load(client)
            baseline = await _export(client, sql=_SQL.replace("c.amount", "coalesce(try_cast(c.amount AS DECIMAL), 0)"))
            result = await _call(client, "reconcile_metric", scope=_SCOPE, baseline=baseline)
            assert not result["passed"]
            case, = result["cases"]
            assert case["code"] == "SQL_EXECUTION_FAILED" and case["next_step"]
            assert "message" not in case["error"] and "details" not in case["error"]

    asyncio.run(run())
