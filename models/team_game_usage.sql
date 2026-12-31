-- One row per QB, RB, WR or TE per regular-season game he played, with his share of
-- the team's pass attempts, carries and targets.
-- Team totals count only these four positions, so the shares add up to 1. The few
-- attempts, carries and targets by other positions (mostly fullbacks) are left out.
with usage as (
    select
        player_games.season,
        player_games.week,
        player_games.game_id,
        player_games.team,
        player_games.player_id,
        player_games.player_name,
        player_games.position,
        coalesce(stats.pass_attempts, 0) as pass_attempts,
        player_games.carries,
        player_games.targets
    from {{ ref('player_game_usage') }} as player_games
    left join {{ ref('stg_player_stats') }} as stats
        on player_games.game_id = stats.game_id
        and player_games.player_id = stats.player_id
    where player_games.position in ('QB', 'RB', 'WR', 'TE')
)

-- A share is null when the team had none of that stat in the game.
select
    *,
    pass_attempts / nullif(sum(pass_attempts) over team_game, 0) as pass_attempt_share,
    carries / nullif(sum(carries) over team_game, 0) as carry_share,
    targets / nullif(sum(targets) over team_game, 0) as target_share
from usage
window team_game as (partition by game_id, team)
