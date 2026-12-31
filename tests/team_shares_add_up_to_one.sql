-- Fails if pass attempt, carry or target shares don't total 1 for a team and game.
with totals as (
    select
        game_id,
        team,
        unnest(['pass_attempts', 'carries', 'targets']) as stat,
        unnest([sum(pass_attempts), sum(carries), sum(targets)]) as team_total,
        unnest([
            sum(pass_attempt_share), sum(carry_share), sum(target_share)
        ]) as total_share
    from {{ ref('team_game_usage') }}
    group by game_id, team
)

select *
from totals
where team_total > 0
    and abs(coalesce(total_share, 0) - 1) > 0.000001
