select
    customer_id,
    case when customer_id < 3 then 'early' else 'late' end as tier
from {{ ref('stg_customers') }}
