-- Fails if shares don't total 1 for a team, position and game with an opportunity.
select game_id, team, position, sum(position_opportunity_share) as total_share
from {{ ref('player_game_usage') }}
group by game_id, team, position
having sum(opportunities) > 0
    and abs(coalesce(sum(position_opportunity_share), 0) - 1) > 0.000001
