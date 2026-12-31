"""Share out the news player's expected missed work among his teammates."""

import math
import tomllib

import duckdb

from absence import CONFIG
from candidates import (
    DATABASE,
    STATS,
    describe_database_error,
    finished_weeks,
    normalize_name,
    parse_received,
    query,
)

# Each opportunity type and its points-per-opportunity column in the baselines.
RATES = {
    "carries": "points_per_carry",
    "targets": "points_per_target",
    "pass_attempts": "points_per_pass_attempt",
}

# Method A needs a news player with a real role, and enough games without him to learn from.
MIN_SHARE_FOR_A = 0.15
MIN_GAMES_FOR_A = 2
# Method A's weight is games / (games + this), so it counts more as games without him add up.
BLEND_GAMES = 4

# The same window as player_baseline_by_week: the last 6 games, the latest 3 counted double.
GAME_WEIGHTS = [2, 2, 2, 1, 1, 1]

# Smaller changes than this are left out of the printed table.
MIN_PRINTED_CHANGE = 0.1


class RedistributionError(Exception):
    """The work could not be shared out. The message is safe to show the user."""


def label(stat):
    return stat.replace("_", " ")


def read_fraction(name):
    """Return a setting from config.toml that must be from 0 to 1."""
    try:
        with open(CONFIG, "rb") as file:
            value = tomllib.load(file)[name]
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        raise RedistributionError(f"{CONFIG.name} must contain a line like: {name} = 1.0")
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise RedistributionError(f"{name} must be from 0 to 1, not {value!r}")
    return value


def game_shares(usage, stat):
    """Return {week: {player_id: share of the team's total}}, skipping games with a total of 0."""
    weeks = {}
    for row in usage:
        weeks.setdefault(row["week"], {})[row["player_id"]] = row[stat]
    return {
        week: {player_id: amount / sum(amounts.values()) for player_id, amount in amounts.items()}
        for week, amounts in weeks.items()
        if sum(amounts.values())
    }


def average_share(shares, weeks, player_id):
    """Average a player's share over the team's games. A game he missed counts as 0."""
    games = [shares[week].get(player_id, 0) for week in weeks if week in shares]
    return sum(games) / len(games) if games else 0


def scale_to_one(amounts):
    total = sum(amounts.values())
    return {key: amount / total for key, amount in amounts.items() if amount > 0} if total else {}


def with_without_shares(shares, team, teammates):
    """Method A: who gained share in the games without the news player."""
    gains = {}
    for player in teammates:
        player_id = player["player_id"]
        without = average_share(shares, team["without_player"]["weeks"], player_id)
        gains[player_id] = max(
            0, without - average_share(shares, team["with_player"]["weeks"], player_id)
        )
    return scale_to_one(gains)


def pro_rata_shares(shares, teammates):
    """Method B: each teammate's current share, from the team's last 6 games."""
    current = dict.fromkeys((player["player_id"] for player in teammates), 0)
    for weight, week in zip(GAME_WEIGHTS, sorted(shares, reverse=True)):
        for player_id in current:
            current[player_id] += weight * shares[week].get(player_id, 0)
    return scale_to_one(current)


def can_absorb(stat, news_player, teammate):
    """Quarterbacks only take over a quarterback's passes and runs, and nobody else does."""
    is_qb = teammate["position"] == "QB"
    if stat == "pass_attempts":
        return is_qb
    if stat == "carries":
        return is_qb == (news_player["position"] == "QB")
    return not is_qb


def target_groups(news_player, able):
    """Split teammates into RBs and receivers (WRs and TEs), with each group's fraction."""
    rbs = [player["player_id"] for player in able if player["position"] == "RB"]
    receivers = [player["player_id"] for player in able if player["position"] in ("WR", "TE")]
    if news_player["position"] == "RB":
        to_rbs = read_fraction("rb_targets_to_rbs")
    else:
        to_rbs = 1 - read_fraction("receiver_targets_to_receivers")
    return {"RBs": (to_rbs, rbs), "WRs and TEs": (1 - to_rbs, receivers)}


def fit_groups(shares, fallback, groups):
    """Rescale shares so each group gets its fraction, keeping the split inside it.

    A group with no shares uses fallback's. If that is empty too, the other group gets all.
    """
    parts = {}
    for name, (fraction, player_ids) in groups.items():
        for source in (shares, fallback):
            part = scale_to_one({key: source.get(key, 0) for key in player_ids})
            if part:
                parts[name] = (fraction, part)
                break
    total = sum(fraction for fraction, _ in parts.values())
    fractions = {
        name: fraction / total if total else 1 / len(parts)
        for name, (fraction, _) in parts.items()
    }
    fitted = {
        key: fractions[name] * share
        for name, (_, part) in parts.items()
        for key, share in part.items()
    }
    return fitted, fractions


def calculate_shares(stat, team, teammates):
    """Return the method, the reason, and each teammate's method A, method B and final share."""
    news_player = team["news_player"]
    able = [player for player in teammates if can_absorb(stat, news_player, player)]
    shares = game_shares(team["usage"], stat)
    method_b = pro_rata_shares(shares, able)

    games = len(team["without_player"]["weeks"])
    totals = team["with_player"]["players"].get(news_player["player_id"], {})
    news_share = totals.get(f"{stat}_share") or 0
    method_a = {}
    if news_share < MIN_SHARE_FOR_A:
        reason = f"he had {news_share:.0%} of the team's {label(stat)}, under {MIN_SHARE_FOR_A:.0%}"
    elif games < MIN_GAMES_FOR_A:
        reason = f"the team played {games} game(s) without him, under {MIN_GAMES_FOR_A}"
    else:
        method_a = with_without_shares(shares, team, able)
        reason = f"he had {news_share:.0%} of the team's {label(stat)}, with {games} games without him"
        if not method_a:
            reason = "nobody available gained share in the games without him"

    if method_a and method_b:
        weight = games / (games + BLEND_GAMES)
        method = f"{weight:.0%} A (with/without) + {1 - weight:.0%} B (pro rata)"
    elif method_a:
        weight, method = 1, "A (with/without)"
        reason += ", and nobody available has a recent share"
    elif method_b:
        weight, method = 0, "B (pro rata)"
    elif able and able[0]["position"] == "QB":
        # Teammates are listed in depth chart order.
        method_b = {able[0]["player_id"]: 1.0}
        weight, method = 0, "next QB on the depth chart"
        reason = f"no other QB has any recent {label(stat)}"
    else:
        raise RedistributionError(
            f"No available teammate has any {label(stat)} to base shares on. "
            "Add lines to allocation_overrides.csv, then run dbt build."
        )

    split = None
    if stat == "targets" and news_player["position"] != "QB":
        groups = target_groups(news_player, able)
        if method_a:
            method_a, _ = fit_groups(method_a, method_b, groups)
        if method_b:
            method_b, _ = fit_groups(method_b, method_a, groups)
        _, fractions = fit_groups(method_a or method_b, method_b, groups)
        split = ", ".join(f"{fraction:.0%} to {name}" for name, fraction in fractions.items())

    final = {
        player["player_id"]: weight * method_a.get(player["player_id"], 0)
        + (1 - weight) * method_b.get(player["player_id"], 0)
        for player in able
    }
    return {
        "method": method,
        "reason": reason,
        "split": split,
        "method_a": method_a,
        "method_b": method_b,
        "shares": {player_id: share for player_id, share in final.items() if share > 0},
    }


def override_shares(rows, stat, news_player, teammates):
    """Return shares from allocation_overrides.csv, or None if it has none for this case."""
    matching = [
        row
        for row in rows
        if row["opportunity_type"] == stat
        and normalize_name(row["news_player"]) == normalize_name(news_player["player_name"])
    ]
    if not matching:
        return None

    shares = {}
    for row in matching:
        found = [
            player["player_id"]
            for player in teammates
            if normalize_name(player["player_name"]) == normalize_name(row["teammate"])
        ]
        if len(found) != 1:
            raise RedistributionError(
                f"allocation_overrides.csv names {row['teammate']!r} for {label(stat)}, but "
                f"{len(found)} available {news_player['team']} teammates match"
            )
        shares[found[0]] = shares.get(found[0], 0) + row["share"]
    reasons = "; ".join(
        f"{row['teammate']}: {row['reason'] or 'no reason given'} ({row['source']})"
        for row in matching
    )
    return {
        "method": "override",
        "reason": reasons,
        "split": None,
        "method_a": {},
        "method_b": {},
        "shares": scale_to_one(shares),
    }


def starting_opportunities(games, player_id, team, stat, skip_missed=True):
    """Repeat the own_baseline average without the team's games the news player missed.

    A teammate was already doing some of the news player's work in those games, so leaving
    them in would count that work twice when it is added. Return 0 if no games are left.
    Pass skip_missed=False for work the teammate can't take over, so every game counts.
    """
    recent = [
        game[stat]
        for game in games
        if game["player_id"] == player_id
        and not (
            skip_missed
            and game["team"] == team["news_player"]["team"]
            and game["week"] in team["without_player"]["weeks"]
        )
    ][: len(GAME_WEIGHTS)]
    weights = GAME_WEIGHTS[: len(recent)]
    if not recent:
        return 0.0
    return sum(weight * amount for weight, amount in zip(weights, recent)) / sum(weights)


def position_rate(rows, position, stat):
    """Return a position's average points per opportunity, for a teammate with no rate."""
    rows = [row for row in rows if row["position"] == position]
    total = sum(row[f"expected_{stat}"] for row in rows)
    if not total:
        return 0.0
    return sum(row[f"expected_{stat}"] * row[RATES[stat]] for row in rows) / total


def describe_flags(teammate, has_baseline, has_games_with):
    flags = []
    if teammate["roster_status"] == "DEV":
        flags.append("needs to be elevated or signed")
    if teammate["roster_status"] == "INA":
        flags.append("inactive last game")
    if not has_baseline:
        flags.append("no baseline")
    elif not has_games_with:
        flags.append("no games with him")
    return flags


def check_totals(rows, vacated, rate):
    """Stop if the added work doesn't equal the vacated work for any week and type."""
    for week, amounts in vacated.items():
        for stat in STATS:
            added = sum(row[f"added_{stat}"] for row in rows if row["week"] == week)
            expected = amounts[stat] * rate
            if not math.isclose(added, expected, abs_tol=1e-6):
                raise RedistributionError(
                    f"Week {week} {label(stat)} don't add up: teammates gained {added:.4f}, "
                    f"but {expected:.4f} was available"
                )


def load_inputs(alert, team):
    """Return each teammate's games this season, newest first, and the override lines."""
    received = parse_received(alert["received"])
    try:
        with duckdb.connect(str(DATABASE), read_only=True) as connection:
            games = query(
                connection,
                """
                select week, team, player_id, carries, targets, pass_attempts
                from team_game_usage
                where season = $season and list_contains($weeks, week)
                    and list_contains($player_ids, player_id)
                order by week desc
                """,
                {
                    "season": team["season"],
                    "weeks": finished_weeks(connection, team["season"], received),
                    "player_ids": [player["player_id"] for player in team["listed"]],
                },
            )
            overrides = query(connection, "select * from allocation_overrides", [])
    except duckdb.Error as error:
        raise RedistributionError(describe_database_error(error))
    return games, overrides


def redistribute(alert, team, absence, projections):
    """Return the shares and updated projections, or raise RedistributionError.

    team comes from find_candidates, absence from estimate_absence, and projections from
    get_projections.
    """
    news_player = team["news_player"]
    name = news_player["player_name"]
    teammates = [row for row in team["listed"] if row["player_id"] != news_player["player_id"]]
    rate = read_fraction("absorption_rate")
    games, overrides = load_inputs(alert, team)

    baselines = {(row["player_id"], row["week"]): row for row in projections["rows"]}
    news_rows = [row for row in projections["rows"] if row["player_id"] == news_player["player_id"]]
    if not any(row["projected_points"] for row in news_rows):
        raise RedistributionError(
            f"{projections['source']} projects nothing for {name}, so there is no work to share out"
        )
    # Leave games he left early out of his own average too, or there is too little to share.
    # FantasyPros forecasts a specific week, so only own_baseline needs this.
    is_own = projections["source"] == "own_baseline"
    full = {
        row["week"]: {
            stat: starting_opportunities(games, news_player["player_id"], team, stat)
            if is_own and row["opponent"]
            else row[f"expected_{stat}"]
            for stat in STATS
        }
        for row in news_rows
    }
    chances = {row["week"]: row["p_out"] for row in absence}
    vacated = {}
    for row in news_rows:
        if row["opponent"] and row["week"] not in chances:
            raise RedistributionError(f"There is no chance of missing week {row['week']} for {name}")
        chance = chances[row["week"]] if row["opponent"] else 0
        vacated[row["week"]] = {stat: full[row["week"]][stat] * chance for stat in STATS}

    allocations = {}
    for stat in STATS:
        if not any(amounts[stat] for amounts in full.values()):
            continue
        allocations[stat] = override_shares(
            overrides, stat, news_player, teammates
        ) or calculate_shares(stat, team, teammates)

    rows = []
    for teammate in teammates:
        player_id = teammate["player_id"]
        # Only a QB takes over a QB's work, so nobody else's games need to be left out for him.
        can_replace = (teammate["position"] == "QB") == (news_player["position"] == "QB")
        starts = {
            stat: starting_opportunities(games, player_id, team, stat, can_replace)
            for stat in STATS
        }
        has_games_with = not is_own or not can_replace or any(
            game["player_id"] == player_id
            and (
                game["team"] != news_player["team"]
                or game["week"] in team["with_player"]["weeks"]
            )
            for game in games
        )
        for week, amounts in vacated.items():
            baseline = baselines.get((player_id, week))
            opponent = next(row["opponent"] for row in news_rows if row["week"] == week)
            row = {
                "player_id": player_id,
                "player_name": teammate["player_name"],
                "position": teammate["position"],
                "week": week,
                "opponent": opponent,
                "baseline_points": baseline["projected_points"] if baseline else 0.0,
                "flags": describe_flags(teammate, baseline is not None, has_games_with),
            }
            start_points = baseline["expected_misc_points"] if baseline and opponent else 0.0
            added_points = 0.0
            for stat in STATS:
                expected = baseline[f"expected_{stat}"] if baseline else 0.0
                points_each = baseline[RATES[stat]] if baseline else 0.0
                if not expected and not points_each:
                    points_each = position_rate(projections["rows"], teammate["position"], stat)
                start = starts[stat] if is_own and baseline else expected
                share = allocations.get(stat, {"shares": {}})["shares"].get(player_id, 0)
                added = amounts[stat] * rate * share
                row[f"starting_{stat}"] = start if opponent else 0.0
                row[f"added_{stat}"] = added
                start_points += row[f"starting_{stat}"] * points_each
                added_points += added * points_each
            row["starting_points"] = max(0.0, start_points)
            row["updated_points"] = row["starting_points"] + added_points
            row["change"] = added_points
            rows.append(row)
    check_totals(rows, vacated, rate)

    return {
        "team": team,
        "source": projections["source"],
        "may_include_news": projections["may_include_news"],
        "absorption_rate": rate,
        "chances": chances,
        "vacated": vacated,
        "allocations": allocations,
        "rows": rows,
        "news_rows": [
            {
                "week": row["week"],
                "opponent": row["opponent"],
                "baseline_points": row["projected_points"],
                "updated_points": row["projected_points"] * (1 - chances.get(row["week"], 0)),
                "full_opportunities": full[row["week"]],
            }
            for row in news_rows
        ],
    }


def print_allocation(result, stat):
    """Print one type's shares, next to what teammates really did in games without him."""
    allocation = result["allocations"][stat]
    team = result["team"]
    game = next(row for row in result["news_rows"] if row["opponent"])
    vacated = game["full_opportunities"][stat]
    print(f"\n{label(stat).capitalize()}: {vacated:.1f} a game if he's out")
    print(f"  Method: {allocation['method']}")
    print(f"  Why:    {allocation['reason']}")
    if allocation["split"]:
        print(f"  Split:  {allocation['split']}")
    print(
        f"  {'Player':<22} {'Pos':<3} {'A':>5} {'B':>5} {'Share':>6} {'Start':>6} {'Added':>6}"
        f" {'If out':>6} {'Real avg':>9}  Flags"
    )
    first_rows = {row["player_id"]: row for row in result["rows"] if row["week"] == game["week"]}
    without = team["without_player"]["players"]
    for player_id, share in sorted(allocation["shares"].items(), key=lambda item: -item[1]):
        row = first_rows[player_id]
        start = row[f"starting_{stat}"]
        added = vacated * result["absorption_rate"] * share
        real = without.get(player_id)
        average = f"{real[stat] / real['games']:.1f} ({real['games']})" if real else "-"
        method_a, method_b = (
            f"{allocation[key].get(player_id, 0):.0%}" if allocation[key] else "-"
            for key in ("method_a", "method_b")
        )
        print(
            f"  {row['player_name']:<22} {row['position']:<3} {method_a:>5} {method_b:>5}"
            f" {share:>6.1%} {start:>6.1f} {added:>6.1f} {start + added:>6.1f} {average:>9}"
            f"  {', '.join(row['flags'])}"
        )


def matching_weeks(result):
    """Group weeks in a row with identical numbers, so they can be printed once."""
    groups, previous = [], None
    for news in result["news_rows"]:
        numbers = [bool(news["opponent"]), news["baseline_points"], news["updated_points"]] + [
            row[key]
            for row in result["rows"]
            if row["week"] == news["week"]
            for key in ("baseline_points", "starting_points", "updated_points")
        ]
        if numbers == previous and news["opponent"]:
            groups[-1].append(news)
        else:
            groups.append([news])
        previous = numbers
    return groups


def print_redistribution(result):
    news_player = result["team"]["news_player"]
    name = news_player["player_name"]
    print("\nUpdated Projections")
    print("-------------------")
    print(f"Teammates absorb {result['absorption_rate']:.0%} of what {name} is expected to vacate.")
    if result["may_include_news"]:
        print("WARNING: FantasyPros may have already reacted, so this could count the news twice.")
    elif result["may_include_news"] is None:
        print("WARNING: we can't tell if FantasyPros already reacted, which would count it twice.")

    for stat in result["allocations"]:
        print_allocation(result, stat)
    print("\nStart = expected per game before anything is added.", end=" ")
    if result["source"] == "own_baseline":
        print(f"It leaves out games {name} missed,\nso work teammates already took over isn't counted twice.")
    else:
        print("It is the FantasyPros projection.")
    print(f"Real avg = what he averaged in games without {name} (number of games he played).")

    for group in matching_weeks(result):
        news = group[0]
        week = news["week"]
        if not news["opponent"]:
            print(f"\nWeek {week}: bye")
            continue
        games = ", ".join(f"{row['week']} vs {row['opponent']}" for row in group)
        print(
            f"\nWeek{'s' if len(group) > 1 else ''} {games} (p_out {result['chances'][week]:.3g}"
            f"{', the same each week' if len(group) > 1 else ''})"
        )
        print(
            f"  {'Player':<22} {'Pos':<3} {'Step 6':>6} {'Start':>6} {'+Car':>5} {'+Tgt':>5} {'+Att':>5}"
            f" {'Updated':>7} {'Change':>6}  Flags"
        )
        print(
            f"  {name + ' *':<22} {news_player['position']:<3} {news['baseline_points']:>6.1f}"
            f" {news['baseline_points']:>6.1f} {'':>17} {news['updated_points']:>7.1f}"
            f" {news['updated_points'] - news['baseline_points']:>+6.1f}"
        )
        rows = [row for row in result["rows"] if row["week"] == week]
        for row in sorted(rows, key=lambda row: -row["change"]):
            if row["change"] < MIN_PRINTED_CHANGE:
                continue
            added = " ".join(
                f"{row[f'added_{stat}']:>5.1f}" for stat in ("carries", "targets", "pass_attempts")
            )
            print(
                f"  {row['player_name']:<22} {row['position']:<3} {row['baseline_points']:>6.1f}"
                f" {row['starting_points']:>6.1f} {added} {row['updated_points']:>7.1f}"
                f" {row['change']:>+6.1f}  {', '.join(row['flags'])}"
            )
    print(f"\nChange = Updated - Start. Changes under {MIN_PRINTED_CHANGE} points aren't shown.")
