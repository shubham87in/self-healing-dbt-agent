# Self-Healing dbt Agent

**When the nightly build breaks, this agent works out why, writes the smallest safe fix, proves it in a sandbox, and opens a draft PR. When the fix is a business decision, it files an incident for the owner instead.**

Most dbt failures come from upstream data, not from bad code: a renamed source column, payment retries that fan out a join, a new status value, orphaned keys. Some are safe for an agent to fix. Others look fixable but shouldn't be: widening `accepted_values` or filtering out orphans makes the test green and the numbers wrong. This project encodes that line.

## The loop

```mermaid
flowchart TD
    F[dbt build fails] --> D[Diagnose · code<br/>classify root failures, gather evidence rows]
    D --> P{Policy<br/>auto-fixable?}
    P -- "new category value · orphan keys<br/>nulls · source duplicates" --> I[Incident for the model owner<br/>evidence + options]
    P -- "renamed column · join fan-out" --> L[Propose fix · LLM<br/>one find/replace in one .sql file]
    L --> G[Edit policy · code<br/>models/*.sql only · no YAML/tests · no DML · ≤20 lines]
    G -- rejected: reason fed back --> L
    G --> V[Verify · code<br/>rebuild in a sandbox: target passes, nothing regresses]
    V -- failed: checks fed back --> L
    V -- passed --> PR[Draft PR<br/>diff + evidence + before/after checks]
    PR --> H((Human reviews<br/>and merges))
    I --> H
```

The agent is the **inner loop**: it tries up to 3 times and gets feedback from the policy and the verifier. A human is the **outer loop**: nothing merges without review.

## Scenarios

`scenarios/scenarios.yaml` breaks the demo project the way production breaks:

| Scenario | What happened upstream | Expected | Result |
|---|---|---|---|
| `upstream_column_rename` | `amount_usd` renamed to `order_amount` | Fix: alias in `stg_orders` | ✅ fixed |
| `payment_retries_duplicate` | Retries add extra payment rows → `unique` fails on `fct_orders` | Fix: dedupe in `stg_payments`, not in the fact | ✅ fixed |
| `new_status_value` | Billing launched `partially_refunded` | Escalate: business decision | ✅ escalated |
| `orphan_customers` | Orders reference customers not yet loaded | Escalate: dropping rows loses revenue | ✅ escalated |

Sample outputs: [PR for the fan-out](examples/payment_retries_duplicate/PR.md) · [incident for the new status](examples/new_status_value/INCIDENT.md).

## Quickstart

```bash
git clone https://github.com/shubham87in/self-healing-dbt-agent && cd self-healing-dbt-agent
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
heal scenarios          # runs all four, writes examples/<scenario>/
pytest -q
```

With `ANTHROPIC_API_KEY` set, Claude proposes the fixes instead of the deterministic mock. Policy and verification don't change. `heal project PATH --open-pr` heals a project folder and, when a fix verifies, creates a branch and a **draft** PR with `gh`.

## Design decisions

- **Diagnosis is code, not vibes.** A failing `unique` test on a model with joins is checked for fan-out: does a joined model have several rows per join key? The answer decides both the file to edit and whether the case is auto-fixable at all.
- **Fix at the source of the problem.** Duplicates are removed in the staging model that produces them, so every downstream model benefits and the fact stays honest.
- **The model can't touch tests.** Edits are limited to one `.sql` file under `models/`. YAML, tests, DML and large rewrites are rejected before anything runs.
- **Verified, or not shipped.** Every edit is applied to a sandbox copy and the whole project is rebuilt. The target check must pass and nothing that passed before may fail.
- **Small, offline runner.** `runner.py` is a minimal dbt-compatible builder on SQLite (`ref()`, seeds, `unique` / `not_null` / `accepted_values` / `relationships`), so the full loop runs in CI in under a second.

## Roadmap

- Read real `target/run_results.json` and verify with `dbt build --select state:modified+ --defer` on Snowflake
- Schema-change diagnosis from `INFORMATION_SCHEMA` diffs
- Post incidents to Slack / PagerDuty with the owner from `meta.owner`

## License

MIT
