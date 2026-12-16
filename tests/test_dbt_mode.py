"""Real-dbt mode. Unit tests run everywhere; the end-to-end ones need dbt-duckdb and skip without it."""

import hashlib
import json
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from healer import dbt_mode
from healer.agent import MISSING_COLUMN, heal
from healer.dbt_mode import DbtBackend, DbtModeError, load_results, prepare
from healer.guardrails import row_loss
from healer.llm import MockProposer
from healer.runner import Result
from healer.scenarios import load, materialize

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "demo_project"
SCENARIOS = {s["name"]: s for s in load(ROOT / "scenarios/scenarios.yaml")}
HAVE_DBT = shutil.which("dbt") is not None
needs_dbt = pytest.mark.skipif(not HAVE_DBT, reason="dbt-duckdb not installed (pip install -e '.[dbt]')")


def _artifacts(target: Path, results: list[dict], nodes: dict) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    (target / "run_results.json").write_text(json.dumps({"results": results}))
    (target / "manifest.json").write_text(json.dumps({"nodes": nodes, "sources": {}}))
    return target


MODEL = {
    "unique_id": "model.p.fct_orders",
    "resource_type": "model",
    "name": "fct_orders",
    "original_file_path": "models/marts/fct_orders.sql",
    "schema": "analytics",
}
REL_TEST = {
    "unique_id": "test.p.relationships_fct_orders_customer_id.abc",
    "resource_type": "test",
    "name": "relationships_fct_orders_customer_id",
    "column_name": "customer_id",
    "attached_node": "model.p.fct_orders",
    "test_metadata": {
        "name": "relationships",
        "kwargs": {"column_name": "customer_id", "model": "{{ ref('fct_orders') }}", "to": "ref('dim')", "field": "id"},
    },
}


def test_load_results_maps_dbt_artifacts(tmp_path):
    target = _artifacts(
        tmp_path / "target",
        [
            {"unique_id": "model.p.fct_orders", "status": "success", "message": "OK", "failures": None},
            {"unique_id": REL_TEST["unique_id"], "status": "fail", "message": "Got 2 results", "failures": 2},
        ],
        {MODEL["unique_id"]: MODEL, REL_TEST["unique_id"]: REL_TEST},
    )
    model, test = load_results(target)
    assert (model.status, model.model) == ("success", "fct_orders")
    assert (test.status, test.failures, test.model) == ("fail", 2, "fct_orders")
    assert test.test == {
        "model": "fct_orders",
        "column": "customer_id",
        "kind": "relationships",
        "args": {"to": "ref('dim')", "field": "id"},
        "unique_id": REL_TEST["unique_id"],
    }
    assert dbt_mode.model_paths(target) == {"fct_orders": "models/marts/fct_orders.sql"}
    assert dbt_mode.model_schema(target) == "analytics"


def test_erroring_test_is_not_mistaken_for_a_model_error(tmp_path):
    target = _artifacts(
        tmp_path / "target",
        [{"unique_id": REL_TEST["unique_id"], "status": "error", "message": "Binder Error: ...", "failures": None}],
        {MODEL["unique_id"]: MODEL, REL_TEST["unique_id"]: REL_TEST},
    )
    (r,) = load_results(target)
    assert r.status == "error" and r.model is None


def test_missing_artifacts_say_what_to_do(tmp_path):
    with pytest.raises(DbtModeError, match="Run `dbt build` first"):
        load_results(tmp_path)


@pytest.mark.parametrize(
    "message, column",
    [
        ("no such column: amount_usd", "amount_usd"),
        ('Binder Error: Referenced column "amount_usd" not found in FROM clause!', "amount_usd"),
        ("SQL compilation error: error line 5 at position 4\ninvalid identifier 'AMOUNT_USD'", "AMOUNT_USD"),
        ('column "amount_usd" does not exist', "amount_usd"),
        ("[UNRESOLVED_COLUMN] A column or function parameter with name `amount_usd` cannot be resolved", "amount_usd"),
    ],
)
def test_missing_column_messages_across_warehouses(message, column):
    m = MISSING_COLUMN.search(message)
    assert m and next(g for g in m.groups() if g) == column


def test_row_loss_fails_closed_without_a_warehouse_reader():
    loss = row_loss(None, None, ["fct_orders"], {"order_id"})
    assert loss.problems and "could not run" in loss.problems[0]


def _project(tmp_path: Path, output: dict) -> Path:
    p = tmp_path / "proj"
    p.mkdir()
    (p / "dbt_project.yml").write_text("name: p\nprofile: p\n")
    (p / "profiles.yml").write_text(json.dumps({"p": {"target": "prod", "outputs": {"prod": output}}}))
    return p


def test_shared_warehouse_needs_an_explicit_sandbox_target(tmp_path):
    p = _project(tmp_path, {"type": "snowflake", "account": "x"})
    with pytest.raises(DbtModeError, match="without --target"):
        DbtBackend()._check_isolation(p)
    DbtBackend(target="heal_sandbox")._check_isolation(p)  # explicit scratch target is allowed


def test_duckdb_inside_the_project_is_isolated_by_the_sandbox_copy(tmp_path):
    DbtBackend()._check_isolation(_project(tmp_path, {"type": "duckdb", "path": "dev.duckdb"}))


def test_duckdb_outside_the_project_is_not(tmp_path):
    p = _project(tmp_path, {"type": "duckdb", "path": str(tmp_path / "shared.duckdb")})
    with pytest.raises(DbtModeError):
        DbtBackend()._check_isolation(p)


def test_rebuild_runs_the_command_and_keeps_statuses_of_checks_it_did_not_run(tmp_path):
    """A stand-in for dbt: the command writes run_results.json for the one test it 're-ran'."""
    script = tmp_path / "fake_dbt.py"
    script.write_text(
        textwrap.dedent(
            """
            import json, pathlib, sys
            state = pathlib.Path(sys.argv[1])
            assert (state / "manifest.json").exists(), "state must be a copy of the baseline target/"
            pathlib.Path("target/run_results.json").write_text(json.dumps({"results": [
                {"unique_id": "test.p.relationships_fct_orders_customer_id.abc", "status": "pass", "failures": 0}
            ]}))
            """
        )
    )
    sandbox = tmp_path / "sandbox"
    _artifacts(sandbox / "target", [], {MODEL["unique_id"]: MODEL, REL_TEST["unique_id"]: REL_TEST})
    baseline = [
        Result("model.p.fct_orders", "success", model="fct_orders"),
        Result(REL_TEST["unique_id"], "fail", failures=2, model="fct_orders"),
    ]
    backend = DbtBackend(command=f"{sys.executable} {script} {{state}}")
    after, con = backend.rebuild(sandbox, baseline)
    assert con is None  # no DuckDB profile here
    assert {r.unique_id: r.status for r in after} == {"model.p.fct_orders": "success", REL_TEST["unique_id"]: "pass"}


def test_rebuild_reports_a_command_that_produced_nothing(tmp_path):
    sandbox = tmp_path / "sandbox"
    _artifacts(sandbox / "target", [], {})
    with pytest.raises(DbtModeError, match="produced no run_results.json"):
        DbtBackend(command=f"{sys.executable} -c pass").rebuild(sandbox, [])


# --- end to end with real dbt + DuckDB ----------------------------------------------------------


@pytest.fixture
def failing_build(tmp_path):
    def _make(name):
        project = materialize(PROJECT, SCENARIOS[name], tmp_path / name)
        prepare(project)
        return project

    return _make


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@needs_dbt
def test_dbt_mode_fixes_rename_and_leaves_the_original_untouched(failing_build):
    project = failing_build("upstream_column_rename")
    before = {p: _digest(project / p) for p in ["nimbus.duckdb", "target/run_results.json"]}
    o = heal(project, MockProposer(), backend=DbtBackend())
    assert o.status == "fixed"
    assert "+    order_amount as amount_usd" in o.patch
    assert "state:modified+" in o.verified_with
    assert {p: _digest(project / p) for p in before} == before


@needs_dbt
def test_dbt_mode_fixes_fanout_upstream_with_row_loss_check(failing_build):
    o = heal(failing_build("payment_retries_duplicate"), MockProposer(), backend=DbtBackend())
    assert o.status == "fixed" and "models/stg_payments.sql" in o.patch
    rows = {r["model"]: r for r in o.row_loss}
    assert rows["stg_payments"]["rows_after"] < rows["stg_payments"]["rows_before"]
    assert rows["fct_orders"]["keys_after"] == rows["fct_orders"]["keys_before"]


@needs_dbt
@pytest.mark.parametrize("name", ["renamed_key_with_nulls", "upstream_column_dropped", "conflicting_customer_regions"])
def test_dbt_mode_keeps_step6_guardrails(failing_build, name):
    o = heal(failing_build(name), MockProposer(), backend=DbtBackend())
    assert o.status == "escalated" and o.patch == "" and o.rejected


@needs_dbt
def test_dbt_mode_row_loss_check_catches_conflicting_regions(failing_build):
    o = heal(failing_build("conflicting_customer_regions"), MockProposer(), backend=DbtBackend())
    assert [r["guardrail"] for r in o.rejected] == ["test_weakening", "row_loss"]
    assert "lost their `region`" in o.rejected[1]["reason"]


@needs_dbt
def test_dbt_mode_without_a_warehouse_reader_escalates_instead_of_shipping(failing_build, monkeypatch):
    monkeypatch.setattr(DbtBackend, "_connect", lambda self, project: None)
    o = heal(failing_build("upstream_column_rename"), MockProposer(), backend=DbtBackend())
    assert o.status == "escalated" and o.patch == ""
    assert o.rejected and all("could not run" in r["reason"] for r in o.rejected if r["guardrail"] == "row_loss")
    assert any(r["guardrail"] == "row_loss" for r in o.rejected)
