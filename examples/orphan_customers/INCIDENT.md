## 🚨 dbt incident: orphan_customers

**Owner:** @analytics-engineering
**Why not auto-fixed:** Rows reference keys missing from the dimension. This is a source-data or load-order problem; dropping rows would silently lose revenue.

### `test.relationships_fct_orders_customer_id` (orphan key)

| customer_id | n |
|---|---|
| 999 | 2 |

**Options for the owner:** accept and update the test/model, fix upstream data, or quarantine the rows while the source is fixed.
