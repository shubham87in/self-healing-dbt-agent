"""Materialize a broken copy of the demo project for a scenario."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path
from typing import Any

import yaml


def load(path: Path) -> list[dict[str, Any]]:
    return yaml.safe_load(path.read_text())


def materialize(project: Path, scenario: dict[str, Any], dest: Path) -> Path:
    shutil.copytree(project, dest, dirs_exist_ok=True)
    t = scenario["transform"]
    seed = dest / "seeds" / f"{t['file']}.csv"
    with open(seed, newline="") as fh:
        rows = list(csv.DictReader(fh))
    if renames := t.get("rename_column"):
        rows = [{renames.get(k, k): v for k, v in r.items()} for r in rows]
    if dropped := t.get("drop_column"):
        rows = [{k: v for k, v in r.items() if k != dropped} for r in rows]
    if dup := t.get("duplicate_rows"):
        # Conflicting copies of existing rows: same key, different attribute values.
        key = dup["key"]
        rows += [{**r, **{k: str(v) for k, v in dup["set"].items()}} for r in rows if int(r[key]) in dup["ids"]]
    if ids := t.get("duplicate_order_ids"):
        next_id = max(int(r["payment_id"]) for r in rows) + 1
        for r in [r for r in rows if int(r["order_id"]) in ids]:
            rows.append({**r, "payment_id": str(next_id), "payment_method": "card"})
            next_id += 1
    if sets := t.get("set"):
        for r in rows:
            if int(r[t.get("where_key", "order_id")]) in t["where_order_ids"]:
                r.update({k: str(v) for k, v in sets.items()})
    with open(seed, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return dest
