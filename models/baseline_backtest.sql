{{ config(materialized='view') }}

-- How close the baseline came in 2025, by league and position, for players with at least
-- 3 earlier games. Only weeks the player actually played are compared.
-- A positive bias means the baseline was too high on average.
with compared as (
    select
        baseline.league,
        baseline.position,
        baseline.expected_points,
        actual.total_points as actual_points
    from {{ ref('player_baseline_by_week') }} as baseline
    inner join {{ ref('player_game_points') }} as actual
        using (league, season, week, player_id)
    where baseline.season = 2025
        and baseline.games_used >= 3
        and not baseline.is_reference
)

select
    league,
    coalesce(position, 'All') as position,
    count(*) as player_games,
    avg(expected_points) as average_expected,
    avg(actual_points) as average_actual,
    avg(abs(expected_points - actual_points)) as mean_absolute_error,
    avg(expected_points - actual_points) as average_bias
from compared
group by grouping sets ((league, position), (league))
