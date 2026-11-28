select 'fv latest' as which, label from {{ ref('oddities', 'fv') }}
union all select 'fv 1.5', label from {{ ref('oddities', 'fv', v='1.5') }}
union all select 'fv 1.50', label from {{ ref('oddities', 'fv', v='1.50') }}
union all select 'sv latest', label from {{ ref('oddities', 'sv') }}
union all select 'sv beta', label from {{ ref('oddities', 'sv', v='beta') }}
