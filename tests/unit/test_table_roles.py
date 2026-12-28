"""Graph evidence, uncertain roles and queries against an untouched CLI draft."""

import json

import duckdb
import pytest

from metrickite import cli, profile_datasource, scaffold_ossie_model


def _tables(report):
    return {table["name"]: table for table in report["tables"]}


def _cli(capsys, *args):
    rc = cli.main(list(args))
    result = json.loads(capsys.readouterr().out)
    assert rc == 0, result
    return result


_SOURCES = {"rentals": "rn", "repairs": "rp", "inspections": "ix"}


def _star(db, *, orphan=False):
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE equipment(
                eq_equipment_pin INTEGER PRIMARY KEY, eq_family VARCHAR,
                eq_valid_from DATE, eq_unit_price DECIMAL(10, 2)
            );
            INSERT INTO equipment VALUES
                (10, 'A', '2017-01-01', 20), (11, 'B', '2018-10-01', 25),
                (12, 'A', '2019-04-25', 26);
            CREATE TABLE cycles(
                cl_cycle_pin INTEGER PRIMARY KEY, cl_date DATE, cl_year INTEGER
            );
            INSERT INTO cycles
            SELECT i, d, year(d) FROM (
                SELECT i, DATE '2018-01-01' + i::INT AS d FROM range(2000) r(i)
            );
        """)
        for index, (name, p) in enumerate(_SOURCES.items(), start=1):
            # Different grains. An individual source uses each calendar key at
            # most once. Only a review across sources sees this shared lookup.
            grain = f"{p}_line, {p}_equipment_pin" if index == 1 else f"{p}_line"
            conn.execute(f"""
                CREATE TABLE {name}(
                    {p}_line INTEGER, {p}_equipment_pin INTEGER,
                    {p}_used_cycle_pin INTEGER, {p}_amount DECIMAL(10, 2),
                    PRIMARY KEY ({grain})
                );
                INSERT INTO {name}
                SELECT i, 10 + i % 3, 360 + i, (i + 1) * {index}
                FROM range(12) r(i);
            """)
        if orphan:
            conn.execute("UPDATE repairs SET rp_used_cycle_pin = 3000 WHERE rp_line = 3")


@pytest.mark.parametrize("orphan", [False, True])
def test_shared_lookups_and_full_checks_are_independent(tmp_path, orphan):
    db = tmp_path / "operations.duckdb"
    _star(db, orphan=orphan)
    report = profile_datasource(db, sample_limit=1)
    tables = _tables(report)
    for name, p in _SOURCES.items():
        source = tables[name]
        assert source["role_hint"] == "fact"
        evidence = source["role_evidence"]
        assert evidence["repeated_source_keys"] == {f"{p}_equipment_pin": 9}
        assert evidence["outgoing_targets"] == (
            ["equipment"] if orphan and name == "repairs" else ["cycles", "equipment"]
        )
    assert tables["rentals"]["role_evidence"]["grain"] == ["rn_line", "rn_equipment_pin"]
    for name in ("equipment", "cycles"):
        table = tables[name]
        assert (table["initial_role_hint"], table["role_hint"]) == ("unknown", "dim")
        assert "has_time_column" in table["initial_role_reasons"]
        assert "referenced_by_multiple_tables" in table["role_reasons"]
        evidence = table["role_evidence"]
        assert evidence["incoming_repeated_keys"] == (3 if name == "equipment" else 0)
        expected = set(_SOURCES) - ({"repairs"} if orphan and name == "cycles" else set())
        assert set(evidence["incoming_sources"]) == expected
        assert evidence["incoming_references"] == len(expected)

    expected = {
        (source, f"{p}_{suffix}_pin", target, key):
            "proposed" if orphan and (source, target) == ("repairs", "cycles") else "verified"
        for source, p in _SOURCES.items()
        for suffix, target, key in (
            ("equipment", "equipment", "eq_equipment_pin"), ("used_cycle", "cycles", "cl_cycle_pin")
        )
    }
    decisions = {}
    for edge in report["candidate_relationships"]:
        pair = (edge["from_table"], edge["from_column"], edge["to_table"], edge["to_column"])
        if pair not in expected:
            assert edge["adoption"] != "verified"
            continue
        assert not edge["is_declared_fk"] and not edge["lineage_sources"]
        assert edge["sample_truncated"] and edge["reverse_coverage_kind"] == "lower_bound"
        if edge["to_table"] == "cycles":
            assert edge["name_evidence"]["role"] == "used"
        decisions[pair] = edge["adoption"]
    assert decisions == expected
    assert {
        (r["from"], r["from_columns"][0], r["to"], r["to_columns"][0])
        for r in scaffold_ossie_model(report)["relationships"]
    } == {
        pair for pair, decision in expected.items() if decision == "verified"
    }


def test_unchanged_cli_draft_groups_three_facts_by_shared_attributes(tmp_path, capsys):
    db = tmp_path / "operations.duckdb"
    _star(db)
    draft = tmp_path / "draft.yaml"
    summary = _cli(capsys, "scaffold", str(db), "--output", str(draft))
    assert summary["relationship_count"] == 6
    original = draft.read_bytes()
    validated = _cli(capsys, "validate", str(draft))
    assert validated["strict_ossie"]
    metrics = [f"total_{p}_amount" for p in _SOURCES.values()]
    args = ["--model", str(draft), "--metrics", ",".join(metrics),
            "--dimensions", "equipment.eq_family,cycles.cl_year"]
    plan = _cli(capsys, "explain", *args)
    result = _cli(capsys, "query", *args, "--db", str(db), "--sessions-dir", str(tmp_path / "sessions"))
    assert draft.read_bytes() == original
    assert result["catalog_version"] == plan["catalog_version"] == validated["catalog_version"]
    assert result["row_count"] == len(result["rows"]) == 4
    with duckdb.connect(str(db), read_only=True) as conn:
        for metric, (source, p) in zip(metrics, _SOURCES.items()):
            expected = conn.execute(f"""
                SELECT eq_family, cl_year, sum({p}_amount) FROM {source}
                JOIN equipment ON {p}_equipment_pin = eq_equipment_pin
                JOIN cycles ON {p}_used_cycle_pin = cl_cycle_pin
                GROUP BY eq_family, cl_year
            """).fetchall()
            assert {(row["equipment.eq_family"], row["cycles.cl_year"]): row[metric]
                    for row in result["rows"]} == {(family, year): amount for family, year, amount in expected}


def test_nulls_and_two_roles_of_one_source_do_not_imply_repeat_or_sharing(tmp_path):
    db = tmp_path / "sparse.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE phases(phase_id INTEGER PRIMARY KEY, start_date DATE);
            INSERT INTO phases VALUES (1, '2022-01-01'), (2, '2022-02-01');
            CREATE TABLE fact_jobs(start_phase_id INTEGER, end_phase_id INTEGER, amount DOUBLE);
            INSERT INTO fact_jobs VALUES (1, 2, 11), (2, NULL, 12), (NULL, 1, 13);
        """)
    report = profile_datasource(db)
    target = _tables(report)["phases"]
    assert target["role_hint"] == "unknown"
    evidence = target["role_evidence"]
    assert evidence["incoming_sources"] == ["fact_jobs"] and evidence["incoming_references"] == 2
    assert evidence["incoming_repeated_keys"] == 0
    edges = [e for e in report["candidate_relationships"] if e["to_table"] == "phases"]
    assert len(edges) == 2
    for edge in edges:
        assert edge["verification_status"] == "passed" and edge["adoption"] == "proposed"
        assert "target_role_unknown" in edge["counter_evidence"] and not edge["gate3_compatible"]
        edge.update(adoption="verified", confidence=1, gate3_compatible=True)
        edge["verification"]["adoption"] = "verified"
    assert not scaffold_ossie_model(report, min_rel_confidence=0).get("relationships")


def test_ambiguous_references_and_anonymous_domains_do_not_supply_roles(tmp_path):
    db = tmp_path / "noise.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE north_section(section_id INTEGER PRIMARY KEY, price DOUBLE);
            CREATE TABLE south_section(section_id INTEGER PRIMARY KEY, price DOUBLE);
            INSERT INTO north_section VALUES (1, 10), (2, 20);
            INSERT INTO south_section VALUES (1, 40), (2, 50);
            CREATE TABLE t1(x INTEGER PRIMARY KEY, y VARCHAR);
            INSERT INTO t1 VALUES (1, 'a'), (2, 'b');
            CREATE TABLE t2 AS SELECT i AS x FROM range(5000) r(i);
            CREATE TABLE t3 AS SELECT current_date AS d;
            CREATE TABLE fct_reads AS SELECT i%2+1 AS section_id, i%2+1 AS x FROM range(10) r(i);
        """)
    report = profile_datasource(db)
    tables = _tables(report)
    assert tables["fct_reads"]["role_hint"] == "fact"
    for name in ("t1", "t2", "t3", "north_section", "south_section"):
        assert tables[name]["role_hint"] == "unknown"
        assert not tables[name]["role_evidence"]["incoming_sources"]
    competing = [e for e in report["candidate_relationships"] if e["from_table"] == "fct_reads"
                 and e["from_column"] == "section_id" and e["to_table"].endswith("_section")]
    assert len(competing) == 2 and all(e["adoption"] == "ambiguous" for e in competing)
    assert not scaffold_ossie_model(report, min_rel_confidence=0).get("relationships")


def test_repeated_links_cannot_turn_transaction_grain_into_a_dimension(tmp_path):
    db = tmp_path / "transactions.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("""
            CREATE TABLE invoices(invoice_id INTEGER PRIMARY KEY, issued DATE, amount DECIMAL(9, 2));
            INSERT INTO invoices VALUES (1, '2025-01-01', 45), (2, '2025-03-01', 20);
            CREATE TABLE payments AS SELECT i%2+1 AS invoice_id, 2.5 AS amount FROM range(8) r(i);
            CREATE TABLE fact_adjustments AS SELECT i%2+1 AS invoice_id FROM range(6) r(i);
        """)
    report = profile_datasource(db)
    tables = _tables(report)
    assert tables["invoices"]["role_evidence"]["incoming_repeated_keys"] == 2
    assert tables["payments"]["initial_role_hint"] == "unknown"
    assert all(t["role_hint"] == "fact" for t in tables.values())
    links = [e for e in report["candidate_relationships"] if e["to_table"] == "invoices"]
    assert len(links) == 2 and all(e["adoption"] == "rejected" for e in links)
    assert not scaffold_ossie_model(report).get("relationships")


@pytest.mark.parametrize("with_sql", [False, True])
def test_measure_words_in_reference_columns_do_not_break_a_snowflake(tmp_path, with_sql):
    db = tmp_path / "history.duckdb"
    history = "m_last_sales_period_token" if not with_sql else "m_previous_amount"
    with duckdb.connect(str(db)) as conn:
        conn.execute(f"""
            CREATE TABLE periods(p_period_token INTEGER PRIMARY KEY, p_day DATE);
            INSERT INTO periods VALUES (50, '2023-02-01'), (51, '2023-02-02');
            CREATE TABLE members(
                m_member_token INTEGER PRIMARY KEY, m_name VARCHAR, {history} INTEGER,
                m_sales_price DECIMAL(9, 2), m_first_payment_date_sk INTEGER
            );
            INSERT INTO members VALUES
                (11, 'a', 50, 10, 100), (12, 'b', 51, 20, 101), (13, 'c', 50, 10, 102);
            CREATE TABLE fact_visits AS
                SELECT 11+i%3 AS v_member_token, 5.0 AS v_amount FROM range(12) t(i);
            CREATE TABLE fact_bookings AS
                SELECT 11+i%3 AS b_member_token, 3.0 AS b_amount FROM range(6) t(i);
        """)
    if with_sql:
        (tmp_path / "history.sql").write_text(
            "SELECT * FROM members m JOIN periods p ON m.m_previous_amount = p.p_period_token"
        )
    report = profile_datasource(db, sql_dir=tmp_path if with_sql else None)
    member = _tables(report)["members"]
    assert member["role_hint"] == "dim"
    assert member["role_evidence"]["flow_columns"] == []
    assert member["role_evidence"]["numeric_columns"] == ["m_sales_price"]
    assert member["role_evidence"]["outgoing_targets"] == ["periods"]
    assert member["role_evidence"]["incoming_sources"] == ["fact_bookings", "fact_visits"]
    assert {(r["from"], r["to"]) for r in scaffold_ossie_model(report)["relationships"]} == {
        ("fact_visits", "members"), ("fact_bookings", "members"), ("members", "periods")
    }
