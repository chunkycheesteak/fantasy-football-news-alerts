-- Fails if a player is on the same team's roster more than once in a week.
select season, week, team, player_id, count(*) as row_count
from {{ ref('stg_weekly_rosters') }}
group by season, week, team, player_id
having count(*) > 1
