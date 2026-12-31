"""Save a snapshot of FantasyPros projections, then match its players to our player IDs.

Each run saves one snapshot file in data/fantasypros_snapshots/ and adds it to the database.
If the database is busy, the next run adds the file instead, so no snapshot is lost.
"""

import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import duckdb
from dotenv import dotenv_values

from absence import AbsenceError, fantasy_end_week
from candidates import DATABASE, EASTERN, GAME_LENGTH, POSITIONS, normalize_name, season_of
from load_data import DATA, PROJECT
from models.scoring_settings import load_leagues

API_URL = "https://api.fantasypros.com/public/v2/json/nfl/{season}/projections"
SNAPSHOTS = DATA / "fantasypros_snapshots"
CALL_LOG = DATA / "fantasypros_calls.csv"
RUN_LOG = DATA / "fantasypros_fetch.log"

# FantasyPros allows 100 calls a day and 1 a second.
DAILY_LIMIT = 90
SECONDS_BETWEEN_CALLS = 1.5
RETRY_WAITS = [5, 20]

PLAYER_IDS = DATA / "db_playerids.csv"
PLAYER_IDS_URL = "https://raw.githubusercontent.com/dynastyprocess/data/master/files/db_playerids.csv"
PLAYER_IDS_MAX_AGE = timedelta(days=7)

STATS = [
    "points", "points_ppr", "points_half",
    "pass_att", "pass_cmp", "pass_yds", "pass_tds", "pass_ints", "pass_yds_300", "pass_yds_400",
    "rush_att", "rush_yds", "rush_tds", "rush_yds_100", "rush_yds_200",
    "rec_rec", "rec_yds", "rec_tds", "rec_yds_100", "rec_yds_200",
    "scrimage_yards_100", "scrimage_yards_200", "fumbles", "ret_tds", "2pt_tds",
]  # fmt: skip


class FetchError(Exception):
    """The snapshot could not be fetched. The message is safe to print and log."""


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse redirects, so the API key is never sent to another address."""

    def redirect_request(self, *args):
        return None


def say(message):
    """Print a line and add it to the run log, because scheduled runs have no window."""
    print(message)
    with open(RUN_LOG, "a", encoding="utf-8") as file:
        file.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}\n")


def read_api_key():
    key = (dotenv_values(PROJECT / ".env").get("FANTASYPROS_API_KEY") or "").strip()
    if not key:
        raise FetchError("FANTASYPROS_API_KEY is missing from .env")
    return key


def calls_today():
    """Count today's calls, including retries. Days are in UTC."""
    if not CALL_LOG.exists():
        return 0
    today = datetime.now(timezone.utc).date().isoformat()
    with open(CALL_LOG, encoding="utf-8", newline="") as file:
        return sum(row["called_at_utc"].startswith(today) for row in csv.DictReader(file))


def log_call(week, position, result):
    is_new = not CALL_LOG.exists()
    with open(CALL_LOG, "a", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        if is_new:
            writer.writerow(["called_at_utc", "week", "position", "result"])
        now = datetime.now(timezone.utc)
        writer.writerow([now.isoformat(timespec="seconds"), week, position, result])


def send_request(url, key):
    """Return (HTTP status, body), or raise OSError if there was no response."""
    request = urllib.request.Request(
        url, headers={"x-api-key": key, "User-Agent": "projection-snapshots/1.0"}
    )
    try:
        with urllib.request.build_opener(NoRedirects).open(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""


def fetch(season, week, position, key):
    """Return one projections response, or None if FantasyPros has none for that week."""
    settings = {"position": position, "experts": "show"}
    settings.update({"ros": "true"} if week == "ros" else {"week": week})
    url = f"{API_URL.format(season=season)}?{urllib.parse.urlencode(settings)}"

    for wait in [*RETRY_WAITS, None]:
        if calls_today() >= DAILY_LIMIT:
            raise FetchError(f"Stopped at our limit of {DAILY_LIMIT} calls a day")
        time.sleep(SECONDS_BETWEEN_CALLS)
        try:
            status, body = send_request(url, key)
        except OSError as error:
            status, body = type(error).__name__, b""
        log_call(week, position, status)

        if status == 200:
            try:
                response = json.loads(body)
                if not isinstance(response["players"], list):
                    raise TypeError
            except (ValueError, KeyError, TypeError):
                status = "unreadable response"
            else:
                return response if response["players"] else None
        if status == 404:
            return None
        if status in (401, 403):
            raise FetchError(f"FantasyPros refused the API key (HTTP {status})")
        if wait is not None:
            time.sleep(wait)
    raise FetchError(f"Week {week} {position} failed 3 times (last result: {status})")


def remaining_weeks(season, now):
    """Return the unfinished weeks through the fantasy end week, from the cached schedule."""
    last_kickoffs = {}
    try:
        with open(DATA / "games.csv", encoding="utf-8-sig", newline="") as file:
            for game in csv.DictReader(file):
                if game["season"] == str(season) and game["game_type"] == "REG":
                    # A game without a time yet counts as late in the evening.
                    kickoff = datetime.fromisoformat(
                        f"{game['gameday']}T{game['gametime'] or '20:15'}"
                    ).replace(tzinfo=EASTERN)
                    week = int(game["week"])
                    last_kickoffs[week] = max(last_kickoffs.get(week, kickoff), kickoff)
    except OSError:
        raise FetchError("Could not read data/games.csv. Run load_data.py first")
    if not last_kickoffs:
        raise FetchError(f"data/games.csv has no {season} schedule. Run load_data.py --refresh-2026")
    end_week = fantasy_end_week()
    return [
        week
        for week, kickoff in sorted(last_kickoffs.items())
        if week <= end_week and kickoff + GAME_LENGTH > now
    ]


def fetch_snapshot(season, weeks, key):
    """Fetch every position for the weeks and rest of season, and return one snapshot."""
    needed = [weeks[0], "ros"]
    calls_for_all = len(POSITIONS) * (len(weeks) + 1)
    future_weeks = weeks[1:]
    if future_weeks and calls_today() + calls_for_all > DAILY_LIMIT:
        say("Fetching only this week and rest of season, to stay under the daily limit")
        future_weeks = []

    responses = []
    for week in [*needed, *future_weeks]:
        week_responses = []
        for position in POSITIONS:
            try:
                response = fetch(season, week, position, key)
            except FetchError as error:
                # Rest-of-season totals can fill in a future week, but nothing replaces these.
                if week in needed:
                    raise
                say(f"Skipped week {week}: {error}")
                break
            if response is None:
                if week in needed:
                    raise FetchError(f"FantasyPros has no week {week} {position} projections")
                say(f"Skipped week {week}: FantasyPros has no {position} projections")
                break
            week_responses.append({"week": str(week), "position": position, "response": response})
        # Keep only complete weeks, so a missing position never looks like missing players.
        if len(week_responses) == len(POSITIONS):
            responses.extend(week_responses)

    # Use the time the last response arrived, so nothing in the snapshot is newer than its time.
    fetched_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    return {"fetched_at": fetched_at.isoformat(), "season": season, "responses": responses}


def save_file(snapshot):
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    path = SNAPSHOTS / f"{snapshot['fetched_at'].replace(':', '')}Z.json"
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(snapshot), encoding="utf-8")
    partial.replace(path)


def snapshot_rows(snapshot):
    for item in snapshot["responses"]:
        updated = item["response"].get("last_updated_ts")
        if updated is not None:
            updated = datetime.fromtimestamp(int(updated), timezone.utc).replace(tzinfo=None)
        for player in item["response"]["players"]:
            yield [
                snapshot["fetched_at"],
                updated,
                snapshot["season"],
                item["week"],
                item["position"],
                str(player["fpid"]),
                str(player["mflid"]) if player.get("mflid") else None,
                player["name"],
                player["team_id"],
                *(player["stats"].get(stat) for stat in STATS),
                json.dumps(player),
            ]


def load_snapshots(connection):
    """Add every saved snapshot that isn't in the database yet. Return the rows added."""
    stat_columns = ", ".join(f'"{stat}" double' for stat in STATS)
    connection.execute("create schema if not exists raw")
    connection.execute(
        f"""
        create table if not exists raw.fp_projection_snapshots (
            fetched_at timestamp, last_updated_at timestamp, season integer, week varchar,
            position varchar, fpid varchar, mflid varchar, player_name varchar, team varchar,
            {stat_columns}, raw_json varchar
        )
        """
    )
    loaded = {
        row[0].isoformat()
        for row in connection.execute(
            "select distinct fetched_at from raw.fp_projection_snapshots"
        ).fetchall()
    }
    added = 0
    for path in sorted(SNAPSHOTS.glob("*.json")):
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if snapshot["fetched_at"] in loaded:
            continue
        rows = list(snapshot_rows(snapshot))
        placeholders = ", ".join("?" for _ in rows[0])
        # One transaction, so a snapshot is either all there or not there at all.
        connection.begin()
        connection.executemany(
            f"insert into raw.fp_projection_snapshots values ({placeholders})", rows
        )
        connection.commit()
        added += len(rows)
    return added


def refresh_player_ids():
    """Download the DynastyProcess ID list if ours is missing or over a week old."""
    if PLAYER_IDS.exists():
        age = datetime.now().timestamp() - PLAYER_IDS.stat().st_mtime
        if age < PLAYER_IDS_MAX_AGE.total_seconds():
            return
    partial = PLAYER_IDS.with_name(PLAYER_IDS.name + ".part")
    try:
        with urllib.request.urlopen(PLAYER_IDS_URL, timeout=60) as response:
            partial.write_bytes(response.read())
        partial.replace(PLAYER_IDS)
    except OSError as error:
        kept = "using the older copy" if PLAYER_IDS.exists() else "matching by name only"
        say(f"Could not download the player ID list, so {kept} ({type(error).__name__})")
    finally:
        partial.unlink(missing_ok=True)


def read_player_ids(column, known_players):
    """Return {FantasyPros or MFL ID: our player ID}, leaving out IDs listed for two players."""
    matches = {}
    if PLAYER_IDS.exists():
        with open(PLAYER_IDS, encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                if row[column] not in ("", "NA") and row["gsis_id"] in known_players:
                    matches.setdefault(row[column], set()).add(row["gsis_id"])
    return {key: next(iter(ids)) for key, ids in matches.items() if len(ids) == 1}


def map_players(connection):
    """Match every FantasyPros player seen so far to our player IDs, without guessing."""
    known_players = {
        row[0]
        for row in connection.execute(
            "select distinct gsis_id from raw.weekly_rosters where gsis_id is not null"
        ).fetchall()
    }
    by_name = {}
    for player_id, name, team, position in connection.execute(
        """
        select gsis_id, arg_max(full_name, week::integer), arg_max(team, week::integer),
            arg_max(position, week::integer)
        from raw.weekly_rosters
        where gsis_id is not null
            and season::integer = (select max(season) from raw.fp_projection_snapshots)
        group by gsis_id
        """
    ).fetchall():
        by_name.setdefault((normalize_name(name), team, position), set()).add(player_id)
    by_fpid = read_player_ids("fantasypros_id", known_players)
    by_mflid = read_player_ids("mfl_id", known_players)

    players = connection.execute(
        """
        select fpid, arg_max(mflid, fetched_at), arg_max(player_name, fetched_at),
            arg_max(team, fetched_at), arg_max(position, fetched_at)
        from raw.fp_projection_snapshots
        group by fpid
        """
    ).fetchall()
    team_codes = {"JAC": "JAX", "LAR": "LA"}
    rows, used = [], {}
    for fpid, mflid, name, team, position in players:
        named = by_name.get((normalize_name(name), team_codes.get(team, team), position), set())
        if fpid in by_fpid:
            player_id, matched_by = by_fpid[fpid], "fpid"
        elif mflid in by_mflid:
            player_id, matched_by = by_mflid[mflid], "mflid"
        elif len(named) == 1:
            player_id, matched_by = next(iter(named)), "name, team and position"
        else:
            player_id, matched_by = None, None
        if player_id:
            used.setdefault(player_id, []).append(fpid)
        rows.append([fpid, mflid, name, team, position, player_id, matched_by])
    # Two FantasyPros players can't be the same person, so match neither.
    for row in rows:
        if row[5] and len(used[row[5]]) > 1:
            row[5], row[6] = None, None

    connection.begin()
    connection.execute(
        """
        create or replace table raw.fp_player_map (
            fpid varchar, mflid varchar, player_name varchar, team varchar, position varchar,
            player_id varchar, matched_by varchar
        )
        """
    )
    connection.executemany("insert into raw.fp_player_map values (?, ?, ?, ?, ?, ?, ?)", rows)
    connection.commit()


def report_matches(connection):
    """Report the newest snapshot's matches, and unmatched players projected above 1 point."""
    say("Players in the newest snapshot:")
    for position, matched, unmatched in connection.execute(
        """
        select position, count(distinct fpid) filter (where player_id is not null),
            count(distinct fpid) filter (where player_id is null)
        from raw.fp_projection_snapshots as snapshots
        left join raw.fp_player_map as players using (fpid, position)
        where fetched_at = (select max(fetched_at) from raw.fp_projection_snapshots)
        group by position
        order by list_position(['QB', 'RB', 'WR', 'TE'], position)
        """
    ).fetchall():
        say(f"  {position}: {matched} matched, {unmatched} unmatched")

    _, _, _, scoring = load_leagues(PROJECT)[0]
    for name, team, position, week, points in connection.execute(
        """
        select player_name, team, position, week,
            coalesce(pass_yds, 0) / $passing_yards_per_point
            + coalesce(pass_tds, 0) * $passing_td + coalesce(pass_ints, 0) * $interception
            + coalesce(rush_yds, 0) / $rushing_yards_per_point
            + coalesce(rush_tds, 0) * $rushing_td
            + coalesce(rec_rec, 0) * $reception
            + coalesce(rec_yds, 0) / $receiving_yards_per_point
            + coalesce(rec_tds, 0) * $receiving_td
            + coalesce(fumbles, 0) * $fumble_lost
            + coalesce("2pt_tds", 0) * $two_point_conversion
            + coalesce(ret_tds, 0) * $return_td as league_points
        from raw.fp_projection_snapshots
        where fetched_at = (select max(fetched_at) from raw.fp_projection_snapshots)
            and fpid in (select fpid from raw.fp_player_map where player_id is null)
            and league_points > 1
        order by league_points desc
        """,
        {name: value for name, value in scoring.items() if name != "fumble_recovery_td"},
    ).fetchall():
        when = "rest of season" if week == "ros" else f"week {week}"
        say(f"  REVIEW unmatched: {name} ({position}, {team}), {points:.1f} points, {when}")


def main():
    DATA.mkdir(exist_ok=True)
    say("Started")
    fetch_problem = None
    try:
        now = datetime.now(timezone.utc)
        season = season_of(now)
        weeks = remaining_weeks(season, now)
        if weeks:
            before = calls_today()
            try:
                save_file(fetch_snapshot(season, weeks, read_api_key()))
            finally:
                say(f"Calls: {calls_today() - before} this run, {calls_today()} today")
        else:
            say("No fantasy weeks remain, so nothing was fetched")
    except (FetchError, AbsenceError) as error:
        fetch_problem = error

    # Still load files from earlier runs, even if this fetch failed.
    if any(SNAPSHOTS.glob("*.json")):
        refresh_player_ids()
        try:
            with duckdb.connect(str(DATABASE)) as connection:
                say(f"Rows added to fp_projection_snapshots: {load_snapshots(connection):,}")
                map_players(connection)
                report_matches(connection)
        except duckdb.Error as error:
            say(f"FAILED to update the database: {str(error).splitlines()[0]}")
            say("The snapshot file is safe. Close the DuckDB UI; the next run will add it.")
            sys.exit(1)

    if fetch_problem:
        say(f"FAILED to fetch: {fetch_problem}")
        sys.exit(1)
    say("Finished")


if __name__ == "__main__":
    main()
