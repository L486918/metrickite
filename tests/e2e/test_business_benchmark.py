"""Small synthetic snapshots only. No saved models, reference ranks or answers."""

from contextlib import redirect_stdout
from decimal import Decimal
from hashlib import sha256
import io
import json

import duckdb
import pytest
import yaml

from benchmarks import business
from metrickite import SessionStore, cli


CHANNELS = {"store_sales": "ss", "catalog_sales": "cs", "web_sales": "ws"}
PARTS = [f"total_{prefix}_ext_sales_price" for prefix in CHANNELS.values()]


def snapshot(path):
    with duckdb.connect(str(path)) as conn:
        conn.execute("""
            CREATE TABLE item(i_item_sk INT PRIMARY KEY, i_item_id VARCHAR, i_brand VARCHAR, i_category VARCHAR);
            INSERT INTO item SELECT i, 'sku-' || i,
                CASE WHEN i < 63 THEN 'label-' || i END,
                CASE WHEN i % 5 > 0 THEN 'group-' || (i % 3) END FROM range(1,65) t(i);
            CREATE TABLE date_dim(d_date_sk INT PRIMARY KEY, d_date DATE, d_year INT);
            INSERT INTO date_dim VALUES
              (101, '1998-01-01', 1998), (102, '1998-12-31', 1998),
              (103, '1999-01-01', 1999), (104, '1999-12-31', 1999),
              (105, '2000-02-29', 2000), (106, '2000-07-01', 2000);
        """)
        for n, (table, p) in enumerate(CHANNELS.items()):
            conn.execute(f"""
                CREATE TABLE {table} (
                    {p}_receipt_no INT, {p}_item_sk INT, {p}_other_item_sk INT,
                    {p}_sold_date_sk INT, {p}_ship_date_sk INT, {p}_ext_sales_price DECIMAL(14,4),
                    PRIMARY KEY ({p}_receipt_no, {p}_item_sk)
                );
                INSERT INTO {table}
                    SELECT j * 1000 + i, i, i % 64 + 1, j, LEAST(106, j+1),
                        CASE WHEN i <> 5 THEN (i % 7 + j + {n}) / 100 + i / 10000 END
                    FROM range(1,65) a(i), range(101,107) b(j)
                    WHERE i <> {n+1} AND (i <> 8 OR {n}=0)
            """)


def decisions(work, db):
    draft = work / "discovery.yaml"
    with redirect_stdout(io.StringIO()) as output:
        assert cli.main(["scaffold", str(db), "--name", "business", "--output", str(draft)]) == 0, output.getvalue()
    model = yaml.safe_load(draft.read_bytes())
    metrics = [m for m in model["metrics"] if m["name"] in PARTS]
    assert len(metrics) == 3
    metrics.append({"name": "all_sales", "datatype": "Decimal", "expression": {"sql": " + ".join(PARTS)}})
    for metric in metrics:
        metric["description"] = "售出日按销售明细汇总，不另扣退货"
        metric["ai_context"] = {"synonyms": ["销售金额" + metric["name"]]}
    paths = {
        f"{r['from']}->{r['to']}": [r["name"]] for r in model["relationships"]
        if r["from_columns"][0] in {
            CHANNELS[r["from"]] + "_item_sk", CHANNELS[r["from"]] + "_sold_date_sk"
        }
    }
    assert len(paths) == 6, model["relationships"]
    scopes = []
    for name, names in [("store", PARTS[:1]), ("all", ["all_sales", *PARTS])]:
        scopes.append({
            "name": name, "metrics": names, "choice": "合成测试选择商品直连和售出日期",
            "dimensions": ["item.i_item_id"], "time_role": "sold", "time_dimension": "date_dim.d_date",
            "explicit_paths": {k: v for k, v in paths.items() if name == "all" or k.startswith("store_sales->")},
        })
    return {
        "draft_sha256": sha256(draft.read_bytes()).hexdigest(),
        "discovery": ["从合成库本轮草稿复核各销售事实的商品和日期键"],
        "changes": {"metrics": metrics, "relationships": []}, "confirmed": scopes, "pending": [],
    }


def run(work, *, hints=False, change=None):
    db = work / "tiny.duckdb"
    snapshot(db)
    record = decisions(work, db)
    if change:
        change(record)
    path = work / "record.json"
    path.write_text(json.dumps(record))
    out = work / "result"
    args = ["--db", str(db), "--out", str(out), "--record", str(path), "--actor", "host_agent",
            "--clarifications", "0", "--manual-interventions", "0", "--check"]
    if hints:
        folder = work / "sql"
        folder.mkdir()
        (folder / "lineage.sql").write_text("""
            SELECT t.ss_item_sk FROM {{ ref('store_sales') }} t
            JOIN {{ ref('item') }} i ON t.ss_item_sk = i.i_item_sk;
            SELECT t.ws_item_sk FROM web_sales t JOIN item i ON t.ws_item_sk = i.i_item_sk;
        """)
        args.extend(["--sql-dir", str(folder)])
    rc = business.main(args)
    report = json.loads((out / "report.json").read_text())
    assert report["data_version"] == "sha256:" + sha256(db.read_bytes()).hexdigest()
    return rc, report, out


@pytest.fixture(scope="module")
def accepted(tmp_path_factory):
    return run(tmp_path_factory.mktemp("business"))


def test_isolated_cli_business_acceptance(accepted):
    rc, report, out = accepted
    modes = report["modes"]
    engine, agent = modes["engine_only"], modes["agent_assisted"]
    assert "error" not in report, report.get("error")
    assert "error" not in engine, engine.get("error")
    assert "error" not in agent, agent.get("error")
    assert rc == 0, (agent["checks"], agent["audit"]["blocking_checks"])
    assert report["versions_verified"] and report["versions"] == business.versions()
    assert report["status"] == agent["status"] == "passed"
    assert engine["status"] == "failed" and modes["sql_dbt"]["status"] == "not_applicable"
    assert engine["draft"]["sha256"] == agent["draft"]["sha256"] == engine["model"]["sha256"]
    assert agent["model"]["sha256"] != engine["model"]["sha256"]
    assert agent["replay"]["candidate_sha256"] == agent["model"]["sha256"]
    assert agent["replay"]["catalog_version"] == agent["model"]["catalog_version"]
    assert all(c["status"] == "passed" for c in agent["checks"].values())
    assert agent["regression"]["passed"] == 3
    assert agent["holdout"]["total"] == agent["holdout"]["passed"] == 1
    assert engine["holdout"]["passed"] == 0
    assert agent["actor"] == "host_agent" and agent["manual_interventions"] == 0
    assert agent["no_manual_intervention"] and agent["clarifications_answered"] == 0
    assert agent["ambiguous_paths"] == 6
    assert all(p["expected_response"] and p["code"] == "AMBIGUOUS_JOIN_PATH" for p in agent["omitted_paths"])
    assert all("--explicit-paths" not in e["argv"] for e in engine["execution"])
    assert any(e.get("code") == "AMBIGUOUS_JOIN_PATH" for e in engine["execution"])
    assert engine["queries"][0]["date_range"]["query"]["code"] == "AMBIGUOUS_JOIN_PATH"
    assert all(m["frozen_at"] < report["evaluation_started_at"] for m in (engine, agent))
    for mode in ("engine_only", "agent_assisted"):
        model = modes[mode]["model"]
        raw = (out / mode / model["path"]).read_bytes()
        assert model["strict_ossie"] and sha256(raw).hexdigest() == model["sha256"]
        assert not any(year in raw for year in (b"1998", b"1999", b"2000"))
        assert "用户确认口径" not in raw.decode()
        assert modes[mode]["audit"]["empty_scope"] == "not_checked"
        assert modes[mode]["audit"]["without_baseline"] != "passed"
        assert all(e["model_sha256"] == model["sha256"] for e in modes[mode]["execution"]
                   if e["argv"][0] in {"audit", "query", "explain", "frame"})
        assert not (out / mode / "hints").exists()


def test_leap_day_and_exclusive_upper_boundary(accepted):
    _, report, out = accepted
    agent = report["modes"]["agent_assisted"]

    holdout = report["questions"][-1]
    assert holdout["year"] == 2000
    assert holdout["observed_dates"]["ss"] == {"first": "2000-02-29", "last": "2000-02-29", "distinct_days": 1}
    case = agent["queries"][-1]
    assert case["year_matches_range"] and case["reconciled"]
    assert case["date_range"]["query"]["time_range"] == ["2000-01-01", "2000-07-01"]
    assert case["calendar_year"]["query"]["filters"] == [
        {"field": "date_dim.d_year", "op": "=", "value": 2000},
        {"field": "date_dim.d_date", "op": ">=", "value": "2000-01-01"},
        {"field": "date_dim.d_date", "op": "<", "value": "2000-07-01"},
    ]
    with duckdb.connect(str(out / "source.duckdb"), read_only=True) as db:
        leap_day = db.execute("SELECT SUM(ss_ext_sales_price) FROM store_sales WHERE ss_sold_date_sk=105").fetchone()[0]
    assert Decimal(case["actual"]["totals"][PARTS[0]]) == leap_day


def test_full_ranked_frames_and_nullable_groups(accepted):
    _, report, out = accepted
    agent = report["modes"]["agent_assisted"]
    folder = out / "agent_assisted"
    baseline = json.loads((folder / "baseline.json").read_text(), parse_float=Decimal)
    assert baseline["source"] == "independent_sql" and baseline["data_version"] == report["data_version"]
    assert baseline["catalog_version"] == agent["model"]["catalog_version"]
    decisions = {s["name"]: s["explicit_paths"] for s in agent["confirmed"]}
    store = SessionStore(folder / "sessions")
    for case, reference in zip(agent["queries"], baseline["cases"], strict=True):
        frame = case["date_range"]
        assert frame["result_complete"] and not frame["truncated"]
        assert frame["rows"] == case["calendar_year"]["rows"]
        assert frame["query"]["explicit_paths"] == decisions[case["scope"]]
        assert frame["execution_source"] == "semantic" and frame["catalog_version"] == baseline["catalog_version"]
        assert case["reconciliation"]["cases"][0]["differences"] == []
        saved, meta = store.load_frame(frame["session_id"], frame["frame_id"], preserve_decimal=True)
        assert meta["compiled_sql"] == frame["compiled_sql"] != reference["sql"]
        assert len(saved) == len(frame["rows"]) == reference["row_count"]
        for row, expected in zip(frame["rows"], reference["rows"], strict=True):
            assert all(row[d] == expected[d] for d in frame["query"]["dimensions"])
            assert all(Decimal(str(row[m])) == Decimal(expected[m]) for m in frame["query"]["metrics"])
    _, brands, categories, other = agent["queries"]
    frame = brands["date_range"]
    assert frame["query_preview_truncated"] and len(frame["rows"]) > 50
    assert frame["rows"][18] == brands["actual"]["rank_19"]
    assert categories["actual"]["null_groups"] == 1
    by_brand = {r["item.i_brand"]: r for r in other["date_range"]["rows"]}
    assert by_brand["label-5"]["item.i_category"] is None
    assert all(by_brand["label-5"][m] == 0 for m in ["all_sales", *PARTS])
    missing = by_brand["label-8"]
    assert missing["all_sales"] == missing[PARTS[0]] > 0
    assert missing[PARTS[1]] == missing[PARTS[2]] == 0


def test_historical_lineage_isolated_even_when_record_is_stale(tmp_path):
    rc, report, out = run(tmp_path, hints=True, change=lambda r: r.update(draft_sha256="0" * 64))
    assert rc == 1
    modes = report["modes"]
    assert "draft_sha256 mismatch" in modes["agent_assisted"]["error"]
    assert not modes["agent_assisted"]["queries"]
    assert not (out / "agent_assisted" / "confirmed.yaml").exists()
    assert not modes["engine_only"]["lineage"] and not modes["agent_assisted"]["lineage"]
    hinted = modes["sql_dbt"]
    assert hinted["stage"] == "evaluated" and hinted["actor"] == "engine"
    assert hinted["hints"]["hints/lineage.sql"] == sha256((tmp_path / "sql" / "lineage.sql").read_bytes()).hexdigest()
    assert {
        (e["from_table"], e["from_column"], e["to_column"]): e["lineage_sources"]
        for e in hinted["lineage"] if e["to_table"] == "item"
    } == {
        ("web_sales", "ws_item_sk", "i_item_sk"): ["sql"],
        ("store_sales", "ss_item_sk", "i_item_sk"): ["dbt"],
    }
    assert all("--sql-dir" in event["argv"] for event in hinted["execution"][:2])
    assert all("--explicit-paths" not in event["argv"] for event in hinted["execution"])
    assert hinted["data_version"] == modes["engine_only"]["data_version"]
    assert not (out / "sql_dbt" / "record.json").exists()


def test_wrong_choices_are_reported_even_if_totals_match(tmp_path):
    def wrong_paths(record):
        model = yaml.safe_load((tmp_path / "discovery.yaml").read_bytes())
        relations = {r["from_columns"][0]: r["name"] for r in model["relationships"]}
        store, all_sales = record["confirmed"]
        store["explicit_paths"]["store_sales->item"] = [relations["ss_other_item_sk"]]
        all_sales["explicit_paths"]["web_sales->date_dim"] = [relations["ws_ship_date_sk"]]

    rc, report, _ = run(tmp_path, change=wrong_paths)
    agent = report["modes"]["agent_assisted"]
    assert rc == 1 and agent["status"] == "failed"
    assert agent["model"]["strict_ossie"] and not agent["audit"]["accepted"]
    store, all_sales = agent["queries"][:2]
    original = report["questions"][0]["reference"]["totals"][PARTS[0]]
    assert Decimal(store["actual"]["totals"][PARTS[0]]) == Decimal(original)
    difference = store["reconciliation"]["cases"][0]
    assert difference["code"] == "GROUP_MISMATCH"
    assert {"missing_group", "extra_group", "value", "rank"} <= {d["kind"] for d in difference["differences"]}
    assert any(d.get("delta") for d in difference["differences"])
    assert "REQUIRED_JOIN_MISSING" in all_sales["failures"]
    assert not all_sales["reconciled"] and agent["holdout"]["passed"] == 0


def test_inputs_require_attribution_and_new_destination(tmp_path):
    db, record, out = tmp_path / "tiny.duckdb", tmp_path / "record.json", tmp_path / "result"
    snapshot(db)
    with pytest.raises(ValueError, match="--actor"):
        business.run(db, out, record=record)
    with pytest.raises(ValueError, match="--manual-interventions"):
        business.run(db, out, record=record, actor="human", clarifications=0, manual_interventions=-1)
    assert not out.exists()
    out.mkdir()
    with pytest.raises(FileExistsError):
        business.run(db, out)
    (tmp_path / "tiny.duckdb.wal").touch()
    with pytest.raises(ValueError, match="WAL"):
        business.run(db, tmp_path / "other")


def test_freeze_precedes_questions_and_replacement_blocks_queries(tmp_path):
    db, out = tmp_path / "tiny.duckdb", tmp_path / "result"
    snapshot(db)

    def after_freeze(conn):
        from benchmarks.business_tpcds import questions

        draft = out / "engine_only" / "draft.yaml"
        assert draft.is_file() and not (draft.stat().st_mode & 0o222)
        assert not (out / "engine_only" / "scope.json").exists()
        draft.chmod(0o600)
        draft.write_bytes(draft.read_bytes() + b"\n")
        return questions(conn)

    report = business.run(db, out, suite=after_freeze)
    assert report["status"] == "failed"
    engine = report["modes"]["engine_only"]
    assert report["modes"]["agent_assisted"]["status"] == "not_applicable"
    assert "Frozen model changed" in engine["error"]
    assert not engine["queries"] and not (out / "engine_only" / "sessions").exists()
