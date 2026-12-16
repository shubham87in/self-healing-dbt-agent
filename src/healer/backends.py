"""Where results come from and how a fix is re-verified.

``SqliteBackend`` (default) builds the project with the small offline runner in ``runner.py``.
``DbtBackend`` (``healer.dbt_mode``) reads real ``target/run_results.json`` + ``manifest.json`` and
verifies a fix by running a dbt command in a sandbox copy of the project.

Both hand the agent the same things: dbt-style results, a DB-API connection it can query for evidence
and the row-loss check (or None when there is no way to read the warehouse), and model file paths.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from .runner import Result, build


class Backend(Protocol):
    name: str

    def baseline(self, project: Path) -> tuple[list[Result], Any]:
        """Results of the failing build, and a connection to the data it produced (or None)."""
        ...

    def rebuild(self, sandbox: Path, baseline: list[Result]) -> tuple[list[Result], Any]:
        """Rebuild an edited sandbox copy; return every check's status after the edit, and a connection."""
        ...

    def model_file(self, project: Path, model: str) -> str:
        """Project-relative path of a model's .sql file."""
        ...

    def models(self, project: Path) -> list[str]:
        ...

    def describe(self) -> str:
        """One line for the PR: how the fix was verified."""
        ...


class SqliteBackend:
    name = "sqlite"

    def baseline(self, project: Path) -> tuple[list[Result], Any]:
        return build(project)

    def rebuild(self, sandbox: Path, baseline: list[Result]) -> tuple[list[Result], Any]:
        return build(sandbox)

    def model_file(self, project: Path, model: str) -> str:
        return f"models/{model}.sql"

    def models(self, project: Path) -> list[str]:
        return sorted(p.stem for p in (project / "models").glob("*.sql"))

    def describe(self) -> str:
        return "a full rebuild with the offline SQLite runner"
