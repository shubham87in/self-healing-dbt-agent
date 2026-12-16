## 🔧 Auto-fix: missing column in `stg_orders`

**Failure:** `model.stg_orders`
**Why:** Upstream renamed `amount_usd` to `order_amount`; alias it to keep the model's contract.

### Change
```diff
--- a/models/stg_orders.sql
+++ b/models/stg_orders.sql
@@ -3,5 +3,5 @@
     customer_id,
     order_date,
     status,
-    amount_usd
+    order_amount as amount_usd
 from {{ ref('raw_orders') }}
```

### Evidence
_none_

### Verification (sandbox rebuild)
Verified with a full rebuild with the offline SQLite runner.

| Check | Before | After |
|---|---|---|
| `model.stg_orders` | error | success |
| `model.fct_orders` | skipped | success |
| `test.unique_stg_orders_order_id` | skipped | pass |
| `test.not_null_stg_orders_order_id` | skipped | pass |
| `test.unique_fct_orders_order_id` | skipped | pass |
| `test.not_null_fct_orders_order_id` | skipped | pass |
| `test.not_null_fct_orders_customer_id` | skipped | pass |
| `test.relationships_fct_orders_customer_id` | skipped | pass |
| `test.accepted_values_fct_orders_status` | skipped | pass |

All models and tests pass after the change. Attempts: 1.

### Row-loss check (models that built before and after)

| Model | Rows before | Rows after | Key | Distinct keys before | Distinct keys after |
|---|---|---|---|---|---|
| `stg_customers` | 40 | 40 | `customer_id` | 40 | 40 |
| `stg_payments` | 200 | 200 | `order_id` | 200 | 200 |

No key value disappeared, no null key was dropped or filled in, and no key lost a value it had before.

> Prepared by the self-healing agent for `upstream_column_rename` and opened as a **draft** PR. A human reviews and merges.
