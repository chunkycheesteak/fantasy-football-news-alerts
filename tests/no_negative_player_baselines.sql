-- Fails if any baseline number is negative or missing.
select *
from {{ ref('player_baseline_by_week') }}
where not coalesce(
    games_used >= 1
    and least(
        expected_pass_attempts, expected_carries, expected_targets,
        points_per_pass_attempt, points_per_carry, points_per_target, expected_points
    ) >= 0,
    false
)
    or expected_points is null
    or expected_pass_attempts is null
    or expected_carries is null
    or expected_targets is null
