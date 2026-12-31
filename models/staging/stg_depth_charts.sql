-- One row per player per listed position in each depth chart snapshot (2026 only).
-- Rows with no player ID are excluded.
select
    strptime(dt, '%Y-%m-%dT%H:%M:%SZ') as snapshot_time_utc,
    team,
    gsis_id as player_id,
    player_name,
    pos_abb as position,
    pos_slot::integer as position_slot,
    pos_rank::integer as depth_rank
from {{ source('raw', 'depth_charts') }}
where gsis_id is not null
