{{ config(materialized='view') }}

with rb_snaps as (
    select
        season,
        week,
        player_name,
        team,
        offensive_snaps,
        offensive_snap_share
    from {{ ref('stg_snap_counts') }}
    where position = 'RB'
      and game_type = 'REG'
      and offensive_snaps > 0
),

ranked as (
    select
        *,
        row_number() over (
            partition by season, week
            order by offensive_snap_share desc, offensive_snaps desc, player_name
        ) as snap_share_rank
    from rb_snaps
)

select
    season,
    week,
    snap_share_rank,
    player_name,
    team,
    offensive_snaps,
    round(100 * offensive_snap_share, 1) as snap_share_pct
from ranked
where snap_share_rank <= 10