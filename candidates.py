"""Show how a news player's team has used its QBs, RBs, WRs and TEs.

Uses only data that was available before the alert's received time.
"""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

import duckdb

DATABASE = Path(__file__).parent / "fantasy.duckdb"
EASTERN = ZoneInfo("America/New_York")
POSITIONS = ["QB", "RB", "WR", "TE"]
STATS = ["carries", "targets", "pass_attempts"]

# The data has no end times, so a game counts as finished this long after kickoff.
GAME_LENGTH = timedelta(hours=6)

# A game counts as missed if the news player's snap share was below this fraction of his usual
# share. Teammates were already doing his work after he left.
PARTIAL_GAME = 0.5

# How an alert might name each team: its city and nickname.
TEAM_NAMES = {
    "ARI": ("Arizona", "Cardinals"), "ATL": ("Atlanta", "Falcons"),
    "BAL": ("Baltimore", "Ravens"), "BUF": ("Buffalo", "Bills"),
    "CAR": ("Carolina", "Panthers"), "CHI": ("Chicago", "Bears"),
    "CIN": ("Cincinnati", "Bengals"), "CLE": ("Cleveland", "Browns"),
    "DAL": ("Dallas", "Cowboys"), "DEN": ("Denver", "Broncos"),
    "DET": ("Detroit", "Lions"), "GB": ("Green Bay", "Packers"),
    "HOU": ("Houston", "Texans"), "IND": ("Indianapolis", "Colts"),
    "JAX": ("Jacksonville", "Jaguars"), "KC": ("Kansas City", "Chiefs"),
    "LA": ("Los Angeles", "Rams"), "LAC": ("Los Angeles", "Chargers"),
    "LV": ("Las Vegas", "Raiders"), "MIA": ("Miami", "Dolphins"),
    "MIN": ("Minnesota", "Vikings"), "NE": ("New England", "Patriots"),
    "NO": ("New Orleans", "Saints"), "NYG": ("New York", "Giants"),
    "NYJ": ("New York", "Jets"), "PHI": ("Philadelphia", "Eagles"),
    "PIT": ("Pittsburgh", "Steelers"), "SEA": ("Seattle", "Seahawks"),
    "SF": ("San Francisco", "49ers"), "TB": ("Tampa Bay", "Buccaneers"),
    "TEN": ("Tennessee", "Titans"), "WAS": ("Washington", "Commanders"),
}  # fmt: skip

LISTED_STATUSES = {"ACT": "active", "INA": "inactive", "DEV": "practice squad"}
EXCLUDED_STATUSES = {
    "RES": "on a reserve list",
    "PUP": "on a reserve list",
    "CUT": "cut",
    "RET": "retired",
    "TRD": "traded",
    "EXE": "on an exempt list",
}


class CandidateError(Exception):
    """The team usage could not be worked out. The message is safe to show the user."""


def normalize_name(name):
    """Ignore capitals, punctuation and endings like Jr. when comparing names."""
    words = re.sub(r"[^\w\s]", "", name).casefold().split()
    if len(words) > 2 and words[-1] in {"jr", "sr", "ii", "iii", "iv", "v"}:
        words.pop()
    return " ".join(words)


def query(connection, sql, parameters):
    """Run a query and return its rows as dictionaries."""
    result = connection.execute(sql, parameters)
    columns = [column[0] for column in result.description]
    return [dict(zip(columns, row)) for row in result.fetchall()]


def describe_database_error(error):
    return (
        f"Could not read {DATABASE.name}. Close anything else using it, and check that "
        f"load_data.py and dbt build have been run. ({str(error).splitlines()[0]})"
    )


def parse_received(received):
    try:
        time = datetime.fromisoformat(received)
    except (TypeError, ValueError):
        raise CandidateError(f"The received time isn't a valid date and time: {received!r}")
    if time.tzinfo is None:
        raise CandidateError(f"The received time needs a UTC offset, such as -05:00: {received!r}")
    return time


def season_of(received):
    """Return the NFL season: January and February belong to the year before."""
    local = received.astimezone(EASTERN)
    return local.year if local.month >= 3 else local.year - 1


def finished_weeks(connection, season, received):
    """Return the regular-season weeks whose games had all finished by received."""
    rows = query(
        connection,
        """
        select week
        from stg_games
        where season = $season and game_type = 'REG'
        group by week
        having count(*) = count(kickoff_time_et)
            and max(kickoff_time_et) <= $latest_kickoff
        order by week
        """,
        {
            "season": season,
            # stg_games stores kickoffs in Eastern time without a time zone.
            "latest_kickoff": received.astimezone(EASTERN).replace(tzinfo=None) - GAME_LENGTH,
        },
    )
    return [row["week"] for row in rows]


def latest_rosters(connection, season, weeks):
    """Return every team's roster from its latest eligible week (byes have no roster)."""
    return query(
        connection,
        """
        select team, week, player_id, player_name, position, roster_status
        from stg_weekly_rosters
        where season = $season and game_type = 'REG' and list_contains($weeks, week)
        qualify week = max(week) over (partition by team)
        """,
        {"season": season, "weeks": weeks},
    )


def teams_named(text):
    """Return the codes of the teams that text could mean, such as "Texans" or "Houston"."""
    text = (text or "").strip()
    if text.upper() in TEAM_NAMES:
        return {text.upper()}
    # Nicknames come first, because New York and Los Angeles each have two teams.
    for part in (1, 0):
        codes = {
            code for code, names in TEAM_NAMES.items() if names[part].casefold() in text.casefold()
        }
        if codes:
            return codes
    return set()


def find_news_player(rosters, name, team_text=None):
    """Return the roster row for name. team_text is the alert's team, for shared names."""
    # If a player is on two teams' latest rosters, the later week is his current team.
    matches = {}
    for row in sorted(rosters, key=lambda row: row["week"]):
        if normalize_name(row["player_name"]) == normalize_name(name):
            matches[row["player_id"]] = row

    if not matches:
        raise CandidateError(f"No match: {name} isn't on any team's latest eligible roster")
    # Check the team first, so an alert about a defender never picks his namesake.
    teams = teams_named(team_text)
    for fits in (lambda row: row["team"] in teams, lambda row: row["position"] in POSITIONS):
        narrowed = {player_id: row for player_id, row in matches.items() if fits(row)}
        if len(matches) > 1 and narrowed:
            matches = narrowed
    if len(matches) > 1:
        found = ", ".join(
            f"{row['player_name']} ({row['team']} {row['position']})" for row in matches.values()
        )
        raise CandidateError(f"More than one player matches {name}: {found}")

    player = next(iter(matches.values()))
    if player["position"] not in POSITIONS:
        raise CandidateError(
            f"{player['player_name']} ({player['team']}) plays {player['position']}. "
            f"Only {', '.join(POSITIONS)} are supported."
        )
    return player


def latest_depth_chart(connection, team, received):
    """Return the latest snapshot time before received, and {(player_id, position): rank}."""
    rows = query(
        connection,
        """
        select snapshot_time_utc, player_id, position, depth_rank
        from stg_depth_charts
        where team = $team and snapshot_time_utc < $received
        qualify snapshot_time_utc = max(snapshot_time_utc) over ()
        """,
        {"team": team, "received": received.astimezone(UTC).replace(tzinfo=None)},
    )
    snapshot = rows[0]["snapshot_time_utc"] if rows else None
    return snapshot, {(row["player_id"], row["position"]): row["depth_rank"] for row in rows}


def partial_games(snap_shares):
    """Return {week: snap share} for games far below his usual share, and that usual share."""
    if not snap_shares:
        return {}, None
    usual = median(snap_shares.values())
    return {
        week: share for week, share in snap_shares.items() if share < usual * PARTIAL_GAME
    }, usual


def summarize(usage, weeks):
    """Total each player's usage in the given weeks, and his share of the team's total."""
    rows = [row for row in usage if row["week"] in weeks]
    team_totals = {stat: sum(row[stat] for row in rows) for stat in STATS}
    players = {}
    for row in rows:
        player = players.setdefault(row["player_id"], {"games": 0, **dict.fromkeys(STATS, 0)})
        player["games"] += 1
        for stat in STATS:
            player[stat] += row[stat]
    for player in players.values():
        for stat in STATS:
            total = team_totals[stat]
            player[f"{stat}_share"] = player[stat] / total if total else None
    return {"weeks": weeks, "team_totals": team_totals, "players": players}


def find_candidates(alert, player_name, team_text=None):
    """Return the news player's team usage, or raise CandidateError saying what is wrong.

    team_text is the team as the alert wrote it, used when players share a name.
    """
    if not player_name:
        raise CandidateError("The alert doesn't name a player")
    received = parse_received(alert["received"])
    season = season_of(received)

    try:
        with duckdb.connect(str(DATABASE), read_only=True) as connection:
            weeks = finished_weeks(connection, season, received)
            if not weeks:
                raise CandidateError(f"No {season} week had finished when the alert arrived")

            rosters = latest_rosters(connection, season, weeks)
            news_player = find_news_player(rosters, player_name, team_text)
            team = news_player["team"]
            snapshot, depth_ranks = latest_depth_chart(connection, team, received)
            usage = query(
                connection,
                """
                select week, player_id, carries, targets, pass_attempts
                from team_game_usage
                where season = $season and team = $team and list_contains($weeks, week)
                """,
                {"season": season, "team": team, "weeks": weeks},
            )
            scheduled = query(
                connection,
                """
                select week
                from stg_games
                where season = $season and game_type = 'REG' and list_contains($weeks, week)
                    -- Game IDs look like 2026_13_HOU_PIT.
                    and list_contains(string_split(game_id, '_'), $team)
                """,
                {"season": season, "team": team, "weeks": weeks},
            )
            snaps = query(
                connection,
                """
                select week, offensive_snap_share
                from stg_snap_counts
                where season = $season and team = $team and list_contains($weeks, week)
                    and player_id = $player_id and offensive_snap_share is not null
                """,
                {
                    "season": season,
                    "team": team,
                    "weeks": weeks,
                    "player_id": news_player["player_id"],
                },
            )
    except duckdb.Error as error:
        raise CandidateError(describe_database_error(error))

    team_weeks = {row["week"] for row in usage}
    played = {row["week"] for row in usage if row["player_id"] == news_player["player_id"]}
    # A game with no snap data stays a game he played.
    partial, usual_share = partial_games(
        {row["week"]: row["offensive_snap_share"] for row in snaps if row["week"] in played}
    )
    played -= partial.keys()

    listed, excluded = [], []
    for row in rosters:
        if row["team"] != team or row["position"] not in POSITIONS:
            continue
        row["depth_rank"] = depth_ranks.get((row["player_id"], row["position"]))
        is_news_player = row["player_id"] == news_player["player_id"]
        if is_news_player or row["roster_status"] in LISTED_STATUSES:
            listed.append(row)
        else:
            excluded.append(row)
    for group in (listed, excluded):
        group.sort(
            key=lambda row: (
                POSITIONS.index(row["position"]),
                row["depth_rank"] or 999,
                row["player_name"],
            )
        )

    return {
        "season": season,
        "news_player": news_player,
        "depth_chart_time": snapshot,
        "listed": listed,
        "excluded": excluded,
        "usage": usage,
        "missing_weeks": sorted({row["week"] for row in scheduled} - team_weeks),
        "partial_games": partial,
        "usual_snap_share": usual_share,
        "with_player": summarize(usage, sorted(played)),
        "without_player": summarize(usage, sorted(team_weeks - played)),
    }


def describe_status(code):
    return LISTED_STATUSES.get(code) or EXCLUDED_STATUSES.get(code) or f"status {code}"


def print_group(title, group, result):
    weeks = ", ".join(str(week) for week in group["weeks"])
    print(f"\n{title}: {f'weeks {weeks}' if weeks else 'none'}")
    if not weeks:
        return

    print(
        f"{'Player':<24} {'Pos':<3} {'Status':<14} {'Depth':<10} {'G':>2}"
        f" {'Car':>4} {'Car%':>6} {'Tgt':>4} {'Tgt%':>6} {'Att':>4} {'Att%':>6}"
    )
    nothing = {"games": 0, **{key: 0 for stat in STATS for key in (stat, f"{stat}_share")}}
    for row in result["listed"]:
        player = group["players"].get(row["player_id"], nothing)
        name = row["player_name"]
        if row["player_id"] == result["news_player"]["player_id"]:
            name += " *"
        line = (
            f"{name:<24} {row['position']:<3} {describe_status(row['roster_status']):<14}"
            f" {row['depth_rank'] or 'not listed':<10} {player['games']:>2}"
        )
        for stat in STATS:
            share = player[f"{stat}_share"]
            line += f" {player[stat]:>4} {'-' if share is None else f'{share:.1%}':>6}"
        print(line)


def print_candidates(result):
    player = result["news_player"]
    snapshot = result["depth_chart_time"]
    print("\nTeam Usage")
    print("----------")
    print(f"News player:  {player['player_name']} ({player['team']} {player['position']}), marked *")
    print(f"Roster from:  {result['season']} week {player['week']}")
    print(f"Depth chart:  {f'{snapshot} UTC' if snapshot else 'none available before the alert'}")
    if result["missing_weeks"]:
        weeks = ", ".join(str(week) for week in result["missing_weeks"])
        print(f"Warning:      no stats are loaded for finished week(s) {weeks}")

    for week, share in sorted(result["partial_games"].items()):
        print(
            f"Left early:   week {week} counts as missed, with {share:.0%} of snaps"
            f" (usually {result['usual_snap_share']:.0%})"
        )

    print_group(f"Games {player['player_name']} played", result["with_player"], result)
    print_group(f"Games without {player['player_name']}", result["without_player"], result)
    print("\nG = games played. Shares are of the team's QB, RB, WR and TE total in those games.")

    print("\nExcluded:" if result["excluded"] else "\nExcluded: nobody")
    for row in result["excluded"]:
        reason = describe_status(row["roster_status"])
        print(f"  {row['player_name']} ({row['position']}): {reason}")

    totals = result["with_player"]["players"].get(player["player_id"])
    if totals is None:
        print(f"\n{player['player_name']} hasn't played this season, so he vacates no usage.")
        return
    games = totals["games"]
    print(f"\n{player['player_name']}'s average per game played ({games} games), which he'd vacate:")
    for stat in STATS:
        print(f"  {stat.replace('_', ' ').capitalize() + ':':<15} {totals[stat] / games:.1f}")
