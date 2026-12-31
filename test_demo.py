"""Check demo.py without calling Claude or ntfy.sh, or saving to the real alerts_log."""

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import duckdb

import absence
import alerts_log
import baseline
import candidates
import demo
import hindsight
import main
import recommend
import redistribute
from message import MessageError, write_message
from recommend import AVAILABLE, ROSTER, SETTINGS
from test_message import facts

FACTS = {
    "injured_reserve": {},
    "out_4_6_weeks": {
        "event_type": "injury", "absence_games_min": 4, "absence_games_max": 6
    },
    "out_this_week": {"event_type": "injury", "game_status": "out"},
    "questionable": {"event_type": "injury", "game_status": "questionable"},
    "did_not_practice": {"event_type": "injury", "practice_status": "did_not_practice"},
    "season_ending": {"event_type": "injury", "season_ending": True},
    "suspension": {"event_type": "suspension", "absence_games_min": 3, "absence_games_max": 3},
}  # fmt: skip


def fake_facts(alert):
    """Read the template the way Claude should."""
    for event, (_, template) in demo.EVENTS.items():
        ending = template.removeprefix("{}")
        if alert["body"].endswith(ending):
            return facts(player_name=alert["body"].removesuffix(ending), **FACTS[event])
    raise AssertionError(alert["body"])


def no_claude(*_):
    raise MessageError("Claude is switched off in tests")


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


class DemoTests(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.object(main, "extract_facts", fake_facts),
            patch.object(main, "write_message", lambda *args: write_message(*args, ask=no_claude)),
            patch.object(demo, "send_message", self.fail),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_demo(self, *arguments, seed=42):
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            row, log = demo.run_demo(demo.read_options(arguments), seed)
        return row, log, printed.getvalue()

    def pick(self, *arguments, seed=42):
        return demo.pick_scenario(demo.read_options(arguments), seed)

    def test_same_seed_gives_the_same_scenario(self):
        self.assertEqual(self.pick(), self.pick())
        self.assertEqual(self.run_demo(), self.run_demo())
        self.assertNotEqual(self.pick()["alert"], self.pick(seed=43)["alert"])

    def test_scenarios_follow_the_rules(self):
        settings = recommend.load_settings()
        slots = settings["starting_slots"]
        starters = sum(slots[slot] for slot in [*candidates.POSITIONS, *recommend.FLEX_SLOTS])
        size = {"starter": starters, "bench": settings["bench_size"]}
        for seed in range(12):
            scenario = self.pick(seed=seed)
            news, week, league = scenario["news"], scenario["week"], scenario["league"]
            self.assertTrue(4 <= week <= 16)
            self.assertLessEqual(news["rank"], 20)
            self.assertTrue(all(player["games"] >= 3 for _, player in league["mine"] + [("", news)]))
            received = datetime.fromisoformat(scenario["alert"]["received"])
            self.assertEqual((received.weekday(), received.hour), (2, 12))
            my_ids = [player["player_id"] for _, player in league["mine"]]
            free = {player["player_id"] for player in league["available"]}
            self.assertEqual(len(my_ids), len(set(my_ids)))
            self.assertFalse(free & set(my_ids))
            self.assertEqual(news["player_id"] in my_ids, scenario["on_roster"])
            self.assertEqual(Counter(slot for slot, _ in league["mine"]), size)
            limits = {"QB": 12, "RB": 30, "WR": 30, "TE": 12}
            for row in scenario["known"]["ranked"]:
                if row["rank"] <= limits[row["position"]]:
                    self.assertNotIn(row["player_id"], free)
                elif row["player_id"] not in my_ids:
                    self.assertIn(row["player_id"], free)
            for slot, player in league["mine"]:
                if player["player_id"] != news["player_id"]:
                    low, high = (6, 15) if slot == "starter" else (20, 40)
                    self.assertTrue(low <= player["rank"] <= high)

    def test_star_who_missed_games_is_not_a_free_agent(self):
        scenario = self.pick("--week", "5")
        [bowers] = [
            row for row in scenario["known"]["ranked"] if row["player_name"] == "Brock Bowers"
        ]
        self.assertLess(bowers["games"], 3)
        free = {player["player_name"] for player in scenario["league"]["available"]}
        self.assertNotIn("Brock Bowers", free)

    def test_options_are_used(self):
        scenario = self.pick(
            "--week", "10", "--position", "rb", "--event", "suspension", "--include-on-roster"
        )
        self.assertEqual((scenario["week"], scenario["news"]["position"]), (10, "RB"))
        self.assertEqual((scenario["event"], scenario["on_roster"]), ("suspension", True))
        name = scenario["news"]["player_name"]
        self.assertEqual(self.pick("--week", "10", "--player", name)["news"], scenario["news"])
        for arguments in (["--week", "3"], ["--week", "17"], ["--player", "Nobody Real"]):
            with self.assertRaises(demo.DemoError):
                self.pick(*arguments)

    def test_every_event_reaches_a_recommendation(self):
        rules = {
            "out_4_6_weeks": "stated_timeline", "suspension": "stated_timeline",
            "out_this_week": "out",
        }  # fmt: skip
        for event in demo.EVENTS:
            row, log, printed = self.run_demo("--event", event, "--week", "9")
            self.assertEqual(log["status"], "done", log.get("note"))
            self.assertEqual(row["rule"], rules.get(event, event))
            self.assertTrue(log["message"]["title"].startswith("DEMO - "))
            self.assertEqual(log["result"]["baseline"]["source"], "own_baseline")
            self.assertFalse(log["notified"])
            self.assertLess(printed.index("Alert Message"), printed.index("HINDSIGHT"))

    def test_later_data_is_never_used_before_hindsight(self):
        """Delete everything from the demo week on, and expect the same recommendation."""
        week = 9
        arguments = ["--week", str(week), "--event", "injured_reserve"]
        expected = {}
        for on_roster in ([], ["--include-on-roster"]):
            _, log, printed = self.run_demo(*arguments, *on_roster)
            expected[len(on_roster)] = log, printed.split("\nHINDSIGHT")[0]
        received = self.pick(*arguments)["known"]["received"]

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        copy = Path(folder.name) / "past.duckdb"
        shutil.copy(candidates.DATABASE, copy)
        with duckdb.connect(str(copy)) as connection:
            tables = ["player_game_points", "player_game_usage", "team_game_usage",
                      "raw.weekly_rosters", "raw.snap_counts", "raw.player_stats"]  # fmt: skip
            for table in tables:
                connection.execute(
                    f"delete from {table} where season::int > 2026"
                    f" or (season::int = 2026 and week::int >= {week})"
                )
            # The projection for a week uses only the weeks before it.
            connection.execute(
                f"delete from player_baseline_by_week where season = 2026 and week > {week}"
            )
            cutoff = received.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            connection.execute("delete from raw.depth_charts where dt >= ?", [cutoff])
            connection.execute("delete from raw.fp_projection_snapshots")
        modules = [absence, baseline, candidates, demo, recommend, redistribute, hindsight]
        for module in modules:
            patcher = patch.object(module, "DATABASE", copy)
            patcher.start()
            self.addCleanup(patcher.stop)

        for on_roster in ([], ["--include-on-roster"]):
            _, log, printed = self.run_demo(*arguments, *on_roster)
            self.assertEqual((log, printed.split("\nHINDSIGHT")[0]), expected[len(on_roster)])
            self.assertIn("None of these weeks has finished yet", printed)

    def test_hindsight_runs_only_after_the_recommendation(self):
        steps = []
        real_process, real_look = demo.process_alert, demo.look_back

        def process(*args, **kwargs):
            log = real_process(*args, **kwargs)
            steps.append(("recommended", json.dumps(log, default=str)))
            return log

        def look(alert, found):
            before = json.dumps(found["outcome"]["weeks"])
            result = real_look(alert, found)
            self.assertEqual(json.dumps(found["outcome"]["weeks"]), before)
            steps.append(("hindsight", None))
            return result

        with patch.object(demo, "process_alert", process), patch.object(demo, "look_back", look):
            _, log, _ = self.run_demo()
        self.assertEqual([name for name, _ in steps], ["recommended", "hindsight"])
        self.assertEqual(json.loads(steps[0][1])["message"], log["message"])

    def test_real_files_are_unchanged_and_the_log_says_demo(self):
        real = [ROSTER, SETTINGS, AVAILABLE]
        before = [fingerprint(path) for path in real]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        database = Path(folder.name) / "log.duckdb"
        _, log, _ = self.run_demo("--include-on-roster")
        alerts_log.save_run(**log, database=database)
        alerts_log.save_run(log["alert"], database=database)
        self.assertEqual([fingerprint(path) for path in real], before)
        with duckdb.connect(str(database)) as connection:
            rows = connection.execute("select demo, league from alerts_log order by demo").fetchall()
        self.assertEqual(rows, [(False, None), (True, "Demo League")])

    def test_notify_sends_every_verdict_with_the_news(self):
        sent = []

        def fake_send(message, topic):
            sent.append(message)
            return True, "sent"

        with (
            patch.object(demo, "send_message", fake_send),
            patch.object(demo, "get_topic", lambda: "made-up-topic"),
        ):
            verdicts = set()
            # These two scenarios give a NO and a YES.
            for seed, event in ((1, "did_not_practice"), (42, "injured_reserve")):
                row, log, _ = self.run_demo("--event", event, "--notify", seed=seed)
                verdicts.add(row["verdict"])
                self.assertEqual((log["notified"], log["delivery"]), (True, "sent"))
                self.assertTrue(sent[-1]["title"].startswith(f"DEMO - {row['verdict']}"))
                self.assertTrue(sent[-1]["body"].startswith(f"Fake news: {log['alert']['body']}\n"))
        self.assertEqual((len(sent), verdicts), (2, {"NO", "YES"}))
        self.assertEqual(sent[0]["title"], "DEMO - NO: No move recommended")
        self.assertIn("Add ", sent[1]["title"])

    def test_no_title_replaces_whatever_claude_wrote(self):
        def claude_names_a_move(result, names):
            message = {"title": "NO: add Someone, drop Other", "body": "Body", "detail": "Detail"}
            return message, "llm", None

        with patch.object(main, "write_message", claude_names_a_move):
            row, log, _ = self.run_demo("--event", "did_not_practice", seed=1)
        self.assertEqual(row["verdict"], "NO")
        self.assertEqual(log["message"]["title"], "DEMO - NO: No move recommended")

    def test_my_roster_uses_real_players_and_leaves_the_files_alone(self):
        real = [ROSTER, SETTINGS, AVAILABLE]
        before = [fingerprint(path) for path in real]
        lines = [
            line for line in recommend.read_lines(ROSTER, recommend.ROSTER_COLUMNS)
            if line["position"] in candidates.POSITIONS
        ]  # fmt: skip
        on_ir = {line["player_name"] for line in lines if line["slot"].lower() == "ir"}
        for extra in ([], ["--include-on-roster"]):
            for seed in range(4):
                scenario = self.pick("--my-roster", *extra, seed=seed)
                mine = scenario["league"]["mine"]
                self.assertEqual(
                    [(slot, candidates.normalize_name(row["player_name"])) for slot, row in mine],
                    [(line["slot"].lower(), candidates.normalize_name(line["player_name"]))
                     for line in lines],
                )  # fmt: skip
                my_ids = {row["player_id"] for _, row in mine}
                self.assertEqual(scenario["news"]["player_id"] in my_ids, scenario["on_roster"])
                self.assertNotIn(scenario["news"]["player_name"], on_ir)
                if extra:
                    self.assertTrue(scenario["on_roster"])
            _, log, printed = self.run_demo("--my-roster", *extra, "--week", "16")
            self.assertEqual(log["status"], "done", log.get("note"))
            self.assertEqual(log["league"], recommend.load_settings()["league_name"])
            self.assertTrue(log["demo"] and log["result"]["demo"]["my_roster"])
            self.assertIn("My real roster", printed)
        self.assertEqual([fingerprint(path) for path in real], before)
        self.assertEqual(self.pick("--my-roster"), self.pick("--my-roster"))

    def test_right_and_wrong_verdicts(self):
        cutoffs = {"yes_average": 2.0, "maybe_average": 1.0, "maybe_single_week": 2.0}
        cases = [
            ("YES", None, [2, 2], True), ("YES", None, [1, 2], False),
            ("MAYBE", None, [1, 1], True), ("MAYBE", None, [0, 1], False),
            ("MAYBE", "only if you need help in Week 9", [-3, 2], True),
            ("NO", None, [0, 1], True), ("NO", None, [1, 1], False),
        ]  # fmt: skip
        for verdict, note, gains, expected in cases:
            result = hindsight.was_right(verdict, note, dict(enumerate(gains)), cutoffs)
            self.assertEqual(result, expected, (verdict, gains))

    def test_rewording_cannot_add_facts(self):
        body = "Joe Star is out 4-6 weeks"
        names = {"joe star", "other guy"}
        demo.check_rewording("Joe Star will miss 4-6 weeks", body, "Joe Star", names)
        for text in ("", "Star is out 4-6 weeks", "Joe Star is out 6 weeks",
                     "Texans RB Joe Star is out 4-6 weeks",
                     "Joe Star is out 4-6 weeks, so Other Guy starts"):  # fmt: skip
            with self.assertRaises(demo.DemoError):
                demo.check_rewording(text, body, "Joe Star", names)


if __name__ == "__main__":
    unittest.main()
