-- One row per player per game with offensive snaps.
-- player_id is null when the player's pfr_id is not in the roster file.
-- Includes playoff games: filter on game_type = 'REG' for regular season.
select
    ids.player_id,
    snaps.pfr_player_id as pfr_id,
    coalesce(ids.player_name, snaps.player) as player_name,
    snaps.position,
    snaps.team,
    snaps.game_id,
    snaps.season::integer as season,
    snaps.week::integer as week,
    snaps.game_type,
    snaps.offense_snaps::integer as offensive_snaps,
    snaps.offense_pct::double as offensive_snap_share
from {{ source('raw', 'snap_counts') }} as snaps
left join {{ ref('stg_player_ids') }} as ids
    on snaps.pfr_player_id = ids.pfr_id