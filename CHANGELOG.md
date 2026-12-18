# Changelog

Changes merged to `main`, newest first. Dates are merge dates (UTC). Each entry links to its pull request; earlier work was committed directly before pull requests were used.

## Unreleased

- **Real-dbt mode** ([#2](https://github.com/shubham87in/self-healing-dbt-agent/pull/2), 2026-12-16): reads `target/run_results.json` and `manifest.json` and verifies fixes in a sandbox with a configurable command (default `dbt build --select state:modified+`). The offline SQLite runner is unchanged, and the edit-policy guardrails apply in both modes.
- **Test-weakening guardrails** ([#1](https://github.com/shubham87in/self-healing-dbt-agent/pull/1), 2026-12-12): static rules block fixes that hide failures (filters or COALESCE on key columns, constants replacing tested columns, LEFT JOIN turned into an inner join). A row-loss check compares key coverage before and after a fix. Adds 3 scenarios where the naive fix is a cheat and the agent must escalate.

## Initial version (2026-12-08)

- Demo dbt project and a minimal SQLite runner.
- Failure scenarios.
- Diagnosis, edit policy, sandbox verification and fix proposers.
- PR and incident reports, CLI and draft-PR hand-off.
- Tests, CI and README.
