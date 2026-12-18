"""A tiny dbt-compatible runner on SQLite, so the agent can re-verify its own fixes offline.

It understands `ref()`, seeds, and the four generic dbt tests, and reports results with dbt's
statuses (success/error/pass/fail/skipped). For real projects, ``healer.dbt_mode`` reads dbt's own
run_results.json/manifest.json and verifies with a real dbt command instead.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

import yaml

REF = re.compile(r"\{\{\s*ref\(['\"](\w+)['\"]\)\s*\}\}")


@dataclass
class Result:
    unique_id: str
    status: str  # success | error | pass | fail | skipped
    message: str = ""
    failures: int = 0
    model: str | None = None
    test: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"unique_id": self.unique_id, "status": self.status, "message": self.message, "failures": self.failures}


def _typed(v: str) -> Any:
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return None if v == "" else v


def load_seeds(con: sqlite3.Connection, seeds: Path) -> None:
    for path in sorted(seeds.glob("*.csv")):
        with open(path, newline="") as fh:
            rows = list(csv.DictReader(fh))
        cols = list(rows[0]) if rows else []
        con.execute(f"CREATE TABLE {path.stem} ({', '.join(cols)})")
        con.executemany(
            f"INSERT INTO {path.stem} VALUES ({', '.join('?' * len(cols))})",
            [[_typed(r[c]) for c in cols] for r in rows],
        )


def tests_from_yaml(project: Path) -> list[dict[str, Any]]:
    tests = []
    for path in sorted((project / "models").rglob("*.yml")):
        for model in (yaml.safe_load(path.read_text()) or {}).get("models", []) or []:
            for col in model.get("columns", []) or []:
                for t in col.get("data_tests", col.get("tests", [])) or []:
                    kind, raw = (t, None) if isinstance(t, str) else next(iter(t.items()))
                    args: dict[str, Any] = raw or {}
                    args = args.get("arguments", args)
                    tests.append(
                        {
                            "model": model["name"],
                            "column": col["name"],
                            "kind": kind,
                            "args": args,
                            "unique_id": f"test.{kind}_{model['name']}_{col['name']}",
                        }
                    )
    return tests


def _test_sql(t: dict[str, Any]) -> str:
    m, c, a = t["model"], t["column"], t["args"]
    if t["kind"] == "unique":
        return f"SELECT {c} FROM {m} WHERE {c} IS NOT NULL GROUP BY {c} HAVING COUNT(*) > 1"
    if t["kind"] == "not_null":
        return f"SELECT * FROM {m} WHERE {c} IS NULL"
    if t["kind"] == "accepted_values":
        values = ", ".join("'" + str(v).replace("'", "''") + "'" for v in a["values"])
        return f"SELECT {c}, COUNT(*) AS n FROM {m} WHERE {c} NOT IN ({values}) GROUP BY {c}"
    if t["kind"] == "relationships":
        to = REF.sub(r"\1", "{{ " + a["to"] + " }}") if "ref(" in a["to"] else a["to"]
        return f"SELECT {c} FROM {m} WHERE {c} IS NOT NULL AND {c} NOT IN (SELECT {a['field']} FROM {to})"
    raise ValueError(f"Unsupported test {t['kind']}")


def build(
    project: Path, seeds: Path | None = None, db: Path | str = ":memory:"
) -> tuple[list[Result], sqlite3.Connection]:
    """`dbt build` equivalent: seeds, models in DAG order, then tests. Returns results and connection."""
    con = sqlite3.connect(str(db))
    load_seeds(con, seeds or project / "seeds")
    sql = {p.stem: p.read_text() for p in sorted((project / "models").glob("*.sql"))}
    graph = {name: {r for r in REF.findall(body) if r in sql} for name, body in sql.items()}
    results: list[Result] = []
    failed: set[str] = set()
    for name in TopologicalSorter(graph).static_order():
        uid = f"model.{name}"
        if graph[name] & failed:
            results.append(Result(uid, "skipped", "upstream failed", model=name))
            failed.add(name)
            continue
        rendered = REF.sub(r"\1", sql[name])
        try:
            con.execute(f"CREATE TABLE {name} AS {rendered}")
            results.append(Result(uid, "success", model=name))
        except sqlite3.Error as exc:
            results.append(Result(uid, "error", f"Database Error in model {name}: {exc}", model=name))
            failed.add(name)
    for t in tests_from_yaml(project):
        if t["model"] in failed or t["model"] not in sql:
            results.append(Result(t["unique_id"], "skipped", "model not built", model=t["model"], test=t))
            continue
        rows = con.execute(_test_sql(t)).fetchall()
        n = sum(r[-1] for r in rows) if t["kind"] == "accepted_values" else len(rows)
        results.append(
            Result(
                t["unique_id"],
                "fail" if n else "pass",
                f"Got {n} result(s), configured to fail if != 0" if n else "",
                n,
                t["model"],
                t,
            )
        )
    return results, con
