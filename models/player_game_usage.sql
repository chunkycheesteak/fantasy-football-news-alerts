-- One row per player per regular-season game, for anyone with an offensive snap,
-- a carry, a target or PPR points.
with stats as (
    select * from {{ ref('stg_player_stats') }}
),

snaps as (
    select * from {{ ref('stg_snap_counts') }}
    where player_id is not null
),

-- Keep players found in either file: a player can be on the field without a stat.
combined as (
    select
        coalesce(stats.game_id, snaps.game_id) as game_id,
        coalesce(stats.player_id, snaps.player_id) as player_id,
        coalesce(stats.player_name, snaps.player_name) as player_name,
        coalesce(stats.team, snaps.team) as team,
        coalesce(stats.position, snaps.position) as position,
        coalesce(stats.carries, 0) as carries,
        coalesce(stats.targets, 0) as targets,
        coalesce(stats.carries, 0) + coalesce(stats.targets, 0) as opportunities,
        -- Null means the player is missing from the snap file, not zero snaps.
        snaps.offensive_snaps,
        coalesce(stats.ppr_points, 0) as ppr_points
    from stats
    full outer join snaps
        on stats.game_id = snaps.game_id
        and stats.player_id = snaps.player_id
)

select
    games.season,
    games.week,
    combined.game_id,
    games.game_date,
    games.kickoff_time_et,
    combined.player_id,
    combined.player_name,
    combined.team,
    combined.position,
    combined.carries,
    combined.targets,
    combined.opportunities,
    -- Null when nobody on the team at this position had an opportunity.
    combined.opportunities / nullif(
        sum(combined.opportunities) over (
            partition by combined.game_id, combined.team, combined.position
        ),
        0
    ) as position_opportunity_share,
    combined.offensive_snaps,
    combined.ppr_points
from combined
inner join {{ ref('stg_games') }} as games
    on combined.game_id = games.game_id
where games.game_type = 'REG'
    and (
        combined.opportunities > 0
        or combined.offensive_snaps > 0
        or combined.ppr_points <> 0
    )
