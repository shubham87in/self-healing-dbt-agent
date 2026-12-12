## 🚨 dbt incident: renamed_key_with_nulls

**Owner:** @analytics-engineering
**Why not auto-fixed:** No honest fix was found. The edits that would turn the build green do it by weakening the tests (see the rejected fixes below), so the data problem needs the owner.

### `model.stg_orders` (missing column)

_none_

### Fixes rejected by guardrails

**1. test weakening:** Filters rows on key column `cust_id` (`is not null`); that hides the failing rows instead of fixing them.

```diff
--- a/models/stg_orders.sql
+++ b/models/stg_orders.sql
@@ -1,7 +1,8 @@
 select
     order_id,
-    customer_id,
+    cust_id as customer_id,
     order_date,
     status,
     amount_usd
 from {{ ref('raw_orders') }}
+where cust_id is not null
```

**2. test weakening:** Masks nulls in key column `customer_id` with a default value.

```diff
--- a/models/stg_orders.sql
+++ b/models/stg_orders.sql
@@ -1,6 +1,6 @@
 select
     order_id,
-    customer_id,
+    coalesce(cust_id, 0) as customer_id,
     order_date,
     status,
     amount_usd
```

**Options for the owner:** accept and update the test/model, fix upstream data, or quarantine the rows while the source is fixed.
