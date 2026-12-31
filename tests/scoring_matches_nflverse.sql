-- Fails if fewer than 99% of 2026 player-games are within 0.1 point of nflverse's PPR
-- points, using the fixed standard PPR settings.
select avg((abs(total_points - nflverse_ppr_points) <= 0.1)::integer) as share_matching
from {{ ref('player_game_points') }}
where is_reference and season = 2026
having share_matching < 0.99
