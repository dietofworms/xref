select v1.customer_id, v1.tier as old_tier, v2.tier as new_tier
from {{ ref('core_platform', 'customer_tiers', v=1) }} as v1
join {{ ref('core_platform', 'customer_tiers') }} as v2 using (customer_id)
