select customer_id, sum(amount) as total
from {{ ref('fct_orders') }}
group by customer_id
