select customer_id, 'all' as tier
from {{ ref('stg_customers') }}
