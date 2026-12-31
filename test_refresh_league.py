"""Check the league refresh with made-up players, in a temporary folder."""

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import refresh_league
from recommend import RecommendError
from refresh_league import RefreshError, compare_settings, describe_age, refresh

SETTINGS = {
    "league_name": "Test League",
    "starting_slots": {"QB": 0, "RB": 1, "WR": 0, "TE": 0, "FLEX": 1, "SUPERFLEX": 0, "K": 0, "DEF": 1},
    "bench_size": 1,
    "ir_slots": 1,
}
OLD_ROSTER = "player_name,position,team,slot,out_weeks\nMy Starter,RB,AAA,starter,15\n"
OLD_AVAILABLE = "player_name,position,team,status,out_weeks\nFree Back,RB,CCC,waivers,16\n"


def nfl(number, name, position="RB", status="ACT", team="AAA"):
    return {"player_id": f"nfl{number}", "player_name": name, "position": position, "team": team,
            "roster_status": status, "week": 16}  # fmt: skip


NFL = [
    nfl(1, "My Starter"), nfl(2, "My Bench Jr."), nfl(3, "Hurt Guy", "WR"), nfl(4, "Rival Back"),
    nfl(5, "Free Back", team="CCC"), nfl(6, "Free End", "TE"), nfl(7, "Cut Back", status="CUT"),
]  # fmt: skip
MAPPING = {"101": "nfl1", "102": "nfl2", "103": "nfl3"}


def mine(fp_id, name, position="RB", **extra):
    return {"fp_id": fp_id, "player_name": name, "player_pos": position, **extra}


class RefreshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        downloads = self.folder / "league"
        downloads.mkdir()
        self.roster, self.available = self.folder / "roster.csv", self.folder / "available.csv"
        self.roster.write_text(OLD_ROSTER, "utf-8")
        self.available.write_text(OLD_AVAILABLE, "utf-8")
        changes = {
            "ROSTER": self.roster, "AVAILABLE": self.available, "DOWNLOADS": downloads,
            "BACKUPS": downloads / "backups", "LAST_REFRESH": downloads / "last_refresh.txt",
            "load_settings": lambda: SETTINGS, "load_nfl": lambda now: (NFL, MAPPING, {"nfl6": 5}),
        }  # fmt: skip
        for name, value in changes.items():
            patcher = patch.object(refresh_league, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.starters = {
            "league_key": "key",
            "raw_payload": {"name": "Test League"},
            "starters": [mine("101", "My Starter"), mine("900", "Some Defense", "DST")],
            "bench": [mine("102", "My Bench"), mine("103", "Hurt Guy", "WR", reserve_slot="IR")],
        }
        self.rosters = {
            "league_key": "key",
            "teams": [
                {"team_name": "Me", "is_user_team": True,
                 "roster": {"RB": ["My Starter", "My Bench"], "WR": ["Hurt Guy"], "DST": ["Some Defense"]}},
                {"team_name": "Rival", "is_user_team": False, "roster": {"RB": ["Rival Back"]}},
            ],
        }  # fmt: skip

    def run_refresh(self):
        settings = {"roster_positions": [{"type": "RB", "count": 1}], "n_teams": 2}
        replies = {"starters": self.starters, "rosters": self.rosters, "settings": settings}
        for name, reply in replies.items():
            (self.folder / "league" / f"{name}.json").write_text(json.dumps(reply), "utf-8")
        return refresh()

    def assert_refused(self, reason, error=RefreshError):
        with self.assertRaisesRegex(error, reason):
            self.run_refresh()
        self.assertEqual(self.roster.read_text("utf-8"), OLD_ROSTER)
        self.assertEqual(self.available.read_text("utf-8"), OLD_AVAILABLE)
        self.assertEqual(list(self.folder.glob("*.new")), [])

    def test_files_are_replaced_and_backed_up(self):
        self.run_refresh()
        self.assertEqual(
            self.roster.read_text("utf-8").splitlines()[1:],
            ["My Starter,RB,AAA,starter,15", "My Bench Jr.,RB,AAA,bench,", "Hurt Guy,WR,AAA,IR,"],
        )
        self.assertEqual(
            self.available.read_text("utf-8").splitlines()[1:],
            ["Free Back,RB,CCC,available,16", "Free End,TE,AAA,available,"],
        )
        backups = sorted((self.folder / "league" / "backups").glob("*.csv"))
        self.assertEqual([path.read_text("utf-8") for path in backups], [OLD_AVAILABLE, OLD_ROSTER])

    def test_unknown_player_on_another_team(self):
        self.rosters["teams"][1]["roster"]["RB"] = ["Rivall Back"]
        self.assert_refused("Rivall Back")

    def test_wrong_id_for_my_player(self):
        self.starters["starters"][0]["fp_id"] = "103"
        self.assert_refused("ID is Hurt Guy's")

    def test_missing_player_or_team(self):
        self.starters["bench"].pop()
        self.assert_refused("are different")
        self.rosters["teams"].pop()
        self.assert_refused("1 of 2 teams")

    def test_wrong_league(self):
        self.starters["raw_payload"]["name"] = "Other League"
        self.assert_refused("This is Other League")

    def test_roster_that_main_would_reject(self):
        self.starters["bench"][0]["reserve_slot"] = "IR"
        self.assert_refused("IR", RecommendError)

    def test_different_settings_are_reported(self):
        slots = [{"type": "RB", "count": 2}, {"type": "WR+RB+TE", "count": 1},
                 {"type": "DST", "count": 1}, {"type": "BN", "count": 1}]  # fmt: skip
        differences = compare_settings({"roster_positions": slots}, SETTINGS)
        self.assertEqual(len(differences), 1)
        self.assertTrue(differences[0].startswith("RB: FantasyPros has 2"))

    def test_age_warning(self):
        self.assertIn("never been refreshed", describe_age())
        self.run_refresh()
        now = datetime.now(UTC)
        self.assertNotIn("Warning", describe_age(now + timedelta(hours=23)))
        self.assertIn("Warning", describe_age(now + timedelta(hours=25)))


if __name__ == "__main__":
    unittest.main()
