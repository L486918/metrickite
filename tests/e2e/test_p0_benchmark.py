"""Small, isolated CLI checks for the P0 gate and comparable engine-only reports."""

from copy import deepcopy
import json

import duckdb
import pytest

from benchmarks import automatic_modeling as benchmark, compare
from benchmarks.fixtures import DAILY
from benchmarks.p0 import audit_relationships, summarize
from benchmarks.references import REFERENCES
from metrickite import profile_datasource, scaffold_ossie_model


@pytest.fixture(scope="module")
def combined(tmp_path_factory):
    """Only five populated business tables. Other tables exercise the inventory gate."""
    folder = tmp_path_factory.mktemp("p0")
    source = folder / "tiny.duckdb"
    output = folder / "run.json"
    channels = {"store_sales": "ss", "catalog_sales": "cs", "web_sales": "ws"}
    with duckdb.connect(str(source)) as conn:
        for table in sorted(REFERENCES["tpcds"].roles.keys() - channels.keys() - {"date_dim", "item"}):
            conn.execute(f"CREATE TABLE {table} ({table}_label VARCHAR)")
            conn.execute(f"INSERT INTO {table} VALUES ('{table}')")
        conn.execute("""
            CREATE TABLE item(i_item_sk INT PRIMARY KEY, i_brand VARCHAR);
            INSERT INTO item VALUES (1,'A'),(2,'B'),(3,NULL);
            CREATE TABLE date_dim(d_date_sk INT PRIMARY KEY, d_date DATE, d_year INT);
            INSERT INTO date_dim VALUES (10,'1998-01-01',1998),(11,'1999-01-01',1999),(12,'1998-04-15',1998);
        """)
        for table, p in channels.items():
            conn.execute(f"""
                CREATE TABLE {table} ({p}_receipt_no INT, {p}_item_sk INT, {p}_sold_date_sk INT,
                    {p}_ship_date_sk INT, {p}_ext_sales_price DECIMAL(12,2),
                    PRIMARY KEY ({p}_receipt_no, {p}_item_sk));
                INSERT INTO {table}
                    SELECT i+200, 1+i%3, CASE WHEN i = 3 THEN NULL ELSE 10+i%2 END, 11+i%2, 1+i/100
                    FROM range(30) r(i)
            """)
    before = benchmark.digest(source)
    rc = benchmark.main(["--tpcds", str(source), "--include-daily", "--check-p0", "--output", str(output)])
    report = json.loads(output.read_text())
    assert before == benchmark.digest(source) == report["cases"]["tpcds"]["source"]["sha256"]
    assert rc == 0, report["p0"]
    return report, source


def test_p0_six_candidates_do_not_imply_automatic_path_resolution(combined, monkeypatch, tmp_path):
    report, _ = combined
    assert report["p0"]["status"] == "passed" and report["status"] == "failed"
    case = report["cases"]["tpcds"]
    assert len(case["source"]["physical_tables"]) == 24
    assert case["query_failures"] == 3
    assert all(q["code"] == "AMBIGUOUS_JOIN_PATH" for q in case["queries"])
    assert all("--explicit-paths" not in event["argv"] for event in case["execution"])
    edges = case["relationships"]
    assert edges["target_outcomes"] == {"adopted": 6}
    assert edges["adoption_precision"]["denominator"] == 6
    assert edges["unevaluated_adoptions"] == 3  # independent ship-date links
    assert edges["reviewable_recall"]["value"] == 1
    for target in edges["targets"]:
        assert target["model_relationships"] and target["pure_model_relationships"]
        assert target["decision"] == "verified" and target["evidence_status"] == "passed"
        row, = target["candidates"]
        assert row["role_reported"] and row["role"] == target["expected_role"]
        assert row["supporting_evidence"] and not row["counter_evidence"] and row["next_step"]
        assert target["control"]["source_null_rows"] == int(target["expected_role"] == "sold")
        assert target["control"]["row_count_delta"] == 0

    # Apply both exit policies to precisely the same execution.
    monkeypatch.setattr(benchmark, "run", lambda *args, **kwargs: report)
    assert benchmark.main(["--check", "--check-p0", "--output", str(tmp_path / "all.json")]) == 1


def test_two_strict_drafts_and_sample_boundaries(combined):
    report, _ = combined
    for case in report["cases"].values():
        pure = case["pure_ossie"]
        for artifact, expected in ((case, False), (pure, True)):
            assert artifact["model"]["strict_ossie"] and artifact["model"]["pure_ossie"] is expected
            assert not artifact["aggregation"]["unsafe_sums"]
            scaffold, = [e for e in artifact["execution"] if e["argv"][0] == "scaffold"]
            assert ("--pure-ossie" in scaffold["argv"]) is expected
            validate, = [e for e in artifact["execution"] if e["argv"][0] == "validate"]
            assert "--compat" not in validate["argv"]
            assert validate["model_sha256"] == artifact["model"]["sha256"]
    renamed = report["cases"]["renamed"]
    date, = [t for t in renamed["relationships"]["targets"] if t["expected_role"] == "sold"]
    sample = date["candidates"][0]["sample"]
    assert sample["sample_truncated"] and sample["reverse_coverage_kind"] == "lower_bound"
    assert sample["sampled_distinct"] < date["control"]["matched_distinct"]
    assert date["control"]["target_distinct"] > date["control"]["source_rows"]
    assert renamed["queries"][0]["comparison"]["matched"]
    with duckdb.connect() as conn:
        conn.execute(DAILY["renamed"])
        assert conn.execute("""
            SELECT count(*) FROM (
                SELECT pr_code FROM product GROUP BY pr_code
                HAVING count(*) = 2 AND count(DISTINCT pr_valid_from) = 2
            )
        """).fetchone()[0] == 60


def test_counterexamples_and_forced_choices(combined, tmp_path):
    report, _ = combined
    traps = report["cases"]["ambiguous"]["relationships"]["hazards"]
    assert {t["risk"] for t in traps} == {
        "anonymous", "integer_collision", "duplicate_target", "partial_key", "competing", "high_score",
    }
    assert all(t["evidence_status"] == "passed" and not t["adopted"] and not t["pure_adopted"] for t in traps)
    high = [t for t in traps if t["risk"] == "high_score"]
    assert len(high) == 2 and all(t["candidates"][0]["confidence"] >= 0.70 for t in high)
    # Separate stress test. Never edit the measured drafts or their input profile.
    source = tmp_path / "force.duckdb"
    with duckdb.connect(str(source)) as conn:
        conn.execute(DAILY["ambiguous"])
    profile = profile_datasource(source)
    for row in profile["candidate_relationships"]:
        row.update(confirmed=True, confidence=1.0, status="recommended", adoption="verified")
        if row.get("verification"):
            row["verification"]["adoption"] = "verified"
    for pure in (False, True):
        assert not scaffold_ossie_model(profile, pure_ossie=pure).get("relationships")


@pytest.mark.parametrize(("fault", "expected"), [
    ("legacy", "unevaluated"), ("wrong_keys", "failed"), ("wrong_nulls", "failed"),
    ("unverified", "unevaluated"), ("rejected", "failed"), ("proposed_in_model", "failed"),
    ("reviewable", "passed"),
])
def test_evidence_cannot_be_replaced_by_a_high_score(combined, fault, expected):
    original, source = combined
    cases = deepcopy(original["cases"])
    case = cases["tpcds"]
    rel = case["relationships"]
    pure = case["pure_ossie"]["relationships"]
    target = rel["targets"][1]
    row, = target["candidates"]
    row["confidence"] = 1.0
    if fault == "legacy":
        target["decision"] = "unevaluated"
        row.update(adoption=None, verification=None, name_evidence=None, role_reported=False)
    elif fault == "wrong_keys":
        row["verification"]["from_columns"] = ["other_key"]
    elif fault == "wrong_nulls":
        row["verification"]["source_null_rows"] = 0
    elif fault == "unverified":
        row["verification"] = None
    else:
        decision = "rejected" if fault == "rejected" else "proposed"
        target["decision"] = row["adoption"] = row["verification"]["adoption"] = decision
        row["counter_evidence"] = ["insufficient_semantic_evidence"]
        if fault == "reviewable":
            target["adopted"] = pure["targets"][1]["adopted"] = False
    with duckdb.connect(str(source), read_only=True) as conn:
        audit_relationships(conn, REFERENCES["tpcds"], rel, pure)
    assert target["evidence_status"] == expected
    assert summarize(cases)["checks"]["tpcds"]["A1_candidates"] == expected


def test_hard_gates_cannot_be_skipped(combined):
    report, _ = combined
    cases = deepcopy(report["cases"])
    del cases["tpcds"]
    assert summarize(cases)["status"] == "incomplete"
    cases["star"]["queries"][0]["comparison"]["matched"] = False
    cases["renamed"]["pure_ossie"]["model"]["strict_ossie"] = False
    cases["ambiguous"]["pure_ossie"]["aggregation"]["unsafe_sums"] = {"total": "events.event_id"}
    checks = summarize(cases)["checks"]
    assert checks["star"]["star_reconciled"] == checks["renamed"]["strict_models"] == "failed"
    assert checks["ambiguous"]["A8_safe_sums"] == "failed"


def test_compare_rejects_changed_inputs_and_preserves_gate_failures(combined, tmp_path):
    after, _ = combined
    before = deepcopy(after)
    before["versions"]["engine_sha256"] = "a" * 64
    before["cases"]["star"]["queries"][0]["status"] = "failed"
    before["p0"] = summarize(before["cases"])
    old, new, output = (tmp_path / name for name in ("old.json", "new.json", "diff.md"))
    old.write_text(json.dumps(before))
    new.write_text(json.dumps(after))
    args = ["--before", str(old), "--after", str(new), "--output", str(output), "--check-p0"]
    assert compare.main(args) == 0
    md = output.read_text()
    assert "6/6" in md and "P0 硬性条件 | 失败 | 通过" in md
    assert "AMBIGUOUS_JOIN_PATH" in md and "+100.00" in md
    assert all(t["source_keys"][0] in md for t in after["cases"]["tpcds"]["relationships"]["targets"])
    assert compare.main(["--before", str(new), "--after", str(old), *args[4:]]) == 1
    with pytest.raises(SystemExit):
        compare.main([*args[:4], "--output", str(old)])
    for record, key in (
        (before["versions"], "benchmark_sha256"), (before["versions"], "duckdb"),
        (before["cases"]["star"]["source"], "sha256"),
        (before["cases"]["star"]["source"]["hints"], "sql"),
        (before["cases"]["star"], "manual_interventions"), (before["p0"], "status"),
    ):
        saved, record[key] = record[key], "changed"
        with pytest.raises(ValueError):
            compare.render(before, after)
        record[key] = saved


def test_extension_draft_cannot_stand_in_for_pure_ossie(monkeypatch):
    original = benchmark.cli.main
    monkeypatch.setattr(benchmark, "DAILY", {"star": DAILY["star"]})

    def ignore_mode(args):
        return original([a for a in args if a != "--pure-ossie"])

    monkeypatch.setattr(benchmark.cli, "main", ignore_mode)
    report = benchmark.run()
    case = report["cases"]["star"]
    assert case["query_status"] == "passed" and case["model"]["strict_ossie"]
    assert case["pure_ossie"]["error"] and case["pure_ossie"]["status"] == "failed"
    assert report["p0"]["checks"]["star"]["strict_models"] == report["status"] == "failed"
