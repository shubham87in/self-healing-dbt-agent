from pathlib import Path

import pytest

from healer.agent import check_policy, heal
from healer.cli import run_scenarios
from healer.llm import MockProposer
from healer.scenarios import load, materialize

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "demo_project"
SCENARIOS = {s["name"]: s for s in load(ROOT / "scenarios/scenarios.yaml")}


@pytest.fixture
def broken(tmp_path):
    def _make(name):
        return materialize(PROJECT, SCENARIOS[name], tmp_path / name)

    return _make


def test_clean_project_is_healthy():
    assert heal(PROJECT, MockProposer()).status == "healthy"


def test_column_rename_is_fixed_with_alias(broken):
    o = heal(broken("upstream_column_rename"), MockProposer())
    assert o.status == "fixed"
    assert "+    order_amount as amount_usd" in o.patch


def test_fanout_is_fixed_upstream_not_by_filtering_the_fact(broken):
    o = heal(broken("payment_retries_duplicate"), MockProposer())
    assert o.status == "fixed"
    assert "models/stg_payments.sql" in o.patch


@pytest.mark.parametrize("name", ["new_status_value", "orphan_customers"])
def test_business_decisions_are_escalated_not_patched(broken, name):
    o = heal(broken(name), MockProposer())
    assert o.status == "escalated" and o.patch == ""
    assert o.owner == "@analytics-engineering"


class Scripted:
    name = "scripted"

    def __init__(self, edits):
        self.edits = list(edits)
        self.seen = []

    def propose(self, payload):
        self.seen.append(payload["previous_attempt"])
        return self.edits.pop(0) if self.edits else {}


def test_policy_violation_is_fed_back_and_retried(broken):
    project = broken("upstream_column_rename")
    good = MockProposer().propose(
        {
            "diagnosis": {"kind": "missing_column", "detail": {"column": "amount_usd"}},
            "file": "models/stg_orders.sql",
            "file_content": (project / "models/stg_orders.sql").read_text(),
            "upstream_columns": ["order_id", "customer_id", "order_date", "status", "order_amount"],
        }
    )
    weaken_test = {"file": "models/schema.yml", "find": "unique", "replace": ""}
    proposer = Scripted([weaken_test, good])
    o = heal(project, proposer)
    assert o.status == "fixed"
    assert "Rejected by policy" in o.attempts[0]
    assert proposer.seen[1]["error"].startswith("Only .sql files")


def test_fix_that_does_not_verify_is_not_shipped(broken):
    project = broken("upstream_column_rename")
    useless = {"file": "models/stg_orders.sql", "find": "    status,\n", "replace": "    status, -- touched\n"}
    o = heal(project, Scripted([useless, useless, useless]))
    assert o.status == "gave_up" and o.patch == ""


@pytest.mark.parametrize(
    "edit, reason",
    [
        ({"file": "../etc/passwd", "find": "x", "replace": "y"}, "Only .sql"),
        ({"file": "models/stg_orders.sql", "find": "nope", "replace": "y"}, "exactly once"),
        ({"file": "models/stg_orders.sql", "find": "    status,\n", "replace": "drop table x"}, "DML"),
    ],
)
def test_policy(edit, reason):
    assert reason in check_policy(edit, PROJECT)


def test_all_scenarios(tmp_path):
    assert run_scenarios(PROJECT, ROOT / "scenarios/scenarios.yaml", tmp_path) == 0
