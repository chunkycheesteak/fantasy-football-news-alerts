-- One row per player, linking the two ID systems: player_id (gsis) is used by the
-- stats file and pfr_id (Pro Football Reference) by the snap counts file.
select
    gsis_id as player_id,
    pfr_id,
    arg_max(full_name, season::integer * 100 + week::integer) as player_name
from {{ source('raw', 'weekly_rosters') }}
where gsis_id is not null
    and pfr_id is not null
group by gsis_id, pfr_id
