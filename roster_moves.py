"""Find the best replacement when the news player is on your roster."""

import tomllib

from absence import CONFIG
from candidates import EXCLUDED_STATUSES, POSITIONS
from recommend import (
    AVAILABLE,
    RecommendError,
    best_lineup,
    best_option,
    decide,
    explain,
    find_risers,
    print_move,
    weekly_points,
    zero_absences,
)
from redistribute import describe_flags

MOVES_SHOWN = 3


def is_on_roster(league, news_player):
    return news_player["player_id"] in {player["player_id"] for player in league["players"]}


def load_pool_sizes(news_position, settings):
    """Return how many same-position and flex players to compare."""
    try:
        with open(CONFIG, "rb") as file:
            sizes = tomllib.load(file)["candidate_pool"][news_position]
        same_position, flex = sizes["same_position"], sizes["flex"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        raise RecommendError(
            f"{CONFIG.name} needs a [candidate_pool] line like: "
            f"{news_position} = {{ same_position = 5, flex = 5 }}"
        )
    if settings["starting_slots"]["SUPERFLEX"]:
        flex = sizes.get("flex_if_superflex", flex)
    if not all(type(size) is int and size >= 0 for size in (same_position, flex)):
        raise RecommendError(f"The [candidate_pool] sizes in {CONFIG.name} must be whole numbers")
    return same_position, flex


def build_pool(news_position, available, teammate_ids, points, weeks, settings, sizes):
    """Return the players to compare, with their average projection and why they're included.

    The best at the news player's position come first, then the best flex players left, then
    any affected teammates outside both lists.
    """
    averages = {
        player["player_id"]: sum(points[player["player_id"]][week] for week in weeks) / len(weeks)
        for player in available
    }
    ranked = sorted(
        (
            player
            for player in available
            if player["roster_status"] not in EXCLUDED_STATUSES
            and not set(weeks) <= player["out_weeks"]
            and averages[player["player_id"]] > 0
        ),
        key=lambda player: -averages[player["player_id"]],
    )
    same_position, flex = sizes
    reasons = {}
    for player in [p for p in ranked if p["position"] == news_position][:same_position]:
        reasons[player["player_id"]] = [f"top {news_position}"]
    others = [
        player
        for player in ranked
        if player["position"] in settings["flex_eligible"] and player["player_id"] not in reasons
    ]
    for player in others[:flex]:
        reasons[player["player_id"]] = ["top flex"]
    for player in available:
        if player["player_id"] in teammate_ids:
            reasons.setdefault(player["player_id"], []).append("affected teammate")

    by_id = {player["player_id"]: player for player in available}
    return [
        {**by_id[player_id], "why": why, "average_projection": averages[player_id]}
        for player_id, why in reasons.items()
    ]


def ir_status(facts):
    """Return the roster status the alert gives him, or None."""
    if facts.event_type == "injured_reserve":
        return "IR"
    return "Out" if facts.game_status == "out" else None


def can_move_to_ir(news_player, status, players, settings):
    """Say whether he isn't in an IR slot yet, qualifies for one, and one is open."""
    eligible = {str(name).casefold() for name in settings["ir_eligible_statuses"]}
    used = sum(player["slot"] == "ir" for player in players)
    return (
        news_player["slot"] != "ir"
        and status is not None
        and status.casefold() in eligible
        and used < settings["ir_slots"]
    )


def best_move(candidate, news_player, to_ir, players, open_spots, points, weeks, settings):
    """Return the best way to add the candidate, using your IR slot first if it's allowed."""
    if to_ir:
        # He keeps his updated projection, so any weeks he may return still count.
        option = best_option(candidate, players, 1, points, weeks, settings)
        return {**option, "action": f"nobody (move {news_player['player_name']} to IR)"}
    return best_option(candidate, players, open_spots, points, weeks, settings)


def lineup_loss(players, result, points, weeks, settings):
    """Return {week: (best lineup before the news, best lineup after it)}, with no moves."""
    before = dict(points)
    mine = {player["player_id"] for player in players}
    for row in result["rows"]:
        # A teammate on your roster keeps the work he had before any was added.
        if row["player_id"] in mine and points[row["player_id"]][row["week"]]:
            by_week = before[row["player_id"]]
            before[row["player_id"]] = {**by_week, row["week"]: row["starting_points"]}
    news_id = result["team"]["news_player"]["player_id"]
    before[news_id] = {row["week"]: row["baseline_points"] for row in result["news_rows"]}
    return {
        week: tuple(best_lineup(players, scores, week, settings)[1] for scores in (before, points))
        for week in weeks
    }


def suggest_moves(league, result, projections, facts):
    """Return the best moves after losing the news player.

    league comes from load_league, result from redistribute, projections from
    get_projections, and facts from extract_facts.
    """
    settings, players = league["settings"], league["players"]
    weeks = [row["week"] for row in result["news_rows"]]
    news_id = result["team"]["news_player"]["player_id"]
    news_player = next(player for player in players if player["player_id"] == news_id)
    sizes = load_pool_sizes(news_player["position"], settings)

    available, skipped = league["available"], list(league["skipped"])
    mine = {player["player_id"] for player in players}
    both = sorted(player["player_name"] for key, player in available.items() if key in mine)
    skipped += [f"{name}: already on your roster" for name in both]
    available = {key: player for key, player in available.items() if key not in mine}

    risers = {key: row for key, row in find_risers(result).items() if key not in mine}
    unavailable = [row["player_name"] for key, row in risers.items() if key not in available]

    base = weekly_points(result, projections)
    points, notes = zero_absences(players, base, weeks)
    points, _ = zero_absences(available.values(), points, weeks)
    pool = build_pool(
        news_player["position"], list(available.values()), set(risers), points, weeks, settings, sizes
    )

    status = ir_status(facts)
    to_ir = can_move_to_ir(news_player, status, players, settings)
    moves = []
    for candidate in pool:
        option = best_move(
            candidate, news_player, to_ir, players, league["open_spots"], points, weeks, settings
        )
        verdict, note = decide(option["gains"], league["cutoffs"])
        flags = risers.get(candidate["player_id"], {}).get("flags")
        if flags is None:
            flags = describe_flags(candidate, candidate["player_id"] in base, True)
        moves.append(
            {
                **candidate,
                **option,
                "verdict": verdict,
                "note": note,
                "reason": explain(option, weeks),
                "flags": flags,
            }
        )
    moves.sort(key=lambda row: (-round(row["average"], 6), -round(max(row["gains"].values()), 6)))
    return {
        "news_player": news_player,
        "status": status,
        "to_ir": to_ir,
        "may_return": any(points[news_id].values()),
        "open_spots": league["open_spots"],
        "weeks": weeks,
        "notes": notes,
        "skipped": skipped,
        "unavailable": unavailable,
        "loss": lineup_loss(players, result, points, weeks, settings),
        "pool": pool,
        "moves": moves[:MOVES_SHOWN],
    }


def print_roster_moves(result):
    name = result["news_player"]["player_name"]
    print("\nReplacing Your Player")
    print("---------------------")
    print(f"{name} is on your roster, so this compares everyone available, not just his teammates.")
    for note in result["notes"]:
        print(f"Note: {note}")
    if result["skipped"]:
        print(f"Skipped {len(result['skipped'])} line(s) in {AVAILABLE.name}:")
        for line in result["skipped"]:
            print(f"  {line}")

    print("\nYour best lineup, without K and DEF, if you make no moves:")
    print(f"  {'Week':<7} {'Before':>7} {'After':>7} {'Change':>7}")
    for week, (before, after) in result["loss"].items():
        print(f"  {week:<7} {before:>7.1f} {after:>7.1f} {after - before:>+7.1f}")
    average = sum(after - before for before, after in result["loss"].values()) / len(result["weeks"])
    print(f"  {'Average':<7} {'':>7} {'':>7} {average:>+7.1f}")

    print("\nPlayers compared:")
    print(f"  {'Player':<24} {'Pos':<3} {'Team':<4} {'Avg':>5}  {'Status':<10}  Why")
    for player in result["pool"]:
        print(
            f"  {player['player_name']:<24} {player['position']:<3} {player['team']:<4}"
            f" {player['average_projection']:>5.1f}  {player['available']:<10}  {', '.join(player['why'])}"
        )
    if result["unavailable"]:
        print(f"Gained work, but not available: {', '.join(result['unavailable'])}")
    if not result["pool"]:
        print("  nobody")
        return

    if result["to_ir"]:
        print(f"\n{name} can go in your open IR slot, so no move needs a drop.")
        if result["may_return"]:
            print("If he returns, you'd need to free a roster spot for him.")
    elif result["open_spots"]:
        print("\nYou have an open roster spot, so no move needs a drop.")
    else:
        why = "you have no open IR slot" if result["status"] else "the alert doesn't put him on IR or rule him out"
        print(f"\nEvery move needs a drop: your roster is full and {why}.")
    print(f"\nTop {len(result['moves'])} moves:")
    for move in result["moves"]:
        print_move(move)
