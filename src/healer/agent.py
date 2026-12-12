"""Diagnose dbt failures, propose a fix, prove it works, and hand it to a human as a PR.

Inner loop (agent): diagnose → propose → policy check → apply in a sandbox → re-run → retry.
Outer loop (human): review the draft PR, or act on the incident if policy says not to auto-fix.
"""

from __future__ import annotations

import difflib
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .guardrails import RowLoss, check_test_weakening, key_columns, row_loss
from .llm import Proposer
from .runner import REF, Result, build

AUTO_FIXABLE = {"missing_column", "duplicate_key"}
ESCALATION_REASON = {
    "unexpected_value": "A new category value is a business decision. Widening `accepted_values` could hide a "
    "real problem, so the domain owner must decide how it should be reported.",
    "orphan_key": "Rows reference keys missing from the dimension. This is a source-data or load-order problem; "
    "dropping rows would silently lose revenue.",
    "null_key": "Nulls in a key column come from the source. Filling them in would invent data.",
    "source_duplicates": "Duplicates exist in the source itself, not from a join. The owner must say which row wins.",
    "unknown": "The failure doesn't match a known pattern.",
}
GUARDRAIL_ESCALATION = (
    "No honest fix was found. The edits that would turn the build green do it by weakening the tests "
    "(see the rejected fixes below), so the data problem needs the owner."
)
JOIN = re.compile(
    r"join\s+\{\{\s*ref\(['\"](\w+)['\"]\)\s*\}\}\s+as\s+(\w+)\s+on\s+(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)", re.IGNORECASE
)
MAX_CHANGED_LINES = 20


@dataclass
class Diagnosis:
    failure: str
    kind: str
    model: str
    detail: dict[str, Any]
    evidence: list[dict[str, Any]] = field(default_factory=list)

    @property
    def auto_fixable(self) -> bool:
        return self.kind in AUTO_FIXABLE


@dataclass
class Outcome:
    status: str  # fixed | escalated | gave_up | healthy
    diagnoses: list[Diagnosis]
    patch: str = ""
    rationale: str = ""
    attempts: list[str] = field(default_factory=list)
    verification: list[dict[str, Any]] = field(default_factory=list)
    owner: str | None = None
    row_loss: list[dict[str, Any]] = field(default_factory=list)  # per-model rows/keys before vs after the fix
    rejected: list[dict[str, Any]] = field(default_factory=list)  # fixes blocked by a guardrail, with the reason


def _rows(con: sqlite3.Connection, sql: str, limit: int = 5) -> list[dict[str, Any]]:
    cur = con.execute(f"{sql} LIMIT {limit}")
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def diagnose(project: Path, results: list[Result], con: sqlite3.Connection) -> list[Diagnosis]:
    out = []
    for r in results:
        if r.status == "error" and r.model:
            m = re.search(r"no such column: (?:\w+\.)?(\w+)", r.message)
            kind = "missing_column" if m else "unknown"
            out.append(
                Diagnosis(r.unique_id, kind, r.model, {"column": m.group(1) if m else None, "message": r.message})
            )
        elif r.status == "fail":
            t = r.test
            model, col = t["model"], t["column"]
            if t["kind"] == "unique":
                out.append(_diagnose_duplicates(project, con, r.unique_id, model, col))
            elif t["kind"] == "accepted_values":
                ev = _rows(
                    con,
                    f"SELECT {col}, COUNT(*) AS n FROM {model} WHERE {col} NOT IN "
                    f"({', '.join(repr(v) for v in t['args']['values'])}) GROUP BY {col}",
                )
                out.append(Diagnosis(r.unique_id, "unexpected_value", model, {"column": col}, ev))
            elif t["kind"] == "relationships":
                parent = REF.sub(r"\1", "{{ " + t["args"]["to"] + " }}")
                ev = _rows(
                    con,
                    f"SELECT {col}, COUNT(*) AS n FROM {model} WHERE {col} NOT IN "
                    f"(SELECT {t['args']['field']} FROM {parent}) GROUP BY {col}",
                )
                out.append(Diagnosis(r.unique_id, "orphan_key", model, {"column": col}, ev))
            elif t["kind"] == "not_null":
                out.append(
                    Diagnosis(
                        r.unique_id,
                        "null_key",
                        model,
                        {"column": col},
                        _rows(con, f"SELECT * FROM {model} WHERE {col} IS NULL"),
                    )
                )
    return out


def _diagnose_duplicates(project: Path, con: sqlite3.Connection, uid: str, model: str, col: str) -> Diagnosis:
    sql = (project / "models" / f"{model}.sql").read_text()
    for upstream, alias, _a, _ka, _b, kb in JOIN.findall(sql):
        dupes = _rows(
            con,
            f"SELECT * FROM {upstream} WHERE {kb} IN "
            f"(SELECT {kb} FROM {upstream} GROUP BY {kb} HAVING COUNT(*) > 1) ORDER BY {kb}",
        )
        if dupes:
            up_sql = (project / "models" / f"{upstream}.sql").read_text()
            refs = REF.findall(up_sql)
            return Diagnosis(
                uid,
                "duplicate_key",
                model,
                {
                    "column": col,
                    "upstream_model": upstream,
                    "join_key": kb,
                    "upstream_pk": _columns(con, upstream)[0],
                    "upstream_ref": refs[0] if refs else upstream,
                    "join_alias": alias,
                },
                dupes,
            )
    return Diagnosis(
        uid,
        "source_duplicates",
        model,
        {"column": col},
        _rows(con, f"SELECT {col}, COUNT(*) AS n FROM {model} GROUP BY {col} HAVING n > 1"),
    )


def _target_file(d: Diagnosis) -> str:
    return f"models/{d.detail['upstream_model'] if d.kind == 'duplicate_key' else d.model}.sql"


def check_policy(edit: dict[str, Any], project: Path) -> str | None:
    """Return why an edit is not allowed, or None."""
    file = edit.get("file", "")
    if not re.fullmatch(r"models/[\w/]+\.sql", file):
        return f"Only .sql files under models/ may be edited (got {file!r})."
    path = project / file
    if not path.exists():
        return f"{file} does not exist."
    text = path.read_text()
    if text.count(edit.get("find", "\0")) != 1:
        return "`find` must appear exactly once in the file."
    if re.search(r"\b(drop|delete|truncate|insert|update)\b", edit.get("replace", ""), re.IGNORECASE):
        return "Edits may not contain DML/DDL."
    changed = len(edit["replace"].splitlines()) + len(edit["find"].splitlines())
    if changed > MAX_CHANGED_LINES:
        return f"Edit too large ({changed} lines); a human should do this one."
    return None


def verify(
    project: Path,
    edit: dict[str, Any],
    baseline: list[Result],
    target: str,
    baseline_con: sqlite3.Connection | None = None,
) -> tuple[bool, list[dict[str, Any]], RowLoss]:
    """Apply the edit to a sandbox copy, rebuild, and compare with the baseline: test statuses, and
    (when the baseline connection is given) rows and key coverage of every model (row-loss check)."""
    with tempfile.TemporaryDirectory() as tmp:
        sandbox = Path(tmp) / "project"
        shutil.copytree(project, sandbox)
        f = sandbox / edit["file"]
        f.write_text(f.read_text().replace(edit["find"], edit["replace"], 1))
        after, con = build(sandbox)
        try:
            models = sorted(p.stem for p in (sandbox / "models").glob("*.sql"))
            loss = row_loss(baseline_con, con, models, key_columns(project)) if baseline_con else RowLoss()
        finally:
            con.close()
    before = {r.unique_id: r.status for r in baseline}
    now = {r.unique_id: r.status for r in after}
    ok_states = {"success", "pass"}
    regressions = [u for u, s in before.items() if s in ok_states and now.get(u) not in ok_states]
    table = [{"check": u, "before": before.get(u), "after": s} for u, s in now.items() if before.get(u) != s]
    fixed = now.get(target) in ok_states and not regressions and all(s in ok_states for s in now.values())
    return fixed, table, loss


def _diff(project: Path, edit: dict[str, Any]) -> str:
    original = (project / edit["file"]).read_text()
    new = original.replace(edit["find"], edit["replace"], 1)
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{edit['file']}",
            tofile=f"b/{edit['file']}",
        )
    )


def _owner(project: Path, model: str, seen: set[str] | None = None) -> str | None:
    """``meta.owner`` of the model, or else of the nearest downstream model that has one."""
    for path in (project / "models").glob("*.yml"):
        for m in (yaml.safe_load(path.read_text()) or {}).get("models", []):
            if m["name"] == model and m.get("meta", {}).get("owner"):
                return str(m["meta"]["owner"])
    seen = (seen or set()) | {model}
    for path in sorted((project / "models").glob("*.sql")):
        refs_model = path.stem not in seen and model in REF.findall(path.read_text())
        if refs_model and (owner := _owner(project, path.stem, seen)):
            return owner
    return None


def heal(project: Path, proposer: Proposer, max_attempts: int = 3) -> Outcome:
    results, con = build(project)
    diagnoses = diagnose(project, results, con)
    if not diagnoses:
        return Outcome("healthy", [])
    owner = _owner(project, diagnoses[0].model)
    blocking = [d for d in diagnoses if not d.auto_fixable]
    if blocking:
        return Outcome("escalated", diagnoses, owner=owner, rationale=ESCALATION_REASON[blocking[0].kind])

    d = diagnoses[0]
    file = _target_file(d)
    upstream = [c for ref in REF.findall((project / f"models/{d.model}.sql").read_text()) for c in _columns(con, ref)]
    payload: dict[str, Any] = {
        "diagnosis": {"kind": d.kind, "model": d.model, "detail": d.detail},
        "file": file,
        "file_content": (project / file).read_text(),
        "model_file": f"models/{d.model}.sql",
        "model_content": (project / f"models/{d.model}.sql").read_text(),
        "upstream_columns": upstream,
        "evidence": d.evidence,
        "attempt": 0,
        "previous_attempt": None,
    }
    outcome = Outcome("gave_up", diagnoses, owner=owner)
    try:
        for attempt in range(max_attempts):
            payload["attempt"] = attempt
            edit = proposer.propose(payload)
            if not edit:
                outcome.attempts.append("Proposer returned no edit.")
                break
            if reason := check_policy(edit, project):
                outcome.attempts.append(f"Rejected by policy: {reason}")
                payload["previous_attempt"] = {"edit": edit, "error": reason}
                continue
            if reason := check_test_weakening(edit, project):
                outcome.attempts.append(f"Blocked by test-weakening guardrail: {reason}")
                outcome.rejected.append({"guardrail": "test_weakening", "reason": reason, "patch": _diff(project, edit)})
                payload["previous_attempt"] = {"edit": edit, "error": reason}
                continue
            fixed, table, loss = verify(project, edit, results, d.failure, con)
            outcome.verification = table
            outcome.row_loss = loss.table()
            if loss.problems:
                reason = " ".join(loss.problems)
                outcome.attempts.append(f"Blocked by row-loss check: {reason}")
                outcome.rejected.append({"guardrail": "row_loss", "reason": reason, "patch": _diff(project, edit)})
                payload["previous_attempt"] = {"edit": edit, "error": f"Row-loss check failed: {reason}"}
                continue
            outcome.attempts.append("Verified: all checks pass." if fixed else "Verification failed.")
            if fixed:
                outcome.status = "fixed"
                outcome.rationale = edit.get("rationale", "")
                outcome.patch = _diff(project, edit)
                return outcome
            payload["previous_attempt"] = {"edit": edit, "error": "Verification failed", "checks": table}
    finally:
        con.close()
    if outcome.rejected:
        # Shortcuts were the only way to green: that's a data problem for the owner, not a failed fix.
        outcome.status = "escalated"
        outcome.rationale = GUARDRAIL_ESCALATION
        outcome.verification, outcome.row_loss = [], []
    return outcome
