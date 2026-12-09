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
Never edit tests or YAML, never filter out failing rows to hide them.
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
    """Encodes what a senior engineer would do for the two auto-fixable failure kinds."""

    name = "mock"

    def propose(self, payload: dict[str, Any]) -> dict[str, Any]:
        d = payload["diagnosis"]
        if d["kind"] == "missing_column":
            col = d["detail"]["column"]
            candidates = [c for c in payload["upstream_columns"] if c not in payload["file_content"]]
            best = difflib.get_close_matches(col, candidates, n=1, cutoff=0.3)
            if not best:
                return {}
            return {
                "file": payload["file"],
                "find": f"    {col}\n",
                "replace": f"    {best[0]} as {col}\n",
                "rationale": f"Upstream renamed `{col}` to `{best[0]}`; alias it to keep the model's contract.",
            }
        if d["kind"] == "duplicate_key":
            key, pk, ref = d["detail"]["join_key"], d["detail"]["upstream_pk"], d["detail"]["upstream_ref"]
            find = f"from {{{{ ref('{ref}') }}}}"
            replace = (
                f"{find}\n-- keep the first record per {key}; retries create duplicates\n"
                f"where {pk} in (select min({pk}) from {{{{ ref('{ref}') }}}} group by {key})"
            )
            return {
                "file": payload["file"],
                "find": find,
                "replace": replace,
                "rationale": f"`{d['detail']['upstream_model']}` has several rows per `{key}`, which fans out the join.",
            }
        return {}
