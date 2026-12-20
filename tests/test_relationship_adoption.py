"""Regression tests for adoption, separate from discovery ranking and standalone verification."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from metrickite import (
    load_catalog_from_yaml,
    profile_datasource,
    scaffold_ossie_model,
    scaffold_ossie_yaml,
)


def _profile(tmp_path: Path, schema: str, joins: str = "", **options):
    path = tmp_path / "example.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(schema)
    if joins:
        (tmp_path / "example.sql").write_text(joins, encoding="utf-8")
    return profile_datasource(path, sql_dir=tmp_path, **options)


def _edge(report, column, table, target_key=None, *, source="fact_events"):
    matches = [
        edge for edge in report["candidate_relationships"]
        if (edge["from_table"], edge["from_column"], edge["to_table"]) == (source, column, table)
        and (target_key is None or edge["to_column"] == target_key)
    ]
    assert len(matches) == 1
    return matches[0]


def _force(edge):
    edge.update(status="recommended", confidence=1.0, gate3_compatible=True,
                adoption="verified", confirmed=True, force=True)


def _no_joins(report):
    for pure in (True, False):
        model = scaffold_ossie_model(report, pure_ossie=pure, min_rel_confidence=0)
        assert not model.get("relationships")


def test_rejections_cover_collision_fanout_and_an_accidentally_unique_key_part(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_zone(zone_id INTEGER PRIMARY KEY);
        INSERT INTO dim_zone VALUES (1), (2);
        CREATE TABLE dim_flag AS SELECT * FROM (VALUES (10), (10), (11)) v(flag_id);
        CREATE TABLE dim_plan(plan_id INTEGER, version INTEGER, PRIMARY KEY(plan_id, version));
        INSERT INTO dim_plan VALUES (20, 1), (21, 2);
        CREATE TABLE fact_events AS
            SELECT i % 2 + 1 AS batch_id, i % 2 + 10 AS flag_id, i % 2 + 20 AS plan_id
            FROM range(10) t(i);
    """)
    collision = _edge(report, "batch_id", "dim_zone")
    duplicate = _edge(report, "flag_id", "dim_flag")
    partial = _edge(report, "plan_id", "dim_plan", "plan_id")
    assert collision["containment"] == 1
    assert "insufficient_semantic_evidence" in collision["counter_evidence"]
    assert duplicate["verification"]["row_count_delta"] == 5
    assert {"duplicate_target_key", "join_fanout"} <= set(duplicate["counter_evidence"])
    assert partial["verification"]["target_unique"] is True
    assert "incomplete_target_key" in partial["counter_evidence"]
    for edge in (collision, duplicate, partial):
        assert edge["adoption"] == "rejected"
        assert edge["supporting_evidence"] and edge["next_step"]
        _force(edge)
    _no_joins(report)


def test_ambiguous_even_with_unequal_scores_and_reordered_candidates(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_vendors(id INTEGER PRIMARY KEY);
        CREATE TABLE dim_staff(id INTEGER PRIMARY KEY);
        INSERT INTO dim_vendors VALUES (1), (2);
        INSERT INTO dim_staff VALUES (1), (2);
        CREATE TABLE fact_events(actor INTEGER REFERENCES dim_vendors(id), amount DOUBLE);
        INSERT INTO fact_events VALUES (1, 10), (2, 8), (1, 5);
    """, "SELECT * FROM fact_events e JOIN dim_staff s ON e.actor = s.id")
    preferred = _edge(report, "actor", "dim_vendors")
    other = _edge(report, "actor", "dim_staff")
    assert preferred["confidence"] > other["confidence"] >= 0.7
    assert preferred["status"] == "recommended"
    assert any(q["field"] == "actor" for q in report["clarification_questions"])
    for edge in (preferred, other):
        assert edge["verification_status"] == "passed"
        assert edge["adoption"] == edge["verification"]["adoption"] == "ambiguous"
        assert "competing_targets" in edge["counter_evidence"]
    _no_joins(report)
    # Hiding the competitor behind a threshold or changing its stored decision
    # cannot turn the first entry into a safe default.
    _force(preferred)
    other.update(confidence=0.01, adoption="rejected")
    for _ in range(2):
        assert not scaffold_ossie_model(report, min_rel_confidence=0.99).get("relationships")
        report["candidate_relationships"].reverse()
    _force(other)
    _no_joins(report)


def test_one_source_cannot_pick_between_two_keys_of_the_same_dimension(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_person(id INTEGER PRIMARY KEY, badge INTEGER UNIQUE);
        INSERT INTO dim_person VALUES (1, 2), (2, 1);
        CREATE TABLE fact_events AS SELECT i%2+1 AS person_id FROM range(10) t(i);
    """, """
        SELECT * FROM fact_events e JOIN dim_person p ON e.person_id = p.id;
        SELECT * FROM fact_events e JOIN dim_person p ON e.person_id = p.badge;
    """)
    for target in ("id", "badge"):
        assert _edge(report, "person_id", "dim_person", target)["adoption"] == "ambiguous"
    _no_joins(report)


@pytest.mark.parametrize("pure", [False, True])
def test_distinct_roles_survive_json_roundtrip_and_strict_loading(tmp_path, pure):
    report = _profile(tmp_path, """
        CREATE TABLE dim_day(day_id INTEGER PRIMARY KEY, calendar_day DATE);
        INSERT INTO dim_day VALUES (1, '2020-12-31'), (2, '2021-01-01');
        CREATE TABLE fact_events(sold_day_id INTEGER, ship_day_id INTEGER, amount DOUBLE);
        INSERT INTO fact_events VALUES (1, 2, 10), (2, NULL, 11), (2, 2, 12);
    """, sample_limit=1)
    sold = _edge(report, "sold_day_id", "dim_day")
    shipped = _edge(report, "ship_day_id", "dim_day")
    assert sold["sample_truncated"] and shipped["verification"]["source_null_rows"] == 1
    for edge in (sold, shipped):
        assert edge["adoption"] == edge["verification"]["adoption"] == "verified"
        assert edge["counter_evidence"] == [] and edge["supporting_evidence"]
    counts = report["profiling_stats"]["adoption_counts"]
    assert counts["verified"] == 2 and sum(counts.values()) == len(report["candidate_relationships"])
    report = json.loads(json.dumps(report))
    before = json.dumps(report)
    text = scaffold_ossie_yaml(report, pure_ossie=pure)
    assert before == json.dumps(report)
    catalog = load_catalog_from_yaml(text, strict_ossie=True)
    assert set(catalog.relationships) == {
        "fact_events_sold_day_id_to_dim_day", "fact_events_ship_day_id_to_dim_day"
    }
    assert ("nonportable_extensions" not in text) == pure
    assert not any(field in text for field in (
        "adoption", "confidence", "containment", "supporting_evidence", "verification"
    ))


def test_orphan_is_still_recommended_but_requires_repair(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_site AS SELECT i AS site_id FROM range(99) t(i);
        CREATE TABLE fact_events AS SELECT i AS site_id, 1.0 AS amount FROM range(100) t(i);
    """, sample_limit=1)
    edge = _edge(report, "site_id", "dim_site")
    assert edge["status"] == "recommended" and edge["verification_status"] == "failed"
    assert edge["verification"]["orphan_rows"] == 1
    assert edge["adoption"] == "proposed" and "unmatched_source_keys" in edge["counter_evidence"]
    _force(edge)
    edge["verification_status"] = edge["verification"]["verification_status"] = "passed"
    edge["verification"]["reasons"] = []
    _no_joins(report)


def test_provenance_and_named_string_references_survive_without_weak_integer_fallback(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_users(user_id INTEGER PRIMARY KEY, country VARCHAR);
        INSERT INTO dim_users VALUES (1, 'US'), (2, 'UK'), (3, 'UK');
        CREATE TABLE dim_regions(country VARCHAR, region VARCHAR);
        INSERT INTO dim_regions VALUES ('US', 'North'), ('UK', 'West');
        CREATE TABLE dim_agents(id INTEGER PRIMARY KEY);
        INSERT INTO dim_agents VALUES (4), (5);
        CREATE TABLE dim_code(x INTEGER PRIMARY KEY);
        INSERT INTO dim_code VALUES (7), (8);
        CREATE TABLE fact_events AS
            SELECT i%3+1 AS buyer_uid, i%2+4 AS u, i%2+7 AS x FROM range(12) t(i);
    """, "SELECT * FROM fact_events e JOIN {{ ref('dim_agents') }} a ON e.u = a.id")
    assert _edge(report, "buyer_uid", "dim_users")["adoption"] == "verified"
    assert _edge(report, "country", "dim_regions", source="dim_users")["adoption"] == "verified"
    dbt = _edge(report, "u", "dim_agents")
    assert dbt["adoption"] == "verified" and dbt["lineage_sources"] == ["dbt"]
    weak = _edge(report, "x", "dim_code")
    assert weak["adoption"] == "proposed" and weak["verification_status"] == "pending"
    _force(weak)
    assert {r["from_columns"][0] for r in scaffold_ossie_model(report, min_rel_confidence=0)["relationships"]} == {
        "buyer_uid", "country", "u",
    }


def test_fact_targets_and_all_edges_of_a_dimension_cycle_are_rejected(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE fact_orders(order_id INTEGER PRIMARY KEY, amount DOUBLE);
        INSERT INTO fact_orders VALUES (100, 11), (101, 12);
        CREATE TABLE fact_events AS SELECT i%2 + 100 AS order_id FROM range(8) t(i);
        CREATE TABLE dim_route(route_id INTEGER PRIMARY KEY, depot_id INTEGER);
        CREATE TABLE dim_depot(depot_id INTEGER PRIMARY KEY, route_id INTEGER);
        INSERT INTO dim_route VALUES (1, 11), (2, 11);
        INSERT INTO dim_depot VALUES (11, 1), (12, 1);
    """)
    fact = _edge(report, "order_id", "fact_orders")
    assert fact["adoption"] == "rejected" and "target_not_dimension" in fact["counter_evidence"]
    _force(fact)
    for source, column, target in (
        ("dim_route", "depot_id", "dim_depot"), ("dim_depot", "route_id", "dim_route"),
    ):
        edge = _edge(report, column, target, column, source=source)
        assert edge["verification_status"] == "passed"
        assert edge["adoption"] == "rejected" and "dimension_cycle" in edge["counter_evidence"]
        _force(edge)
    _no_joins(report)


def test_stale_or_forged_recommendations_cannot_replace_evidence(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_region(region_id INTEGER PRIMARY KEY);
        INSERT INTO dim_region VALUES (1), (2);
        CREATE TABLE fact_events AS SELECT i%2+1 AS region_id FROM range(8) t(i);
    """)
    original = _edge(report, "region_id", "dim_region")
    assert original["adoption"] == "verified"
    assert len(scaffold_ossie_model(report)["relationships"]) == 1
    for change in (
        lambda e: e.pop("adoption"),
        lambda e: e.update(adoption="proposed"),
        lambda e: e.update(verification=None),
        lambda e: e.update(verification_status="pending"),
        lambda e: e.update(name_evidence={}, name_score=1),
        lambda e: e.update(cardinality="OneToMany"),
        lambda e: e["verification"].update(adoption="rejected"),
        lambda e: e["verification"].update(target_key_covered=None),
        lambda e: e["verification"].update(verification_status="pending"),
        lambda e: e["verification"].update(from_columns=["different_key"]),
        lambda e: e["verification"].pop("rows_after_join"),
        lambda e: e["verification"].update(row_count_delta=1),
        lambda e: e["verification"].update(target_unique=False),
        lambda e: e["verification"].update(target_key_covered=False),
        lambda e: e["verification"].update(target_duplicate_rows=1),
        lambda e: e["verification"].update(matched_rows=7),
    ):
        edge = json.loads(json.dumps(original))
        _force(edge)
        change(edge)
        _no_joins({**report, "candidate_relationships": [edge]})

    target = next(t for t in report["tables"] if t["name"] == "dim_region")
    target["candidate_primary_keys"] = []
    _no_joins(report)
    target["candidate_primary_keys"] = [
        {"columns": ["region_id", "version"], "source": "declared_constraint"},
        {"columns": ["region_id"], "source": "inferred_unique_column"},
    ]
    _no_joins(report)


def test_composite_declaration_is_a_lead_even_when_column_names_differ(tmp_path):
    report = _profile(tmp_path, """
        CREATE TABLE dim_codes(a INTEGER, b INTEGER, PRIMARY KEY (a, b));
        INSERT INTO dim_codes VALUES (1, 10), (2, 20);
        CREATE TABLE fact_events(x INTEGER, y INTEGER, FOREIGN KEY(x, y) REFERENCES dim_codes(a, b));
        INSERT INTO fact_events VALUES (1, 10), (2, 20), (2, 20);
    """)
    for source, target in (("x", "a"), ("y", "b")):
        edge = _edge(report, source, "dim_codes", target)
        assert not edge["is_declared_fk"] and edge["is_composite_fk_part"]
        assert edge["adoption"] == "rejected"
        assert "incomplete_target_key" in edge["counter_evidence"]
    _no_joins(report)
