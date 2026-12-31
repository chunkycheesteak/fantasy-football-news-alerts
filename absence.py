"""Estimate how likely a news player is to miss each of his team's remaining games."""

import tomllib
from pathlib import Path

import duckdb

from candidates import (
    DATABASE,
    EASTERN,
    describe_database_error,
    parse_received,
    query,
    season_of,
)

CONFIG = Path(__file__).parent / "config.toml"
SPECULATIVE_MULTIPLIER = 0.5


class AbsenceError(Exception):
    """The absence could not be estimated. The message is safe to show the user."""


def fantasy_end_week():
    try:
        with open(CONFIG, "rb") as file:
            week = tomllib.load(file)["fantasy_season_end_week"]
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        raise AbsenceError(f"{CONFIG.name} must contain a line like: fantasy_season_end_week = 17")
    if type(week) is not int or not 1 <= week <= 18:
        raise AbsenceError(f"fantasy_season_end_week must be a week from 1 to 18, not {week!r}")
    return week


def matching_rules(facts):
    """Return the name of every rule in absence_rules.csv that fits the facts."""
    matches = {"other"}
    if facts.season_ending:
        matches.add("season_ending")
    if facts.absence_games_min is not None or facts.absence_games_max is not None:
        matches.add("stated_timeline")
    if facts.event_type in {"injured_reserve", "suspension", "return"}:
        matches.add(facts.event_type)
    if facts.game_status:
        matches.add(facts.game_status)
    if facts.practice_status in {"did_not_practice", "limited"}:
        matches.add(facts.practice_status)
    return matches


def chance_of_missing(chances, game_number, facts):
    """Look up one game's chance. chances maps each "game" value in the rule to p_out."""
    # "At least 4 weeks" has no maximum, and "up to 3 weeks" has no minimum.
    shortest = facts.absence_games_min or 0
    longest = shortest if facts.absence_games_max is None else facts.absence_games_max

    if str(game_number) in chances:
        chance = chances[str(game_number)]
    elif "min" in chances and game_number <= shortest:
        chance = chances["min"]
    elif "max" in chances and game_number <= longest:
        chance = chances["max"]
    else:
        chance = chances["later"]

    if facts.certainty == "speculative":
        chance *= SPECULATIVE_MULTIPLIER
    return chance


def estimate_absence(alert, facts, team):
    """Return one row per remaining game, or raise AbsenceError saying what is wrong."""
    received = parse_received(alert["received"])
    end_week = fantasy_end_week()

    try:
        with duckdb.connect(str(DATABASE), read_only=True) as connection:
            rules = query(connection, "select rule, priority, game, p_out from absence_rules", [])
            # Bye weeks have no row in stg_games, so they are never counted as games.
            games = query(
                connection,
                """
                select
                    season,
                    week,
                    case when home_team = $team then away_team else home_team end as opponent
                from stg_games
                where season = $season
                    and game_type = 'REG'
                    and week <= $end_week
                    and $team in (home_team, away_team)
                    and kickoff_time_et > $received
                order by kickoff_time_et
                """,
                {
                    "team": team,
                    "season": season_of(received),
                    "end_week": end_week,
                    # stg_games stores kickoffs in Eastern time without a time zone.
                    "received": received.astimezone(EASTERN).replace(tzinfo=None),
                },
            )
    except duckdb.Error as error:
        raise AbsenceError(describe_database_error(error))

    priorities = {row["rule"]: row["priority"] for row in rules}
    missing = sorted(matching_rules(facts) - priorities.keys())
    if missing:
        raise AbsenceError(f"absence_rules.csv has no line for: {', '.join(missing)}")
    rule = min(matching_rules(facts), key=lambda name: (priorities[name], name))
    chances = {row["game"]: row["p_out"] for row in rules if row["rule"] == rule}
    if "later" not in chances:
        raise AbsenceError(f'absence_rules.csv has no "later" line for {rule}')

    return [
        {
            **game,
            "game_number": number,
            "rule": rule,
            "p_out": chance_of_missing(chances, number, facts),
        }
        for number, game in enumerate(games, start=1)
    ]


def print_absence(rows):
    print("\nExpected Absence")
    print("----------------")
    if not rows:
        print("No games remain in the fantasy season.")
        return
    print(f"{'Season':<7} {'Week':>4} {'Opponent':<8} {'Game':>4} {'Rule':<16} {'p_out':>6}")
    for row in rows:
        print(
            f"{row['season']:<7} {row['week']:>4} {row['opponent']:<8} {row['game_number']:>4}"
            f" {row['rule']:<16} {row['p_out']:>6.3g}"
        )
