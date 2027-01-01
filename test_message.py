"""Check the alert message, its safety checks and the log, without calling Claude."""

import json
import tempfile
import unittest
from pathlib import Path

import duckdb

from absence import estimate_absence
from alerts_log import save_run
from baseline import get_projections
from candidates import find_candidates
from extract import AlertFacts
from message import (
    BODY_CHARACTERS,
    DETAIL_WORDS,
    NEWS_CHARACTERS,
    TITLE_CHARACTERS,
    AlertMessage,
    MessageError,
    add_news,
    build_result,
    check_message,
    league_prefix,
    load_notify_on,
    prepare_input,
    template_message,
    write_message,
)
from recommend import explain, load_league, recommend
from redistribute import redistribute
from test_recommend import WEEKS, add_with_gains

FOLDER = Path(__file__).parent
NFL_NAMES = {"new back", "hurt starter", "other back", "travis kelce", "backup"}


def facts(**changes):
    empty = dict.fromkeys(AlertFacts.model_fields)
    return AlertFacts(
        **{**empty, "is_player_news": True, "player_name": "Hurt Starter", "certainty": "confirmed",
           "event_type": "injured_reserve", **changes}
    )  # fmt: skip


def move(*gains, name="New Back", flags=(), available="free agent"):
    """Return one step 8 recommendation with these weekly gains."""
    option, verdict, note = add_with_gains(*gains)
    return {
        "player_name": name, "position": "RB", **option, "available": available, "verdict": verdict,
        "note": note, "reason": explain(option, WEEKS), "flags": list(flags),
    }  # fmt: skip


def made_up_result(*moves, may_include_news=False, source="fantasypros"):
    alert = {
        "received": "2026-12-09T12:00:00-05:00", "title": "News", "subtitle": "",
        "body": "Hurt Starter has been placed on Injured Reserve",
    }  # fmt: skip
    news = {"player_name": "Hurt Starter", "team": "XXX", "position": "RB"}
    projections = {
        "source": source, "based_on": "a snapshot", "snapshot_time": "2026-12-09T10:00:00-05:00",
        "note": None, "may_include_news": may_include_news,
    }  # fmt: skip
    return build_result(
        alert,
        {"settings": {"league_name": "Test League"}},
        facts(),
        [{"week": week, "rule": "ir", "p_out": 1.0} for week in WEEKS],
        {"team": {"news_player": news}, "allocations": {}},
        projections,
        {"candidates": list(moves), "rostered": []},
    )


def good_reply(result):
    """Reply like Claude would, using the template's text without the league's name."""
    message = template_message(result)
    message["body"] = message["body"].removeprefix(league_prefix(result))
    return AlertMessage(**message)


class MessageTests(unittest.TestCase):
    def assert_valid(self, result, message, names=NFL_NAMES):
        self.assertLessEqual(len(message["title"]), TITLE_CHARACTERS)
        self.assertLessEqual(len(message["body"]), BODY_CHARACTERS)
        self.assertLessEqual(len(message["detail"].split()), DETAIL_WORDS)
        check_message(message, prepare_input(result), league_prefix(result), names)

    def test_montgomery_backtest(self):
        alert = json.loads((FOLDER / "test_cases" / "montgomery_alert.json").read_text("utf-8"))
        news = facts(player_name="David Montgomery")
        team = find_candidates(alert, "David Montgomery")
        absence = estimate_absence(alert, news, team["news_player"]["team"])
        projections = get_projections(alert, news_player=team["news_player"])
        updated = redistribute(alert, team, absence, projections)
        league = load_league(alert)
        outcome = recommend(league, updated, projections)
        result = build_result(alert, league, news, absence, updated, projections, outcome)
        json.dumps(result)

        self.assertEqual(result["news_player"]["name"], "David Montgomery")
        self.assertEqual(list(result["absence"]["p_out"]), ["14", "15", "16", "17"])
        self.assertEqual(result["baseline"]["source"], "own_baseline")
        names = {name for name, _ in league["nfl_players"]}
        message, path, _ = write_message(result, names, ask=lambda *_: good_reply(result))
        self.assertEqual(path, "llm")
        self.assertTrue(message["title"].startswith(result["verdict"]))
        self.assert_valid(result, message, names)

    def test_no_is_written_and_notified(self):
        result = made_up_result(move(0.2, 0.2, 0.2, 0.2))
        message = template_message(result)
        self.assertEqual(result["verdict"], "NO")
        self.assertIn("NO", load_notify_on())
        self.assertTrue(message["title"].startswith("NO: "))
        self.assertIn("No move recommended", message["body"])
        self.assert_valid(result, message)

    def test_nobody_to_add_is_a_no(self):
        result = made_up_result()
        self.assertEqual(result["verdict"], "NO")
        self.assert_valid(result, template_message(result))

    def test_maybe_names_its_weeks(self):
        result = made_up_result(move(3, 0, 0, 0))
        message = template_message(result)
        self.assertEqual(result["verdict"], "MAYBE")
        self.assertIn("only if you need help in Week 14", message["body"])
        self.assert_valid(result, message)
        unnamed = good_reply(result)
        unnamed.body = unnamed.body.replace("in Week 14", "soon")
        self.assertEqual(write_message(result, NFL_NAMES, lambda *_: unnamed)[1], "template")

    def test_best_verdict_leads(self):
        result = made_up_result(move(0.9, 0.9, 0.9, 0.9), move(3, 0, 0, 0, name="Other Back"))
        self.assertEqual(result["recommendations"][0]["add"], "Other Back")

    def test_flags_and_league_are_shown(self):
        row = move(3, 3, 3, 3, flags=["needs to be elevated or signed"], available="waivers")
        result = made_up_result(row, may_include_news=True)
        message = template_message(result)
        self.assertTrue(message["body"].startswith("Test League: "))
        self.assertIn("FantasyPros may already include this news", message["body"])
        for flag in ("elevated or signed", "on waivers", "already include this news"):
            self.assertIn(flag, message["detail"])
        self.assert_valid(result, message)


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.result = made_up_result(move(3, 2.5, 2.5, 2.5), move(1.5, 1.5, 1.5, 1.5, name="Other Back"))

    def path_for(self, **changes):
        reply = good_reply(self.result)
        for part, change in changes.items():
            setattr(reply, part, change(getattr(reply, part)))
        message, path, problem = write_message(self.result, NFL_NAMES, lambda *_: reply)
        if path == "template":
            self.assertEqual(message, template_message(self.result))
            self.assertTrue(problem)
        return path

    def test_good_reply_is_used(self):
        self.assertEqual(self.path_for(), "llm")

    def test_weeks_is_not_mistaken_for_a_player(self):
        reply = good_reply(self.result)
        reply.detail += " The gains in Weeks 15 and 16 match."
        names = NFL_NAMES | {"sam weeks"}
        self.assertEqual(write_message(self.result, names, lambda *_: reply)[1], "llm")
        reply.detail += " Consider Sam Weeks."
        self.assertEqual(write_message(self.result, names, lambda *_: reply)[1], "template")

    def test_made_up_number_falls_back(self):
        self.assertEqual(self.path_for(detail=lambda text: text + " He averages 18.7 points."), "template")
        self.assertEqual(self.path_for(detail=lambda text: text + " He had eleven catches."), "template")

    def test_other_bad_replies_fall_back(self):
        bad = {
            "wrong verdict": {"title": lambda text: text.replace("YES", "MAYBE")},
            "unknown player": {"detail": lambda text: text + " Consider Travis Kelce."},
            "long title": {"title": lambda text: text + " x" * 30},
            "long body": {"body": lambda text: text + " x" * 100},
            "long detail": {"detail": lambda text: text + " x" * 120},
            "certain": {"detail": lambda text: text + " It's guaranteed."},
            "empty": {"detail": lambda text: " "},
        }
        for name, change in bad.items():
            with self.subTest(name):
                self.assertEqual(self.path_for(**change), "template")

    def test_failed_call_falls_back(self):
        def fail(*_):
            raise MessageError("the call to Claude failed")

        self.assertEqual(write_message(self.result, NFL_NAMES, fail)[1:], ("template", "the call to Claude failed"))

    def test_news_comes_first(self):
        message = {"title": "NO", "body": "No move.", "detail": "Why."}
        added = add_news(message, {"body": "A is out.\n\nB starts."})
        self.assertEqual(added, {**message, "body": "News: A is out. B starts.\n\nNo move."})
        self.assertEqual(message["body"], "No move.")
        news = add_news(message, {"body": "word " * 500})["body"].split("\n\n")[0]
        self.assertLessEqual(len(news), len("News: ") + NEWS_CHARACTERS)
        self.assertTrue(news.endswith("…"))

    def test_run_is_logged(self):
        alert = {**self.result["alert"]}
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "log.duckdb"
            message = template_message(self.result)
            for _ in range(2):
                save_run(alert, "Test League", "Hurt Starter", self.result, message, "template", True,
                         database=database)  # fmt: skip
            with duckdb.connect(str(database)) as connection:
                rows = connection.execute(
                    "select alert_id, cast(received_at as varchar), path, notified,"
                    " json_extract_string(result, '$.verdict') from alerts_log"
                ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], rows[1])
        self.assertEqual(rows[0][1:], ("2026-12-09 17:00:00", "template", True, "YES"))


if __name__ == "__main__":
    unittest.main()
