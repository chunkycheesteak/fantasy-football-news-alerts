-- Fails if a player has more than one row for the same league, snapshot and week.
select league, snapshot_fetched_at, season, week, player_id, count(*) as row_count
from {{ ref('fp_baseline') }}
group by league, snapshot_fetched_at, season, week, player_id
having count(*) > 1
