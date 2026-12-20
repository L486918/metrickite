"""End-to-end checks for evidence exposed by profile_datasource."""

from pathlib import Path

import duckdb
import pytest

from metrickite import profile_datasource, scaffold_ossie_model
from metrickite.errors import ExecutionError, SemanticValidationError


@pytest.mark.parametrize("pure", [True, False])
def test_scaffold_does_not_assign_a_role_by_table_size(tmp_path, pure):
    db = tmp_path / "unknown.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE dim_tier (id INTEGER PRIMARY KEY, label VARCHAR);
            INSERT INTO dim_tier VALUES (1, 'basic'), (2, 'pro');
            CREATE TABLE mystery AS SELECT i % 7 AS x FROM range(1000) t(i);
        """)
    report = profile_datasource(db)
    assert {t["name"]: t["role_hint"] for t in report["tables"]} == {
        "dim_tier": "dim", "mystery": "unknown"
    }
    with pytest.raises(SemanticValidationError) as exc:
        scaffold_ossie_model(report, pure_ossie=pure)
    assert exc.value.code == "NO_FACT_DATASET"
    assert exc.value.repair_hint
    with duckdb.connect(str(db)) as conn:
        conn.execute("CREATE TABLE fact_orders AS SELECT 1 AS order_id, 1.25 AS amount")
    report = profile_datasource(db)
    draft = scaffold_ossie_model(report, pure_ossie=pure)
    assert {ds["name"] for ds in draft["datasets"]} == {"dim_tier", "fact_orders"}
    deferred = [q["table"] for q in report["clarification_questions"] if q["category"] == "table_role"]
    assert deferred == ["mystery"]


def test_one_table_profile_keeps_inventory_names_and_reads_only_the_requested_table(tmp_path):
    db = tmp_path / "inventory.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE SCHEMA west;
            CREATE SCHEMA east;
            CREATE TABLE west.events(event_id INTEGER PRIMARY KEY, amount DECIMAL(9, 2));
            INSERT INTO west.events VALUES (1, 2.25), (2, 3.50);
            CREATE TABLE east.events(id INTEGER);
            CREATE VIEW unavailable AS SELECT error('must not scan this view') AS problem;
        """)
    for name in ("west.events", "west_events"):
        profile = profile_datasource(db, table=name)
        assert profile["profiling_stats"]["tables_profiled"] == 1
        table, = profile["tables"]
        assert (table["name"], table["source"], table["row_count"]) == ("west_events", "west.events", 2)
        assert table["candidate_primary_keys"][0]["columns"] == ["event_id"]
        assert not profile["candidate_relationships"]

    with pytest.raises(ExecutionError) as exc:
        profile_datasource(db, table="events")
    assert exc.value.code == "DATASOURCE_TABLE_NOT_FOUND"
    assert set(exc.value.candidates) == {"west_events", "east_events"}


def _candidate(profile, source, column, target, key):
    matches = [
        edge for edge in profile["candidate_relationships"]
        if (edge["from_table"], edge["from_column"], edge["to_table"], edge["to_column"])
        == (source, column, target, key)
    ]
    assert len(matches) == 1
    return matches[0]


def test_join_provenance_is_kept_per_pair_and_not_counted_twice(tmp_path: Path):
    db = tmp_path / "examples.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE dim_teams(id INTEGER PRIMARY KEY)")
        con.execute("INSERT INTO dim_teams SELECT i FROM range(200) r(i)")
        con.execute("""
            CREATE TABLE fct_visits(
                event_id INTEGER PRIMARY KEY,
                a INTEGER REFERENCES dim_teams(id), b INTEGER, c INTEGER, d INTEGER
            )
        """)
        con.execute("INSERT INTO fct_visits SELECT i, i%6, i%6, i%6, i%6 FROM range(30) r(i)")

    sql = tmp_path / "examples.sql"
    sql.write_text("""
        SELECT * FROM fct_visits v JOIN dim_teams t ON v.b = t.id;
        SELECT * FROM {{ source('raw', 'fct_visits') }} v
          JOIN {{ ref('dim_teams') }} t ON t.id = v.c;
        SELECT * FROM fct_visits v JOIN dim_teams t ON v.d = t.id;
        SELECT * FROM fct_visits v JOIN {{ ref('dim_teams') }} t ON v.d = t.id;
    """, encoding="utf-8")
    profile = profile_datasource(db, sql_dir=tmp_path)
    a, b, c, d = (_candidate(profile, "fct_visits", col, "dim_teams", "id") for col in "abcd")
    assert a["is_declared_fk"] and a["lineage_sources"] == []
    assert not any(edge["is_declared_fk"] for edge in (b, c, d))
    assert b["lineage_sources"] == ["sql"]
    assert c["lineage_sources"] == ["dbt"]
    assert d["lineage_sources"] == ["dbt", "sql"]
    assert b["confidence"] == c["confidence"] == d["confidence"]
    assert "sql_lineage_join" in c["signals"]  # Existing clients still get the general signal.


@pytest.mark.parametrize("prefix, suffix", [("ax", "rid"), ("bk", "token")])
def test_roles_survive_renaming_with_sparse_dates(tmp_path: Path, prefix: str, suffix: str):
    db = tmp_path / "dispatch.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute(f"""
            CREATE TABLE day_lookup(
                zz_day_{suffix} INTEGER PRIMARY KEY, zz_date DATE, zz_year INTEGER
            );
            INSERT INTO day_lookup
            SELECT i, DATE '2020-01-01' + i::INT, 2020 FROM range(366) r(i);
            CREATE TABLE dim_asset(
                uu_asset_{suffix} INTEGER PRIMARY KEY, uu_label VARCHAR, uu_valid_from DATE
            );
            INSERT INTO dim_asset SELECT i, 'asset-' || i, DATE '2019-01-01' FROM range(10) r(i);
            CREATE TABLE fct_dispatch AS SELECT
                i AS {prefix}_event_{suffix},
                i % 10 AS {prefix}_asset_{suffix},
                i % 5 AS {prefix}_sold_day_{suffix},
                i % 5 + 1 AS {prefix}_ship_day_{suffix},
                5.0 AS {prefix}_amount
            FROM range(60) r(i)
        """)

    profile = profile_datasource(db, sample_limit=3)
    for entity, role in (("day", "sold"), ("day", "ship"), ("asset", None)):
        source_key = "_".join(s for s in (prefix, role, entity, suffix) if s)
        target_key = ("zz_day_" if entity == "day" else "uu_asset_") + suffix
        target = "day_lookup" if entity == "day" else "dim_asset"
        edge = _candidate(profile, "fct_dispatch", source_key, target, target_key)
        assert edge["name_score"] > 0
        assert edge["name_evidence"]["role"] == role
        assert edge["verification_status"] == "passed"
        assert edge["status"] == "recommended"
        assert not edge["is_declared_fk"] and not edge["lineage_sources"]


def test_distinct_entities_with_the_same_short_name_are_not_merged(tmp_path: Path):
    db = tmp_path / "zones.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE dim_vendor_zone(vz_zone_ref INTEGER PRIMARY KEY, vz_label VARCHAR);
            CREATE TABLE dim_client_zone(cz_zone_ref INTEGER PRIMARY KEY, cz_label VARCHAR);
            INSERT INTO dim_vendor_zone SELECT i, 'vendor' FROM range(12) r(i);
            INSERT INTO dim_client_zone SELECT i, 'client' FROM range(24) r(i);
            CREATE TABLE fct_events AS SELECT i AS e_id, i%12 AS e_zone_ref,
                4.2 AS e_amount FROM range(60) r(i)
        """)
    profile = profile_datasource(db)
    # A unique key on one dimension is also a subset of the other dimension.
    # Neither the fact's generic reference nor this subset establishes a link.
    for source, column in (("fct_events", "e_zone_ref"), ("dim_vendor_zone", "vz_zone_ref")):
        edge = _candidate(profile, source, column, "dim_client_zone", "cz_zone_ref")
        assert "ambiguous_target" in edge["name_evidence"]["conflicts"]
        assert edge["status"] == "ambiguous"
    assert not scaffold_ossie_model(profile).get("relationships")


def test_same_anonymous_column_is_not_an_entity_match(tmp_path: Path):
    db = tmp_path / "anonymous.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE dim_a(x INTEGER PRIMARY KEY);
            INSERT INTO dim_a SELECT i FROM range(12) r(i);
            CREATE TABLE fct_b AS SELECT i%12 AS x, 2.5 AS y FROM range(60) r(i)
        """)
    profile = profile_datasource(db)
    edge = _candidate(profile, "fct_b", "x", "dim_a", "x")
    assert edge["name_evidence"]["needs_review"]
    assert "insufficient_semantic_evidence" in edge["signals"]
    assert edge["status"] == "low_confidence"
    assert not scaffold_ossie_model(profile).get("relationships")
