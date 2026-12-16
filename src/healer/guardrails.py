"""Guardrails against fixes that make the tests green by weakening them indirectly.

The edit policy already stops the proposer from touching tests or YAML. A determined (or desperate)
proposer can still turn a test green by changing the data the test sees:

- filtering out the rows that fail (``where customer_id is not null``, ``not in (<bad keys>)``);
- masking nulls in a key column (``coalesce(customer_id, 0)``);
- stubbing a tested column with a constant (``null as status``);
- turning a ``left join`` into an inner join so orphans silently disappear;
- blanking a column for the problem rows (joining a filtered dimension).

Two layers catch these:

1. **Static rules** read the edit before anything runs (``check_test_weakening``).
2. **Row-loss check** compares every model that built before the fix with the same model after it, in
   the sandbox (``row_loss``): key values must not disappear, nulls in key columns must not vanish,
   and no key may lose a value it had in another column. Removing duplicate rows is fine; removing
   entities, or the facts about them, is not.

Key columns are the columns that carry ``unique``, ``not_null`` or ``relationships`` tests anywhere in
the project, matched by name in every model that has them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import db
from .runner import tests_from_yaml

KEY_TESTS = {"unique", "not_null", "relationships"}
NULL_MASK_FUNCS = r"(?:coalesce|ifnull|nvl|isnull|nullif|zeroifnull)"


def key_columns(project: Path) -> set[str]:
    return {t["column"].lower() for t in tests_from_yaml(project) if t["kind"] in KEY_TESTS}


def tested_columns(project: Path) -> set[str]:
    return {t["column"].lower() for t in tests_from_yaml(project)}


def _added_lines(edit: dict[str, Any]) -> list[str]:
    before = set(edit.get("find", "").splitlines())
    return [line for line in edit.get("replace", "").splitlines() if line not in before]


def _strip_comments(line: str) -> str:
    return re.sub(r"--.*$", "", line)


def check_test_weakening(edit: dict[str, Any], project: Path) -> str | None:
    """Why ``edit`` would weaken a test without fixing the data, or None."""
    keys, tested = key_columns(project), tested_columns(project)
    added = [_strip_comments(line).lower() for line in _added_lines(edit)]
    text = "\n".join(added)
    # Columns that the edit aliases to a key (``cust_id as customer_id``) count as that key.
    key_like = set(keys)
    for src, alias in re.findall(r"(\w+)\s+as\s+(\w+)", text):
        if alias in keys:
            key_like.add(src)
    if key_like:
        names = "|".join(sorted(map(re.escape, key_like)))
        filt = re.search(rf"\b(?:\w+\.)?({names})\s+(is\s+not\s+null|not\s+in\b|<>|!=)", text)
        if filt:
            return (
                f"Filters rows on key column `{filt.group(1)}` (`{filt.group(2)}`); that hides the failing rows "
                "instead of fixing them."
            )
        for line in added:
            if re.search(rf"\b{NULL_MASK_FUNCS}\s*\(", line) and re.search(rf"\b({names})\b", line):
                col = re.search(rf"\b({names})\b", line)
                assert col is not None
                return f"Masks nulls in key column `{col.group(1)}` with a default value."
    if tested:
        names = "|".join(sorted(map(re.escape, tested)))
        stub = re.search(rf"^\s*,?\s*(null|'[^']*'|-?\d+(?:\.\d+)?)\s+as\s+({names})\b", text, re.MULTILINE)
        if stub:
            return f"Replaces tested column `{stub.group(2)}` with the constant `{stub.group(1)}`."
    find = edit.get("find", "").lower()
    if re.search(r"\bleft\s+(?:outer\s+)?join\b", find):
        left = len(re.findall(r"\bleft\s+(?:outer\s+)?join\b", find))
        if len(re.findall(r"\bleft\s+(?:outer\s+)?join\b", edit.get("replace", "").lower())) < left:
            return "Turns a LEFT JOIN into an inner join, which silently drops rows without a match."
    return None


# --- row-loss check -----------------------------------------------------------------------------


@dataclass
class ModelDelta:
    model: str
    rows_before: int
    rows_after: int
    key: str | None = None
    keys_before: int | None = None
    keys_after: int | None = None


@dataclass
class RowLoss:
    deltas: list[ModelDelta] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def table(self) -> list[dict[str, Any]]:
        return [d.__dict__ for d in self.deltas]


def _distinct(con: Any, table: str, col: str) -> set[Any]:
    return {r[0] for r in con.execute(f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL").fetchall()}


def _count(con: Any, sql: str) -> int:
    return int(con.execute(sql).fetchone()[0])


def _sample(values: set[Any], n: int = 5) -> str:
    return ", ".join(map(str, sorted(values, key=str)[:n])) + (" …" if len(values) > n else "")


def row_loss(before: Any, after: Any, models: list[str], keys: set[str]) -> RowLoss:
    """Compare every model that exists in both builds. Models that did not build before are skipped:
    there is nothing to compare them with (the static rules still apply to them).

    Fails closed: without a connection to both builds (real-dbt mode on a warehouse with no reader),
    the result carries a problem, so the agent escalates instead of shipping an unchecked fix."""
    out = RowLoss()
    if before is None or after is None:
        out.problems.append(
            "Row-loss check could not run: no way to read this warehouse (supported: SQLite runner, DuckDB). "
            "A fix that hasn't been checked for lost rows isn't shipped."
        )
        return out
    common = db.tables(before) & db.tables(after)
    for model in models:
        if model not in common:
            continue
        cols_b, cols_a = db.columns(before, model), db.columns(after, model)
        rows_b, rows_a = _count(before, f"SELECT COUNT(*) FROM {model}"), _count(after, f"SELECT COUNT(*) FROM {model}")
        model_keys = [c for c in cols_b if c.lower() in keys and c in cols_a]
        if not model_keys:
            out.deltas.append(ModelDelta(model, rows_b, rows_a))
            continue
        pk = model_keys[0]
        vals_b, vals_a = _distinct(before, model, pk), _distinct(after, model, pk)
        out.deltas.append(ModelDelta(model, rows_b, rows_a, pk, len(vals_b), len(vals_a)))
        for k in model_keys:
            kb, ka = _distinct(before, model, k), _distinct(after, model, k)
            nulls_b = _count(before, f"SELECT COUNT(*) FROM {model} WHERE {k} IS NULL")
            nulls_a = _count(after, f"SELECT COUNT(*) FROM {model} WHERE {k} IS NULL")
            if lost := kb - ka:
                out.problems.append(f"`{model}.{k}`: {len(lost)} value(s) disappeared ({_sample(lost)}).")
            if nulls_a < nulls_b:
                how = "replaced by new values" if ka - kb else "removed"
                out.problems.append(f"`{model}.{k}`: {nulls_b - nulls_a} row(s) with a null key were {how}.")
        for col in cols_b:
            if col in model_keys or col not in cols_a:
                continue
            q = f"SELECT COUNT(DISTINCT {pk}) FROM {model} WHERE {col} IS NOT NULL"
            had, has = _count(before, q), _count(after, q)
            if has < had:
                out.problems.append(f"`{model}.{col}`: {had - has} `{pk}` value(s) lost their `{col}`.")
    return out
