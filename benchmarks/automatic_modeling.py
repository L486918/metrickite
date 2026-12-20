"""Run with python -m benchmarks.automatic_modeling [--tpcds FILE --include-daily] [--output REPORT]."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import chdir, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import platform
import shutil
import tempfile
from time import perf_counter

import duckdb
from sqlglot import exp
import yaml

import metrickite
from metrickite import cli, load_catalog, SessionStore
from metrickite.runtime.executor import df_to_json_records

from .fixtures import DAILY

DB = Path("source.duckdb")
MODEL = Path("draft.yaml")
SESSIONS = Path("sessions")
LIMIT = 10000


def digest(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def source_version(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        h.update(path.relative_to(root).as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


class IntegrityError(RuntimeError):
    """Never continue querying after an unexpected model or catalog change."""


class CommandError(RuntimeError):
    def __init__(self, command, result):
        super().__init__(f"{command} failed: {result.get('code', result.get('message'))}")
        self.diagnostics = {k: result[k] for k in ("code", "message", "candidates", "repair_hint")
                            if k in result}
        self.diagnostics["path_status"] = {
            "AMBIGUOUS_JOIN_PATH": "ambiguous",
            "DIMENSION_UNREACHABLE": "unreachable",
        }.get(result.get("code"), "unknown")


def has_extensions(node):
    if isinstance(node, dict):
        return "nonportable_extensions" in node or any(map(has_extensions, node.values()))
    return isinstance(node, list) and any(map(has_extensions, node))


class Trial:
    """One immutable model and an independent CLI log for each mode."""

    def __init__(self, name, *, pure=False):
        self.name = name
        self.pure = pure
        self.path = Path("pure.yaml") if pure else MODEL
        self.sha = self.catalog_version = None
        self.log = []
        self.report = {
            "status": "failed", "execution": self.log,
            "manual_interventions": 0, "clarifications_answered": 0,
            "query_status": "not_run", "query_failures": None,
        }

    def command(self, *args):
        argv = [str(a) for a in args]
        record = {"argv": argv, "ok": False}
        self.log.append(record)
        start = perf_counter()
        try:
            if self.sha:
                if not self.path.is_file() or self.path.is_symlink():
                    raise IntegrityError("Frozen draft missing or replaced")
                record["model_sha256"] = digest(self.path)
                if record["model_sha256"] != self.sha:
                    raise IntegrityError("Draft changed before " + argv[0])
            with redirect_stdout(io.StringIO()) as stdout:
                record["exit_code"] = cli.main(argv)
            if self.sha and (not self.path.is_file() or self.path.is_symlink() or digest(self.path) != self.sha):
                raise IntegrityError("Draft changed during " + argv[0])
            result = json.loads(stdout.getvalue())
            for key in ("catalog_version", "compiled_sql", "session_id", "frame_id", "row_count", "truncated"):
                if key in result:
                    record[key] = result[key]
            if record["exit_code"] or not result.get("ok", argv[0] == "profile"):
                error = CommandError(argv[0], result)
                record.update(error.diagnostics)
                raise error
            if self.catalog_version and result.get("catalog_version") != self.catalog_version:
                raise IntegrityError("Unexpected catalog version from " + argv[0])
            record["ok"] = True
            return result
        except (Exception, SystemExit) as exc:
            record["error"] = str(exc)
            if isinstance(exc, SystemExit):
                raise RuntimeError(f"CLI exited with {exc.code}") from exc
            raise
        finally:
            record["elapsed_ms"] = round(1000 * (perf_counter() - start), 1)

    def freeze(self, external: Path | None):
        if external:
            if not external.is_file():
                raise ValueError("DuckDB snapshot not found")
            if Path(str(external) + ".wal").exists():
                raise ValueError("Provide a checkpointed snapshot without a WAL")
            shutil.copyfile(external, DB)
            source = {"version": "file_sha256", "sha256": digest(DB)}
        else:
            ddl = DAILY[self.name]
            with duckdb.connect(str(DB)) as conn:
                conn.execute(ddl)
            source = {"version": "fixture_sql_sha256", "sha256": hashlib.sha256(ddl.encode()).hexdigest()}
        DB.chmod(0o400)
        self.report["source"] = source
        with duckdb.connect(str(DB), read_only=True) as conn:
            source["physical_tables"] = [row[0] for row in conn.execute(
                "SELECT table_name FROM duckdb_tables() WHERE NOT internal ORDER BY table_name"
            ).fetchall()]
            constraints = conn.execute("""
                SELECT table_name, constraint_type, constraint_column_names
                FROM duckdb_constraints() WHERE constraint_type IN ('PRIMARY KEY', 'UNIQUE', 'FOREIGN KEY')
            """).fetchall()
            self.keys = {(table, col) for table, _, cols in constraints for col in cols}
            source["hints"] = {"constraints": dict(Counter(kind for _, kind, _ in constraints)),
                               "sql": False, "dbt": False, "template": False}
        self.profile = self.command("profile", DB)
        self.report["profile"] = self.profile["profiling_stats"]
        self.report["clarifications_asked"] = len(self.profile.get("clarification_questions", []))
        self.standard = Trial(self.name, pure=True)
        self.report["pure_ossie"] = self.standard.report
        try:
            self.standard.freeze_model()
        except Exception as exc:
            self.standard.report["error"] = str(exc)
        self.freeze_model()

    def freeze_model(self):
        path = self.path
        if path.exists() or path.is_symlink():
            raise IntegrityError("Draft already exists before scaffold")
        flags = ["--pure-ossie"] if self.pure else []
        result = self.command("scaffold", DB, *flags, "--output", path)
        if path.is_symlink() or not path.is_file():
            raise IntegrityError("Scaffold did not produce a regular file")
        path.chmod(0o400)
        self.sha = digest(path)
        self.report["model"] = {"sha256": self.sha}
        validated = self.command("validate", path)
        self.report["model"].update(validated)
        if validated["strict_ossie"] is not True or not validated["catalog_version"]:
            raise IntegrityError("Strict validation missing")
        extensions = has_extensions(yaml.safe_load(path.read_text(encoding="utf-8")))
        if result.get("pure_ossie") is not self.pure or extensions == self.pure:
            raise IntegrityError("Unexpected Ossie extension mode")
        self.report["model"]["pure_ossie"] = self.pure
        self.catalog_version = validated["catalog_version"]
        self.catalog = load_catalog(path, strict_ossie=True)
        if self.catalog.version_hash != self.catalog_version or digest(path) != self.sha:
            raise IntegrityError("Frozen catalog mismatch")

    def metric(self, question):
        # Resolve a generated direct SUM by semantics, never by a preferred metric name.
        matches = [m.name for m in self.catalog.metrics.values()
                   if m.root_dataset == question.root and isinstance(m.ast, exp.Sum)
                   and isinstance(m.ast.this, exp.Column) and m.ast.this.name == question.measure
                   and not m.filters]
        if len(matches) != 1:
            raise ValueError(f"Expected one SUM({question.root}.{question.measure}), got {matches}")
        return matches[0]

    def reachability(self, probe, question):
        from .scoring import model_edge

        dim = f"{probe.edge.target}.{probe.dimension}"
        outcome = {"root": probe.edge.source, "dimension": dim, "reachable": False,
                   "path_status": "unknown"}
        try:
            plan = self.command("explain", "--model", MODEL, "--metrics", self.metric(question),
                                "--dimensions", dim)
            edges = [model_edge(self.catalog.relationships[j["relationship"]])
                     for sq in plan["subqueries"] if sq["root_dataset"] == probe.edge.source
                     for j in sq["join_paths"]]
            if not any(edge.identity == probe.edge.identity for edge in edges):
                outcome["path_status"] = "wrong_keys"
                raise ValueError("Expected join keys absent from plan")
            outcome["reachable"] = True
            outcome["path_status"] = "resolved"
        except IntegrityError:
            raise
        except Exception as exc:
            outcome["error"] = str(exc)
            if isinstance(exc, CommandError):
                outcome.update(exc.diagnostics)
        return outcome

    def query(self, question):
        from .scoring import compare_groups

        outcome = {"root": question.root, "group": question.group, "measure": question.measure,
                   "reference_sql": question.sql.strip(), "status": "failed"}
        try:
            with duckdb.connect(str(DB), read_only=True) as conn:
                expected = conn.execute(question.sql).fetchall()
            outcome["expected_groups"] = len(expected)
            metric = self.metric(question)
            args = ["--model", MODEL, "--metrics", metric, "--dimensions", question.group, "--limit", LIMIT]
            if question.filters:
                args.extend(["--filters", json.dumps(question.filters)])
            try:
                self.command("explain", *args)
            except IntegrityError:
                raise
            except Exception as exc:
                # Record the actual query result even when the old planner cannot explain it.
                outcome["explain_error"] = str(exc)
                if isinstance(exc, CommandError):
                    outcome["explain_diagnostics"] = exc.diagnostics
            result = self.command("query", *args, "--db", DB, "--sessions-dir", SESSIONS)
            frame, meta = SessionStore(SESSIONS).load_frame(result["session_id"], result["frame_id"])
            for key in ("catalog_version", "session_id", "frame_id", "compiled_sql", "row_count"):
                if meta[key] != result[key]:
                    raise IntegrityError("Frame metadata mismatch: " + key)
            if len(frame) != result["row_count"] or len(frame) >= LIMIT:
                raise ValueError("Incomplete frame or query limit reached")
            rows = df_to_json_records(frame, max_rows=len(frame))
            outcome["frame"] = {"query": meta["query"], "rows": rows,
                                "session_id": meta["session_id"], "frame_id": meta["frame_id"]}
            comparison = compare_groups(expected, [(r[question.group], r[metric]) for r in rows])
            outcome["comparison"] = comparison
            if comparison["matched"] and "explain_error" not in outcome:
                outcome["status"] = "passed"
        except IntegrityError:
            raise
        except Exception as exc:
            outcome["error"] = str(exc)
            if isinstance(exc, CommandError):
                outcome.update(exc.diagnostics)
        return outcome

    def evaluate(self):
        from .p0 import audit_relationships
        from .references import REFERENCES
        from .scoring import check_sums, rate, score_relationships, score_roles

        ref = REFERENCES[self.name]
        report = self.report
        edges = score_relationships(ref, self.profile["candidate_relationships"],
                                    self.catalog.relationships.values())
        report["relationships"] = edges
        report["table_roles"] = score_roles(ref, self.profile, self.catalog)
        report["aggregation"] = check_sums(self.catalog, self.keys)
        pure = self.standard.report
        if "error" not in pure:
            if digest(self.standard.path) != self.standard.sha:
                raise IntegrityError("Frozen pure Ossie draft changed")
            catalog = self.standard.catalog
            pure["aggregation"] = check_sums(catalog, self.keys)
            pure["relationships"] = score_relationships(
                ref, self.profile["candidate_relationships"], catalog.relationships.values()
            )
            if not pure["aggregation"]["unsafe_sums"] and not pure["relationships"]["incorrect_adoptions"]:
                pure["status"] = "passed"
        with duckdb.connect(str(DB), read_only=True) as conn:
            audit_relationships(conn, ref, edges, pure.get("relationships"))
        by_root = {q.root: q for q in ref.questions}
        probes = [self.reachability(p, by_root[p.edge.source]) for p in ref.probes]
        report["dimensions"] = probes
        reached = sum(p["reachable"] for p in probes)
        report["dimension_reachability"] = rate(reached, len(probes))
        report["dimension_reachability"]["definition"] = "CLI resolves expected join keys without explicit paths"
        report["dimension_reachability"]["path_counts"] = dict(Counter(p["path_status"] for p in probes))
        queries = report["queries"] = [self.query(q) for q in ref.questions]
        report["query_failures"] = sum(q["status"] != "passed" for q in queries)
        report["query_status"] = "failed" if report["query_failures"] else "passed"
        report["checks"] = {
            "pure_ossie_checked": pure["status"] == "passed",
            "all_tables_profiled": {t["name"] for t in self.profile["tables"]} == set(ref.roles),
            "all_model_roles_correct": report["table_roles"]["accuracy"]["value"] == 1,
            "all_strict_candidates_found": all(t["strict_hit"] for t in edges["targets"]) if probes else None,
            "no_incorrect_adoptions_in_scope": not edges["incorrect_adoptions"],
            "no_unsafe_sums_in_scope": not report["aggregation"]["unsafe_sums"],
            "all_dimensions_reachable": reached == len(probes) if probes else None,
            "all_queries_reconciled": not report["query_failures"],
        }
        if False not in report["checks"].values():
            report["status"] = "passed"


def run(tpcds: Path | None = None, *, include_daily: bool = False) -> dict:
    external = tpcds.resolve() if tpcds else None
    names = list(DAILY) if include_daily or not external else []
    if external:
        names.append("tpcds")
    trials = {name: Trial(name) for name in names}
    report = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "versions": {"metrickite": metrickite.__version__, "duckdb": duckdb.__version__,
                     "python": platform.python_version(),
                     "engine_sha256": source_version(Path(metrickite.__file__).parent),
                     "benchmark_sha256": source_version(Path(__file__).parent)},
        "mode": "engine_only", "agent_assisted": "not_applicable", "sql_dbt": "not_applicable",
        "cases": {name: trial.report for name, trial in trials.items()},
    }
    with tempfile.TemporaryDirectory(prefix="metrickite-benchmark-") as tmp:
        for name, trial in trials.items():
            work = Path(tmp) / name
            work.mkdir()
            with chdir(work):
                try:
                    trial.freeze(external if name == "tpcds" else None)
                except Exception as exc:
                    trial.report["error"] = str(exc)
        # No question, gold label or reference SQL is needed in the modeling phase.
        for name, trial in trials.items():
            if "error" in trial.report:
                continue
            with chdir(Path(tmp) / name):
                try:
                    trial.evaluate()
                except Exception as exc:
                    trial.report["error"] = str(exc)
    from .p0 import summarize

    report["p0"] = summarize(report["cases"])
    report["status"] = "passed" if all(t.report["status"] == "passed" for t in trials.values()) else "failed"
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tpcds", type=Path, help="Run this external DuckDB snapshot alone by default")
    parser.add_argument("--include-daily", action="store_true", help="Include daily cases alongside --tpcds")
    parser.add_argument("--output", type=Path, help="JSON report (defaults to stdout)")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any case failed")
    parser.add_argument("--check-p0", action="store_true", help="Require the complete daily + snapshot P0 suite")
    args = parser.parse_args(argv)
    if args.output and args.tpcds:
        if args.output.resolve() == args.tpcds.resolve() or (
            args.output.exists() and args.tpcds.exists() and args.output.samefile(args.tpcds)
        ):
            parser.error("Output must not overwrite the source database")
    report = run(args.tpcds, include_daily=args.include_daily)
    payload = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return int((args.check and report["status"] != "passed")
               or (args.check_p0 and report["p0"]["status"] != "passed"))


if __name__ == "__main__":
    raise SystemExit(main())
