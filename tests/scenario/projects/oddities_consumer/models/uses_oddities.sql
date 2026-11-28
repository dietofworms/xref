select 'aliased' as source, count(*) as n from {{ ref('oddities', 'aliased') }}
union all select 'MixedCase', count(*) from {{ ref('oddities', 'MixedCase') }}
union all select 'order', count(*) from {{ ref('oddities', 'order') }}
union all select 'ref', count(*) from {{ ref('oddities', 'ref') }}
union all select 'config', count(*) from {{ ref('oddities', 'config') }}
union all select 'undocumented', count(*) from {{ ref('oddities', 'undocumented') }}
union all select 'a_view', count(*) from {{ ref('oddities', 'a_view') }}
union all select 'events', count(*) from {{ ref('oddities', 'events') }}
union all select 'fancy_docs', count(*) from {{ ref('oddities', 'fancy_docs') }}
