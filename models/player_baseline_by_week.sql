-- One row per league, player and regular-season week, projecting that week from earlier
-- weeks of the same season only. Players appear once they have played a game.
with games as (
    select * from {{ ref('player_game_points') }}
),

weeks as (
    select distinct season, week
    from {{ ref('stg_games') }}
    where game_type = 'REG'
),

-- Every earlier game that each week's projection may use.
earlier_games as (
    select
        weeks.week as projected_week,
        games.*,
        row_number() over (
            partition by games.league, games.season, weeks.week, games.player_id
            order by games.week desc
        ) as games_ago
    from weeks
    inner join games
        on weeks.season = games.season
        and games.week < weeks.week
),

-- The last 3 games count double, the 3 before them count once, and older ones not at all.
weighted as (
    select
        *,
        case when games_ago <= 3 then 2 when games_ago <= 6 then 1 else 0 end as weight
    from earlier_games
),

players as (
    select
        league,
        any_value(is_reference) as is_reference,
        season,
        projected_week as week,
        player_id,
        arg_max(player_name, week) as player_name,
        arg_max(team, week) as team,
        arg_max(position, week) as position,
        count(*) as games_used,
        sum(weight * pass_attempts) / sum(weight) as expected_pass_attempts,
        sum(weight * carries) / sum(weight) as expected_carries,
        sum(weight * targets) / sum(weight) as expected_targets,
        sum(pass_attempts) as season_pass_attempts,
        sum(carries) as season_carries,
        sum(targets) as season_targets,
        sum(passing_points) as season_passing_points,
        sum(rushing_points) as season_rushing_points,
        sum(receiving_points) as season_receiving_points
    from weighted
    group by league, season, projected_week, player_id
),

-- Average points per opportunity for each position. A position with none so far gets 0.
position_rates as (
    select
        league,
        season,
        projected_week as week,
        position,
        coalesce(sum(passing_points) / nullif(sum(pass_attempts), 0), 0) as pass_attempt_rate,
        coalesce(sum(rushing_points) / nullif(sum(carries), 0), 0) as carry_rate,
        coalesce(sum(receiving_points) / nullif(sum(targets), 0), 0) as target_rate
    from earlier_games
    group by league, season, projected_week, position
),

-- Blend each player's own rate with his position's, as if the position's were 30 extra
-- opportunities. Rates below 0 (from interceptions and fumbles) are raised to 0.
blended as (
    select
        players.*,
        greatest(0, (
            season_passing_points + 30 * pass_attempt_rate
        ) / (season_pass_attempts + 30)) as points_per_pass_attempt,
        greatest(0, (
            season_rushing_points + 30 * carry_rate
        ) / (season_carries + 30)) as points_per_carry,
        greatest(0, (
            season_receiving_points + 30 * target_rate
        ) / (season_targets + 30)) as points_per_target
    from players
    inner join position_rates
        using (league, season, week, position)
)

select
    league,
    is_reference,
    season,
    week,
    player_id,
    player_name,
    team,
    position,
    games_used,
    expected_pass_attempts,
    expected_carries,
    expected_targets,
    points_per_pass_attempt,
    points_per_carry,
    points_per_target,
    -- Return and fumble recovery touchdowns are too rare to predict.
    0.0::double as expected_misc_points,
    expected_pass_attempts * points_per_pass_attempt
    + expected_carries * points_per_carry
    + expected_targets * points_per_target as expected_points
from blended
