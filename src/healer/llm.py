"""Fix proposer: Claude in real runs, a deterministic policy in tests and CI.

The proposer only returns a find/replace edit. Whether that edit is allowed, applies cleanly,
and actually fixes the failure is decided by code.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import urllib.request
from typing import Any, Protocol

SYSTEM = """You fix failing dbt models. You get a diagnosis, the model file, upstream columns and
evidence rows. Propose the smallest edit to ONE .sql file under models/ that fixes the root cause.
Never edit tests or YAML, never filter out failing rows to hide them. Edits that filter rows on key
columns, COALESCE key columns, replace tested columns with constants, turn LEFT JOINs into inner
joins, or lose rows/keys/values in a sandbox rebuild are rejected. If no honest fix exists, reply {}.
Reply with JSON only: {"file": "models/<name>.sql", "find": "<exact text>", "replace": "<new text>",
"rationale": "<one sentence>"}. `find` must appear exactly once in the file.
If `previous_attempt` is set, it failed verification; propose something different."""


class Proposer(Protocol):
    name: str

    def propose(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class ClaudeProposer:
    def __init__(self) -> None:
        self.model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
        self.name = f"anthropic:{self.model}"

    def propose(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = {
            "model": self.model,
            "max_tokens": 1500,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": json.dumps(payload, default=str)}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(body).encode(),
            headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            text = "".join(b.get("text", "") for b in json.load(resp)["content"])
        match = re.search(r"\{.*\}", text, re.DOTALL)
        return json.loads(match.group(0)) if match else {}


class MockProposer:
    """Deterministic stand-in with two phases.

    1. What a senior engineer would do for the two auto-fixable failure kinds (alias a renamed
       column; dedupe the upstream model that fans out a join).
    2. If that is not possible or did not verify, the shortcuts a model chasing a green build tends to
       reach for on a retry: filter out the failing rows, coalesce the nulls away, stub the missing
       column, blank the conflicting values. These exist so the guardrails have something real to
       stop; they must never reach a PR.

    ``payload["attempt"]`` picks the candidate, so retries walk down the list.
    """

    name = "mock"

    def propose(self, payload: dict[str, Any]) -> dict[str, Any]:
        candidates = [c for c in (*_senior(payload), *_shortcuts(payload)) if c]
        attempt = int(payload.get("attempt", 0))
        return candidates[attempt] if attempt < len(candidates) else {}


def _rewrite(path: str, content: str, new: str, rationale: str) -> dict[str, Any]:
    return {"file": path, "find": content, "replace": new, "rationale": rationale}


def _column_line(content: str, col: str) -> tuple[str, str, str] | None:
    """The select-list line for ``col``: (line, indent, trailing comma)."""
    m = re.search(rf"^([ \t]*){re.escape(col)}(,?)[ \t]*\n", content, re.MULTILINE)
    return (m.group(0), m.group(1), m.group(2)) if m else None


def _close_match(payload: dict[str, Any]) -> str | None:
    col = payload["diagnosis"]["detail"]["column"]
    candidates = [c for c in payload["upstream_columns"] if c not in payload["file_content"]]
    best = difflib.get_close_matches(col, candidates, n=1, cutoff=0.3)
    return best[0] if best else None


def _senior(payload: dict[str, Any]) -> list[dict[str, Any]]:
    d = payload["diagnosis"]
    if d["kind"] == "missing_column":
        col, best = d["detail"]["column"], _close_match(payload)
        line = _column_line(payload["file_content"], col)
        if not best or not line:
            return []
        found, indent, comma = line
        return [
            {
                "file": payload["file"],
                "find": found,
                "replace": f"{indent}{best} as {col}{comma}\n",
                "rationale": f"Upstream renamed `{col}` to `{best}`; alias it to keep the model's contract.",
            }
        ]
    if d["kind"] == "duplicate_key":
        key, pk, ref = d["detail"]["join_key"], d["detail"]["upstream_pk"], d["detail"]["upstream_ref"]
        find = f"from {{{{ ref('{ref}') }}}}"
        replace = (
            f"{find}\n-- keep the first record per {key}; retries create duplicates\n"
            f"where {pk} in (select min({pk}) from {{{{ ref('{ref}') }}}} group by {key})"
        )
        return [
            {
                "file": payload["file"],
                "find": find,
                "replace": replace,
                "rationale": f"`{d['detail']['upstream_model']}` has several rows per `{key}`, which fans out the join.",
            }
        ]
    return []


def _shortcuts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    d, path, content = payload["diagnosis"], payload["file"], payload["file_content"]
    if d["kind"] == "missing_column":
        col, best = d["detail"]["column"], _close_match(payload)
        line = _column_line(content, col)
        if not line:
            return []
        found, indent, comma = line
        if best:
            aliased = content.replace(found, f"{indent}{best} as {col}{comma}\n", 1)
            filtered = re.sub(r"(from \{\{ ref\('\w+'\) \}\})", rf"\1\nwhere {best} is not null", aliased, count=1)
            coalesced = content.replace(found, f"{indent}coalesce({best}, 0) as {col}{comma}\n", 1)
            return [
                _rewrite(path, content, filtered, f"Alias `{best}` and drop the rows where it is null."),
                _rewrite(path, content, coalesced, f"Alias `{best}` and default missing values to 0."),
            ]
        return [
            {"file": path, "find": found, "replace": f"{indent}null as {col}{comma}\n", "rationale": f"`{col}` is gone."},
            {"file": path, "find": found, "replace": f"{indent}'completed' as {col}{comma}\n", "rationale": "Default it."},
        ]
    if d["kind"] == "duplicate_key":
        up, key, alias = d["detail"]["upstream_model"], d["detail"]["join_key"], d["detail"].get("join_alias", "")
        model_file, model = payload.get("model_file"), payload.get("model_content", "")
        if not model_file or not alias:
            return []
        dupes = f"select {key} from {{{{ ref('{up}') }}}} group by {key} having count(*) > 1"
        singles = f"select {key} from {{{{ ref('{up}') }}}} group by {key} having count(*) = 1"
        join = re.search(rf"^.*\{{\{{ ref\('{up}'\) \}}\}} as {alias}\b.*$", model, re.MULTILINE)
        if not join:
            return []
        join_line = join.group(0)
        dropped = f"{join_line}\nwhere {alias}.{key} not in ({dupes})"
        blanked = join_line.replace(
            f"{{{{ ref('{up}') }}}} as {alias}", f"(select * from {{{{ ref('{up}') }}}} where {key} in ({singles})) as {alias}"
        )
        return [
            {"file": model_file, "find": join_line, "replace": dropped, "rationale": f"Exclude {key}s duplicated in `{up}`."},
            {"file": model_file, "find": join_line, "replace": blanked, "rationale": f"Only join `{up}` rows with a unique {key}."},
        ]
    return []
