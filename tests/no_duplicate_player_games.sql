-- Fails if a player has more than one row for the same game.
select player_id, game_id, count(*) as row_count
from {{ ref('player_game_usage') }}
group by player_id, game_id
having count(*) > 1
