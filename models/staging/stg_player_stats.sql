-- One row per player per game with the usage and scoring stats we need.
-- Rows with no player_id are excluded: they are one leftover row per week that
-- holds only penalties and safeties, with no carries, targets or points.
select
    player_id,
    player_display_name as player_name,
    position,
    team,
    game_id,
    season::integer as season,
    week::integer as week,
    season_type,
    attempts::integer as pass_attempts,
    carries::integer as carries,
    targets::integer as targets,
    passing_yards::double as passing_yards,
    passing_tds::integer as passing_tds,
    passing_interceptions::integer as interceptions,
    sack_fumbles_lost::integer as sack_fumbles_lost,
    passing_2pt_conversions::integer as passing_2pt_conversions,
    rushing_yards::double as rushing_yards,
    rushing_tds::integer as rushing_tds,
    rushing_fumbles_lost::integer as rushing_fumbles_lost,
    rushing_2pt_conversions::integer as rushing_2pt_conversions,
    receptions::integer as receptions,
    receiving_yards::double as receiving_yards,
    receiving_tds::integer as receiving_tds,
    receiving_fumbles_lost::integer as receiving_fumbles_lost,
    receiving_2pt_conversions::integer as receiving_2pt_conversions,
    special_teams_tds::integer as return_tds,
    fumble_recovery_tds::integer as fumble_recovery_tds,
    fantasy_points_ppr::double as ppr_points
from {{ source('raw', 'player_stats') }}
where player_id is not null
