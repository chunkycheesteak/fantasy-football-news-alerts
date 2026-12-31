"""Read one NFL news alert from a JSON file and print every step, from its facts to add/drop
recommendations and a short alert message. Every run is saved in alerts_log."""

import argparse
import json
import sys

from absence import AbsenceError, estimate_absence, print_absence
from alerts_log import LogError, save_run
from baseline import DEFAULT_LEAGUE, DEFAULT_SOURCE, BaselineError, get_projections, print_baseline
from candidates import CandidateError, find_candidates, print_candidates
from extract import ExtractionError, extract_facts
from message import (
    MessageError,
    build_result,
    load_notify_on,
    print_message,
    write_message,
)
from recommend import (
    ROSTER,
    RecommendError,
    load_league,
    print_recommendations,
    recommend,
)
from redistribute import RedistributionError, print_redistribution, redistribute
from refresh_league import describe_age
from roster_moves import is_on_roster, print_roster_moves, suggest_moves

REQUIRED_FIELDS = ["received", "title", "subtitle", "body"]


def load_alert(path):
    """Return the alert stored at path, or raise ValueError saying what is wrong."""
    try:
        with open(path, encoding="utf-8") as file:
            alert = json.load(file)
    except FileNotFoundError:
        raise ValueError(f"File not found: {path}")
    except OSError as error:
        raise ValueError(f"Could not read {path}: {error.strerror}")
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not a UTF-8 text file")
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} is not valid JSON (line {error.lineno}: {error.msg})")

    if not isinstance(alert, dict):
        raise ValueError("The alert must be a JSON object with named fields")

    missing = [field for field in REQUIRED_FIELDS if field not in alert]
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")

    if not isinstance(alert["body"], str) or not alert["body"].strip():
        raise ValueError("The 'body' field must contain text, but it is empty or not text")

    return alert


def print_alert(alert):
    print("NFL News Alert")
    print("--------------")
    for field in REQUIRED_FIELDS:
        label = field.capitalize() + ":"
        print(f"{label:<10} {alert[field] or '(none)'}")


def print_facts(facts):
    print()
    print("Extracted Facts")
    print("---------------")
    for field, value in facts:
        if value is None:
            value = "(not stated)"
        elif isinstance(value, bool):
            value = "yes" if value else "no"
        print(f"{field + ':':<18} {value}")


def analyze(alert, league_name, roster_path, found, demo=None):
    """Run and print every step, saving the results in found. See process_alert for demo.

    Return why the alert stopped before a recommendation, or None if it got one.
    """
    try:
        facts = found["facts"] = extract_facts(alert)
    except ExtractionError as error:
        return f"Error: {error}"
    print_facts(facts)
    if not facts.is_player_news:
        return "This isn't news about a player."

    # Test alerts about made-up players name a team, because no roster lists them.
    team = alert.get("test_team")
    result = None
    if team:
        print(f"\nTest alert: skipping the team lookup and using {team}'s schedule.")
    else:
        try:
            result = find_candidates(alert, facts.player_name, facts.team)
        except CandidateError as error:
            return f"Team usage not available. {error}"
        print_candidates(result)
        team = result["news_player"]["team"]

    absence, problem = None, None
    try:
        absence = found["absence"] = estimate_absence(alert, facts, team)
        print_absence(absence)
    except (AbsenceError, CandidateError) as error:
        problem = f"Expected absence not available. {error}"
    if not result:
        return problem or "Test alerts about made-up players stop here."

    try:
        projections = found["projections"] = get_projections(
            alert,
            league_name,
            source="own_baseline" if demo else DEFAULT_SOURCE,
            news_player=result["news_player"],
        )
        print_baseline(projections, result["listed"], league_name)
    except (BaselineError, AbsenceError, CandidateError) as error:
        return f"Baseline projections not available. {error}"
    if problem:
        return problem

    try:
        updated = found["updated"] = redistribute(alert, result, absence, projections)
        print_redistribution(updated)
    except RedistributionError as error:
        return f"Updated projections not available. {error}"

    # league_settings.yaml and roster.csv describe only the default league.
    if league_name != DEFAULT_LEAGUE:
        return f"Recommendations only work for the {DEFAULT_LEAGUE} league for now."
    try:
        league = found["league"] = load_league(alert, roster_path, **(demo or {}))
        if not demo:
            print(f"\n{describe_age()}")
        # Losing one of your own players opens the search to everyone available.
        if is_on_roster(league, result["news_player"]):
            found["outcome"] = suggest_moves(league, updated, projections, facts)
            print_roster_moves(found["outcome"])
        else:
            found["outcome"] = recommend(league, updated, projections)
            print_recommendations(found["outcome"])
    except (RecommendError, CandidateError) as error:
        return f"Recommendations not available. {error}"
    return None


def create_message(alert, found, demo=None):
    """Write and print the message. Return the values to log."""
    league = found["league"]
    result = build_result(
        alert,
        league,
        found["facts"],
        found["absence"],
        found["updated"],
        found["projections"],
        found["outcome"],
    )
    nfl_names = {name for name, _ in league["nfl_players"]}
    notified = result["verdict"] in load_notify_on()
    message, path, problem = write_message(result, nfl_names)
    if result["verdict"] == "NO":
        # Claude's title for a NO can still name the move, which reads like advice to make it.
        message["title"] = "NO: No move recommended"
    if demo:
        message["title"] = f"DEMO - {message['title']}"
        # A demo sends any verdict, but only when asked.
        print_message(message, path, problem, True, sender="demo.py --notify")
    else:
        print_message(message, path, problem, notified)
    return {
        "league": result["league"],
        "news_player": result["news_player"]["name"],
        "result": result,
        "message": message,
        "path": path,
        "notified": notified,
        "note": problem,
    }


def process_alert(
    alert, league_name=DEFAULT_LEAGUE, roster_path=ROSTER, demo=None, found=None
):
    """Run every step for one alert, and return the values to save in alerts_log.

    "notified" says whether the verdict calls for a notification. Only server.py sends one.

    Only demo.py uses demo and found. demo is {"settings_path": ..., "available_path": ...}: it
    switches to own_baseline and labels the message DEMO. found is filled with every step's
    results.
    """
    print_alert(alert)
    found = {} if found is None else found
    stopped = analyze(alert, league_name, roster_path, found, demo)
    if not stopped:
        try:
            return {**create_message(alert, found, demo), "status": "done"}
        except MessageError as error:
            stopped = f"Message not available. {error}"
    print(f"\n{stopped}")
    facts = found.get("facts")
    # An alert that isn't about a player is finished. Any other stop is worth trying again.
    return {
        "news_player": facts and facts.player_name,
        "result": {"facts": facts.model_dump()} if facts else None,
        "note": stopped,
        "status": "not news" if facts and not facts.is_player_news else "failed",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alert_file", help="path to one alert, such as test_cases/montgomery_alert.json")
    parser.add_argument(
        "--league",
        default=DEFAULT_LEAGUE,
        help="whose scoring to use: the name of an enabled file in leagues/, without .toml",
    )
    parser.add_argument(
        "--roster", default=ROSTER, help="a different roster file to try, instead of roster.csv"
    )
    args = parser.parse_args()

    try:
        alert = load_alert(args.alert_file)
    except ValueError as error:
        sys.exit(f"Error: {error}")

    log = process_alert(alert, args.league, args.roster)
    try:
        save_run(alert, **log)
        print("\nSaved to alerts_log.")
    except LogError as error:
        print(f"\nWarning: this run wasn't saved to alerts_log. {error}")
    if not log["result"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
