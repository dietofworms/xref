{{ config(materialized='incremental', unique_key='id') }}
select * from (values (1, 'a'), (2, 'b')) as t(id, label)
{% if is_incremental() %}
where id > (select coalesce(max(id), 0) from {{ this }})
{% endif %}
