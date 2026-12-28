"""Business acceptance is independent of model validation and query execution."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
import yaml

from metrickite import cli, load_catalog, load_catalog_from_yaml
from metrickite.governance.audit import audit_model


_MODEL = """
version: "0.3.0"
name: delivery
datasets:
  - name: walk_in
    source: CounterSales
    fields:
      - {name: ticket, expression: {sql: ticket}, datatype: Integer}
      - {name: token, expression: {sql: seller_sk}, datatype: Integer}
      - {name: sold, expression: {sql: sold}, datatype: Integer}
      - {name: sent, expression: {sql: sent}, datatype: Integer}
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
    metrics:
      - name: revenue
        description: 门店按销售日统计行金额，含税，不另扣退货。
        expression: {sql: SUM(amount)}
        datatype: Decimal
        ai_context: {synonyms: [门店销售额, 销售额]}
      - {name: mystery, expression: {sql: "SUM(COALESCE(token, 0))"}, datatype: Integer}
      - {name: dubious, expression: {sql: SUM(ticket)}, datatype: Integer}
      - {name: legitimate_sk, expression: {sql: COUNT(DISTINCT token)}, datatype: Integer}
      - {name: adjusted, expression: {sql: SUM(CASE WHEN token > 0 THEN amount ELSE 0 END)}, datatype: Decimal}
  - name: remote
    source: main.mail
    fields:
      - {name: payment, expression: {sql: payment}, datatype: Decimal}
    metrics:
      - name: remote_amount
        description: Total payment from remote.
        expression: {sql: SUM(payment)}
        datatype: Decimal
  - name: makers
    source: main.sellers
    primary_key: [uid]
    fields:
      - {name: uid, expression: {sql: uid}, datatype: Integer}
      - {name: label, expression: {sql: label}, datatype: String}
  - name: days
    source: main.calendar
    primary_key: [uid]
    fields:
      - {name: uid, expression: {sql: uid}, datatype: Integer}
      - {name: stamp, expression: {sql: stamp}, datatype: Date}
      - {name: fiscal_year, expression: {sql: fiscal_year}, datatype: Integer}
metrics:
  - name: combined
    description: 门店加邮购，邮购退货处理待确认。
    ai_context: {synonyms: [销售额]}
    expression: {sql: revenue + remote_amount}
    datatype: Decimal
  - {name: indirect, expression: {sql: mystery + revenue}, datatype: Decimal}
relationships:
  - {name: seller, from: walk_in, to: makers, from_columns: [token], to_columns: [uid]}
  - {name: sold_on, from: walk_in, to: days, from_columns: [sold], to_columns: [uid]}
  - {name: sent_on, from: walk_in, to: days, from_columns: [sent], to_columns: [uid]}
"""

_ROLE = {
    "name": "售出", "time_dimension": "days.stamp", "start_date": "2025-01-01",
    "end_date": "2026-01-01", "explicit_paths": {"walk_in->days": ["sold_on"]},
}
_STORE = {
    "name": "门店", "metrics": ["revenue"], "search_terms": {"revenue": ["门店销售额"]},
    "dimension_combinations": [["makers.label"]], "time_roles": [_ROLE],
}


def build_demo(directory: Path) -> None:
    with duckdb.connect(str(directory / "shop.duckdb")) as conn:
        conn.execute("""
            CREATE TABLE countersales(ticket INTEGER PRIMARY KEY, seller_sk INT, sold INT, sent INT, amount DECIMAL);
            CREATE TABLE mail(payment DECIMAL);
            CREATE TABLE sellers(uid INT PRIMARY KEY, label VARCHAR);
            CREATE TABLE calendar(uid INT PRIMARY KEY, stamp DATE, fiscal_year INT);
            CREATE SCHEMA archive;
            CREATE TABLE archive.countersales(old_ticket INT);
            INSERT INTO countersales VALUES (1, 2, 3, 4, 8.00);
            INSERT INTO sellers VALUES (2, 'A');
            INSERT INTO calendar VALUES (3, '2025-12-31', 2025), (4, '2026-01-01', 2026);
        """)
    (directory / "model.yaml").write_text(_MODEL, encoding="utf-8")


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    build_demo(tmp_path)

    def invoke(*args: str, error: str = "") -> dict:
        rc = cli.main(args)
        result = json.loads(capsys.readouterr().out)
        assert rc == (1 if error else 0), result
        assert result["ok"] == (not error)
        if error:
            assert result["code"] == error
        return result

    return invoke


def checks(scope, kind):
    return [c for c in scope["checks"] if c["check"] == kind]


def test_strict_historical_draft_still_fails_business_checks(run):
    model = yaml.safe_load(_MODEL)
    del model["relationships"]
    # The old draft treated the calendar as a metric owner. Even out-of-scope
    # year sums must appear in the model-wide findings alongside proxy keys.
    model["datasets"][-1]["metrics"] = [
        {"name": "unrelated", "expression": {"sql": "SUM(fiscal_year)"}, "datatype": "Integer"}
    ]
    model["datasets"][0]["metrics"][0].update(description="Total amount from walk_in.")
    Path("historical.yaml").write_text(yaml.safe_dump(model, allow_unicode=True))
    valid = run("validate", "historical.yaml")
    assert valid["strict_ossie"] and "accepted" not in valid
    Path("scope.json").write_text(json.dumps({"scopes": [_STORE]}))
    before = {p: p.read_bytes() for p in Path.cwd().iterdir()}
    report = run("audit", "--model", "historical.yaml", "--scope", "scope.json", "--db", "shop.duckdb")
    assert {p: p.read_bytes() for p in Path.cwd().iterdir()} == before
    assert report["catalog_version"] == valid["catalog_version"]
    store, = report["scopes"]
    assert store["status"] == "failed" and not store["accepted"] and not report["accepted"]
    assert checks(store, "definition")[0]["status"] == "needs_review"
    assert {c["evidence"]["field"] for c in store["checks"]
            if c["evidence"].get("code") == "DIMENSION_UNREACHABLE"} == {"makers.label", "days.stamp"}
    assert checks(store, "query_plan")[0]["status"] == "failed"
    risks = report["aggregation"]["evidence"]["findings"]
    assert {(f["metric"], f["column"]) for f in risks} == {
        ("unrelated", "fiscal_year"), ("mystery", "seller_sk"), ("dubious", "ticket"),
    }
    assert all(not f["affected_scopes"] for f in risks)
    assert checks(store, "aggregation")[0]["status"] == "passed"


def test_independent_scope_plans_and_source_inventory(run):
    Path("scope.yaml").write_text("""
scopes:
  - name: 门店
    metrics: [revenue]
    search_terms: {revenue: [门店销售额]}
    dimension_combinations: [[makers.label], [makers.label, days.fiscal_year]]
    time_roles:
      - name: 售出
        time_dimension: days.stamp
        start_date: 2025-01-01
        end_date: 2026-01-01
        explicit_paths: {"walk_in->days": [sold_on]}
      - name: 发货
        time_dimension: days.stamp
        time_grain: month
        explicit_paths: {days: [sent_on]}
    reconciliation: {passed: true, status: passed, reference: unsafe.sql}
  - name: 全渠道
    metrics: [combined]
    search_terms: {combined: [销售额, 门店销售额]}
    dimension_combinations: [[makers.label]]
    time_roles: [{name: 售出, time_dimension: days.stamp, explicit_paths: {days: [sold_on]}}]
  - name: 待复核
    metrics: [indirect]
""", encoding="utf-8")
    report = run("audit", "--model", "model.yaml", "--scope", "scope.yaml", "--db", "shop.duckdb")
    inv = report["inventory"]["evidence"]
    assert inv["table_count"] == 5 and inv["included_count"] == 4
    tables = {t["source"]: t for t in inv["tables"]}
    assert tables["main.countersales"]["datasets"] == ["walk_in"]
    assert tables["archive.countersales"]["datasets"] == []
    assert tables["archive.countersales"]["reason"] == "no_matching_dataset_source"
    store, combined, risky = report["scopes"]
    assert store["status"] == "not_checked"
    assert checks(store, "search")[0]["evidence"]["exact_matches"] == ["revenue"]
    assert checks(store, "source_coverage")[0]["status"] == "passed"
    recon, = checks(store, "reconciliation")
    assert recon["status"] == "not_checked" and recon["evidence"]["reference_supplied"]
    assert all(c["status"] == "passed" for c in store["checks"] if c != recon)
    assert {c["evidence"]["time_role"] for c in checks(store, "dimension")} == {"售出", "发货"}
    plans = [c["evidence"] for c in checks(store, "query_plan")]
    assert len(plans) == 4 and plans[0]["query"]["start_date"] == "2025-01-01"
    for plan in plans:
        joins = plan["subqueries"][0]["join_paths"]
        assert {j["relationship"] for j in joins} == {
            "seller", "sold_on" if plan["time_role"] == "售出" else "sent_on",
        }

    assert combined["status"] == "failed"
    assert [c["status"] for c in checks(combined, "search")] == ["needs_review", "failed"]
    assert {c["evidence"]["root_dataset"] for c in checks(combined, "time_role")
            if c["status"] == "failed"} == {"remote"}
    assert {c["evidence"]["metric"] for c in checks(combined, "definition")
            if c["status"] == "needs_review"} == {"combined", "remote_amount"}
    assert checks(risky, "aggregation")[0]["evidence"]["flagged_metrics"] == ["mystery"]
    assert risky["status"] == "needs_review"
    assert all(not s["accepted"] for s in report["scopes"])
    assert all(c["evidence"] and c["next_step"] for s in report["scopes"] for c in s["checks"])
    assert not Path(".metrickite").exists()


def test_empty_requirements_and_unavailable_source_never_pass(run):
    base = ["audit", "--model", "model.yaml"]
    for args in [[], ["--scope", "empty.yaml"]]:
        Path("empty.yaml").write_text("scopes: []")
        report = run(*base, *args)
        assert report["scopes"] == [] and report["status"] == "not_checked"
        assert not report["accepted"] and report["inventory"]["status"] == "not_checked"
        assert report["aggregation"]["evidence"]["findings"]

    Path("scope.json").write_text(json.dumps({"scopes": [_STORE, {"name": "empty"}]}))
    for db in [[], ["--db", "missing.duckdb"]]:
        report = run(*base, "--scope", "scope.json", *db)
        store, empty = report["scopes"]
        assert not Path("missing.duckdb").exists()
        assert empty["status"] == "not_checked" and not empty["accepted"]
        assert store["status"] == "not_checked" and not store["accepted"]
        assert checks(store, "source_coverage")[0]["status"] == "not_checked"
        assert checks(store, "query_plan")[0]["status"] == "passed"
        assert checks(store, "reconciliation")[0]["status"] == "not_checked"


def test_plan_errors_have_diagnostics_and_do_not_hide_other_scopes():
    catalog = load_catalog_from_yaml(_MODEL, strict_ossie=True)
    ambiguous = {"name": "归属", "time_dimension": "days.stamp"}
    request = {"scopes": [
        {"name": "路径", "metrics": ["revenue"], "time_roles": [
            ambiguous,
            {**ambiguous, "name": "无效", "explicit_paths": {"days": ["nonexistent"]}},
            {**_ROLE, "name": "倒序", "start_date": "2026-01-02"},
            {**_ROLE, "name": "错误字段", "time_dimension": "days.fiscal_year"},
        ]},
        {"name": "口径缺失", "metrics": ["not_in_model"]},
        _STORE,
    ]}
    before = json.dumps(request)
    report = audit_model(catalog, request)
    assert json.dumps(request) == before
    roles, missing, good = report["scopes"]
    assert [c["evidence"]["error"]["code"] for c in checks(roles, "query_plan")] == [
        "AMBIGUOUS_JOIN_PATH", "INVALID_EXPLICIT_PATH", "INVALID_TIME_RANGE", "INVALID_TIME_DIMENSION",
    ]
    choice = checks(roles, "time_role")[0]
    assert choice["status"] == "needs_review"
    assert sorted(choice["evidence"]["candidates"]) == [["sent_on"], ["sold_on"]]
    assert checks(missing, "metric")[0]["evidence"]["code"] == "UNKNOWN_METRIC"
    assert checks(good, "query_plan")[0]["status"] == "passed"


@pytest.mark.parametrize("wrong_source", ["other.mail", "other.main.mail"])
def test_missing_dataset_only_blocks_the_dependent_scope(tmp_path, wrong_source):
    build_demo(tmp_path)
    model = _MODEL.replace("source: main.mail", f"source: {wrong_source}")
    model = model.replace("source: CounterSales", 'source: shop.main."CounterSales"')
    request = {"scopes": [_STORE, {"name": "邮购", "metrics": ["remote_amount"]}]}
    report = audit_model(load_catalog_from_yaml(model), request, db=tmp_path / "shop.duckdb")
    assert report["inventory"]["evidence"]["missing_datasets"] == ["remote"]
    store, mail = report["scopes"]
    assert checks(store, "source_coverage")[0]["status"] == "passed"
    assert checks(mail, "source_coverage")[0]["evidence"]["missing_datasets"] == ["remote"]
    assert mail["status"] == "failed"


def test_key_hidden_by_a_field_expression_and_combination_specific_paths():
    raw = _MODEL.replace("sql: seller_sk", "sql: CAST(seller_sk AS BIGINT)")
    model = yaml.safe_load(raw)
    del model["relationships"][0]
    model["relationships"].append({
        "name": "seller", "from": "walk_in", "to": "makers",
        "from_columns": ["ticket"], "to_columns": ["uid"],
    })
    catalog = load_catalog_from_yaml(yaml.safe_dump(model), strict_ossie=True)
    scope = {**_STORE, "dimension_combinations": [["makers.label"], []],
             "explicit_paths": {"makers": ["seller"]}}
    report = audit_model(catalog, {"scopes": [scope]})
    risks = report["aggregation"]["evidence"]["findings"]
    assert {(f["metric"], f["column"]) for f in risks} == {("mystery", "seller_sk"), ("dubious", "ticket")}
    plans = checks(report["scopes"][0], "query_plan")
    assert [p["status"] for p in plans] == ["passed", "passed"]
    assert [p["evidence"]["query"]["explicit_paths"] for p in plans] == [
        {"makers": ["seller"], "walk_in->days": ["sold_on"]}, {"walk_in->days": ["sold_on"]},
    ]


def test_invalid_scope_does_not_silently_drop_requirements(run):
    invalid = [
        "scopes: [",
        "scopes: [{name: A, metrics: [a], metrics: [b]}]",
        "scopes: [{name: A}, {name: A}]",
        "scopes: [{name: A, passed: true}]",
        "scopes: [{name: A, metrics: [revenue], search_terms: {combined: [销售额]}}]",
        "scopes: [{name: A, metrics: [revenue], dimension_combinations: [makers.label]}]",
    ]
    for raw in invalid:
        Path("invalid.yaml").write_text(raw)
        error = run("audit", "--model", "model.yaml", "--scope", "invalid.yaml", error="INVALID_AUDIT_SCOPE")
        assert error["repair_hint"]


@pytest.mark.parametrize("pure", [True, False])
def test_generated_file_model_uses_real_catalog_paths_and_leaves_files_alone(run, pure):
    data = Path("data")
    data.mkdir()
    (data / "events.csv").write_text("event_key,line_amount\n1,3.0\n2,4.0\n3,3.0\n")
    run("scaffold", str(data), "--output", "draft.yaml", *(["--pure-ossie"] if pure else []))
    catalog = load_catalog("draft.yaml", strict_ossie=True)
    before = Path("draft.yaml").read_bytes()
    (data / "extra.csv").write_text("id\n1\n")
    report = audit_model(catalog, {"scopes": [
        {"name": "金额", "metrics": ["total_line_amount"]},
    ]}, db=data)
    assert Path("draft.yaml").read_bytes() == before
    inv = report["inventory"]["evidence"]
    assert inv["source_type"] == "files" and inv["included_count"] == 1 and inv["table_count"] == 2
    scope, = report["scopes"]
    assert checks(scope, "definition")[0]["status"] == "needs_review"
    assert checks(scope, "query_plan")[0]["status"] == "passed"
    assert checks(scope, "aggregation")[0]["status"] == "passed"
    assert checks(scope, "source_coverage")[0]["status"] == "passed"
