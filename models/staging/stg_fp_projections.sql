-- One row per FantasyPros snapshot, week and matched player with his projected stats.
-- Week is null for rest-of-season totals. Stats FantasyPros doesn't give are 0.
select
    snapshots.fetched_at as snapshot_fetched_at,
    snapshots.last_updated_at,
    snapshots.season,
    try_cast(snapshots.week as integer) as week,
    snapshots.week = 'ros' as is_rest_of_season,
    snapshots.position,
    players.player_id,
    snapshots.player_name,
    -- Free agents have no team.
    case snapshots.team
        when 'JAC' then 'JAX'
        when 'LAR' then 'LA'
        when 'FA' then null
        else snapshots.team
    end as team,
    coalesce(pass_att, 0) as pass_attempts,
    coalesce(pass_yds, 0) as passing_yards,
    coalesce(pass_tds, 0) as passing_tds,
    coalesce(pass_ints, 0) as interceptions,
    coalesce(rush_att, 0) as carries,
    coalesce(rush_yds, 0) as rushing_yards,
    coalesce(rush_tds, 0) as rushing_tds,
    coalesce(rec_rec, 0) as receptions,
    coalesce(rec_yds, 0) as receiving_yards,
    coalesce(rec_tds, 0) as receiving_tds,
    coalesce(fumbles, 0) as fumbles_lost,
    coalesce("2pt_tds", 0) as two_point_conversions,
    coalesce(ret_tds, 0) as return_tds
from {{ source('raw', 'fp_projection_snapshots') }} as snapshots
inner join {{ source('raw', 'fp_player_map') }} as players
    on snapshots.fpid = players.fpid
where players.player_id is not null
