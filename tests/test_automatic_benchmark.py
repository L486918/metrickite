"""Run small CLI benchmarks daily, including honest failures and held-out controls."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
import sqlglot

from benchmarks import automatic_modeling as benchmark
from benchmarks.fixtures import DAILY
from benchmarks.references import Edge, Probe, Reference, REFERENCES
from benchmarks.scoring import check_sums, compare_groups, score_relationships


def test_daily_cli_report(tmp_path):
    output = tmp_path / "daily.json"
    assert benchmark.main(["--output", str(output), "--check"]) == 0
    report = json.loads(output.read_text())
    assert report["status"] == "passed"
    assert report["p0"]["status"] == "incomplete" and report["p0"]["missing_cases"] == ["tpcds"]
    assert report["mode"] == "engine_only" and report["versions"]["engine_sha256"]
    star = report["cases"]["star"]
    assert star["status"] == "passed", star
    assert star["source"]["hints"]["constraints"] == {"PRIMARY KEY": 3}
    assert star["model"]["strict_ossie"] and star["manual_interventions"] == 0
    assert star["relationships"]["adoption_precision"]["value"] == 1
    assert star["dimension_reachability"]["numerator"] == 2
    assert star["table_roles"]["accuracy"]["numerator"] == 3
    assert not star["aggregation"]["unsafe_sums"]
    question, = star["queries"]
    assert question["comparison"]["matched"] and question["expected_groups"] == 60
    rows = question["frame"]["rows"]
    assert len(rows) == 60 and any(r[question["group"]] is None for r in rows)

    events = star["execution"]
    assert [e["argv"][0] for e in events[:3]] == ["profile", "scaffold", "validate"]
    assert [e["argv"][0] for e in events[-2:]] == ["explain", "query"]
    assert events[-1]["truncated"] and events[-1]["row_count"] == len(rows)
    assert events[-1]["frame_id"] == question["frame"]["frame_id"]
    for event in events[2:]:
        assert event["model_sha256"] == star["model"]["sha256"]
        assert event["catalog_version"] == star["model"]["catalog_version"]
        assert events[1]["argv"][-1] in event["argv"]

    renamed = report["cases"]["renamed"]
    assert renamed["status"] == "passed", renamed
    assert renamed["relationships"]["candidate_recall"]["denominator"] == 2
    assert renamed["relationships"]["candidate_recall"]["numerator"] == 2
    assert renamed["relationships"]["required_role_recall"]["denominator"] == 1
    assert renamed["relationships"]["required_role_recall"]["numerator"] == 1
    assert renamed["relationships"]["adoption_coverage"]["value"] == 1
    assert renamed["dimension_reachability"]["numerator"] == 2
    assert renamed["queries"][0]["expected_groups"] == 60
    assert renamed["queries"][0]["comparison"]["matched"]
    assert renamed["query_failures"] == 0

    traps = report["cases"]["ambiguous"]
    assert traps["status"] == "passed", traps
    assert traps["relationships"]["candidate_recall"]["status"] == "not_evaluable"
    assert traps["relationships"]["adoption_precision"]["status"] == "not_evaluable"
    assert traps["dimension_reachability"]["value"] is None
    assert traps["queries"][0]["comparison"]["matched"]
    assert traps["relationships"]["incorrect_adoptions"] == traps["model"]["relationship_count"] == 0
    assert traps["checks"]["no_incorrect_adoptions_in_scope"]


def candidate(edge, **extra):
    return dict(from_table=edge.source, from_columns=edge.source_keys,
                to_table=edge.target, to_columns=edge.target_keys, **extra)


def relationship(edge):
    return SimpleNamespace(from_dataset=edge.source, from_columns=edge.source_keys,
                           to_dataset=edge.target, to_columns=edge.target_keys, name="link")


def test_legacy_keys_do_not_supply_missing_sold_roles():
    reference = REFERENCES["tpcds"]
    candidates = [candidate(p.edge, name_score=0, status="low_confidence") for p in reference.probes]
    legacy = score_relationships(reference, candidates, [])
    assert legacy["candidate_key_recall"]["numerator"] == 6
    assert legacy["candidate_recall"]["numerator"] == 3  # only the unqualified item links
    assert legacy["required_role_recall"]["numerator"] == 0
    assert legacy["pending_targets"] == 6 and legacy["adopted_targets"] == 0
    # Preserve the old open-key count, without assigning decisions to a legacy engine.
    assert legacy["target_outcomes"] == legacy["target_decisions"] == {"unevaluated": 6}
    assert legacy["unevaluated_decisions"] == 6
    assert legacy["adoption_precision"]["status"] == "not_evaluable"
    assert all(not t["candidates"][0]["role_reported"] for t in legacy["targets"])

    candidates[1]["name_evidence"] = {"role": "sold"}
    candidates[3]["name_evidence"] = {"role": "ship"}
    outside = Edge("inventory", ("inv_item_sk",), "item", ("i_item_sk",))
    candidates.append(candidate(outside))
    accepted = [relationship(t.edge) for t in reference.probes] + [relationship(outside)]
    scored = score_relationships(reference, candidates, accepted)
    assert scored["candidate_recall"]["numerator"] == 4
    assert scored["required_role_recall"]["numerator"] == 1
    assert scored["unevaluated_adoptions"] == scored["unevaluated_candidates"] == 1
    assert scored["adoption_precision"]["denominator"] == 6
    assert scored["adoption_coverage"]["numerator"] == scored["adoption_precision"]["numerator"] == 4
    assert scored["incorrect_adoptions"] == 2


def test_direction_complete_key_pairs_and_rejections():
    edge = Edge("lines", ("a", "b"), "sku", ("x", "y"))
    reference = Reference({}, [Probe(edge, "brand")], [])
    wrong = [
        Edge("sku", ("x", "y"), "lines", ("a", "b")),
        Edge("lines", ("a",), "sku", ("x",)),
        Edge("lines", ("a", "b"), "sku", ("y", "x")),
    ]
    candidates = [candidate(e) for e in wrong] + [candidate(edge, adoption="rejected")]
    result = score_relationships(reference, candidates, [relationship(e) for e in wrong])
    assert result["candidate_recall"]["value"] == 0
    assert result["incorrect_adoptions"] == 3
    equivalent = Edge("lines", ("b", "a"), "sku", ("y", "x"))
    result = score_relationships(reference, [candidate(edge), candidate(equivalent)], [relationship(equivalent)])
    assert result["candidate_recall"]["numerator"] == result["adoption_coverage"]["numerator"] == 1


def test_aggregate_safety_checks_columns_instead_of_metric_names():
    expressions = {
        "a": "SUM(product_sk)", "b": "SUM(calendar_year)", "c": "SUM(ticket_number)",
        "total_sku_id": "SUM(amount)", "orders": "COUNT(order_id)",
    }
    metrics = {name: SimpleNamespace(root_dataset="sales", ast=sqlglot.parse_one(sql, read="duckdb"))
               for name, sql in expressions.items()}
    result = check_sums(SimpleNamespace(metrics=metrics), {("sales", "ticket_number")})
    assert result["unsafe_sums"] == {
        "a": "sales.product_sk", "b": "sales.calendar_year", "c": "sales.ticket_number",
    }
    assert result["unsafe_rate"]["value"] == 3 / 5


def test_reconciliation_catches_offsetting_errors_missing_groups_and_nulls():
    result = compare_groups([(None, 2), ("a", 6), ("b", 1)], [(None, 3), ("a", 5), ("c", 1)])
    assert not result["matched"] and result["missing"] == ["b"] and result["extra"] == ["c"]
    assert [d["delta"] for d in result["differences"]] == ["1.00", "-1.00"]
    assert compare_groups([(None, 1.235)], [(None, 1.24)])["matched"]
    assert not compare_groups([], [])["matched"]
    with pytest.raises(ValueError, match="Duplicate group"):
        compare_groups([("a", 5)], [("a", 2), ("a", 3)])


@pytest.mark.parametrize("fault", ["scaffold", "draft", "catalog"])
def test_failed_stage_or_model_substitution_stops_queries(monkeypatch, tmp_path, fault):
    original = benchmark.cli.main
    monkeypatch.setattr(benchmark, "DAILY", {"star": DAILY["star"]})

    def changed_cli(args):
        if fault == "scaffold" and args[0] == "scaffold":
            print(json.dumps({"ok": False, "code": "OLD_VERSION_FAILURE"}))
            return 1
        if fault == "catalog" and args[0] == "explain":
            print(json.dumps({"ok": True, "catalog_version": "other"}))
            return 0
        rc = original(args)
        if fault == "draft" and args[0] == "explain":
            model = Path(args[args.index("--model") + 1])
            model.chmod(0o600)
            model.write_bytes(model.read_bytes() + b"\n")
        return rc

    monkeypatch.setattr(benchmark.cli, "main", changed_cli)
    output = tmp_path / "failed.json"
    assert benchmark.main(["--output", str(output), "--check"]) == 1
    result = json.loads(output.read_text())["cases"]["star"]
    assert result["status"] == "failed" and result["query_status"] == "not_run"
    assert not result["execution"][-1]["ok"] and result["error"]
    assert all(event["argv"][0] != "query" for event in result["execution"])


def test_external_snapshot_is_read_only_and_report_survives_wrong_schema(tmp_path):
    source = tmp_path / "external.duckdb"
    with duckdb.connect(str(source)) as conn:
        conn.execute(DAILY["star"])
    before = benchmark.digest(source)
    report = benchmark.run(source)
    case = report["cases"]["tpcds"]
    assert case["source"]["sha256"] == before == benchmark.digest(source)
    assert str(source) not in json.dumps(report)
    assert report["status"] == "failed" and case["query_failures"] == 3
    assert case["relationships"]["candidate_recall"]["denominator"] == 6
    assert case["table_roles"]["accuracy"]["denominator"] == 24
    assert report["p0"]["checks"]["tpcds"]["A1_physical_tables"] == "failed"
    assert report["p0"]["checks"]["tpcds"]["A1_candidates"] == "failed"
    with pytest.raises(SystemExit):
        benchmark.main(["--tpcds", str(source), "--output", str(source)])
    assert benchmark.digest(source) == before


@pytest.mark.parametrize(("code", "status"), [
    ("AMBIGUOUS_JOIN_PATH", "ambiguous"),
    ("DIMENSION_UNREACHABLE", "unreachable"),
])
def test_path_diagnostics_survive_cli_failure(monkeypatch, code, status):
    original = benchmark.cli.main
    monkeypatch.setattr(benchmark, "DAILY", {"star": DAILY["star"]})
    diagnostics = {"code": code, "candidates": ["one", "two"], "repair_hint": "inspect paths"}

    def rejected_plan(args):
        if args[0] in {"explain", "query"}:
            print(json.dumps({"ok": False, **diagnostics}))
            return 1
        return original(args)

    monkeypatch.setattr(benchmark.cli, "main", rejected_plan)
    case = benchmark.run()["cases"]["star"]
    assert case["status"] == "failed" and case["query_failures"] == 1
    assert case["dimension_reachability"]["path_counts"] == {status: 2}
    assert case["dimension_reachability"]["numerator"] == 0
    query, = case["queries"]
    for event in [*case["dimensions"], query, query["explain_diagnostics"], *case["execution"][3:]]:
        assert event["path_status"] == status
        assert all(event[k] == v for k, v in diagnostics.items())
        assert "--explicit-paths" not in event.get("argv", [])
