select
    payment_id,
    order_id,
    payment_method
from {{ ref('raw_payments') }}
