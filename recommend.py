"""Decide whether to add each teammate who gained work, by comparing your best lineups."""

import csv
import json
import re
import tomllib
from pathlib import Path

import duckdb
import yaml

from absence import CONFIG
from candidates import (
    DATABASE,
    EXCLUDED_STATUSES,
    POSITIONS,
    describe_database_error,
    describe_status,
    finished_weeks,
    latest_rosters,
    normalize_name,
    parse_received,
    season_of,
    teams_named,
)
from redistribute import MIN_PRINTED_CHANGE

FOLDER = Path(__file__).parent
SETTINGS = FOLDER / "league_settings.yaml"
ROSTER = FOLDER / "roster.csv"
AVAILABLE = FOLDER / "available_players.csv"
AVAILABLE_COLUMNS = ["player_name", "position", "team", "status", "out_weeks"]
# FantasyPros can't tell free agents from players on waivers, so refreshes use "available".
AVAILABLE_STATUSES = {"available": "available", "free_agent": "free agent", "waivers": "waivers"}

FLEX_SLOTS = {"FLEX": "flex_eligible", "SUPERFLEX": "superflex_eligible"}
# Kickers and defenses are never compared or dropped.
SKIPPED_POSITIONS = {"K", "DEF"}
ROSTER_COLUMNS = ["player_name", "position", "team", "slot", "out_weeks"]
SLOTS = {"starter", "bench", "ir"}
CUTOFFS = ["yes_average", "maybe_average", "maybe_single_week"]

SETTINGS_TEMPLATE = """\
# Your fantasy league's roster rules. Change these if your league's rules change.
# The name shown at the start of each notification.
league_name: {league_name}

starting_slots:
  QB: {QB}
  RB: {RB}
  WR: {WR}
  TE: {TE}
  FLEX: {FLEX}
  SUPERFLEX: {SUPERFLEX}
  # Kickers and defenses are recorded here but left out of add/drop comparisons.
  K: {K}
  DEF: {DEF}

flex_eligible: [RB, WR, TE]
superflex_eligible: [QB, RB, WR, TE]

# Bench slots don't include IR slots.
bench_size: {bench_size}
ir_slots: {ir_slots}

# A player with one of these statuses can go in an IR slot.
ir_eligible_statuses: [IR, Out]
"""


class RecommendError(Exception):
    """No recommendation could be made. The message is safe to show the user."""


def is_count(value):
    return type(value) is int and value >= 0


def ask_settings():
    """Ask for the league's roster rules once, and save them in league_settings.yaml."""
    print(f"\n{SETTINGS.name} doesn't exist yet, so enter your league's roster rules once.")
    questions = {
        **{slot: f"{slot} starting slots" for slot in [*POSITIONS, *FLEX_SLOTS, "K", "DEF"]},
        "bench_size": "Bench slots (not counting IR)",
        "ir_slots": "IR slots",
    }
    try:
        # A name in JSON quotes is also valid YAML, whatever characters it has.
        answers = {"league_name": json.dumps(input("League name: ").strip(), ensure_ascii=False)}
    except EOFError:
        raise RecommendError(f"{SETTINGS.name} is needed. Run this in a terminal to create it")
    for key, question in questions.items():
        while key not in answers:
            try:
                reply = input(f"{question}: ").strip()
            except EOFError:
                raise RecommendError(f"{SETTINGS.name} is needed. Run this in a terminal to create it")
            if reply.isdecimal():
                answers[key] = int(reply)
            else:
                print("Type a whole number, such as 0 or 2.")
    SETTINGS.write_text(SETTINGS_TEMPLATE.format(**answers), encoding="utf-8")


def load_settings(path=None):
    """Return the roster rules in league_settings.yaml, or in path if one is given."""
    if path is None:
        path = SETTINGS
        if not path.exists():
            ask_settings()
    try:
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
        slots = settings["starting_slots"]
        counts = [slots[slot] for slot in [*POSITIONS, *FLEX_SLOTS]]
        counts += [settings["bench_size"], settings["ir_slots"]]
        eligible = [position for key in FLEX_SLOTS.values() for position in settings[key]]
    except (OSError, UnicodeDecodeError, yaml.YAMLError, KeyError, TypeError) as error:
        raise RecommendError(f"{SETTINGS.name} is missing something or isn't valid ({error})")
    if not all(is_count(count) for count in counts):
        raise RecommendError(f"Every slot count in {SETTINGS.name} must be 0 or a whole number")
    if not set(eligible) <= set(POSITIONS):
        raise RecommendError(f"{SETTINGS.name}: flex positions can only be {', '.join(POSITIONS)}")
    # YAML reads a name like 2026 as a number.
    settings["league_name"] = str(settings.get("league_name") or "").strip() or None
    if not isinstance(settings.setdefault("ir_eligible_statuses", ["IR", "Out"]), list):
        raise RecommendError(f"{SETTINGS.name}: ir_eligible_statuses should look like [IR, Out]")
    return settings


def load_cutoffs():
    try:
        with open(CONFIG, "rb") as file:
            verdict = tomllib.load(file)["verdict"]
        cutoffs = {name: verdict[name] for name in CUTOFFS}
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        raise RecommendError(f"{CONFIG.name} needs a [verdict] section with {', '.join(CUTOFFS)}")
    if not all(type(value) in (int, float) for value in cutoffs.values()):
        raise RecommendError(f"The [verdict] cutoffs in {CONFIG.name} must be numbers")
    return cutoffs


def parse_weeks(text):
    """Turn "14", "14-15" or "14; 16" into a set of weeks."""
    weeks = set()
    for part in re.split(r"[,;]", text):
        if not part.strip():
            continue
        match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", part)
        if not match:
            raise ValueError(f"out_weeks {text!r} should look like 14 or 14-15")
        weeks.update(range(int(match[1]), int(match[2] or match[1]) + 1))
    return weeks


def index_rosters(rosters):
    """Return {(name, position): {player_id: his latest NFL roster row}}."""
    index = {}
    for row in sorted(rosters, key=lambda row: row["week"]):
        key = normalize_name(row["player_name"]), row["position"]
        index.setdefault(key, {})[row["player_id"]] = row
    return index


def match_player(line, nfl_players):
    """Return the NFL roster row for one line of a CSV file, or raise ValueError."""
    found = nfl_players.get((normalize_name(line["player_name"]), line["position"]), {})
    if len(found) > 1:
        teams = teams_named(line["team"])
        found = {key: row for key, row in found.items() if row["team"] in teams}
    if len(found) != 1:
        raise ValueError("no single match on any NFL roster at the time of the alert")
    return next(iter(found.values()))


def read_lines(path, columns):
    """Return the lines of a CSV file that name a player. Only out_weeks may be missing."""
    try:
        with open(path, encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            lines = [{key: (line.get(key) or "").strip() for key in columns} for line in reader]
            missing = set(columns) - {"out_weeks"} - set(reader.fieldnames or [])
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RecommendError(f"Could not read {path.name}: {error}")
    if missing:
        raise RecommendError(f"{path.name} is missing these columns: {', '.join(sorted(missing))}")
    for line in lines:
        line["position"] = line["position"].upper().replace("DST", "DEF")
    return [line for line in lines if line["player_name"]]


def read_roster(path, settings, nfl_players):
    """Return your QBs, RBs, WRs and TEs, and how many roster spots are open.

    Stop if any line doesn't match, because a missing player would skew every comparison.
    """
    players, problems, used, on_ir = [], [], 0, 0
    for line in read_lines(path, ROSTER_COLUMNS):
        slot = line["slot"].lower()
        try:
            if slot not in SLOTS:
                raise ValueError(f"slot {line['slot']!r} should be starter, bench or IR")
            if line["position"] in SKIPPED_POSITIONS:
                # Only a spare one takes a spot that another player could use.
                used += slot == "bench"
                continue
            if line["position"] not in POSITIONS:
                raise ValueError(f"position {line['position']!r} isn't supported")
            row = match_player(line, nfl_players)
            if row["player_id"] in {player["player_id"] for player in players}:
                raise ValueError("listed twice")
            players.append(
                {
                    "player_id": row["player_id"],
                    "player_name": row["player_name"],
                    "position": row["position"],
                    "team": row["team"],
                    "slot": slot,
                    "roster_status": row["roster_status"],
                    "out_weeks": parse_weeks(line["out_weeks"]),
                }
            )
            on_ir += slot == "ir"
            used += slot != "ir"
        except ValueError as error:
            problems.append(f"  {line['player_name']}: {error}")
    if problems:
        raise RecommendError(f"Fix these lines in {path.name}:\n" + "\n".join(problems))
    if not players:
        raise RecommendError(f"{path.name} is empty. Add your players first")

    slots = settings["starting_slots"]
    size = sum(slots[slot] for slot in [*POSITIONS, *FLEX_SLOTS]) + settings["bench_size"]
    if used > size or on_ir > settings["ir_slots"]:
        raise RecommendError(
            f"{path.name} has {used} players and {on_ir} on IR, but {SETTINGS.name} has room "
            f"for {size} (not counting a starting K and DEF) and {settings['ir_slots']} on IR"
        )
    return players, size - used


def load_available(nfl_players, path=None):
    """Return available_players.csv matched to player IDs, and the lines that were skipped."""
    players, skipped = {}, []
    for line in read_lines(path or AVAILABLE, AVAILABLE_COLUMNS):
        try:
            if line["position"] not in POSITIONS:
                raise ValueError(f"position {line['position']!r} isn't supported")
            status = line["status"].lower().replace(" ", "_")
            if status not in AVAILABLE_STATUSES:
                raise ValueError(f"status {line['status']!r} should be available, free_agent or waivers")
            row = match_player(line, nfl_players)
            players[row["player_id"]] = {
                **{key: row[key] for key in ("player_id", "player_name", "position", "team")},
                "slot": "available",
                "roster_status": row["roster_status"],
                "out_weeks": parse_weeks(line["out_weeks"]),
                "available": AVAILABLE_STATUSES[status],
            }
        except ValueError as error:
            skipped.append(f"{line['player_name']} ({line['position']}): {error}")
    return players, skipped


def load_league(alert, roster_path=ROSTER, settings_path=None, available_path=None):
    """Return your league's settings, roster and available players.

    Players are matched to NFL rosters from before the alert. Only demo.py gives the last two
    paths, to use its own files instead of yours.
    """
    settings, cutoffs = load_settings(settings_path), load_cutoffs()
    received = parse_received(alert["received"])
    season = season_of(received)
    try:
        with duckdb.connect(str(DATABASE), read_only=True) as connection:
            weeks = finished_weeks(connection, season, received)
            rosters = latest_rosters(connection, season, weeks)
    except duckdb.Error as error:
        raise RecommendError(describe_database_error(error))
    nfl_players = index_rosters(rosters)
    players, open_spots = read_roster(Path(roster_path), settings, nfl_players)
    available, skipped = load_available(nfl_players, available_path)
    return {
        "settings": settings,
        "cutoffs": cutoffs,
        "players": players,
        "open_spots": open_spots,
        "nfl_players": nfl_players,
        "available": available,
        "skipped": skipped,
    }


def weekly_points(result, projections):
    """Return {player_id: {week: points}}: updated for the news team, baseline for the rest."""
    points = {}
    for row in projections["rows"]:
        points.setdefault(row["player_id"], {})[row["week"]] = row["projected_points"]
    for row in result["rows"]:
        points.setdefault(row["player_id"], {})[row["week"]] = row["updated_points"]
    news_id = result["team"]["news_player"]["player_id"]
    for row in result["news_rows"]:
        points.setdefault(news_id, {})[row["week"]] = row["updated_points"]
    return points


def zero_absences(players, points, weeks):
    """Score players 0 for weeks they can't play. Return points and a note for each player."""
    points, notes = dict(points), []
    for player in players:
        by_week = points.get(player["player_id"])
        if player["slot"] == "ir":
            out, reason = set(weeks), "in your IR slot"
        elif player["roster_status"] in EXCLUDED_STATUSES:
            out, reason = set(weeks), describe_status(player["roster_status"])
        else:
            out, reason = player["out_weeks"] & set(weeks), "listed as Out"
        if out:
            notes.append(f"{player['player_name']} scores 0 in {name_weeks(out)}: {reason}")
        elif by_week is None:
            notes.append(f"{player['player_name']} scores 0: no projection")
        elif missing := set(weeks) - by_week.keys():
            notes.append(f"{player['player_name']} has no game left in {name_weeks(missing)}")
        points[player["player_id"]] = {
            week: 0.0 if week in out else (by_week or {}).get(week, 0.0) for week in weeks
        }
    return points, notes


def best_lineup(players, points, week, settings):
    """Return the highest-scoring lineup for one week as (slot, player) pairs, and its total.

    Players projected for 0 are never started, so a slot can stay empty.
    """
    available = sorted(
        (player for player in players if points[player["player_id"]][week] > 0),
        key=lambda player: -points[player["player_id"]][week],
    )
    eligible = {position: [position] for position in POSITIONS}
    # FLEX is filled before SUPERFLEX because it accepts fewer positions.
    eligible.update({slot: settings[key] for slot, key in FLEX_SLOTS.items()})
    lineup = []
    for slot, positions in eligible.items():
        fits = [player for player in available if player["position"] in positions]
        for player in fits[: settings["starting_slots"][slot]]:
            lineup.append((slot, player))
            available.remove(player)
    return lineup, sum(points[player["player_id"]][week] for _, player in lineup)


def lineup_ids(lineup):
    return {player["player_id"] for _, player in lineup}


def best_option(candidate, players, open_spots, points, weeks, settings):
    """Return the best way to add the candidate: with no drop, or dropping one player."""
    before = {week: best_lineup(players, points, week, settings) for week in weeks}
    drops = [None] if open_spots > 0 else [p for p in players if p["slot"] != "ir"]
    options = []
    for drop in drops:
        kept = [player for player in players if player is not drop] + [candidate]
        after = {week: best_lineup(kept, points, week, settings) for week in weeks}
        gains = {week: after[week][1] - before[week][1] for week in weeks}
        replaced = {}
        for week in weeks:
            starters = lineup_ids(after[week][0])
            if candidate["player_id"] in starters:
                for _, player in before[week][0]:
                    if player["player_id"] not in starters:
                        replaced[player["player_name"]] = None
        options.append(
            {
                "drop": drop,
                "gains": gains,
                "average": sum(gains.values()) / len(weeks),
                "starts": [w for w in weeks if candidate["player_id"] in lineup_ids(after[w][0])],
                "replaced": list(replaced),
            }
        )

    def rank(option):
        # Round so that tiny decimal errors don't decide a tie. If the gains tie too, drop
        # whoever is projected for the fewest points.
        drop = option["drop"]
        dropped_points = sum(points[drop["player_id"]].values()) if drop else 0
        return (
            round(option["average"], 6),
            round(max(option["gains"].values()), 6),
            -dropped_points,
        )

    return max(options, key=rank)


def decide(gains, cutoffs):
    """Return (verdict, note) for {week: gain}. Every remaining week counts in the average."""
    # Round so that a gain of exactly 2.0 isn't lost to a tiny decimal error.
    average = round(sum(gains.values()) / len(gains), 6)
    if average >= cutoffs["yes_average"]:
        return "YES", None
    if average >= cutoffs["maybe_average"]:
        return "MAYBE", None
    weeks = [week for week in gains if round(gains[week], 6) >= cutoffs["maybe_single_week"]]
    if not weeks:
        return "NO", None
    note = f"only if you need help in {name_weeks(weeks)}"
    if set(weeks) <= set(sorted(gains)[:2]):
        note += ", a win-now move"
    return "MAYBE", note


def name_weeks(weeks):
    weeks = sorted(weeks)
    return f"Week{'s' if len(weeks) > 1 else ''} {', '.join(str(week) for week in weeks)}"


def explain(option, weeks):
    """Say in one sentence why the option helps or doesn't."""
    if not option["starts"]:
        return "He wouldn't make your best lineup in any remaining week."
    when = "every week" if option["starts"] == weeks else f"in {name_weeks(option['starts'])}"
    replaced = f" ahead of {' and '.join(option['replaced'])}" if option["replaced"] else ""
    return (
        f"He'd start {when}{replaced}, changing your best lineup by"
        f" {option['average']:+.2f} points a week."
    )


def find_risers(result):
    """Return {player_id: row} for teammates whose projection rose, biggest rise first."""
    risers = {}
    for row in sorted(result["rows"], key=lambda row: -row["change"]):
        if row["change"] >= MIN_PRINTED_CHANGE:
            risers.setdefault(row["player_id"], row)
    return risers


def recommend(league, result, projections):
    """Return a recommendation for every teammate whose projection rose.

    league comes from load_league, result from redistribute, and projections from
    get_projections.
    """
    settings, cutoffs = league["settings"], league["cutoffs"]
    players, open_spots = league["players"], league["open_spots"]
    weeks = [row["week"] for row in result["news_rows"]]
    risers = find_risers(result)
    points, notes = zero_absences(players, weekly_points(result, projections), weeks)
    addable = [league["available"][key] for key in risers if key in league["available"]]
    points, more_notes = zero_absences(addable, points, weeks)
    notes += more_notes
    current = {week: best_lineup(players, points, week, settings) for week in weeks}

    mine = {player["player_id"]: player for player in players}

    rostered, unavailable, candidates = [], [], []
    for player_id, row in risers.items():
        if player_id in mine:
            starts = [week for week in weeks if player_id in lineup_ids(current[week][0])]
            rostered.append({**row, "points": points[player_id], "starts": starts})
            continue
        if player_id not in league["available"]:
            # Say if his line was skipped, since he may be available after all.
            name = f"{row['player_name']} ({row['position']}): "
            problem = next((line for line in league["skipped"] if line.startswith(name)), None)
            unavailable.append(problem or row["player_name"])
            continue
        candidate = {key: row[key] for key in ("player_id", "player_name", "position")}
        option = best_option(candidate, players, open_spots, points, weeks, settings)
        verdict, note = decide(option["gains"], cutoffs)
        candidates.append(
            {
                **candidate,
                **option,
                "available": league["available"][player_id]["available"],
                "verdict": verdict,
                "note": note,
                "reason": explain(option, weeks),
                "flags": row["flags"],
            }
        )
    order = ["YES", "MAYBE", "NO"]
    candidates.sort(key=lambda row: (order.index(row["verdict"]), -row["average"]))
    return {
        "weeks": weeks,
        "open_spots": open_spots,
        "notes": notes,
        "current": current,
        "points": points,
        "rostered": rostered,
        "unavailable": unavailable,
        "candidates": candidates,
    }


def print_move(row):
    """Print one move. A move can name its own "action", such as moving a player to IR."""
    drop = row["drop"]
    dropped = f"{drop['player_name']} ({drop['position']})" if drop else "nobody (open spot)"
    gains = ", ".join(f"{gain:+.2f} (Wk {week})" for week, gain in row["gains"].items())
    print(f"\n{row['verdict']}{f', {row["note"]}' if row['note'] else ''}")
    print(f"  Add:          {row['player_name']} ({row['position']}, {row['available']})")
    print(f"  Drop:         {row.get('action') or dropped}")
    print(f"  Average gain: {row['average']:+.2f} a week")
    print(f"  By week:      {gains}")
    print(f"  Reason:       {row['reason']}")
    if row["flags"]:
        print(f"  Flags:        {', '.join(row['flags'])}")


def print_recommendations(result):
    weeks = result["weeks"]
    print("\nRecommendations")
    print("---------------")
    for note in result["notes"]:
        print(f"Note: {note}")
    spots = result["open_spots"]
    print(f"Open roster spots: {spots or 'none, so every add needs a drop'}")
    totals = ", ".join(f"{total:.1f} (Wk {week})" for week, (_, total) in result["current"].items())
    print(f"Your best lineup now, without K and DEF: {totals}")
    week = weeks[0]
    print(f"\nBest lineup for week {week}:")
    for slot, player in result["current"][week][0]:
        print(f"  {slot:<9} {player['player_name']:<22} {result['points'][player['player_id']][week]:>5.1f}")

    for player in result["rostered"]:
        projected = ", ".join(f"{player['points'][week]:.1f} (Wk {week})" for week in weeks)
        starts = name_weeks(player["starts"]) if player["starts"] else "no week"
        print(f"\n{player['player_name']} ({player['position']}) is already on your roster")
        print(f"  New projection: {projected}")
        print(f"  Makes your best lineup in: {starts}")

    for row in result["candidates"]:
        print_move(row)

    if result["unavailable"]:
        print(f"\nGained work, but not available: {', '.join(result['unavailable'])}")
    if not result["candidates"] and not result["rostered"]:
        print("\nNobody to add.")
