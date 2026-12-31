{{ config(materialized='view') }}

{% set stats = [
    'pass_attempts', 'passing_yards', 'passing_tds', 'interceptions',
    'carries', 'rushing_yards', 'rushing_tds',
    'receptions', 'receiving_yards', 'receiving_tds',
    'fumbles_lost', 'two_point_conversions', 'return_tds'
] %}

-- One row per league, FantasyPros snapshot, player and remaining regular-season week, with
-- the same columns as player_baseline_by_week. This is a view, so new snapshots appear
-- without running dbt build.
with projections as (
    select * from {{ ref('stg_fp_projections') }}
),

snapshots as (
    select
        snapshot_fetched_at,
        season,
        max(last_updated_at) as last_updated_at,
        min(week) as first_week,
        -- Kickoffs are in Eastern time and fetch times are in UTC.
        timezone('America/New_York', timezone('UTC', snapshot_fetched_at)) as fetched_at_et
    from projections
    group by snapshot_fetched_at, season
),

snapshot_weeks as (
    select distinct snapshot_fetched_at, week
    from projections
    where not is_rest_of_season
),

players as (
    select
        snapshot_fetched_at,
        season,
        player_id,
        any_value(player_name) as player_name,
        any_value(team) as team,
        any_value(position) as position
    from projections
    group by snapshot_fetched_at, season, player_id
),

team_weeks as (
    select season, week, unnest([home_team, away_team]) as team
    from {{ ref('stg_games') }}
    where game_type = 'REG'
),

season_weeks as (
    select distinct season, week from team_weeks
),

-- What is left of each player's rest-of-season totals after the weeks FantasyPros
-- projected separately.
weekly_totals as (
    select
        snapshot_fetched_at,
        player_id,
        {% for stat in stats %}sum({{ stat }}) as {{ stat }}{{ ', ' if not loop.last }}{% endfor %}
    from projections
    where not is_rest_of_season
    group by snapshot_fetched_at, player_id
),

unassigned as (
    select
        season_totals.snapshot_fetched_at,
        season_totals.player_id,
        {% for stat in stats %}
        greatest(
            0, season_totals.{{ stat }} - coalesce(weekly_totals.{{ stat }}, 0)
        ) as {{ stat }}{{ ', ' if not loop.last }}
        {% endfor %}
    from projections as season_totals
    left join weekly_totals using (snapshot_fetched_at, player_id)
    where season_totals.is_rest_of_season
),

-- Every remaining week for every player, including byes.
player_weeks as (
    select
        players.*,
        season_weeks.week,
        team_weeks.team is not null as has_game,
        snapshot_weeks.week is not null as has_weekly_projections,
        count(*) filter (where has_game and not has_weekly_projections) over (
            partition by players.snapshot_fetched_at, players.player_id
        ) as games_to_fill
    from players
    inner join snapshots using (snapshot_fetched_at, season)
    inner join season_weeks
        on players.season = season_weeks.season
        and season_weeks.week >= snapshots.first_week
    left join team_weeks
        on players.season = team_weeks.season
        and season_weeks.week = team_weeks.week
        and players.team = team_weeks.team
    left join snapshot_weeks
        on players.snapshot_fetched_at = snapshot_weeks.snapshot_fetched_at
        and season_weeks.week = snapshot_weeks.week
),

-- Use the weekly projection if there is one, or an even share of what is left. A player
-- FantasyPros left out of a week it did project is expected to do nothing.
stat_lines as (
    select
        player_weeks.*,
        case
            when weekly.player_id is not null then 'weekly'
            when has_weekly_projections then 'not projected'
            when not has_game then 'no game'
            when unassigned.player_id is not null then 'rest of season'
            else 'not projected'
        end as projection_from,
        {% for stat in stats %}
        case projection_from
            when 'weekly' then weekly.{{ stat }}
            when 'rest of season' then unassigned.{{ stat }} / games_to_fill
            else 0
        end as {{ stat }}{{ ', ' if not loop.last }}
        {% endfor %}
    from player_weeks
    left join projections as weekly
        on player_weeks.snapshot_fetched_at = weekly.snapshot_fetched_at
        and player_weeks.player_id = weekly.player_id
        and player_weeks.week = weekly.week
    left join unassigned
        on player_weeks.snapshot_fetched_at = unassigned.snapshot_fetched_at
        and player_weeks.player_id = unassigned.player_id
),

-- Regular-season games from this season and last that finished before each snapshot. A game
-- counts as finished 6 hours after kickoff, as in candidates.py.
finished_games as (
    select
        snapshots.snapshot_fetched_at,
        stats.player_id,
        stats.position,
        stats.receptions,
        stats.targets
    from snapshots
    inner join {{ ref('stg_player_stats') }} as stats
        on stats.season between snapshots.season - 1 and snapshots.season
    inner join {{ ref('stg_games') }} as games
        on stats.game_id = games.game_id
    where games.game_type = 'REG'
        and games.kickoff_time_et + interval 6 hours <= snapshots.fetched_at_et
),

player_catches as (
    select
        snapshot_fetched_at,
        player_id,
        count(*) as games_used,
        sum(receptions) as receptions,
        sum(targets) as targets
    from finished_games
    group by snapshot_fetched_at, player_id
),

position_catches as (
    select snapshot_fetched_at, position, sum(receptions) / sum(targets) as catch_rate
    from finished_games
    group by snapshot_fetched_at, position
    having sum(targets) > 0
),

-- FantasyPros doesn't project targets, so work them out from receptions. Each player's
-- catch rate is blended with his position's, as if the position's were 30 extra targets.
with_targets as (
    select
        stat_lines.*,
        coalesce(player_catches.games_used, 0) as games_used,
        (
            coalesce(player_catches.receptions, 0) + 30 * position_catches.catch_rate
        ) / (coalesce(player_catches.targets, 0) + 30) as blended_catch_rate,
        stat_lines.receptions / blended_catch_rate as derived_targets
    from stat_lines
    left join player_catches using (snapshot_fetched_at, player_id)
    left join position_catches using (snapshot_fetched_at, position)
),

-- Rates below 0 (from interceptions) are raised to 0, as in player_baseline_by_week.
rates as (
    select
        scoring.league,
        scoring.is_reference,
        with_targets.*,
        coalesce(greatest(0, (
            passing_yards / passing_yards_per_point
            + passing_tds * passing_td
            + interceptions * interception
        ) / nullif(pass_attempts, 0)), 0) as points_per_pass_attempt,
        coalesce(greatest(0, (
            rushing_yards / rushing_yards_per_point + rushing_tds * rushing_td
        ) / nullif(carries, 0)), 0) as points_per_carry,
        coalesce(greatest(0, (
            receptions * reception
            + receiving_yards / receiving_yards_per_point
            + receiving_tds * receiving_td
        ) / nullif(derived_targets, 0)), 0) as points_per_target,
        two_point_conversions * two_point_conversion
        + fumbles_lost * fumble_lost
        + return_tds * return_td as expected_misc_points
    from with_targets
    cross join {{ ref('scoring_settings') }} as scoring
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
    -- The games behind the catch rate.
    games_used,
    pass_attempts as expected_pass_attempts,
    carries as expected_carries,
    derived_targets as expected_targets,
    points_per_pass_attempt,
    points_per_carry,
    points_per_target,
    expected_misc_points,
    greatest(
        0,
        pass_attempts * points_per_pass_attempt
        + carries * points_per_carry
        + derived_targets * points_per_target
        + expected_misc_points
    ) as expected_points,
    receptions as projected_receptions,
    blended_catch_rate as catch_rate,
    projection_from,
    snapshot_fetched_at,
    snapshots.last_updated_at,
    'fantasypros' as source
from rates
inner join snapshots using (snapshot_fetched_at, season)
