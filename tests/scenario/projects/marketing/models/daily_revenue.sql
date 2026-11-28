select order_date, revenue
from {{ ref('core_platform', 'orders_daily') }}
