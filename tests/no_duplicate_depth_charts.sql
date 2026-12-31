-- Fails if a snapshot lists a player twice at the same position for a team.
select snapshot_time_utc, team, player_id, position, count(*) as row_count
from {{ ref('stg_depth_charts') }}
where position in ('QB', 'RB', 'WR', 'TE')
group by snapshot_time_utc, team, player_id, position
having count(*) > 1
