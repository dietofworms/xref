-- Third hop: campaigns refs marketing, which refs core_platform.
select customer_id, segment
from {{ ref('marketing', 'customer_segments') }}
where segment = 'high'
