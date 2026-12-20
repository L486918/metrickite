"""Read-only relationship checks and sample boundaries exposed via the CLI."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from metrickite import cli
from metrickite.modeling import profile_datasource, scaffold_ossie_model, verify_relationship


def _check(capsys, path, source, source_keys, target, target_keys, *, rc=0):
    code = cli.main([
        "verify-relationship", str(path),
        "--from-table", source, "--from-columns", source_keys,
        "--to-table", target, "--to-columns", target_keys,
    ])
    assert code == rc
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is (rc == 0)
    return result


def _edge(report, column, target):
    return next(
        r for r in report["candidate_relationships"]
        if r["from_table"] == "fact_sales" and r["from_column"] == column and r["to_table"] == target
    )


def test_large_items_and_sparse_calendar(capsys, tmp_path: Path):
    db = tmp_path / "sales.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE dim_item(item_id INTEGER PRIMARY KEY, valid_from DATE);
            INSERT INTO dim_item SELECT i, DATE '2000-01-01' FROM range(1800) r(i);
            CREATE TABLE dim_day(day_id INTEGER PRIMARY KEY, d DATE);
            INSERT INTO dim_day SELECT i, DATE '1900-01-01' + i::INT FROM range(73049) r(i);
            CREATE TABLE fact_sales AS
                SELECT i % 1800 AS item_id, 40000 + i % 2 AS day_id FROM range(3600) r(i);
        """)

    before = db.stat().st_mtime_ns
    # A second connection must use the same read-only configuration.
    with duckdb.connect(str(db), read_only=True):
        assert cli.main(["profile", str(db), "--sample-limit", "1000"]) == 0
        profile = json.loads(capsys.readouterr().out)
        assert profile["profiling_stats"]["sample_limit"] == 1000
        item = _edge(profile, "item_id", "dim_item")
        assert item["sample_limit"] == item["sampled_distinct"] == 1000
        assert item["sample_truncated"] is True
        assert item["source_distinct"] == item["target_distinct"] == 1800
        assert item["matched_distinct"] == item["containment_denominator"] == 1000
        assert item["containment"] == 1
        assert item["reverse_coverage_kind"] == "lower_bound"
        assert item["reverse_coverage_denominator"] == 1800
        assert item["reverse_coverage"] == pytest.approx(1000 / 1800)
        assert item["verification"]["reverse_coverage"] == 1
        assert item["verification"]["matched_distinct"] == 1800
        assert item["verification"]["reverse_coverage_kind"] == "exact"

        day = _edge(profile, "day_id", "dim_day")
        assert day["sample_truncated"] is False
        assert day["reverse_coverage_kind"] == "exact"
        assert day["reverse_coverage"] == pytest.approx(2 / 73049)
        assert day["verification_status"] == "passed"
        assert day["status"] == item["status"] == "recommended"
        tiny = profile_datasource(db, sample_limit=1)
        for col, target, reference in (("day_id", "dim_day", day), ("item_id", "dim_item", item)):
            edge = _edge(tiny, col, target)
            assert edge["sample_truncated"] is True
            assert edge["status"] == reference["status"]
            assert edge["confidence"] == reference["confidence"]
            result = _check(capsys, db, "fact_sales", col, target, col)
            assert result["adoption"] == "proposed"
            assert result["verification_status"] == "passed"
            assert result["match_rate"] == 1
            assert result["rows_before_join"] == result["rows_after_join"] == 3600
    assert db.stat().st_mtime_ns == before


def test_composite_key_counts_nulls_orphans_and_distinct_matches(capsys, tmp_path: Path):
    db = tmp_path / "pair.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE SCHEMA inventory;
            CREATE TABLE inventory.items (tenant INTEGER, sku INTEGER, PRIMARY KEY(tenant, sku));
            INSERT INTO inventory.items VALUES (1, 2), (2, 1), (3, 2);
            CREATE TABLE sales (account INTEGER, product INTEGER);
            INSERT INTO sales VALUES (1, 2), (1, 2), (2, 1), (2, 2),
                                     (1, NULL), (NULL, 1), (NULL, NULL);
        """)
    result = _check(capsys, db, "sales", "product, account", "inventory.items", "sku,tenant")
    assert result["target_key_covered"] is True
    assert result["target_unique"] is True
    assert result["source_null_rows"] == 3
    assert result["source_distinct"] == result["target_distinct"] == 3
    assert result["orphan_rows"] == result["orphan_distinct"] == 1
    assert result["matched_rows"] == 3
    assert result["match_rate_denominator"] == 4
    assert result["match_rate"] == 0.75
    assert result["matched_distinct"] == 2
    assert result["containment_denominator"] == result["reverse_coverage_denominator"] == 3
    assert result["containment"] == result["reverse_coverage"] == pytest.approx(2 / 3)
    assert result["rows_before_join"] == result["rows_after_join"] == 7
    assert result["adoption"] == "proposed"
    assert "unmatched_source_keys" in result["reasons"]

    # Today the tenant happens to be unique. It still omits part of the primary key.
    partial = _check(capsys, db, "sales", "account", "items", "tenant")
    assert partial["target_unique"] is True and partial["target_key_covered"] is False
    assert partial["adoption"] == "rejected"
    assert "incomplete_target_key" in partial["reasons"]
    assert not any(edge["to_table"] == "items" for edge in profile_datasource(db)["candidate_relationships"])


def test_duplicate_keys_do_not_inflate_match_rate(capsys, tmp_path: Path):
    db = tmp_path / "duplicate.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE sales AS SELECT * FROM (VALUES (1,1), (1,1), (1,2), (1,NULL)) t(a,b);
            CREATE TABLE items AS SELECT * FROM (VALUES (1,1), (1,1), (1,1), (1,2), (NULL,1)) t(a,b);
        """)
    result = _check(capsys, db, "sales", "a,b", "items", "a,b")
    assert result["match_rate"] == result["containment"] == 1
    assert result["matched_rows"] == result["match_rate_denominator"] == 3
    assert result["orphan_rows"] == 0 and result["source_null_rows"] == 1
    assert result["target_unique"] is False
    assert result["target_null_rows"] == 1 and result["target_duplicate_rows"] == 2
    assert result["rows_before_join"] == 4
    assert result["rows_after_join"] == 8
    assert result["row_count_delta"] == 4
    assert result["verification_status"] == "failed" and result["adoption"] == "rejected"
    assert {"duplicate_target_key", "join_fanout", "null_target_key"} <= set(result["reasons"])


def test_rare_duplicate_does_not_round_to_unique(capsys, tmp_path: Path):
    db = tmp_path / "rare.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE VIEW dim_product AS
                SELECT i AS product_id FROM range(2000001) r(i) UNION ALL SELECT 2000000;
            CREATE TABLE fact_sales AS SELECT 1::BIGINT AS product_id;
        """)
    result = _check(capsys, db, "fact_sales", "product_id", "dim_product", "product_id")
    assert result["target_unique"] is False
    assert result["target_duplicate_rows"] == 1
    assert result["match_rate"] == 1 and result["row_count_delta"] == 0
    assert result["adoption"] == "rejected"
    report = profile_datasource(db)
    edge = _edge(report, "product_id", "dim_product")
    assert edge["adoption"] == "rejected"
    assert "duplicate_target_key" in edge["counter_evidence"]
    assert edge["verification"]["target_duplicate_rows"] == 1
    assert edge["verification"]["target_unique"] is False
    assert not scaffold_ossie_model(report, min_rel_confidence=0).get("relationships")


def test_sample_cannot_promote_a_poor_full_match(tmp_path: Path):
    db = tmp_path / "biased.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE fact_sales AS SELECT i % 100 AS item_id FROM range(200) r(i);
            CREATE TABLE dim_item AS SELECT i AS item_id FROM range(70) r(i);
        """)
    # A single sampled key can only give 0% or 100%. Both outcomes must defer
    # to the actual 70% match, which is below the discovery threshold.
    edge = _edge(profile_datasource(db, sample_limit=1), "item_id", "dim_item")
    assert edge["verification"]["orphan_rows"] == 60
    assert edge["verification"]["containment"] == pytest.approx(0.7)
    assert edge["verification_status"] == "failed"
    assert edge["status"] != "recommended"


def test_manual_candidate_without_sql_and_empty_evidence(capsys, tmp_path: Path):
    db = tmp_path / "opaque.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE x(a INTEGER);
            INSERT INTO x VALUES (1), (2), (NULL);
            CREATE TABLE y(b INTEGER);
            INSERT INTO y VALUES (1), (2);
            CREATE TABLE z(b INTEGER);
            CREATE TABLE n(a INTEGER);
            INSERT INTO n VALUES (NULL);
        """)
    match = verify_relationship(db, from_table="x", from_columns=["a"], to_table="y", to_columns=["b"])
    assert match["verification_status"] == "passed" and match["adoption"] == "proposed"
    assert match["target_key_covered"] is None
    assert match["match_rate"] == 1 and match["source_null_rows"] == 1
    for table, col in [("z", "b"), ("n", "a")]:
        source = _check(capsys, db, table, col, "y", "b")
        assert source["match_rate"] is None and source["containment"] is None
        assert source["verification_status"] == "pending" and source["adoption"] == "proposed"
        target = _check(capsys, db, "x", "a", table, col)
        assert target["reverse_coverage"] is None and target["target_unique"] is not True
        assert target["verification_status"] == "pending" and target["adoption"] == "proposed"


def test_files_quoted_identifiers_and_invalid_keys(capsys, tmp_path: Path):
    data = tmp_path / "shop's data"
    data.mkdir()
    (data / "order.csv").write_text('group,"a""b",label\n1,2,item\n1,2,other\n')
    (data / "lookup.csv").write_text("group,id\n1,2\n")
    files = {p: p.read_bytes() for p in data.iterdir()}
    result = _check(capsys, data, "order", 'group,a"b', "lookup", "group,id")
    assert result["source_type"] == "files" and result["matched_rows"] == 2
    for source, source_keys, target_keys, code in [
        ("missing", "group", "group", "RELATIONSHIP_TABLE_NOT_FOUND"),
        ("order", "label", "id", "RELATIONSHIP_TYPE_MISMATCH"),
        ("order", "group", "id,group", "RELATIONSHIP_KEY_MISMATCH"),
        ("order", "group,", "id,group", "INVALID_RELATIONSHIP_COLUMNS"),
        ("order", "group,group", "id,group", "INVALID_RELATIONSHIP_COLUMNS"),
        ("order", 'group,a"b', "id,id", "INVALID_RELATIONSHIP_COLUMNS"),
        ("order", 'group,a"b', "group,bad", "RELATIONSHIP_COLUMN_NOT_FOUND"),
        ("order", 'group"; DROP TABLE lookup; --', "id", "RELATIONSHIP_COLUMN_NOT_FOUND"),
    ]:
        error = _check(capsys, data, source, source_keys, "lookup", target_keys, rc=1)
        assert error["code"] == code and error["verification_status"] == "pending"
        assert error["adoption"] == "proposed"
    assert files == {p: p.read_bytes() for p in data.iterdir()}
    assert cli.main(["profile", str(data), "--sample-limit", "0"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
