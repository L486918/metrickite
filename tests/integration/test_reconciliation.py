"""Public CLI / Python checks using independently grouped temporary data."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from pathlib import Path

import duckdb
import pytest
import yaml

from metrickite import SessionStore, cli, load_catalog, load_catalog_from_yaml
from metrickite.governance.audit import audit_model
from metrickite.governance.reconciliation import data_version, reconcile_metric
from tests.integration.test_audit import build_demo, checks, _STORE
from tests.integration.test_multi_fact import (
    BRAND, CATEGORY, CHANNELS, DATE, PARTS, build_channels, calendar_paths, confirmed_model,
)


def _export(catalog, db, cases):
    return {
        "catalog_version": catalog.version_hash, "data_version": data_version(db),
        "source": "independent_sql", "cases": cases,
    }


def _case(db, name, plan, sql):
    with duckdb.connect(str(db), read_only=str(db) != ":memory:") as conn:
        values = conn.execute(sql).fetchall()
    rows = [
        dict(zip(plan["expected_columns"], row, strict=True))
        for row in values
    ]
    return {
        "scope": name, "time_role": plan["time_role"], "query": plan["query"],
        "sql": sql, "row_count": len(rows), "rows": rows,
    }


def _plans(catalog, scope):
    item, = audit_model(catalog, scope)["scopes"]
    return [check["evidence"] for check in checks(item, "query_plan")]


def _cli(capsys, *args, error=None):
    rc = cli.main(args)
    result = json.loads(capsys.readouterr().out)
    assert rc == (1 if error else 0), result
    if error:
        assert not result["ok"] and result["code"] == error
    else:
        assert result["ok"]
    return result


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = Path("journal.duckdb")
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE journal (desk INTEGER, amount DECIMAL(32, 4), weight DECIMAL(10, 5));
            INSERT INTO journal SELECT i, i, 0.45671 FROM range(1, 61) AS t(i);
            INSERT INTO journal VALUES
              (61, 9900000000000012.0011, 1.5), (62, 9900000000000012.0012, 0),
              (63, 6, 3), (NULL, 6, NULL);
        """)
    model = """
version: "0.3.0"
name: posting
datasets:
  - name: entries
    source: journal
    fields:
      - {name: desk, expression: {sql: desk}, datatype: Integer, dimension: {is_time: false}}
      - {name: amount, expression: {sql: amount}, datatype: Decimal}
      - {name: weight, expression: {sql: weight}, datatype: Decimal}
    metrics:
      - {name: revenue, description: 按台席汇总入账金额, expression: {sql: SUM(amount)}, datatype: Decimal}
      - {name: mean_weight, description: 按台席取平均重量, expression: {sql: AVG(weight)}, datatype: Float}
"""
    Path("model.yaml").write_text(model, encoding="utf-8")
    catalog = load_catalog("model.yaml", strict_ossie=True)
    scope = {"scopes": [{
        "name": "入账", "metrics": ["revenue", "mean_weight"],
        "dimension_combinations": [["entries.desk"]],
        "reconciliation": {"precision": {"revenue": "money", "mean_weight": 3}},
    }]}
    sql = "SELECT desk, SUM(amount), AVG(weight) FROM journal GROUP BY desk ORDER BY desk"
    plan, = _plans(catalog, scope)
    return catalog, scope, db, _export(catalog, db, [_case(db, "入账", plan, sql)])


def _run(ledger):
    catalog, scope, db, baseline = ledger
    return reconcile_metric(catalog, scope, db=db, baseline=baseline, sessions_dir="sessions")


def test_cli_reads_decimal_full_frame_and_audit_reexecutes(ledger, capsys):
    catalog, scope, db, baseline = ledger
    Path("scope.json").write_text(json.dumps(scope))
    Path("independent.json").write_text(json.dumps(baseline, default=str))
    args = ["--model", "model.yaml", "--scope", "scope.json", "--db", str(db),
            "--baseline", "independent.json", "--sessions-dir", "sessions"]
    result = _cli(capsys, "reconcile", *args)
    assert result["passed"] and result["data_version"] == "sha256:" + hashlib.sha256(db.read_bytes()).hexdigest()
    case, = result["cases"]
    assert case["row_count"] == case["baseline_row_count"] == 64
    assert case["differences"] == [] and case["frame_complete"]
    frame = _cli(capsys, "frame", "--sessions-dir", "sessions", "--session-id", case["session_id"],
                 "--frame-id", case["frame_id"])
    assert frame["result_complete"] and frame["execution_source"] == "semantic"
    assert case["executed_query"] == frame["query"]
    assert case["compiled_sql"] == frame["compiled_sql"]
    assert frame["catalog_version"] == catalog.version_hash == case["catalog_version"]
    assert [row["entries.desk"] for row in frame["rows"][:2]] == [62, 61]
    assert [row["entries.desk"] for row in frame["rows"] if row["revenue"] == 6] == [6, 63, None]
    assert frame["rows"][-1]["entries.desk"] == 1

    audit = _cli(capsys, "audit", *args)
    assert audit["accepted"], audit["scopes"][0]["checks"]
    verified, = checks(audit["scopes"][0], "reconciliation")
    assert verified["evidence"]["cases"][0]["session_id"] != case["session_id"]
    Path("independent.json").write_text(json.dumps(result))
    _cli(capsys, "audit", *args, error="INVALID_BASELINE")


def test_same_total_does_not_cancel_group_errors_or_mask_null(ledger):
    rows = ledger[-1]["cases"][0]["rows"]
    first, second = rows[:2]
    first["revenue"], second["revenue"] = second["revenue"], first["revenue"]
    first["mean_weight"] = "0.45681"  # rounds to the same value at 3 places
    second["mean_weight"] = "0.45641"
    rows[-1]["mean_weight"] = 0  # null is not zero
    result = _run(ledger)
    assert not result["passed"]
    case, = result["cases"]
    diffs = {(d["key"]["entries.desk"], d["metric"]): d["delta"]
             for d in case["differences"] if d["kind"] == "value"}
    assert diffs == {(1, "revenue"): "-1.00", (2, "revenue"): "1.00",
                     (2, "mean_weight"): "0.001", (None, "mean_weight"): None}
    assert case["row_count"] > 50


def test_equal_cents_can_hide_a_rank_change(ledger):
    rows = ledger[-1]["cases"][0]["rows"]
    a, b = rows[60:62]
    a["revenue"], b["revenue"] = b["revenue"], a["revenue"]
    case, = _run(ledger)["cases"]
    assert case["status"] == "failed"
    assert {(d["kind"], d["expected"], d["actual"]) for d in case["differences"]} == {
        ("rank", 2, 1), ("rank", 1, 2),
    }


def test_missing_extra_and_duplicate_null_keys(ledger):
    rows = ledger[-1]["cases"][0]["rows"]
    rows[-1]["entries.desk"] = 999
    case, = _run(ledger)["cases"]
    assert {"kind": "missing_group", "key": {"entries.desk": 999}} in case["differences"]
    assert {"kind": "extra_group", "key": {"entries.desk": None}} in case["differences"]
    rows[-1]["entries.desk"] = rows[0]["entries.desk"] = None
    case, = _run(ledger)["cases"]
    assert case["differences"] == [{"kind": "duplicate_key", "side": "baseline", "key": {"entries.desk": None}}]


def test_preview_cannot_pass_even_at_the_max_query_limit(ledger):
    _, _, db, baseline = ledger
    reference, = baseline["cases"]
    reference["rows"] = reference["rows"][:50]
    case, = _run(ledger)["cases"]
    assert case["code"] == "BASELINE_ROW_COUNT_MISMATCH"
    reference["row_count"] = 50
    assert not _run(ledger)["passed"]
    with duckdb.connect(str(db)) as conn:
        conn.execute("INSERT INTO journal SELECT i, i, 0 FROM range(100, 10200) AS t(i)")
    baseline["data_version"] = data_version(db)
    case, = _run(ledger)["cases"]
    assert case["limit_truncated"] and case["row_count"] == 10000
    assert case["code"] == "INCOMPLETE_SEMANTIC_FRAME" and case["status"] == "failed"


def test_snapshot_change_and_wrong_model_are_blocked_before_execution(ledger):
    catalog, scope, db, baseline = ledger
    other = load_catalog_from_yaml(Path("model.yaml").read_text().replace("入账金额", "税后金额"))
    assert _run((other, scope, db, baseline))["scopes"][0]["code"] == "CATALOG_VERSION_MISMATCH"
    with duckdb.connect(str(db)) as conn:
        conn.execute("CREATE TABLE unrelated(n INT)")
    result = _run(ledger)
    assert not result["passed"] and result["scopes"][0]["code"] == "DATA_VERSION_MISMATCH"
    assert not Path("sessions").exists()


def test_untrusted_references_never_run_sql_or_accept_success_flags(ledger, capsys):
    catalog, scope, db, baseline = ledger
    ref, = baseline["cases"]
    compiled = _run(ledger)["cases"][0]["compiled_sql"]
    for sql in ("SELECT 1", "SELECT * FROM absent", "SELECT * FROM journal LIMIT 50",
                "SELECT * FROM (SELECT * FROM journal LIMIT 10)", "SELECT * FROM journal OFFSET 1",
                "SELECT * FROM journal TABLESAMPLE reservoir(10 rows)", compiled,
                "SELECT * FROM journal; COPY journal TO 'untrusted.csv'"):
        ref["sql"] = sql
        result = _run(ledger)
        assert not result["passed"] and result["cases"][0]["code"] == "INVALID_BASELINE_SQL"
    assert not Path("untrusted.csv").exists()
    scope["scopes"][0]["reconciliation"] = {"passed": True, "sql": "COPY journal TO 'untrusted.csv'"}
    assert not _run(ledger)["passed"] and not Path("untrusted.csv").exists()
    Path("scope.json").write_text(json.dumps(scope))
    for bad in [dict(baseline, source="semantic"), {"passed": True}, dict(baseline, preview_truncated=False),
                dict(baseline, cases=[dict(ref, truncated=True)])]:
        Path("bad.json").write_text(json.dumps(bad, default=str))
        _cli(capsys, "reconcile", "--model", "model.yaml", "--scope", "scope.json",
             "--db", str(db), "--baseline", "bad.json", error="INVALID_BASELINE")
    Path("bad.json").write_text('{"cases": [], "cases": []}')
    _cli(capsys, "audit", "--model", "model.yaml", "--baseline", "bad.json", error="INVALID_BASELINE")


def test_all_channels_each_combination_and_date_role(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    db = Path("orders.duckdb")
    build_channels(db)
    _cli(capsys, "scaffold", str(db), "--output", "draft.yaml")
    model = confirmed_model(Path("draft.yaml"))
    for metric in model["metrics"]:
        metric["description"] = "按所选日期归属合计明细金额，不扣退货。"
    for ds in model["datasets"]:
        for metric in ds.get("metrics", []):
            metric["description"] = "按所选日期归属汇总本渠道明细。"
    Path("model.yaml").write_text(yaml.safe_dump(model))
    catalog = load_catalog("model.yaml", strict_ossie=True)
    metrics = [*PARTS, "combined_amount"]
    scope = {"scopes": [{
        "name": "渠道", "metrics": metrics, "dimension_combinations": [[BRAND], [BRAND, CATEGORY], []],
        "time_roles": [{
            "name": role, "time_dimension": DATE, "time_grain": "month" if role == "ship" else "total",
            "start_date": "2025-01-01", "end_date": "2026-01-01", "explicit_paths": calendar_paths(model, role),
        } for role in ("sold", "ship")],
        "reconciliation": {"precision": dict.fromkeys(metrics, "money"), "rank_by": "combined_amount"},
    }]}
    # Independent physical UNION ALL. No semantic expressions, join graph or SQL are used.
    cases = []
    for plan in _plans(catalog, scope):
        role = plan["time_role"]
        lines = " UNION ALL ".join(
            f"SELECT '{p}' AS channel, {p}_product_key AS item, {p}_{role}_day_key AS stamp, "
            f"{p}_amount AS amount FROM {table}" for table, p in CHANNELS.items()
        )
        fields = [field.split(".")[1] for field in plan["query"]["dimensions"]]
        if role == "ship":
            fields.insert(0, "strftime(d_date, '%Y-%m')")
        fields.extend(f"SUM(CASE WHEN channel='{p}' THEN amount ELSE 0 END)" for p in CHANNELS.values())
        sql = f"""
            WITH lines AS ({lines})
            SELECT {', '.join(fields)}, SUM(amount) FROM lines
            JOIN dim_product ON item=p_product_key JOIN dim_day ON stamp=d_day_key
            WHERE d_date >= DATE '2025-01-01' AND d_date < DATE '2026-01-01'
            GROUP BY ALL
        """
        cases.append(_case(db, "渠道", plan, sql))
    baseline = _export(catalog, db, list(reversed(cases)))
    report = audit_model(catalog, scope, db=db, baseline=baseline)
    assert report["accepted"], [c for c in report["scopes"][0]["checks"] if c["status"] != "passed"]
    verified = checks(report["scopes"][0], "reconciliation")[0]["evidence"]["cases"]
    assert len(verified) == 6 and all(c["status"] == "passed" for c in verified)
    assert all(c["order_by"][0]["field"] == "combined_amount" for c in verified)
    assert verified[4]["keys"] == ["time_bucket", BRAND, CATEGORY]
    assert any(row.get(CATEGORY) is None for row in cases[1]["rows"])
    assert any(row[PARTS[0]] == 0 for row in cases[0]["rows"])
    # The derived total is unchanged. Differences in any component must still block delivery.
    cases[1]["rows"][0][PARTS[-1]] += 1
    report = audit_model(catalog, scope, db=db, baseline=baseline)
    assert not report["accepted"]
    verified = checks(report["scopes"][0], "reconciliation")[0]["evidence"]["cases"]
    failed, = [c for c in verified if c["status"] == "failed"]
    assert failed["differences"][0]["metric"] == PARTS[-1]
    cases[1]["rows"][0][PARTS[-1]] -= 1
    baseline["cases"].pop()
    report = audit_model(catalog, scope, db=db, baseline=baseline)
    assert not report["accepted"]
    assert checks(report["scopes"][0], "reconciliation")[0]["evidence"]["cases"][0]["code"] == "MISSING_BASELINE_CASE"


def test_each_scope_requires_its_own_declarations_and_checks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    build_demo(tmp_path)
    db = Path("shop.duckdb")
    catalog = load_catalog("model.yaml")
    store = deepcopy(_STORE)
    store["reconciliation"] = {"precision": {"revenue": "money"}}
    scope = {"scopes": [store]}
    plan, = _plans(catalog, scope)
    reference = _case(db, store["name"], plan, """
        SELECT label, SUM(amount) FROM countersales JOIN sellers ON seller_sk = sellers.uid
        JOIN calendar ON sold = calendar.uid
        WHERE stamp >= DATE '2025-01-01' AND stamp < DATE '2026-01-01' GROUP BY label
    """)
    baseline = _export(catalog, db, [reference])
    assert audit_model(catalog, scope, db=db, baseline=baseline)["accepted"]
    for patch in [
        {"metrics": ["combined"]}, {"dimensions": []}, {"time_grain": "month"},
        {"time_dimension": "days.fiscal_year"}, {"start_date": "2025-04-01"},
        {"end_date": "2025-12-01"}, {"explicit_paths": {"walk_in->days": ["sent_on"]}},
    ]:
        wrong = dict(reference, query={**plan["query"], **patch})
        report = audit_model(catalog, scope, db=db, baseline=_export(catalog, db, [wrong]))
        assert not report["accepted"] and checks(report["scopes"][0], "reconciliation")[0]["status"] == "failed"
    for cases in [[dict(reference, scope="其他")], [dict(reference, time_role="其他")], [reference, reference]]:
        assert not audit_model(catalog, scope, db=db, baseline=_export(catalog, db, cases))["accepted"]
    assert not audit_model(catalog, scope, baseline=baseline)["accepted"]
    bad = dict(store, name="重名检索", search_terms={"revenue": ["销售额"]})
    scope["scopes"].append(bad)
    baseline["cases"].append(dict(reference, scope=bad["name"]))
    report = audit_model(catalog, scope, db=db, baseline=baseline)
    good, review = report["scopes"]
    assert good["accepted"] and not report["accepted"] and not review["accepted"]
    assert checks(review, "reconciliation")[0]["status"] == "passed"
    assert checks(review, "search")[0]["status"] == "needs_review"


def test_non_semantic_or_incomplete_metadata_never_passes(ledger, monkeypatch):
    original = SessionStore.load_frame
    for change in [{"execution_source": "independent_sql"}, {"execution_source": "unknown"},
                   {"frame_complete": None}, {"limit_truncated": None}, {"query": {}},
                   {"catalog_version": "previous"}, {"compiled_sql": "SELECT 0"}]:
        def read(self, *args, **kwargs):
            frame, metadata = original(self, *args, **kwargs)
            return frame, {**metadata, **change}

        monkeypatch.setattr(SessionStore, "load_frame", read)
        result = _run(ledger)
        assert result["cases"][0]["code"] == "FRAME_LINEAGE_MISMATCH" and not result["passed"]


def test_failed_execution_is_not_replaced_by_baseline(ledger):
    catalog, scope, db, baseline = ledger
    with duckdb.connect(str(db)) as conn:
        conn.execute("ALTER TABLE journal DROP COLUMN weight")
    baseline["data_version"] = data_version(db)
    report = audit_model(catalog, scope, db=db, baseline=baseline)
    assert not report["accepted"]
    case, = checks(report["scopes"][0], "reconciliation")[0]["evidence"]["cases"]
    assert case["code"] == "SQL_EXECUTION_FAILED" and "frame_id" not in case


@pytest.mark.parametrize("directory", [False, True])
def test_generated_file_model_uses_versioned_files(tmp_path, monkeypatch, capsys, directory):
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    csv = Path("data/rows.csv").resolve()
    csv.write_text("line_key,line_amount\n1,2.50\n2,3.25\n3,5.00\n")
    source = csv.parent if directory else csv
    _cli(capsys, "scaffold", str(source), "--output", "draft.yaml")
    catalog = load_catalog("draft.yaml")
    scope = {"scopes": [{
        "name": "小计", "metrics": ["total_line_amount"],
        "reconciliation": {"precision": {"total_line_amount": "money"}},
    }]}
    plan, = _plans(catalog, scope)
    case = _case(":memory:", "小计", plan, f"SELECT sum(line_amount) FROM '{csv}'")
    baseline = _export(catalog, source, [case])
    result = reconcile_metric(catalog, scope, db=source, baseline=baseline)
    assert result["passed"] and result["cases"][0]["keys"] == []
    report = audit_model(catalog, scope, db=source, baseline=baseline)
    assert not report["accepted"] and checks(report["scopes"][0], "definition")[0]["status"] == "needs_review"
    assert checks(report["scopes"][0], "reconciliation")[0]["status"] == "passed"
    csv.write_text(csv.read_text() + "4,0.00\n")
    changed = reconcile_metric(catalog, scope, db=source, baseline=baseline)
    assert not changed["passed"] and changed["scopes"][0]["code"] == "DATA_VERSION_MISMATCH"


def test_snapshot_must_cover_all_required_data_and_stay_stable(ledger, monkeypatch):
    catalog, scope, db, baseline = ledger
    with duckdb.connect(str(db)) as conn:
        conn.execute("ALTER TABLE journal RENAME TO entries")
        conn.execute("CREATE VIEW journal AS SELECT * FROM entries")
    baseline["data_version"] = data_version(db)
    report = audit_model(catalog, scope, db=db, baseline=baseline)
    assert not report["accepted"]
    assert checks(report["scopes"][0], "source_coverage")[0]["evidence"]["unversioned_datasets"] == ["entries"]
    with duckdb.connect(str(db)) as conn:
        conn.execute("DROP VIEW journal")
        conn.execute("ALTER TABLE entries RENAME TO journal")
    baseline["data_version"] = data_version(db)
    original = SessionStore.load_frame

    def replace_snapshot(self, *args, **kwargs):
        frame = original(self, *args, **kwargs)
        with duckdb.connect(str(db)) as conn:
            conn.execute("INSERT INTO journal VALUES (0, 0, 0)")
        return frame

    monkeypatch.setattr(SessionStore, "load_frame", replace_snapshot)
    result = _run(ledger)
    assert not result["passed"] and result["scopes"][0]["code"] == "DATASOURCE_CHANGED"


def test_invalid_precision_incomplete_rows_and_duplicate_semantic_keys(ledger, monkeypatch):
    _, scope, _, baseline = ledger
    rules = scope["scopes"][0]["reconciliation"]
    for bad in [True, -1, 39, 2.0, None]:
        rules["precision"]["mean_weight"] = bad
        assert _run(ledger)["scopes"][0]["code"] == "INVALID_RECONCILIATION_RULES"
    del rules["precision"]["mean_weight"]
    assert not _run(ledger)["passed"]
    rules["precision"]["mean_weight"] = 3
    row = baseline["cases"][0]["rows"][0]
    for bad in ["NaN", "Infinity", True, "12,350.55"]:
        row["revenue"] = bad
        assert not _run(ledger)["passed"]
    del row["revenue"]
    assert not _run(ledger)["passed"]
    row["revenue"] = Decimal(1)
    original = SessionStore.load_frame

    def duplicate(self, *args, **kwargs):
        frame, metadata = original(self, *args, **kwargs)
        frame.iloc[0] = frame.iloc[1]
        return frame, metadata

    monkeypatch.setattr(SessionStore, "load_frame", duplicate)
    case, = _run(ledger)["cases"]
    assert case["differences"][0]["side"] == "semantic"
    assert case["differences"][0]["kind"] == "duplicate_key"


@pytest.mark.parametrize("invalid", ["NaN", "Infinity"])
def test_nonfinite_source_measure_cannot_pass_as_null(ledger, invalid):
    _, _, db, baseline = ledger
    # The independent export has a legitimate NULL average for the NULL desk.
    with duckdb.connect(str(db)) as conn:
        conn.execute("ALTER TABLE journal ALTER weight TYPE DOUBLE")
        conn.execute("UPDATE journal SET weight = CAST(? AS DOUBLE) WHERE desk IS NULL", [invalid])
    baseline["data_version"] = data_version(db)
    result = _run(ledger)
    assert not result["passed"] and result["cases"][0]["code"] == "NON_FINITE_RESULT"


def test_saved_order_must_also_match_the_raw_semantic_values(ledger, monkeypatch):
    original = SessionStore.load_frame

    def swapped(self, *args, **kwargs):
        frame, metadata = original(self, *args, **kwargs)
        # Keep the keys and amounts to cents in place, swap the sub-cent values.
        first, second = frame.loc[0, "revenue"], frame.loc[1, "revenue"]
        frame.loc[0, "revenue"], frame.loc[1, "revenue"] = second, first
        return frame, metadata

    monkeypatch.setattr(SessionStore, "load_frame", swapped)
    result = _run(ledger)
    assert not result["passed"]
    assert {d["kind"] for d in result["cases"][0]["differences"]} == {"frame_order", "rank"}
