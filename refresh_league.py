"""Update roster.csv and available_players.csv from FantasyPros.

Only Claude can use the FantasyPros connector, so ask Claude to "refresh my league". Claude:
1. calls resync_league for the league, so FantasyPros has its latest rosters
2. saves these replies in data/league/ (unused parts can be left out):
   - get_current_starters as starters.json, keeping league_key, starters, bench and
     raw_payload.name
   - get_roster with all_teams=true as rosters.json
   - get_league_settings as settings.json, keeping roster_positions and n_teams
3. runs this script

If anything doesn't match, nothing changes. The previous files are kept in
data/league/backups/.
"""

import csv
import json
import shutil
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta

import duckdb

from candidates import (
    DATABASE,
    POSITIONS,
    describe_database_error,
    latest_rosters,
    normalize_name,
    season_of,
)
from recommend import (
    AVAILABLE,
    AVAILABLE_COLUMNS,
    FOLDER,
    ROSTER,
    ROSTER_COLUMNS,
    SETTINGS,
    RecommendError,
    index_rosters,
    load_settings,
    read_lines,
    read_roster,
)

DOWNLOADS = FOLDER / "data" / "league"
BACKUPS = DOWNLOADS / "backups"
LAST_REFRESH = DOWNLOADS / "last_refresh.txt"
MAX_AGE = timedelta(days=1)
# How FantasyPros names the slots in league_settings.yaml.
SLOTS = {"DST": "DEF", "WR+RB+TE": "FLEX", "QB+WR+RB+TE": "SUPERFLEX", "BN": "bench_size"}
OFF_ROSTER = {"CUT", "RET"}


class RefreshError(Exception):
    """The files were left alone. The message is safe to show the user."""


def describe_age(now=None):
    """Say when your roster was last refreshed, with a warning if that was too long ago."""
    try:
        refreshed = datetime.fromisoformat(LAST_REFRESH.read_text(encoding="utf-8").strip())
        age = (now or datetime.now(UTC)) - refreshed
    except (OSError, ValueError, TypeError):
        return 'Warning: your roster has never been refreshed. Ask Claude to "refresh my league".'
    when = refreshed.astimezone().strftime("%b %d, %Y at %I:%M %p")
    if age > MAX_AGE:
        return (
            f"Warning: your roster was last refreshed {when}, so recent adds and drops may be "
            'missing. Ask Claude to "refresh my league".'
        )
    return f"Your roster was last refreshed {when}."


def load_downloads():
    """Return the three replies, and when the oldest was saved."""
    replies, saved = [], []
    for name in ("starters", "rosters", "settings"):
        path = DOWNLOADS / f"{name}.json"
        try:
            replies.append(json.loads(path.read_text(encoding="utf-8")))
            saved.append(datetime.fromtimestamp(path.stat().st_mtime, UTC))
        except (OSError, ValueError) as error:
            raise RefreshError(f"Could not read {path.name}: {error}")
    return *replies, min(saved)


def load_nfl(now):
    """Return the latest NFL rosters by player ID, and the FantasyPros ID mapping."""
    try:
        with duckdb.connect(str(DATABASE), read_only=True) as connection:
            rows = latest_rosters(connection, season_of(now), list(range(1, 23)))
            mapping = dict(
                connection.execute("select fpid, player_id from raw.fp_player_map").fetchall()
            )
            projections = dict(
                connection.execute(
                    """
                    select player_id, sum(expected_points) from fp_baseline
                    where league = 'default' and snapshot_fetched_at =
                        (select max(snapshot_fetched_at) from fp_baseline)
                    group by player_id
                    """
                ).fetchall()
            )
    except duckdb.Error as error:
        raise RefreshError(describe_database_error(error))
    return rows, mapping, projections


def build_roster(starters, nfl_index, by_id, mapping):
    """Return your QBs, RBs, WRs and TEs as roster.csv lines, by player ID."""
    lines, problems = {}, []
    players = [(row, "starter") for row in starters["starters"]]
    players += [(row, row.get("reserve_slot") or "bench") for row in starters["bench"]]
    for row, slot in players:
        name, position = row["player_name"], row["player_pos"]
        if position not in POSITIONS:
            continue
        found = nfl_index.get((normalize_name(name), position), {})
        player = by_id.get(mapping.get(str(row["fp_id"])))
        if not player and len(found) == 1:
            player = next(iter(found.values()))
        if not player:
            problems.append(f"{name} ({position}): not found on any NFL roster")
        elif normalize_name(player["player_name"]).split()[-1] != normalize_name(name).split()[-1]:
            problems.append(f"{name} ({position}): his FantasyPros ID is {player['player_name']}'s")
        elif slot not in ("starter", "bench", "IR"):
            problems.append(f"{name} ({position}): the {slot} slot isn't supported")
        else:
            lines[player["player_id"]] = {
                **{key: player[key] for key in ("player_name", "position", "team")},
                "slot": slot,
            }
    return lines, problems


def find_owned(rosters, nfl_index):
    """Return the player IDs on every team, by whether the team is yours."""
    owned, problems, notes = {True: set(), False: set()}, [], []
    for team in rosters["teams"]:
        for position in POSITIONS:
            for name in team["roster"].get(position, []):
                found = nfl_index.get((normalize_name(name), position), {})
                if not found:
                    problems.append(f"{name} ({position}, {team['team_name']}): not found")
                if len(found) > 1 and not team["is_user_team"]:
                    notes.append(f"Two NFL players are named {name}, so both count as owned.")
                owned[team["is_user_team"]] |= found.keys()
    return owned, problems, notes


def compare_settings(downloaded, settings):
    """Return how your league's slots differ from league_settings.yaml."""
    theirs = Counter()
    for row in downloaded["roster_positions"]:
        theirs[SLOTS.get(row["type"], row["type"])] += row["count"]
    ours = {**settings["starting_slots"], "bench_size": settings["bench_size"]}
    return [
        f"{slot}: FantasyPros has {theirs[slot]}, {SETTINGS.name} has {ours.get(slot, 0)}"
        for slot in sorted(theirs.keys() | ours.keys())
        if theirs[slot] != ours.get(slot, 0) and slot != "IR"
    ]


def saved_out_weeks():
    """Return the out_weeks you've filled in, by name and position."""
    weeks = {}
    for path, columns in ((AVAILABLE, AVAILABLE_COLUMNS), (ROSTER, ROSTER_COLUMNS)):
        if path.exists():
            for line in read_lines(path, columns):
                if line["out_weeks"]:
                    weeks[normalize_name(line["player_name"]), line["position"]] = line["out_weeks"]
    return weeks


def write_lines(path, columns, lines):
    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(lines)


def names_in(path, columns):
    if not path.exists():
        return set()
    return {(line["player_name"], line["position"]) for line in read_lines(path, columns)}


def refresh():
    """Replace both files, and return what changed."""
    starters, rosters, downloaded, saved = load_downloads()
    settings = load_settings()
    league = starters["raw_payload"]["name"]
    if starters["league_key"] != rosters["league_key"]:
        raise RefreshError("The downloaded files are for different leagues")
    if league != settings["league_name"]:
        raise RefreshError(f"This is {league}, but {SETTINGS.name} is for {settings['league_name']}")
    if len(rosters["teams"]) != downloaded["n_teams"]:
        raise RefreshError(
            f"rosters.json has {len(rosters['teams'])} of {downloaded['n_teams']} teams"
        )

    rows, mapping, projections = load_nfl(saved)
    by_id = {row["player_id"]: row for row in sorted(rows, key=lambda row: row["week"])}
    nfl_index = index_rosters(rows)
    mine, problems = build_roster(starters, nfl_index, by_id, mapping)
    owned, unmatched, notes = find_owned(rosters, nfl_index)
    if problems + unmatched:
        raise RefreshError("These players don't match:\n  " + "\n  ".join(problems + unmatched))
    if not mine or not mine.keys() <= owned[True] or len(mine) != sum(
        len(team["roster"].get(position, []))
        for team in rosters["teams"]
        if team["is_user_team"]
        for position in POSITIONS
    ):
        raise RefreshError("Your players in starters.json and rosters.json are different")

    available = [
        row
        for player_id, row in by_id.items()
        if row["position"] in POSITIONS
        and row["roster_status"] not in OFF_ROSTER
        and player_id not in mine.keys() | owned[True] | owned[False]
    ]
    available.sort(
        key=lambda row: (
            POSITIONS.index(row["position"]),
            -(projections.get(row["player_id"]) or 0),
            row["player_name"],
        )
    )
    out_weeks = saved_out_weeks()

    def finish(row, **extra):
        key = normalize_name(row["player_name"]), row["position"]
        kept = {name: row[name] for name in ("player_name", "position", "team")}
        return {**kept, **extra, "out_weeks": out_weeks.get(key, "")}

    new_roster, new_available = ROSTER.with_suffix(".new"), AVAILABLE.with_suffix(".new")
    before = names_in(ROSTER, ROSTER_COLUMNS), names_in(AVAILABLE, AVAILABLE_COLUMNS)
    try:
        write_lines(new_roster, ROSTER_COLUMNS, [finish(row, slot=row["slot"]) for row in mine.values()])
        write_lines(
            new_available, AVAILABLE_COLUMNS, [finish(row, status="available") for row in available]
        )
        # Check the new roster exactly as main.py will, before replacing anything.
        read_roster(new_roster, settings, nfl_index)
        BACKUPS.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        for path in (ROSTER, AVAILABLE):
            if path.exists():
                shutil.copy2(path, BACKUPS / f"{path.stem}_{stamp}.csv")
        new_roster.replace(ROSTER)
        new_available.replace(AVAILABLE)
        LAST_REFRESH.write_text(saved.isoformat(timespec="seconds"), encoding="utf-8")
    finally:
        new_roster.unlink(missing_ok=True)
        new_available.unlink(missing_ok=True)
    return {
        "league": league,
        "roster": (before[0], names_in(ROSTER, ROSTER_COLUMNS)),
        "available": (before[1], names_in(AVAILABLE, AVAILABLE_COLUMNS)),
        "settings": compare_settings(downloaded, settings),
        "notes": notes,
    }


def print_changes(title, before, after):
    print(f"\n{title}: {len(after)} players")
    for label, names in (("Added", after - before), ("Removed", before - after)):
        if names:
            print(f"  {label}: {', '.join(f'{name} ({position})' for name, position in sorted(names))}")
    if before == after:
        print("  No changes")


def main():
    try:
        result = refresh()
    except (RefreshError, RecommendError) as error:
        sys.exit(f"Nothing was changed. {error}")
    except (KeyError, TypeError, AttributeError) as error:
        sys.exit(f"Nothing was changed. The downloaded files aren't in the expected format: {error!r}")
    except OSError as error:
        sys.exit(f"Could not finish saving, so check both files. Is one open? {error}")
    print(f"Refreshed {result['league']}. {describe_age()}")
    print_changes(ROSTER.name, *result["roster"])
    print_changes(AVAILABLE.name, *result["available"])
    if result["settings"]:
        print(f"\nCheck {SETTINGS.name}, because these are different:")
        for line in result["settings"]:
            print(f"  {line}")
    else:
        print(f"\n{SETTINGS.name} matches your league's starting slots and bench size.")
    for note in result["notes"]:
        print(f"Note: {note}")


if __name__ == "__main__":
    main()
