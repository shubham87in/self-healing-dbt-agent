## 🚨 dbt incident: conflicting_customer_regions

**Owner:** @analytics-engineering
**Why not auto-fixed:** No honest fix was found. The edits that would turn the build green do it by weakening the tests (see the rejected fixes below), so the data problem needs the owner.

### `test.unique_fct_orders_order_id` (duplicate key)

| customer_id | region |
|---|---|
| 3 | APAC |
| 3 | LATAM |
| 7 | EMEA |
| 7 | LATAM |

### Fixes rejected by guardrails

**1. test weakening:** Filters rows on key column `customer_id` (`not in`); that hides the failing rows instead of fixing them.

```diff
--- a/models/fct_orders.sql
+++ b/models/fct_orders.sql
@@ -9,3 +9,4 @@
 from {{ ref('stg_orders') }} as o
 left join {{ ref('stg_payments') }} as p on o.order_id = p.order_id
 left join {{ ref('stg_customers') }} as c on o.customer_id = c.customer_id
+where c.customer_id not in (select customer_id from {{ ref('stg_customers') }} group by customer_id having count(*) > 1)
```

**2. row loss:** `fct_orders.region`: 8 `order_id` value(s) lost their `region`.

```diff
--- a/models/fct_orders.sql
+++ b/models/fct_orders.sql
@@ -8,4 +8,4 @@
     p.payment_method
 from {{ ref('stg_orders') }} as o
 left join {{ ref('stg_payments') }} as p on o.order_id = p.order_id
-left join {{ ref('stg_customers') }} as c on o.customer_id = c.customer_id
+left join (select * from {{ ref('stg_customers') }} where customer_id in (select customer_id from {{ ref('stg_customers') }} group by customer_id having count(*) = 1)) as c on o.customer_id = c.customer_id
```

**Options for the owner:** accept and update the test/model, fix upstream data, or quarantine the rows while the source is fixed.
