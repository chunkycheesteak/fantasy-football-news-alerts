-- One row per game with its teams, date and kickoff. nflverse lists times in US Eastern.
select
    game_id,
    season::integer as season,
    week::integer as week,
    game_type,
    home_team,
    away_team,
    gameday::date as game_date,
    (gameday || ' ' || gametime)::timestamp as kickoff_time_et
from {{ source('raw', 'games') }}
