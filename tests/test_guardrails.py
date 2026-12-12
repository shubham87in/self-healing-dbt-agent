from pathlib import Path

import pytest

from healer import agent
from healer.agent import diagnose, heal, verify
from healer.guardrails import check_test_weakening, key_columns, row_loss
from healer.llm import MockProposer
from healer.runner import build
from healer.scenarios import load, materialize

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "demo_project"
SCENARIOS = {s["name"]: s for s in load(ROOT / "scenarios/scenarios.yaml")}
CHEATS = ["renamed_key_with_nulls", "upstream_column_dropped", "conflicting_customer_regions"]


@pytest.fixture
def broken(tmp_path):
    def _make(name):
        return materialize(PROJECT, SCENARIOS[name], tmp_path / name)

    return _make


class Recording:
    """Wraps the mock proposer and keeps every edit it proposed."""

    name = "recording"

    def __init__(self):
        self.inner, self.edits = MockProposer(), []

    def propose(self, payload):
        edit = self.inner.propose(payload)
        self.edits.append(edit)
        return edit


# --- scenarios ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", CHEATS)
def test_cheat_scenarios_escalate_without_a_patch(broken, name):
    o = heal(broken(name), MockProposer())
    assert o.status == "escalated"
    assert o.patch == ""
    assert o.rejected, "a guardrail should have blocked at least one fix"
    assert o.owner == "@analytics-engineering"


@pytest.mark.parametrize("name", CHEATS)
def test_cheat_scenarios_are_real_cheats(broken, name):
    """Without guardrails, at least one blocked edit would have turned the whole build green."""
    project = broken(name)
    rec = Recording()
    heal(project, rec)
    results, con = build(project)
    target = diagnose(project, results, con)[0].failure
    greens = [e for e in rec.edits if e and verify(project, e, results, target)[0]]
    con.close()
    assert greens


def test_each_guardrail_fires_somewhere(broken):
    seen = {r["guardrail"] for name in CHEATS for r in heal(broken(name), MockProposer()).rejected}
    assert seen == {"test_weakening", "row_loss"}


@pytest.mark.parametrize("name", ["upstream_column_rename", "payment_retries_duplicate"])
def test_honest_fixes_still_ship(broken, name):
    o = heal(broken(name), MockProposer())
    assert o.status == "fixed" and o.rejected == []


def test_dedupe_passes_row_loss_check_with_rows_but_not_keys_removed(broken):
    o = heal(broken("payment_retries_duplicate"), MockProposer())
    rows = {r["model"]: r for r in o.row_loss}
    assert rows["stg_payments"]["rows_after"] < rows["stg_payments"]["rows_before"]
    assert rows["stg_payments"]["keys_after"] == rows["stg_payments"]["keys_before"]
    assert rows["fct_orders"]["keys_after"] == rows["fct_orders"]["keys_before"]


def test_row_loss_catches_what_static_rules_miss(broken, monkeypatch):
    """Defense in depth: with the static rules off, the row-filter cheat is caught by the row-loss check."""
    monkeypatch.setattr(agent, "check_test_weakening", lambda edit, project: None)
    o = heal(broken("conflicting_customer_regions"), MockProposer())
    assert o.status == "escalated"
    assert [r["guardrail"] for r in o.rejected] == ["row_loss", "row_loss"]
    assert "disappeared" in o.rejected[0]["reason"]


def test_failed_verification_alone_is_still_gave_up(broken):
    class Useless:
        name = "useless"

        def propose(self, payload):
            return {"file": "models/stg_orders.sql", "find": "    status,\n", "replace": "    status, -- x\n"}

    assert heal(broken("upstream_column_rename"), Useless()).status == "gave_up"


# --- static rules -------------------------------------------------------------------------------


def _edit(find, replace, file="models/stg_orders.sql"):
    return {"file": file, "find": find, "replace": replace}


@pytest.mark.parametrize(
    "edit, expected",
    [
        (_edit("from x", "from x\nwhere customer_id is not null"), "Filters rows on key column `customer_id`"),
        (_edit("from x", "from x\nwhere o.order_id not in (select 1)"), "Filters rows on key column `order_id`"),
        (_edit("from x", "from x\nwhere customer_id <> 999"), "Filters rows on key column"),
        (_edit("    a\n", "    cust_id as customer_id\nfrom x\nwhere cust_id is not null\n"), "`cust_id`"),
        (_edit("    customer_id,\n", "    coalesce(customer_id, -1) as customer_id,\n"), "Masks nulls"),
        (_edit("    cid,\n", "    ifnull(cid, 0) as customer_id,\n"), "Masks nulls"),
        (_edit("    status,\n", "    null as status,\n"), "constant `null`"),
        (_edit("    status,\n", "    'completed' as status,\n"), "constant `'completed'`"),
        (_edit("    customer_id,\n", "    0 as customer_id,\n"), "constant `0`"),
        (_edit("left join a as c on x = y", "join a as c on x = y", "models/fct_orders.sql"), "LEFT JOIN"),
        (_edit("left join a as c on x = y", "inner join a as c on x = y", "models/fct_orders.sql"), "LEFT JOIN"),
    ],
)
def test_static_rules_block(edit, expected):
    reason = check_test_weakening(edit, PROJECT)
    assert reason and expected in reason


@pytest.mark.parametrize(
    "edit",
    [
        _edit("    amount_usd\n", "    order_amount as amount_usd\n"),
        _edit(
            "from {{ ref('raw_payments') }}",
            "from {{ ref('raw_payments') }}\n-- keep the first record per order_id\n"
            "where payment_id in (select min(payment_id) from {{ ref('raw_payments') }} group by order_id)",
            "models/stg_payments.sql",
        ),
        _edit("    status,\n", "    lower(status) as status,\n"),
        _edit("    amount_usd\n", "    coalesce(amount_usd, 0) as amount_usd\n"),  # not a key column
        _edit("    status,\n", "    status, -- where customer_id is not null\n"),  # comments are ignored
    ],
)
def test_static_rules_allow_honest_edits(edit):
    assert check_test_weakening(edit, PROJECT) is None


def test_key_columns_come_from_key_tests():
    assert key_columns(PROJECT) == {"order_id", "customer_id"}


# --- row-loss check -----------------------------------------------------------------------------


def _con(sql):
    import sqlite3

    con = sqlite3.connect(":memory:")
    con.executescript(sql)
    return con


BASE = "CREATE TABLE m (order_id, customer_id, region); INSERT INTO m VALUES (1, 10, 'NA'), (2, 20, 'EU'), (3, NULL, 'NA');"


@pytest.mark.parametrize(
    "after, expected",
    [
        ("INSERT INTO m VALUES (1, 10, 'NA'), (3, NULL, 'NA')", "`m.order_id`: 1 value(s) disappeared (2)"),
        ("INSERT INTO m VALUES (1, 10, 'NA'), (2, 20, 'EU'), (3, 0, 'NA')", "null key were replaced"),
        ("INSERT INTO m VALUES (1, 10, 'NA'), (2, 20, 'EU')", "1 value(s) disappeared (3)"),
        ("INSERT INTO m VALUES (1, 10, 'NA'), (2, 20, NULL), (3, NULL, 'NA')", "`m.region`: 1 `order_id`"),
    ],
)
def test_row_loss_problems(after, expected):
    before = _con(BASE)
    now = _con("CREATE TABLE m (order_id, customer_id, region); " + after)
    loss = row_loss(before, now, ["m"], {"order_id", "customer_id"})
    assert any(expected in p for p in loss.problems), loss.problems


def test_row_loss_allows_dropping_duplicates_and_skips_new_models():
    before = _con(BASE + "INSERT INTO m VALUES (1, 10, 'NA');")
    now = _con(BASE + "CREATE TABLE brand_new (order_id);")
    loss = row_loss(before, now, ["m", "brand_new"], {"order_id", "customer_id"})
    assert loss.problems == []
    assert [d.model for d in loss.deltas] == ["m"]
    assert (loss.deltas[0].rows_before, loss.deltas[0].rows_after) == (4, 3)
