"""Compare a demo's recommendation with what really happened afterwards.

This reads results from after the alert, so only demo.py may use it, and only once every other
step has finished. Nothing here feeds back into a recommendation.
"""

from datetime import UTC, datetime

import duckdb

from baseline import DEFAULT_LEAGUE
from candidates import DATABASE, finished_weeks, parse_received, query, season_of
from message import VERDICTS
from recommend import best_lineup, weekly_points, zero_absences

TEAMMATES_SHOWN = 3


def load_actual(season, first_week):
    """Return {player_id: {week: points}}, {team: weeks with a game} and the finished weeks."""
    with duckdb.connect(str(DATABASE), read_only=True) as connection:
        finished = finished_weeks(connection, season, datetime.now(UTC))
        rows = query(
            connection,
            """
            select player_id, week, total_points
            from player_game_points
            where league = $league and season = $season and week >= $first_week
            """,
            {"league": DEFAULT_LEAGUE, "season": season, "first_week": first_week},
        )
        games = query(
            connection,
            """
            select week, home_team, away_team
            from stg_games
            where season = $season and game_type = 'REG' and week >= $first_week
            """,
            {"season": season, "first_week": first_week},
        )
    actual, scheduled = {}, {}
    for row in rows:
        actual.setdefault(row["player_id"], {})[row["week"]] = row["total_points"]
    for game in games:
        for team in (game["home_team"], game["away_team"]):
            scheduled.setdefault(team, set()).add(game["week"])
    # A finished week only counts once its results have been loaded.
    loaded = {row["week"] for row in rows}
    return actual, scheduled, [week for week in finished if week in loaded]


def find_lead(outcome):
    """Return the move the message was about, or None if there was nobody to compare."""
    moves = outcome["moves"] if "moves" in outcome else outcome["candidates"]
    return min(moves, key=lambda row: VERDICTS.index(row["verdict"]), default=None)


def average(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def was_right(verdict, note, gains, cutoffs):
    """Say whether the verdict fits the actual gains, using the same cutoffs in config.toml.

    YES needs an average of yes_average, and MAYBE one of maybe_average. A MAYBE for certain
    weeks only is also right if any week reached maybe_single_week. NO is right if the
    average stayed under maybe_average.
    """
    gain = round(average(gains.values()), 6)
    if verdict == "YES":
        return gain >= cutoffs["yes_average"]
    if verdict == "NO":
        return gain < cutoffs["maybe_average"]
    one_week = note and max(gains.values()) >= cutoffs["maybe_single_week"]
    return bool(gain >= cutoffs["maybe_average"] or one_week)


def look_back(alert, found):
    """Return what really happened, for the weeks finished so far."""
    league, updated, outcome = found["league"], found["updated"], found["outcome"]
    news = updated["team"]["news_player"]
    weeks = [row["week"] for row in updated["news_rows"]]
    actual, scheduled, finished = load_actual(season_of(parse_received(alert["received"])), weeks[0])
    played = [week for week in weeks if week in finished]

    absence = []
    for row in found["absence"]:
        missed = None
        if row["week"] in played:
            missed = row["week"] not in actual.get(news["player_id"], {})
        absence.append({"week": row["week"], "p_out": row["p_out"], "missed": missed})

    lead = find_lead(outcome)
    points = weekly_points(updated, found["projections"])
    mine = list(league["players"])
    add = league["available"][lead["player_id"]] if lead else None
    points, _ = zero_absences([*mine, *([add] if add else [])], points, weeks)

    people = [("news player", news)]
    if lead:
        people.append(("add", add))
        if lead["drop"]:
            people.append(("drop", lead["drop"]))
    changes = {}
    for row in updated["rows"]:
        changes[row["player_id"]] = changes.get(row["player_id"], 0) + row["change"]
    listed = {row["player_id"]: row for row in updated["team"]["listed"]}
    affected = sorted((key for key in changes if changes[key] > 0), key=lambda key: -changes[key])
    people += [("teammate", listed[key]) for key in affected[:TEAMMATES_SHOWN]]

    players = []
    for role, player in people:
        by_week = actual.get(player["player_id"], {})
        projected = points.get(player["player_id"], {})
        players.append(
            {
                "role": role,
                "name": player["player_name"],
                "weeks": {
                    week: {
                        "projected": projected.get(week, 0.0),
                        "actual": by_week.get(week),
                        "bye": week not in scheduled.get(player["team"], set()),
                    }
                    for week in weeks
                },
            }
        )

    result = {
        "weeks": weeks,
        "played": played,
        "absence": absence,
        "players": players,
        "lead": lead,
        "gains": None,
        "right": None,
    }
    if not lead or not played:
        return result

    # The same best-lineup comparison as before, but with real points. Not playing scores 0.
    kept = [player for player in mine if player is not lead["drop"]] + [add]
    real = {
        player["player_id"]: {
            week: actual.get(player["player_id"], {}).get(week, 0.0) for week in played
        }
        for player in [*mine, add]
    }
    settings = league["settings"]
    result["gains"] = {
        week: best_lineup(kept, real, week, settings)[1] - best_lineup(mine, real, week, settings)[1]
        for week in played
    }
    result["actual_gain"] = average(result["gains"].values())
    result["projected_gain"] = average(lead["gains"][week] for week in played)
    result["right"] = was_right(lead["verdict"], lead["note"], result["gains"], league["cutoffs"])
    return result


def print_hindsight(result):
    print("\nHINDSIGHT")
    print("---------")
    print("Real results from after the alert. None of this was used above. The news was made up,")
    print("so the news player usually kept playing and his teammates didn't get his work.")
    if not result["played"]:
        print("\nNone of these weeks has finished yet.")
        return
    if later := [str(week) for week in result["weeks"] if week not in result["played"]]:
        print(f"Not played yet, so left out: Week {', '.join(later)}")

    print("\nDid the news player miss the game?")
    print(f"  {'Week':<5} {'p_out':>6}  Really")
    counted = [row for row in result["absence"] if row["missed"] is not None]
    for row in counted:
        print(f"  {row['week']:<5} {row['p_out']:>6.3g}  {'missed' if row['missed'] else 'played'}")
    print(
        f"  Games missed: {sum(row['missed'] for row in counted)}, "
        f"predicted {sum(row['p_out'] for row in counted):.1f}"
    )

    print("\nActual / projected points (DNP = did not play):")
    print(
        f"  {'Player':<24} {'Role':<11}"
        + "".join(f" {f'Wk {week}':>11}" for week in result["played"])
        + f" {'Average':>11}"
    )
    for player in result["players"]:
        line = f"  {player['name']:<24} {player['role']:<11}"
        rows = [player["weeks"][week] for week in result["played"]]
        for row in rows:
            if row["actual"] is not None:
                text = f"{row['actual']:.1f} / {row['projected']:.1f}"
            else:
                text = "bye" if row["bye"] else f"DNP / {row['projected']:.1f}"
            line += f" {text:>11}"
        scored = average(row["actual"] or 0 for row in rows)
        print(line + f" {f'{scored:.1f} / {average(row["projected"] for row in rows):.1f}':>11}")

    lead = result["lead"]
    if not lead:
        print("\nThere was nobody to compare, so there is no move to check.")
        return
    drop = lead.get("action") or (lead["drop"] and lead["drop"]["player_name"]) or "nobody"
    print(f"\nMove checked: add {lead['player_name']}, drop {drop}")
    print(f"  {'Week':<8} {'Actual':>7} {'Projected':>10}")
    for week, gain in result["gains"].items():
        print(f"  {week:<8} {gain:>+7.2f} {lead['gains'][week]:>+10.2f}")
    print(f"  {'Average':<8} {result['actual_gain']:>+7.2f} {result['projected_gain']:>+10.2f}")
    print("  Actual gains compare the best possible lineups, picked after seeing the scores.")
    print(f"\nWas {lead['verdict']} right? {'Yes' if result['right'] else 'No'}")
