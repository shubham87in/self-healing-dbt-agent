select
    order_id,
    customer_id,
    order_date,
    status,
    amount_usd
from {{ ref('raw_orders') }}
