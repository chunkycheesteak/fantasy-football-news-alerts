-- One row per player per team per week with his roster status.
-- Teams have no rows in their bye week. Rows with no player ID are excluded.
select
    season::integer as season,
    week::integer as week,
    game_type,
    team,
    gsis_id as player_id,
    full_name as player_name,
    -- The roster file lists fullbacks as RB, but the stats file keeps them separate.
    case when depth_chart_position = 'FB' then 'FB' else position end as position,
    status as roster_status
from {{ source('raw', 'weekly_rosters') }}
where gsis_id is not null
