-- Fails if a rule has a chance outside 0 to 1, an unknown game value, a repeated line,
-- more than one priority, or no "later" line.
select rule, 'chance outside 0 to 1' as problem
from {{ ref('absence_rules') }}
where p_out not between 0 and 1

union all

select rule, 'unknown game value: ' || game
from {{ ref('absence_rules') }}
where game not in ('min', 'max', 'later')
    and not regexp_full_match(game, '[1-9][0-9]*')

union all

select rule, 'repeated line for game ' || game
from {{ ref('absence_rules') }}
group by rule, game
having count(*) > 1

union all

select rule, 'more than one priority'
from {{ ref('absence_rules') }}
group by rule
having count(distinct priority) > 1

union all

select rule, 'no "later" line'
from {{ ref('absence_rules') }}
group by rule
having count(*) filter (where game = 'later') = 0
