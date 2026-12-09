"""Write the hand-off for the human: a draft PR, or an incident when policy says don't auto-fix."""

from __future__ import annotations

import json
from pathlib import Path

from .agent import Outcome


def _evidence(rows: list[dict]) -> str:
    if not rows:
        return "_none_"
    cols = list(rows[0])
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(str(r[c]) for c in cols) + " |" for r in rows]
    return "\n".join(lines)


def pr_body(o: Outcome, scenario: str) -> str:
    d = o.diagnoses[0]
    checks = "\n".join(f"| `{c['check']}` | {c['before']} | {c['after']} |" for c in o.verification)
    return f"""## 🔧 Auto-fix: {d.kind.replace("_", " ")} in `{d.model}`

**Failure:** `{d.failure}`
**Why:** {o.rationale}

### Change
```diff
{o.patch.rstrip()}
```

### Evidence
{_evidence(d.evidence)}

### Verification (sandbox rebuild)
| Check | Before | After |
|---|---|---|
{checks}

All models and tests pass after the change. Attempts: {len(o.attempts)}.

> Prepared by the self-healing agent for `{scenario}` and opened as a **draft** PR. A human reviews and merges.
"""


def incident(o: Outcome, scenario: str) -> str:
    parts = [
        f"## 🚨 dbt incident: {scenario}",
        "",
        f"**Owner:** {o.owner or 'unassigned'}",
        f"**Why not auto-fixed:** {o.rationale}",
        "",
    ]
    for d in o.diagnoses:
        parts += [f"### `{d.failure}` ({d.kind.replace('_', ' ')})", "", _evidence(d.evidence), ""]
    parts.append(
        "**Options for the owner:** accept and update the test/model, fix upstream data, or "
        "quarantine the rows while the source is fixed."
    )
    return "\n".join(parts) + "\n"


def write(o: Outcome, scenario: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    if o.status == "fixed":
        (out_dir / "fix.patch").write_text(o.patch)
        path = out_dir / "PR.md"
        path.write_text(pr_body(o, scenario))
    else:
        path = out_dir / "INCIDENT.md"
        path.write_text(incident(o, scenario))
    (out_dir / "outcome.json").write_text(
        json.dumps({"status": o.status, "attempts": o.attempts, "failures": [d.failure for d in o.diagnoses]}, indent=2)
    )
    return path
