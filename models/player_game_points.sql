-- One row per league and QB, RB, WR or TE per regular-season game he played, with his
-- fantasy points under that league's scoring. Misc points are return and fumble recovery
-- touchdowns, which aren't passing, rushing or receiving.
with games as (
    select
        usage.season,
        usage.week,
        usage.game_id,
        usage.team,
        usage.player_id,
        usage.player_name,
        usage.position,
        usage.pass_attempts,
        usage.carries,
        usage.targets,
        stats.* exclude (
            season, week, season_type, game_id, team, player_id, player_name, position,
            pass_attempts, carries, targets
        )
    from {{ ref('team_game_usage') }} as usage
    left join {{ ref('stg_player_stats') }} as stats
        on usage.game_id = stats.game_id
        and usage.player_id = stats.player_id
),

points as (
    select
        scoring.league,
        scoring.is_reference,
        games.season,
        games.week,
        games.game_id,
        games.team,
        games.player_id,
        games.player_name,
        games.position,
        games.pass_attempts,
        games.carries,
        games.targets,
        -- Players on the field without a stat have no stats row, so they score 0.
        coalesce(
            passing_yards / passing_yards_per_point
            + passing_tds * passing_td
            + interceptions * interception
            + sack_fumbles_lost * fumble_lost
            + passing_2pt_conversions * two_point_conversion,
            0
        ) as passing_points,
        coalesce(
            rushing_yards / rushing_yards_per_point
            + rushing_tds * rushing_td
            + rushing_fumbles_lost * fumble_lost
            + rushing_2pt_conversions * two_point_conversion,
            0
        ) as rushing_points,
        coalesce(
            receptions * reception
            + receiving_yards / receiving_yards_per_point
            + receiving_tds * receiving_td
            + receiving_fumbles_lost * fumble_lost
            + receiving_2pt_conversions * two_point_conversion,
            0
        ) as receiving_points,
        coalesce(
            return_tds * return_td + fumble_recovery_tds * fumble_recovery_td, 0
        ) as misc_points,
        coalesce(games.ppr_points, 0) as nflverse_ppr_points
    from games
    cross join {{ ref('scoring_settings') }} as scoring
)

select
    * exclude (nflverse_ppr_points),
    passing_points + rushing_points + receiving_points + misc_points as total_points,
    nflverse_ppr_points
from points
