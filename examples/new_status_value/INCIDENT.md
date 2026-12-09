## 🚨 dbt incident: new_status_value

**Owner:** @analytics-engineering
**Why not auto-fixed:** A new category value is a business decision. Widening `accepted_values` could hide a real problem, so the domain owner must decide how it should be reported.

### `test.accepted_values_fct_orders_status` (unexpected value)

| status | n |
|---|---|
| partially_refunded | 2 |

**Options for the owner:** accept and update the test/model, fix upstream data, or quarantine the rows while the source is fixed.
