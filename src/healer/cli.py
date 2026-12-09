"""heal: run a dbt project, fix what is safe to fix, escalate the rest.

heal scenarios                 run every broken scenario and score the outcomes
heal project PATH [--open-pr]  heal a project folder; --open-pr creates a draft PR with gh
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .agent import heal
from .llm import ClaudeProposer, MockProposer, Proposer
from .report import write
from .scenarios import load, materialize


def _proposer() -> Proposer:
    return ClaudeProposer() if os.environ.get("ANTHROPIC_API_KEY") else MockProposer()


def run_scenarios(project: Path, spec: Path, out: Path) -> int:
    proposer, passed, cases = _proposer(), 0, load(spec)
    for sc in cases:
        with tempfile.TemporaryDirectory() as tmp:
            broken = materialize(project, sc, Path(tmp) / "project")
            outcome = heal(broken, proposer)
        report = write(outcome, sc["name"], out / sc["name"])
        ok = outcome.status == sc["expect"]
        passed += ok
        print(f"{'✅' if ok else '❌'} {sc['name']:<28} {outcome.status:<10} → {report}")
    print(f"{passed}/{len(cases)} scenarios handled as expected (proposer: {proposer.name})")
    return 0 if passed == len(cases) else 1


def open_pr(project: Path, patch: Path, body: Path, branch: str) -> None:
    """Create a branch with the fix and open a DRAFT pull request. Never merges."""
    cmds = [
        ["git", "checkout", "-b", branch],
        ["git", "apply", str(patch)],
        ["git", "commit", "-am", f"fix(dbt): {branch}"],
        ["git", "push", "-u", "origin", branch],
        ["gh", "pr", "create", "--draft", "--title", f"[auto-fix] {branch}", "--body-file", str(body)],
    ]
    for cmd in cmds:
        subprocess.run(cmd, cwd=project, check=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="heal")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scenarios")
    s.add_argument("--project", type=Path, default=Path("demo_project"))
    s.add_argument("--spec", type=Path, default=Path("scenarios/scenarios.yaml"))
    s.add_argument("--out", type=Path, default=Path("examples"))
    pr = sub.add_parser("project")
    pr.add_argument("path", type=Path)
    pr.add_argument("--out", type=Path, default=Path("heal_out"))
    pr.add_argument("--open-pr", action="store_true")
    args = p.parse_args(argv)

    if args.cmd == "scenarios":
        return run_scenarios(args.project, args.spec, args.out)
    outcome = heal(args.path, _proposer())
    report = write(outcome, args.path.name, args.out)
    print(f"{outcome.status}: {report}")
    if outcome.status == "fixed" and args.open_pr:
        open_pr(args.path, (args.out / "fix.patch").resolve(), report.resolve(), f"auto-fix/{args.path.name}")
    return 0 if outcome.status in {"fixed", "healthy"} else 2


if __name__ == "__main__":
    sys.exit(main())
