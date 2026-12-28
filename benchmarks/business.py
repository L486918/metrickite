"""Run python -m benchmarks.business --db SNAPSHOT --out NEW_DIRECTORY [--help]."""

from __future__ import annotations

import argparse
from contextlib import chdir, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import platform
import shutil
from time import perf_counter

import duckdb
import metrickite
from metrickite import cli, load_catalog
from metrickite.governance import confirmation
from metrickite.governance.reconciliation import data_version

from .automatic_modeling import IntegrityError, digest, source_version


def now():
    return datetime.now(timezone.utc).isoformat()


def versions():
    return {
        "python": platform.python_version(), "duckdb": duckdb.__version__, "metrickite": metrickite.__version__,
        "engine_sha256": source_version(Path(metrickite.__file__).parent),
        "benchmark_sha256": source_version(Path(__file__).parent),
    }


def save(path, payload):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, ensure_ascii=False, allow_nan=False, default=str)
        stream.write("\n")


def freeze(path):
    if path.is_symlink() or not path.is_file():
        raise IntegrityError(f"Expected a new regular file: {path}")
    path.chmod(0o400)
    return digest(path)


class Trial:
    """All CLI paths and commands are relative to this trial's private directory."""

    db = Path("../source.duckdb")

    def __init__(self, mode, version):
        self.mode = mode
        self.model = Path("draft.yaml")
        self.sha = self.catalog = None
        self.scopes = {}
        self.report = {
            "status": "failed", "stage": "modeling", "data_version": version,
            "actor": "engine", "clarifications_answered": 0, "manual_interventions": 0,
            "hints": {}, "execution": [], "queries": [], "no_manual_intervention": True,
        }

    def verify(self):
        if self.sha and (self.model.is_symlink() or not self.model.is_file()
                         or digest(self.model) != self.sha):
            raise IntegrityError(f"Frozen model changed: {self.model}")

    def command(self, *args, required=True, replay=False):
        self.verify()
        argv = list(map(str, args))
        entry = {"module": "metrickite.governance.confirmation" if replay else "metrickite.cli",
                 "argv": argv, "model_sha256": self.sha}
        self.report["execution"].append(entry)
        start = perf_counter()
        try:
            with redirect_stdout(io.StringIO()) as output:
                rc = (confirmation if replay else cli).main(argv)
            result = json.loads(output.getvalue())
            entry["exit_code"] = rc
            entry.update({k: result[k] for k in (
                "ok", "code", "message", "expected", "candidates", "repair_hint",
                "catalog_version", "session_id", "frame_id", "row_count", "compiled_sql",
            ) if k in result})
            if rc or not result["ok"]:
                if required:
                    raise ValueError(f"{result.get('code')}: {result.get('message')}")
            elif self.catalog and self.catalog.version_hash != result.get("catalog_version"):
                raise IntegrityError(f"Catalog version mismatch during {argv[0]}")
            return result
        finally:
            entry["elapsed_ms"] = round((perf_counter() - start) * 1000, 1)
            self.verify()

    def _hints(self, directory):
        for path in sorted(directory.rglob("*.sql")):
            if not path.is_file() or path.is_symlink():
                raise ValueError("Expected regular SQL files")
            dest = Path("hints") / path.relative_to(directory)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
            self.report["hints"][str(dest)] = freeze(dest)
        if not self.report["hints"]:
            raise ValueError("No SQL/dbt files supplied")

    def _replay(self, record, actor):
        path = Path("record.json")
        shutil.copyfile(record, path)
        self.report["record_sha256"] = freeze(path)
        decisions = json.loads(path.read_bytes())
        if any(s.get("start_date") or s.get("end_date") for s in decisions["confirmed"]):
            raise ValueError("Confirm general roles without evaluation date ranges")
        candidate = Path("confirmed.yaml")
        replay = self.command("--draft", self.model, "--record", path, "--source", self.db,
                              "--output", candidate, "--actor", actor, replay=True)
        if (replay["actor"] != actor or replay["draft_sha256"] != self.sha
                or freeze(candidate) != replay["candidate_sha256"]):
            raise IntegrityError("Confirmation replay mismatch")
        self.report.update({
            "replay": replay, "discovery": decisions["discovery"], "confirmed": decisions["confirmed"],
            "changes": {key: len(nodes) for key, nodes in decisions["changes"].items()},
        })
        self.scopes = {s["name"]: s for s in replay["audit_request"]["scopes"]}
        self.model = candidate
        self.sha = replay["candidate_sha256"]

    def build(self, *, record=None, actor=None, clarifications=None, manual_interventions=None, sql_dir=None):
        flags = []
        if sql_dir:
            self._hints(sql_dir)
            flags = ["--sql-dir", "hints"]
        if record:
            self.report.update(actor=actor, clarifications_answered=clarifications,
                               manual_interventions=manual_interventions,
                               no_manual_intervention=actor == "host_agent" and manual_interventions == 0)
        profile = Path("profile.json")
        stats = self.command("profile", self.db, *flags, "--output", profile)["profiling_stats"]
        self.report.update(profile=stats, profile_sha256=freeze(profile))
        self.report["lineage"] = [
            {k: edge[k] for k in ("from_table", "from_column", "to_table", "to_column", "lineage_sources")}
            for edge in json.loads(profile.read_bytes())["candidate_relationships"] if edge.get("lineage_sources")
        ]
        draft = self.command("scaffold", self.db, "--name", "business", *flags, "--output", self.model)
        self.sha = freeze(self.model)
        validated = self.command("validate", self.model)
        self.report.update(draft={"sha256": self.sha, **validated},
                           clarifications_asked=len(draft["clarification_questions"]),
                           clarification_questions=draft["clarification_questions"])
        if not validated["strict_ossie"]:
            raise IntegrityError("Draft has not passed strict validation")
        if record:
            self._replay(record, actor)
            validated = self.command("validate", self.model)
        self.catalog = load_catalog(self.model, strict_ossie=True)
        if not validated["strict_ossie"] or self.catalog.version_hash != validated["catalog_version"]:
            raise IntegrityError("Frozen catalog mismatch")
        self.verify()
        self.report.update(model={"path": str(self.model), "sha256": self.sha, **validated},
                           stage="frozen", frozen_at=now())


def run(db: Path, out: Path, *, record: Path | None = None, actor: str | None = None,
        clarifications: int | None = None, manual_interventions: int | None = None,
        sql_dir: Path | None = None, suite=None) -> dict:
    """Run isolated builds, then call suite(read_only_connection) once for all modes."""
    if record is None:
        if any(v is not None for v in (actor, clarifications, manual_interventions)):
            raise ValueError("Attribution requires --record")
    elif actor not in {"human", "host_agent"} or any(
        type(n) is not int or n < 0 for n in (clarifications, manual_interventions)
    ):
        raise ValueError("Supply --actor, --clarifications and --manual-interventions with --record")
    if not db.is_file() or db.suffix.lower() not in {".duckdb", ".db"}:
        raise ValueError("Supply a closed DuckDB snapshot")
    db = db.resolve()
    version = data_version(db)
    out = out.resolve()
    out.mkdir(parents=True, mode=0o700)
    snapshot = out / "source.duckdb"
    shutil.copyfile(db, snapshot)
    if "sha256:" + freeze(snapshot) != version:
        raise IntegrityError("Snapshot changed during copy")
    modes = {}
    target = "agent_assisted" if record else "engine_only"
    report = {"started_at": now(), "data_version": version, "modes": modes, "status": "failed",
              "required_mode": target}
    builds = {"engine_only": {}}
    if record:
        builds["agent_assisted"] = dict(record=record.resolve(), actor=actor,
                                         clarifications=clarifications, manual_interventions=manual_interventions)
    else:
        modes["agent_assisted"] = {"status": "not_applicable", "reason": "No confirmation supplied"}
    if sql_dir:
        builds["sql_dbt"] = {"sql_dir": sql_dir.resolve()}
    else:
        modes["sql_dbt"] = {"status": "not_applicable", "reason": "No historical SQL/dbt supplied"}
    replay = ["python", "-m", "benchmarks.business", "--db", "source.duckdb", "--out", "replayed"]
    if record:
        replay += ["--record", "agent_assisted/record.json", "--actor", actor,
                   "--clarifications", str(clarifications), "--manual-interventions", str(manual_interventions)]
    if sql_dir:
        replay += ["--sql-dir", "sql_dbt/hints"]
    if suite is None:
        report["replay_argv"] = replay + ["--check"]
    frozen = []
    for name, inputs in builds.items():
        trial = Trial(name, version)
        modes[name] = trial.report
        (out / name).mkdir()
        with chdir(out / name):
            try:
                trial.build(**inputs)
                frozen.append(trial)
            except Exception as exc:
                trial.report["error"] = str(exc)

    # The evaluator, its physical bindings, holdouts and SQL are outside all builds.
    report["versions"] = versions()
    try:
        if data_version(snapshot) != version:
            raise IntegrityError("Snapshot changed during modeling")
        if record and "draft" in modes["agent_assisted"] and "draft" in modes["engine_only"]:
            if modes["agent_assisted"]["draft"]["sha256"] != modes["engine_only"]["draft"]["sha256"]:
                raise IntegrityError("Inconsistent drafts from the same unhinted input")
        if suite is None:
            from .business_tpcds import questions as suite
        from .business_evaluation import evaluate, references

        report["evaluation_started_at"] = now()
        report["suite"] = f"{suite.__module__}.{suite.__name__}"
        with duckdb.connect(str(snapshot), read_only=True) as conn:
            cases = references(conn, suite)
        report["questions"] = [q.summary(rows) for q, rows in cases]
        save(out / "references.json", report["questions"])
        for trial in frozen:
            with chdir(out / trial.mode):
                try:
                    trial.report["stage"] = "evaluation"
                    trial.verify()
                    evaluate(trial, cases)
                    trial.verify()
                    trial.report["stage"] = "evaluated"
                except Exception as exc:
                    trial.report.update(status="failed", error=str(exc))
        if data_version(snapshot) != version:
            raise IntegrityError("Snapshot changed during evaluation")
        report["versions_verified"] = versions() == report["versions"]
        if not report["versions_verified"]:
            raise IntegrityError("Source version changed during evaluation")
        if all(modes[name]["stage"] == "evaluated" for name in builds) and modes[target]["status"] == "passed":
            report["status"] = "passed"
    except Exception as exc:
        report["error"] = str(exc)
    report["finished_at"] = now()
    save(out / "report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path, help="New private directory for snapshot, evidence and report")
    parser.add_argument("--record", type=Path, help="Current metrickite.governance.confirmation JSON, not a model")
    parser.add_argument("--actor", choices=["host_agent", "human"])
    parser.add_argument("--clarifications", type=int, help="Number of clarifications answered")
    parser.add_argument("--manual-interventions", type=int, help="Number of manual interventions")
    parser.add_argument("--sql-dir", type=Path, help="Trusted historical SQL/dbt only, for the third build")
    parser.add_argument("--check", action="store_true", help="Require confirmed acceptance, or engine acceptance alone")
    args = vars(parser.parse_args(argv))
    check = args.pop("check")
    try:
        result = run(**args)
    except (OSError, ValueError, IntegrityError) as exc:
        parser.error(str(exc))
    print(json.dumps({"report": str(args["out"] / "report.json"), "status": result["status"],
                      "modes": {k: v["status"] for k, v in result["modes"].items()},
                      "error": result.get("error")}, ensure_ascii=False))
    return int(check and result["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
