-- Fails if any FantasyPros baseline number is negative or missing. Misc points may be
-- negative, because they include lost fumbles.
select *
from {{ ref('fp_baseline') }}
where not coalesce(expected_pass_attempts >= 0, false)
    or not coalesce(expected_carries >= 0, false)
    or not coalesce(expected_targets >= 0, false)
    or not coalesce(projected_receptions >= 0, false)
    or not coalesce(points_per_pass_attempt >= 0, false)
    or not coalesce(points_per_carry >= 0, false)
    or not coalesce(points_per_target >= 0, false)
    or not coalesce(expected_points >= 0, false)
    or not coalesce(catch_rate > 0 and catch_rate <= 1, false)
    or expected_misc_points is null
