-- A second consumer of core_platform (fan-out).
select c.customer_id, sum(o.amount) as revenue
from {{ ref('core_platform', 'dim_customers') }} as c
join {{ ref('core_platform', 'fct_orders') }} as o using (customer_id)
where o.is_completed
group by c.customer_id
