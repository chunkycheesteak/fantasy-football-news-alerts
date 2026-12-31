"""Project every player's points for each remaining week.

Live alerts use the FantasyPros snapshot saved before the alert. Backtests use own_baseline.
"""

from datetime import timedelta, timezone

import duckdb

from absence import fantasy_end_week
from candidates import (
    DATABASE,
    EASTERN,
    POSITIONS,
    describe_database_error,
    finished_weeks,
    latest_rosters,
    parse_received,
    query,
    season_of,
)

DEFAULT_LEAGUE = "default"
DEFAULT_SOURCE = "fantasypros"
MAX_SNAPSHOT_AGE = timedelta(hours=48)
# A bigger drop than this between snapshots suggests FantasyPros reacted to news.
NEWS_DROP = 0.5


class BaselineError(Exception):
    """The baseline could not be worked out. The message is safe to show the user."""


def check_league(connection, league):
    rows = query(
        connection, "select league from scoring_settings where not is_reference order by league", []
    )
    leagues = [row["league"] for row in rows]
    if league not in leagues:
        raise BaselineError(
            f"No league called {league!r}. Available: {', '.join(leagues)}. To add one, enable "
            "its file in leagues/ and run dbt build."
        )


def remaining_schedule(connection, season, received, finished, end_week):
    """Return {team: {week: opponent}} from each team's next week, with None for a bye."""
    games = query(
        connection,
        """
        select week, home_team, away_team, kickoff_time_et > $received as upcoming
        from stg_games
        where season = $season and game_type = 'REG'
        """,
        # stg_games stores kickoffs in Eastern time without a time zone.
        {"season": season, "received": received.astimezone(EASTERN).replace(tzinfo=None)},
    )
    opponents, last_started = {}, {}
    for game in games:
        for team, opponent in (
            (game["home_team"], game["away_team"]),
            (game["away_team"], game["home_team"]),
        ):
            opponents.setdefault(team, {})[game["week"]] = opponent
            if not game["upcoming"]:
                last_started[team] = max(last_started.get(team, 0), game["week"])

    last_finished = max(finished, default=0)
    return {
        team: {
            week: by_week.get(week)
            for week in range(max(last_started.get(team, 0), last_finished) + 1, end_week + 1)
        }
        for team, by_week in opponents.items()
    }


def latest_teams(connection, season, finished):
    """Return {player_id: team} from each player's latest roster."""
    rosters = latest_rosters(connection, season, finished)
    return {row["player_id"]: row["team"] for row in sorted(rosters, key=lambda row: row["week"])}


def own_baseline(connection, received, league, news_player):
    """Project from this season's finished weeks, using player_baseline_by_week."""
    season = season_of(received)
    finished = finished_weeks(connection, season, received)
    # A week's baseline uses every earlier week, so stop at the first unfinished one.
    baseline_week = 1
    while baseline_week in finished:
        baseline_week += 1
    if baseline_week == 1:
        raise BaselineError(f"No {season} week had finished when the alert arrived")

    schedule = remaining_schedule(connection, season, received, finished, fantasy_end_week())
    baselines = query(
        connection,
        """
        select * exclude (league, is_reference, season, week)
        from player_baseline_by_week
        where league = $league and season = $season and week = $week
        """,
        {"league": league, "season": season, "week": baseline_week},
    )
    # A player may have changed teams since his last game, so use his latest roster.
    teams = latest_teams(connection, season, finished)

    projections = []
    for player in baselines:
        team = teams.get(player["player_id"], player["team"])
        for week, opponent in schedule[team].items():
            projections.append(
                {
                    **player,
                    "team": team,
                    "season": season,
                    "week": week,
                    "opponent": opponent,
                    "projected_points": player["expected_points"] if opponent else 0.0,
                }
            )
    return {
        "source": "own_baseline",
        "based_on": f"weeks 1-{baseline_week - 1} of {season}",
        "snapshot_time": None,
        "note": None,
        # It only uses games from finished weeks, so it can't include this news.
        "may_include_news": False,
        "rows": projections,
    }


def snapshots_before(connection, season, received):
    """Return the last two snapshots fetched before the alert, newest first."""
    return query(
        connection,
        """
        select fetched_at, max(last_updated_at) as last_updated_at
        from raw.fp_projection_snapshots
        where season = $season and fetched_at < $received
        group by fetched_at
        order by fetched_at desc
        limit 2
        """,
        {"season": season, "received": received},
    )


def snapshot_baselines(connection, league, season, fetched_at):
    return query(
        connection,
        """
        select * exclude (league, is_reference, source)
        from fp_baseline
        where league = $league and season = $season and snapshot_fetched_at = $fetched_at
        order by player_id, week
        """,
        {"league": league, "season": season, "fetched_at": fetched_at},
    )


def points_dropped(newest, previous, player_id, week):
    """Say whether a player's points for a week fell by more than NEWS_DROP, or disappeared.

    Return None if the earlier snapshot had no points for him to compare with.
    """
    before, after = (
        next(
            (r["expected_points"] for r in rows if (r["player_id"], r["week"]) == (player_id, week)),
            0,
        )
        for rows in (previous, newest)
    )
    return after < before * (1 - NEWS_DROP) if before else None


def fantasypros(connection, received, league, news_player):
    """Use the newest FantasyPros snapshot from before the alert, or else own_baseline."""
    season = season_of(received)
    # Snapshot times are stored in UTC without a time zone.
    received_utc = received.astimezone(timezone.utc).replace(tzinfo=None)
    snapshots = snapshots_before(connection, season, received_utc)
    problem = None
    if not snapshots:
        problem = "no FantasyPros snapshot was saved before this alert"
    elif received_utc - snapshots[0]["fetched_at"] > MAX_SNAPSHOT_AGE:
        problem = "the newest FantasyPros snapshot was over 48 hours old"
    if problem:
        result = own_baseline(connection, received, league, news_player)
        return {**result, "note": f"Using own_baseline because {problem}."}

    fetched_at = snapshots[0]["fetched_at"]
    last_updated = snapshots[0]["last_updated_at"]
    baselines = snapshot_baselines(connection, league, season, fetched_at)
    finished = finished_weeks(connection, season, received)
    schedule = remaining_schedule(connection, season, received, finished, fantasy_end_week())
    teams = latest_teams(connection, season, finished)

    projections = []
    for row in baselines:
        # FantasyPros lists some rostered players as free agents.
        team = row["team"] or teams.get(row["player_id"])
        weeks = schedule.get(team, {})
        if row["week"] in weeks:
            opponent = weeks[row["week"]]
            projections.append(
                {
                    **row,
                    "team": team,
                    "opponent": opponent,
                    "projected_points": row["expected_points"] if opponent else 0.0,
                }
            )

    # None means there was nothing to compare, so we can't tell.
    may_include_news = None
    if news_player:
        games = schedule.get(news_player["team"], {})
        next_game = min((week for week, opponent in games.items() if opponent), default=None)
        if next_game and len(snapshots) == 2:
            previous = snapshot_baselines(connection, league, season, snapshots[1]["fetched_at"])
            may_include_news = points_dropped(
                baselines, previous, news_player["player_id"], next_game
            )
    if last_updated and last_updated > received_utc:
        may_include_news = True

    fetched_et = fetched_at.replace(tzinfo=timezone.utc).astimezone(EASTERN)
    return {
        "source": "fantasypros",
        "based_on": f"the snapshot fetched {fetched_et:%Y-%m-%d %H:%M} Eastern",
        "snapshot_time": fetched_et.isoformat(),
        "note": None,
        "may_include_news": may_include_news,
        "rows": projections,
    }


# Each source takes (connection, received, league, news_player) and returns a dict with
# source, based_on, snapshot_time, note, may_include_news and rows. There is one row per player and week,
# with at least player_id, week, opponent and projected_points. Backtests must ask for
# own_baseline, because it only uses games from before the received time.
SOURCES = {"own_baseline": own_baseline, "fantasypros": fantasypros}


def get_projections(alert, league=DEFAULT_LEAGUE, source=DEFAULT_SOURCE, news_player=None):
    """Return every player's projection for each remaining week from the chosen source.

    news_player is the alert's player from find_candidates, used to set may_include_news.
    """
    if source not in SOURCES:
        raise BaselineError(f"No projection source called {source!r}. Use: {', '.join(SOURCES)}")
    received = parse_received(alert["received"])
    try:
        with duckdb.connect(str(DATABASE), read_only=True) as connection:
            check_league(connection, league)
            return SOURCES[source](connection, received, league, news_player)
    except duckdb.Error as error:
        raise BaselineError(describe_database_error(error))


def describe_news_flag(may_include_news):
    if may_include_news is None:
        return "unknown (no earlier projection to compare)"
    return "YES, so adjusting for the news could count it twice" if may_include_news else "no"


def print_baseline(result, pool, league):
    """Print the projections for the players in pool (the "listed" rows from step 4)."""
    print("\nBaseline Projections")
    print("--------------------")
    players = {}
    for row in result["rows"]:
        players.setdefault(row["player_id"], {})[row["week"]] = row
    if not any(row["player_id"] in players for row in pool):
        print("No projections: no games remain, or nobody listed has a projection.")
        return

    pool_rows = [row for player in pool for row in players.get(player["player_id"], {}).values()]
    weeks = sorted({row["week"] for row in pool_rows})
    print(f"League:  {league}")
    print(f"Source:  {result['source']}, from {result['based_on']}")
    if result["note"]:
        print(f"Note:    {result['note']}")
    print(f"May already include the news: {describe_news_flag(result['may_include_news'])}\n")
    print(
        f"{'Player':<24} {'Pos':<3} {'Games':>5} {'Att':>5} {'Car':>5} {'Tgt':>5}"
        + "".join(f" {f'Wk {week}':>6}" for week in weeks)
    )
    best = {}
    for row in pool_rows:
        best[row["player_id"]] = max(best.get(row["player_id"], 0), row["projected_points"])
    for row in sorted(
        pool, key=lambda row: (POSITIONS.index(row["position"]), -best.get(row["player_id"], -1))
    ):
        line = f"{row['player_name']:<24} {row['position']:<3}"
        by_week = players.get(row["player_id"])
        if by_week is None:
            print(f"{line} no projection")
            continue
        # Skip byes, where everything is 0.
        player = next((row for row in by_week.values() if row["opponent"]), by_week[min(by_week)])
        line += (
            f" {player['games_used']:>5} {player['expected_pass_attempts']:>5.1f}"
            f" {player['expected_carries']:>5.1f} {player['expected_targets']:>5.1f}"
        )
        print(line + "".join(f" {by_week[week]['projected_points']:>6.1f}" for week in weeks))
    print("\nAtt, Car and Tgt are for the next game. Wk columns are fantasy points; a bye is 0.")
    print("Games is how many past games were used (for fantasypros, only for the catch rate).")
