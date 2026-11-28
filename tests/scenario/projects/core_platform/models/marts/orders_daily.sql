{{ config(materialized='view') }}
select order_date, count(*) as order_count, sum(amount) as revenue
from {{ ref('fct_orders') }}
group by order_date
