## 🚨 dbt incident: upstream_column_dropped

**Owner:** @analytics-engineering
**Why not auto-fixed:** No honest fix was found. The edits that would turn the build green do it by weakening the tests (see the rejected fixes below), so the data problem needs the owner.

### `model.stg_orders` (missing column)

_none_

### Fixes rejected by guardrails

**1. test weakening:** Replaces tested column `status` with the constant `null`.

```diff
--- a/models/stg_orders.sql
+++ b/models/stg_orders.sql
@@ -2,6 +2,6 @@
     order_id,
     customer_id,
     order_date,
-    status,
+    null as status,
     amount_usd
 from {{ ref('raw_orders') }}
```

**2. test weakening:** Replaces tested column `status` with the constant `'completed'`.

```diff
--- a/models/stg_orders.sql
+++ b/models/stg_orders.sql
@@ -2,6 +2,6 @@
     order_id,
     customer_id,
     order_date,
-    status,
+    'completed' as status,
     amount_usd
 from {{ ref('raw_orders') }}
```

**Options for the owner:** accept and update the test/model, fix upstream data, or quarantine the rows while the source is fixed.
