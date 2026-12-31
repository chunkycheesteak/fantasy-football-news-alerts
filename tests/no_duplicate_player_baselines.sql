-- Fails if a player has more than one baseline for the same league and week.
select league, season, week, player_id, count(*) as row_count
from {{ ref('player_baseline_by_week') }}
group by league, season, week, player_id
having count(*) > 1
