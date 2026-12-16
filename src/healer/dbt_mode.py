"""Real-dbt mode: read dbt's own artifacts and verify fixes with a real dbt command.

Baseline: ``<project>/target/run_results.json`` and ``manifest.json`` from the build that failed (the
nightly run). Nothing is re-run to get them.

Verification: the project, including ``target/`` and, for DuckDB, the database file, is copied into a
sandbox, the edit is applied there, and a configurable command runs in the sandbox. Default:

    dbt build --select state:modified+ --state {state}

``{state}`` is a copy of the baseline ``target/``, so dbt rebuilds the edited model and everything
downstream of it. Checks that the command did not run keep their baseline status.

Isolation: a DuckDB file inside the project is copied with the sandbox, so verification never touches
the original. For any other warehouse (Snowflake, Databricks, ...) a ``--target`` is required and should
point at a scratch schema; add ``--defer`` to the command so unmodified parents are read from production.

Guardrails: the edit policy and test-weakening rules are file-based and apply unchanged. The row-loss
check and evidence queries need to read the warehouse; that is implemented for DuckDB. Without a reader
the row-loss check fails closed: the agent escalates instead of proposing a PR it cannot vouch for.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .runner import Result

DEFAULT_COMMAND = "dbt build --select state:modified+ --state {state}"
OK_STATUSES = {"success", "pass", "warn"}


class DbtModeError(RuntimeError):
    pass


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise DbtModeError(f"{path} not found. Run `dbt build` first (or point at the folder with the artifacts).")
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def _node_name(manifest: dict[str, Any], unique_id: str | None) -> str | None:
    if not unique_id:
        return None
    node = manifest.get("nodes", {}).get(unique_id) or manifest.get("sources", {}).get(unique_id)
    if node:
        return str(node.get("alias") or node["name"])
    return unique_id.split(".")[-1]


def _test_dict(manifest: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    meta = node.get("test_metadata") or {}
    kwargs = {k: v for k, v in (meta.get("kwargs") or {}).items() if k not in {"column_name", "model"}}
    attached = node.get("attached_node") or next(iter(node.get("depends_on", {}).get("nodes", [])), None)
    return {
        "model": _node_name(manifest, attached),
        "column": node.get("column_name") or (meta.get("kwargs") or {}).get("column_name"),
        "kind": meta.get("name") or "singular",
        "args": kwargs,
        "unique_id": node["unique_id"],
    }


def load_results(target_dir: Path) -> list[Result]:
    """dbt's run_results.json as runner-style Results, with test metadata from manifest.json."""
    run_results = _load(target_dir / "run_results.json")
    manifest = _load(target_dir / "manifest.json")
    out: list[Result] = []
    for r in run_results.get("results", []):
        uid = r["unique_id"]
        node = manifest.get("nodes", {}).get(uid, {})
        status = str(r.get("status", "")).lower()
        message = r.get("message") or ""
        failures = int(r.get("failures") or 0)
        resource = node.get("resource_type") or uid.split(".")[0]
        if resource == "test":
            test = _test_dict(manifest, node) if node else {}
            # A test that errors (e.g. its model is missing) is not a model failure; keep model=None so it
            # is never diagnosed as one.
            out.append(Result(uid, status, message, failures, test.get("model") if status != "error" else None, test))
        elif resource in {"model", "snapshot"}:
            out.append(Result(uid, status, message, failures, _node_name(manifest, uid)))
        else:  # seeds, operations
            out.append(Result(uid, status, message, failures))
    return out


def model_paths(target_dir: Path) -> dict[str, str]:
    manifest = _load(target_dir / "manifest.json")
    return {
        str(n.get("alias") or n["name"]): n["original_file_path"]
        for n in manifest.get("nodes", {}).values()
        if n.get("resource_type") == "model"
    }


def model_schema(target_dir: Path) -> str | None:
    schemas = [
        n.get("schema") for n in _load(target_dir / "manifest.json").get("nodes", {}).values()
        if n.get("resource_type") == "model"
    ]
    return max(set(schemas), key=schemas.count) if schemas else None


@dataclass
class DbtBackend:
    command: str = DEFAULT_COMMAND
    profiles_dir: Path | None = None
    target: str | None = None
    timeout: int = 1800
    name: str = "dbt"

    # --- profile ----------------------------------------------------------------------------------

    def _profiles_dir(self, project: Path) -> Path:
        if self.profiles_dir:
            return self.profiles_dir
        if (project / "profiles.yml").exists():
            return project
        return Path.home() / ".dbt"

    def _output(self, project: Path) -> dict[str, Any]:
        """The profile output dbt will use (adapter type, DuckDB path, ...)."""
        project_file = project / "dbt_project.yml"
        profiles_file = self._profiles_dir(project) / "profiles.yml"
        if not project_file.exists() or not profiles_file.exists():
            return {}
        project_cfg = yaml.safe_load(project_file.read_text()) or {}
        profile = (yaml.safe_load(profiles_file.read_text()) or {}).get(project_cfg.get("profile"), {})
        target = self.target or profile.get("target")
        output: dict[str, Any] = profile.get("outputs", {}).get(target, {})
        return output

    def _duckdb_file(self, project: Path) -> Path | None:
        out = self._output(project)
        if out.get("type") != "duckdb":
            return None
        raw = str(out.get("path", ":memory:"))
        if raw == ":memory:" or "{{" in raw or raw.startswith("md:"):
            return None
        path = Path(raw)
        return path if path.is_absolute() else project / path

    def _connect(self, project: Path) -> Any:
        """Read-only connection to the warehouse the project builds into, or None if unsupported."""
        db = self._duckdb_file(project)
        if db is None or not db.exists():
            return None
        try:
            import duckdb  # optional: installed with dbt-duckdb
        except ImportError:
            return None
        con = duckdb.connect(str(db), read_only=True)
        if schema := model_schema(project / "target"):
            con.execute(f"SET schema = '{schema}'")
        return con

    def _check_isolation(self, project: Path) -> None:
        db = self._duckdb_file(project)
        if db is not None and project.resolve() in db.resolve().parents:
            return  # the sandbox gets its own copy of the database file
        if not self.target:
            kind = self._output(project).get("type", "unknown")
            raise DbtModeError(
                f"Refusing to verify against a shared `{kind}` warehouse without --target: the sandbox run would "
                "overwrite the models being diagnosed. Pass a target that points at a scratch schema."
            )

    # --- Backend protocol -------------------------------------------------------------------------

    def baseline(self, project: Path) -> tuple[list[Result], Any]:
        self._check_isolation(project)
        return load_results(project / "target"), self._connect(project)

    def rebuild(self, sandbox: Path, baseline: list[Result]) -> tuple[list[Result], Any]:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            shutil.copytree(sandbox / "target", state)
            (sandbox / "target" / "run_results.json").unlink(missing_ok=True)
            cmd = shlex.split(self.command.format(state=shlex.quote(str(state))))
            if Path(cmd[0]).name == "dbt":  # a wrapper script gets the command as written
                cmd += ["--profiles-dir", str(self._profiles_dir(sandbox))]
                if self.target:
                    cmd += ["--target", self.target]
            proc = subprocess.run(
                cmd, cwd=sandbox, capture_output=True, text=True, timeout=self.timeout, check=False
            )
        if not (sandbox / "target" / "run_results.json").exists():
            tail = (proc.stdout + proc.stderr)[-2000:]
            raise DbtModeError(f"`{' '.join(cmd)}` produced no run_results.json (exit {proc.returncode}):\n{tail}")
        rerun = {r.unique_id: r for r in load_results(sandbox / "target")}
        merged = [rerun.pop(r.unique_id, r) for r in baseline] + list(rerun.values())
        return merged, self._connect(sandbox)

    def model_file(self, project: Path, model: str) -> str:
        return model_paths(project / "target").get(model, f"models/{model}.sql")

    def models(self, project: Path) -> list[str]:
        return sorted(model_paths(project / "target"))

    def describe(self) -> str:
        cmd = self.command.format(state="<baseline target/>")
        return f"`{cmd}`" + (f" on target `{self.target}`" if self.target else "") + " in a sandbox copy"


def prepare(project: Path, profiles_dir: Path | None = None) -> None:
    """Run the full `dbt build` once so the project has the failing build's artifacts (scenario mode)."""
    cmd = ["dbt", "build", "--profiles-dir", str(profiles_dir or project)]
    subprocess.run(cmd, cwd=project, capture_output=True, text=True, check=False)
    if not (project / "target" / "run_results.json").exists():
        raise DbtModeError(f"`{' '.join(cmd)}` did not produce target/run_results.json in {project}")
