-- Fails if an override has an unknown type or source, a share that isn't above 0, or a
-- repeated line.
select news_player, teammate, 'unknown opportunity type' as problem
from {{ ref('allocation_overrides') }}
where not coalesce(opportunity_type in ('carries', 'targets', 'pass_attempts'), false)

union all

select news_player, teammate, 'source must be manual or llm'
from {{ ref('allocation_overrides') }}
where not coalesce(source in ('manual', 'llm'), false)

union all

select news_player, teammate, 'share must be above 0'
from {{ ref('allocation_overrides') }}
where not coalesce(share > 0, false)

union all

select news_player, teammate, 'repeated line'
from {{ ref('allocation_overrides') }}
group by news_player, opportunity_type, teammate
having count(*) > 1
