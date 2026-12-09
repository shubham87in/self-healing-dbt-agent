select
    o.order_id,
    o.customer_id,
    c.region,
    o.order_date,
    o.status,
    o.amount_usd,
    p.payment_method
from {{ ref('stg_orders') }} as o
left join {{ ref('stg_payments') }} as p on o.order_id = p.order_id
left join {{ ref('stg_customers') }} as c on o.customer_id = c.customer_id
