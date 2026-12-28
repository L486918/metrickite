"""Host collaboration from an isolated source. Only the CLI supplies semantic numbers."""

from __future__ import annotations

import asyncio
from contextlib import redirect_stdout
from decimal import Decimal
import hashlib
from io import StringIO
import json
from pathlib import Path

import duckdb
from fastmcp import Client
import pytest
import yaml

from metrickite import cli
from metrickite.governance import confirmation
from metrickite.mcp_server.server import create_mcp_server


ROOTS = {"fact_workshop": "w", "fact_field": "f", "fact_partner": "p"}


def run(*args, command=cli.main, error=False):
    with redirect_stdout(StringIO()) as output:
        rc = command([str(a) for a in args])
    payload = json.loads(output.getvalue(), parse_float=Decimal)
    assert rc == (1 if error else 0), payload
    assert payload.get("ok") is (not error), payload
    return payload


def build_source(db: Path):
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE dim_hub(hub_id INTEGER PRIMARY KEY, area VARCHAR);
            INSERT INTO dim_hub VALUES (101, '北区'), (102, '南区'), (103, '西区');
            CREATE TABLE dim_day(day_id INTEGER PRIMARY KEY, stamp DATE);
            INSERT INTO dim_day VALUES (11, '2031-11-30'), (12, '2031-12-01'), (13, '2032-01-01');
        """)
        for root, prefix in ROOTS.items():
            locator = "w_point" if prefix == "w" else f"{prefix}_hub_id"
            conn.execute(f"""
                CREATE TABLE {root}(
                    {prefix}_ticket_id INTEGER PRIMARY KEY, {locator} INTEGER,
                    {prefix}_opened_day_id INTEGER, {prefix}_closed_day_id INTEGER,
                    {prefix}_quantity INTEGER, {prefix}_amount DECIMAL(10,2)
                );
                INSERT INTO {root} VALUES
                    (1, 101, 11, 12, 2, 19.25), (2, 101, 12, 12, 3, 8.50),
                    (3, 102, 12, 13, 4, 6.00), (4, 103, 12, 12, 7, 20.15);
            """)
        conn.execute("""
            DELETE FROM fact_partner WHERE p_ticket_id = 4;
            DELETE FROM fact_field WHERE f_ticket_id = 2;
        """)


@pytest.fixture(scope="module")
def work(tmp_path_factory):
    folder = tmp_path_factory.mktemp("repairs")
    db = folder / "jobs.duckdb"
    build_source(db)
    run("profile", db, "--output", folder / "profile.json")
    run("scaffold", db, "--output", folder / "draft.yaml")
    return folder


def decisions(folder):
    draft = folder / "draft.yaml"
    model = yaml.safe_load(draft.read_bytes())
    profile = json.loads((folder / "profile.json").read_bytes())
    rel = {
        "name": "workshop_location", "from": "fact_workshop", "to": "dim_hub",
        "from_columns": ["w_point"], "to_columns": ["hub_id"], "cardinality": "ManyToOne",
        "description": "负责人确认工位编码指向维修站，按维修站统计区域。",
    }
    assert not any(r["from_columns"] == rel["from_columns"] for r in model["relationships"])
    evidence = run(
        "verify-relationship", folder / "jobs.duckdb", "--from-table", rel["from"],
        "--from-columns", rel["from_columns"][0], "--to-table", rel["to"],
        "--to-columns", rel["to_columns"][0],
    )
    assert evidence["verification_status"] == "passed" and evidence["adoption"] == "proposed"
    assert evidence["target_unique"] and not evidence["orphan_rows"]
    assert evidence["rows_before_join"] == evidence["rows_after_join"]
    paths = {
        f"{r['from']}->dim_day": [r["name"]]
        for r in model["relationships"] if r["from_columns"][0].endswith("_closed_day_id")
    }
    parts = []
    for root, p in ROOTS.items():
        original = next(m for m in model["metrics"] if m["expression"]["sql"] == f"SUM({p}_amount)")
        parts.append({
            **original, "expression": {"sql": f"SUM({p}_quantity * {p}_amount)"},
            "description": f"{root} 维修工单的工时乘以小时费率，单位为元",
            "ai_context": {"synonyms": [f"{root}工费"], "instructions": "按工单计费"},
        })
    total = {
        "name": "service_cost", "datatype": "Decimal",
        "expression": {"sql": " + ".join(m["name"] for m in parts)},
        "description": "三类维修工单的应计工费合计",
        "ai_context": {"synonyms": ["完工劳务费"]},
    }
    return {
        "draft_sha256": hashlib.sha256(draft.read_bytes()).hexdigest(),
        "discovery": [
            f"profile.json 发现 {len(profile['tables'])} 张表，工位关系缺失",
            f"定向全量复核工位，匹配 {evidence['matched_rows']} 行，目标唯一且无扇出",
        ],
        "changes": {"metrics": [*parts, total], "relationships": [rel]},
        "confirmed": [{
            "name": "完工工费", "metrics": [total["name"], *(m["name"] for m in parts)],
            "choice": "负责人选择车间、外勤和合作方，逐单按工时乘费率计元，不扣返工。",
            "dimensions": ["dim_hub.area"], "time_role": "完工日", "time_dimension": "dim_day.stamp",
            "start_date": "2031-12-01", "end_date": "2032-01-01", "explicit_paths": paths,
        }],
        "pending": [{"name": "返工冲销", "reason": "请负责人明确冲销归属月份"}],
    }


def replay(work, record, output, *, error=False, source=True):
    args = ["--source", work / "jobs.duckdb"] if source else []
    return run("--draft", work / "draft.yaml", "--record", record, "--output", output, *args,
               command=confirmation.main, error=error)


def baseline(db, scope, plan):
    # Read physical tickets independently only after the candidate is frozen.
    sql = """
        WITH fees AS (
            SELECT w_point AS hub, w_closed_day_id AS finished, w_quantity*w_amount AS cost, 'w' AS src
            FROM fact_workshop
            UNION ALL SELECT f_hub_id, f_closed_day_id, f_quantity*f_amount, 'f' FROM fact_field
            UNION ALL SELECT p_hub_id, p_closed_day_id, p_quantity*p_amount, 'p' FROM fact_partner
        )
        SELECT area, SUM(cost),
               SUM(CASE WHEN src='w' THEN cost ELSE 0 END),
               SUM(CASE WHEN src='f' THEN cost ELSE 0 END),
               SUM(CASE WHEN src='p' THEN cost ELSE 0 END)
        FROM fees JOIN dim_hub ON hub = hub_id JOIN dim_day ON finished = day_id
        WHERE stamp >= DATE '2031-12-01' AND stamp < DATE '2032-01-01'
        GROUP BY area ORDER BY SUM(cost) DESC, area
    """
    with duckdb.connect(str(db), read_only=True) as conn:
        rows = [dict(zip(["dim_hub.area", *scope["metrics"]], row, strict=True))
                for row in conn.execute(sql).fetchall()]
    return {
        "scope": scope["name"], "time_role": plan["time_role"], "query": plan["query"],
        "sql": sql, "row_count": len(rows), "rows": rows,
    }


async def check_reload(work, candidate, version, scope):
    server = create_mcp_server(model_path=work / "draft.yaml", db_path=work / "jobs.duckdb",
                               sessions_dir=candidate.parent / "mcp")
    async with Client(server) as client:
        before = (await client.call_tool("search_metrics", {"query": "完工劳务费"})).data
        assert before["catalog_version"] != version and not before["metrics"]
        loaded = (await client.call_tool("load_workspace", {
            "model_path": str(candidate), "db_path": str(work / "jobs.duckdb"), "strict_ossie": True,
        })).data
        assert loaded["ok"] and loaded["catalog_version"] == version
        found = (await client.call_tool("search_metrics", {"query": "完工劳务费"})).data
        assert found["catalog_version"] == version
        assert any(m["name"] == "service_cost" and "完工劳务费" in m["synonyms"]
                   for m in found["metrics"])
        assert "返工冲销" in found["ai_context"]["instructions"]
        detail = (await client.call_tool("describe_metric", {"metric_name": "service_cost"})).data
        assert detail["catalog_version"] == version and "合计" in detail["description"]
        assert set(detail["root_datasets"]) == set(ROOTS)
        assert {"dim_hub.area", "dim_day.stamp"} <= set(detail["reachable_dimensions"])
        assert set(detail["resolved_base_metrics"]) == set(scope["metrics"]) - {"service_cost"}
        assert all(name in detail["expression"] for name in detail["resolved_base_metrics"])
        assert scope["choice"] in detail["ai_context"]["instructions"]
        assert scope["start_date"] in detail["ai_context"]["instructions"]
        assert "完工日" in detail["ai_context"]["instructions"]


def test_replay_attributes_only_new_decisions_to_the_host(work, tmp_path):
    record = tmp_path / "decisions.json"
    choice = decisions(work)
    previous = "用户确认口径（候选） 既有说明，原样保留"
    choice["changes"]["metrics"][0]["ai_context"]["instructions"] = previous
    record.write_text(json.dumps(choice, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "agent.yaml"
    result = run("--source", work / "jobs.duckdb", "--draft", work / "draft.yaml", "--record", record,
                 "--actor", "host_agent", "--output", output, command=confirmation.main)
    assert result["actor"] == "host_agent"
    assert hashlib.sha256(output.read_bytes()).hexdigest() == result["candidate_sha256"]
    model = yaml.safe_load(output.read_bytes())
    name = choice["changes"]["metrics"][0]["name"]
    item = next(m for m in model["metrics"] if m["name"] == name)
    assert item["ai_context"]["instructions"].startswith(previous + "\n宿主 Agent 选择口径（候选） ")
    assert "宿主 Agent 选择口径（候选）" in model["ai_context"]["instructions"]


def test_replay_and_check_complete_groups(work, tmp_path):
    db, draft = work / "jobs.duckdb", work / "draft.yaml"
    original = draft.read_bytes()
    draft_version = run("validate", draft)["catalog_version"]
    record, candidate = tmp_path / "decisions.json", tmp_path / "candidate.yaml"
    choice = decisions(work)
    record.write_text(json.dumps(choice, ensure_ascii=False), encoding="utf-8")
    result = replay(work, record, candidate)
    assert result["actor"] == "human"
    assert "用户确认口径（候选）" in yaml.safe_load(candidate.read_bytes())["ai_context"]["instructions"]
    assert result["stage"] == "candidate" and "accepted" not in result
    assert result["pending"] == choice["pending"]
    assert result["relationship_checks"]["workshop_location"]["verification_status"] == "passed"
    second = tmp_path / "second.yaml"
    assert replay(work, record, second) == result
    assert candidate.read_bytes() == second.read_bytes()
    assert hashlib.sha256(candidate.read_bytes()).hexdigest() == result["candidate_sha256"]
    assert draft.read_bytes() == original
    validated = run("validate", candidate)
    version = validated["catalog_version"]
    assert validated["strict_ossie"] and version == result["catalog_version"] != draft_version
    asyncio.run(check_reload(work, candidate, version, choice["confirmed"][0]))

    request = result["audit_request"]
    scope, = request["scopes"]
    role, = scope["time_roles"]
    assert role == {"name": "完工日", "time_dimension": "dim_day.stamp",
                    "start_date": "2031-12-01", "end_date": "2032-01-01"}
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(request), encoding="utf-8")
    for model in (draft, candidate):
        report = run("audit", "--model", model, "--db", db, "--scope", scope_path)
        audited, = report["scopes"]
        assert audited["name"] == scope["name"] and not audited["accepted"]
        assert report["catalog_version"] == (draft_version if model == draft else version)
        if model == draft:
            assert any(c["evidence"].get("code") == "UNKNOWN_METRIC" for c in audited["checks"])
        else:
            search = [c for c in audited["checks"] if c["check"] == "search"]
            assert len(search) == len(scope["metrics"]) and all(c["status"] == "passed" for c in search)

    args = [
        "--metrics", ",".join(scope["metrics"]), "--dimensions", scope["dimension_combinations"][0][0],
        "--time-dimension", role["time_dimension"], "--start", role["start_date"],
        "--end", role["end_date"], "--explicit-paths", json.dumps(scope["explicit_paths"]),
        "--order-by", '[{"field":"service_cost","direction":"desc"},{"field":"dim_hub.area"}]',
    ]
    assert run("explain", "--model", draft, *args, error=True)["code"] == "UNKNOWN_METRIC"
    plan = run("explain", "--model", candidate, *args)
    sessions = tmp_path / "sessions"
    result = run("query", "--model", candidate, "--db", db, "--sessions-dir", sessions, *args)
    frame = run("frame", "--sessions-dir", sessions, "--session-id", result["session_id"],
                "--frame-id", result["frame_id"])
    assert frame["catalog_version"] == version and frame["compiled_sql"] == plan["compiled_sql"]
    assert frame["result_complete"] and frame["execution_source"] == "semantic"
    assert frame["query"]["time_range"] == [role["start_date"], role["end_date"]]
    assert frame["query"]["explicit_paths"] == scope["explicit_paths"]
    static_plan, = [c["evidence"] for c in audited["checks"] if c["check"] == "query_plan"]
    assert static_plan["query"]["start_date"] == role["start_date"]
    assert static_plan["query"]["end_date"] == role["end_date"]
    case = baseline(db, scope, static_plan)
    assert frame["rows"] == case["rows"]
    with redirect_stdout(StringIO()) as help_text, pytest.raises(SystemExit):
        cli.main(["audit", "--help"])
    if "--baseline" not in help_text.getvalue():
        return
    scope["reconciliation"] = {
        "precision": dict.fromkeys(scope["metrics"], "money"), "rank_by": "service_cost",
    }
    review, export = tmp_path / "review.json", tmp_path / "baseline.json"
    review.write_text(json.dumps(request), encoding="utf-8")
    export.write_text(json.dumps({
        "source": "independent_sql", "catalog_version": version,
        "data_version": "sha256:" + hashlib.sha256(db.read_bytes()).hexdigest(), "cases": [case],
    }, default=str), encoding="utf-8")
    audit = run("audit", "--model", candidate, "--scope", review, "--db", db,
                "--baseline", export, "--sessions-dir", sessions)
    checked, = audit["scopes"]
    assert checked["name"] == scope["name"] and checked["accepted"] is True, checked["checks"]
    assert audit["catalog_version"] == version


def test_multiple_periods_and_undated_compatibility(work, tmp_path):
    choices = decisions(work)
    scope = choices["confirmed"][0]
    choices["confirmed"].append({
        **scope, "name": "上个期间", "start_date": "2031-11-01", "end_date": scope["start_date"],
    })
    undated = {k: v for k, v in scope.items() if k not in ("start_date", "end_date")}
    choices["confirmed"].append({**undated, "name": "不限定期间"})
    record = tmp_path / "record.json"
    record.write_text(json.dumps(choices), encoding="utf-8")
    result = replay(work, record, tmp_path / "candidate.yaml")
    roles = [s["time_roles"][0] for s in result["audit_request"]["scopes"]]
    assert roles[0]["start_date"] == roles[1]["end_date"]
    assert roles[1]["start_date"] == "2031-11-01"
    assert roles[2] == {"name": scope["time_role"], "time_dimension": scope["time_dimension"]}


def test_nested_total_can_use_parts_without_certifying_them_separately(work, tmp_path):
    choices = decisions(work)
    first, second, third, total = choices["changes"]["metrics"]
    subtotal = {
        "name": "internal_cost", "datatype": "Decimal", "description": "车间和外勤工费小计",
        "expression": {"sql": f"{first['name']} + {second['name']}"},
    }
    total["expression"]["sql"] = f"{subtotal['name']} + {third['name']}"
    choices["changes"]["metrics"].insert(-1, subtotal)
    choices["confirmed"][0]["metrics"] = [total["name"]]
    record = tmp_path / "record.json"
    record.write_text(json.dumps(choices), encoding="utf-8")
    result = replay(work, record, tmp_path / "nested.yaml")
    scope, = result["audit_request"]["scopes"]
    assert scope["metrics"] == [total["name"]]
    assert len(scope["explicit_paths"]) == len(ROOTS)


@pytest.mark.parametrize(("patch", "code"), [
    ({"end_date": None}, "INVALID_TIME_RANGE"),
    ({"start_date": "2032-01-02"}, "INVALID_TIME_RANGE"),
    ({"end_date": "2031-12-01"}, "INVALID_TIME_RANGE"),
    ({"end_date": "2031-12-33"}, "INVALID_DATE_FORMAT"),
    ({"time_role": None, "time_dimension": None}, "CONFIRMATION_REPLAY_FAILED"),
    ({"explicit_paths": {}}, "AMBIGUOUS_JOIN_PATH"),
    ({"explicit_paths": {"dim_day": ["missing"]}}, "INVALID_EXPLICIT_PATH"),
])
def test_scope_must_actually_plan(work, tmp_path, patch, code):
    choices = decisions(work)
    choices["confirmed"][0].update(patch)
    record, output = tmp_path / "record.json", tmp_path / "candidate.yaml"
    record.write_text(json.dumps(choices), encoding="utf-8")
    assert replay(work, record, output, error=True)["code"] == code
    assert not output.exists()


def test_cannot_replace_draft_record_or_prior_candidate(work, tmp_path):
    draft = work / "draft.yaml"
    record, output = tmp_path / "decisions.json", tmp_path / "candidate.yaml"
    record.write_text(json.dumps(decisions(work)), encoding="utf-8")
    replay(work, record, output)
    alias = tmp_path / "alias.yaml"
    alias.symlink_to(draft)
    for target in (draft, alias, record, output):
        original = target.read_bytes()
        replay(work, record, target, error=True)
        assert target.read_bytes() == original


@pytest.mark.parametrize("invalid", [
    "different_draft", "duplicate_key", "duplicate_metric", "pending_scope", "fake_acceptance",
    "unknown_formula", "missing_synonym", "unverified", "orphan", "one_to_one", "duplicate_target",
])
def test_incomplete_or_unsafe_decisions_leave_no_candidate(work, tmp_path, invalid):
    choices = decisions(work)
    metrics = choices["changes"]["metrics"]
    edge = choices["changes"]["relationships"][0]
    if invalid == "different_draft":
        choices["draft_sha256"] = hashlib.sha256(b"").hexdigest()
    elif invalid == "duplicate_metric":
        metrics.append(metrics[-1])
    elif invalid == "duplicate_target":
        choices["confirmed"][0]["metrics"].append(metrics[-1]["name"])
    elif invalid == "pending_scope":
        choices["pending"][0]["name"] = choices["confirmed"][0]["name"]
    elif invalid == "fake_acceptance":
        choices["confirmed"][0]["accepted"] = True
    elif invalid == "unknown_formula":
        metrics[-1]["expression"]["sql"] = "missing_metric + 1"
    elif invalid == "missing_synonym":
        metrics[-1]["ai_context"]["synonyms"] = []
    elif invalid == "orphan":
        edge["from_columns"] = ["w_ticket_id"]
    elif invalid == "one_to_one":
        edge["cardinality"] = "OneToOne"
    record, output = tmp_path / "decisions.json", tmp_path / "candidate.yaml"
    raw = json.dumps(choices)
    if invalid == "duplicate_key":
        raw = '{"confirmed": [],' + raw[1:]
    record.write_text(raw, encoding="utf-8")
    failure = replay(work, record, output, error=True, source=invalid != "unverified")
    if invalid == "orphan":
        assert "unmatched_source_keys" in failure["message"]
    assert not output.exists()


def test_pure_ossie_preserves_dataset_local_definitions(work, tmp_path):
    draft, record, output = (tmp_path / name for name in ("draft.yaml", "record.json", "candidate.yaml"))
    run("scaffold", work / "jobs.duckdb", "--pure-ossie", "--output", draft)
    model = yaml.safe_load(draft.read_bytes())
    base = next(m for ds in model["datasets"] for m in ds.get("metrics", [])
                if m["expression"]["sql"] == "SUM(w_quantity)")
    metric = {**base, "description": "车间工时求和", "ai_context": {"synonyms": ["车间总工时"]}}
    record.write_text(json.dumps({
        "draft_sha256": hashlib.sha256(draft.read_bytes()).hexdigest(),
        "discovery": ["探查得到独立的车间工单表和工时字段"],
        "changes": {"metrics": [metric]},
        "confirmed": [{"name": "车间", "metrics": [base["name"]], "choice": "用户仅确认车间全期工时"}],
        "pending": [{"name": "外包", "reason": "核对计量单位"}],
    }), encoding="utf-8")
    result = replay(tmp_path, record, output, source=False)
    assert not result["audit_request"]["scopes"][0]["time_roles"]
    assert "nonportable_extensions" not in output.read_text(encoding="utf-8")
    after = yaml.safe_load(output.read_bytes())
    assert "metrics" not in after
    changed = next(m for ds in after["datasets"] for m in ds.get("metrics", [])
                   if m["name"] == base["name"])
    assert changed["description"] == metric["description"]
    assert run("validate", output)["strict_ossie"]
