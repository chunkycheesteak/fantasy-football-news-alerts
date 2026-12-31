"""Check the add/drop rules with made-up players and projections."""

import unittest

from recommend import best_lineup, best_option, decide, parse_weeks, recommend, zero_absences

CUTOFFS = {"yes_average": 2.0, "maybe_average": 1.0, "maybe_single_week": 2.0}
WEEKS = [14, 15, 16, 17]


def league(bench=1, **slots):
    return {
        "starting_slots": {**dict.fromkeys(["QB", "RB", "WR", "TE", "FLEX", "SUPERFLEX"], 0), **slots},
        "flex_eligible": ["RB", "WR", "TE"],
        "superflex_eligible": ["QB", "RB", "WR", "TE"],
        "bench_size": bench,
        "ir_slots": 1,
    }


def player(name, position="RB", slot="bench"):
    return {
        "player_id": name,
        "player_name": name,
        "position": position,
        "slot": slot,
        "roster_status": "ACT",
        "out_weeks": set(),
    }


def by_week(*points):
    return dict(zip(WEEKS, points))


def add_with_gains(*gains):
    """Add a back who beats a 10-point starter by these amounts, then return the verdict."""
    players = [player("Starter", slot="starter"), player("Backup")]
    points = {
        "Starter": by_week(10, 10, 10, 10),
        "Backup": by_week(1, 1, 1, 1),
        "New": by_week(*(10 + gain for gain in gains)),
    }
    option = best_option(player("New"), players, 0, points, WEEKS, league(RB=1))
    return option, *decide(option["gains"], CUTOFFS)


class VerdictTests(unittest.TestCase):
    def test_average_of_2_is_yes(self):
        option, verdict, note = add_with_gains(2.0, 2.0, 2.0, 2.0)
        self.assertAlmostEqual(option["average"], 2.0)
        self.assertEqual((verdict, note), ("YES", None))

    def test_average_of_2_survives_decimal_error(self):
        option, verdict, _ = add_with_gains(0.1, 0.2, 3.3, 4.4)
        self.assertAlmostEqual(option["average"], 2.0)
        self.assertEqual(verdict, "YES")

    def test_average_of_1_99_is_maybe(self):
        option, verdict, note = add_with_gains(1.99, 1.99, 1.99, 1.99)
        self.assertAlmostEqual(option["average"], 1.99)
        self.assertEqual((verdict, note), ("MAYBE", None))

    def test_average_of_1_is_maybe(self):
        self.assertEqual(add_with_gains(1.0, 1.0, 1.0, 1.0)[1:], ("MAYBE", None))

    def test_one_big_later_week_is_maybe_and_named(self):
        gains = by_week(0, -0.5, 0, 2.5)
        self.assertEqual(sum(gains.values()) / 4, 0.5)
        self.assertEqual(decide(gains, CUTOFFS), ("MAYBE", "only if you need help in Week 17"))

    def test_big_next_week_is_a_win_now_move(self):
        verdict, note = decide(by_week(2.5, -0.5, 0, 0), CUTOFFS)
        self.assertEqual((verdict, note), ("MAYBE", "only if you need help in Week 14, a win-now move"))

    def test_big_weeks_now_and_later_are_not_win_now(self):
        _, note = decide(by_week(2.0, -0.5, -0.5, 2.0), CUTOFFS)
        self.assertEqual(note, "only if you need help in Weeks 14, 17")

    def test_best_week_of_1_9_is_no(self):
        gains = by_week(1.9, 0.1, 0, 0)
        self.assertEqual(sum(gains.values()) / 4, 0.5)
        self.assertEqual(decide(gains, CUTOFFS), ("NO", None))


class DropTests(unittest.TestCase):
    def test_open_spot_means_no_drop(self):
        players = [player("Starter", slot="starter")]
        points = {"Starter": by_week(10, 10, 10, 10), "New": by_week(12, 12, 12, 12)}
        option = best_option(player("New"), players, 1, points, WEEKS, league(RB=1))
        self.assertIsNone(option["drop"])
        self.assertAlmostEqual(option["average"], 2.0)

    def test_starter_can_be_the_best_drop(self):
        # The bench receiver covers a bye, so the weak starting back is the better drop.
        players = [
            player("Weak RB", slot="starter"),
            player("Star WR", "WR", "starter"),
            player("Bench WR", "WR"),
        ]
        points = {
            "Weak RB": by_week(5, 5, 5, 5),
            "Star WR": by_week(15, 0, 15, 15),
            "Bench WR": by_week(8, 8, 8, 8),
            "New": by_week(9, 9, 9, 9),
        }
        option = best_option(player("New"), players, 0, points, WEEKS, league(RB=1, WR=1))
        self.assertEqual(option["drop"]["player_name"], "Weak RB")
        self.assertAlmostEqual(option["average"], 4.0)

    def test_ir_player_is_never_dropped(self):
        players = [player("Hurt", slot="ir"), player("Starter", slot="starter")]
        points = {
            "Hurt": by_week(0, 0, 0, 0),
            "Starter": by_week(10, 10, 10, 10),
            "New": by_week(1, 1, 1, 1),
        }
        option = best_option(player("New"), players, 0, points, WEEKS, league(bench=0, RB=1))
        self.assertEqual(option["drop"]["player_name"], "Starter")
        self.assertAlmostEqual(option["average"], -9.0)

    def test_equal_averages_use_the_biggest_week(self):
        # Dropping either back costs 4 points in all, but in different weeks.
        players = [player("Even"), player("Spiky")]
        points = {
            "Even": by_week(1, 1, 1, 1),
            "Spiky": by_week(4, 0, 0, 0),
            "New": by_week(6, 6, 6, 6),
        }
        option = best_option(player("New"), players, 0, points, WEEKS, league(bench=0, RB=2))
        self.assertEqual(option["drop"]["player_name"], "Spiky")
        self.assertEqual(max(option["gains"].values()), 6)


class LineupTests(unittest.TestCase):
    def test_flex_and_superflex_take_the_best_left_over(self):
        players = [player("QB1", "QB"), player("QB2", "QB"), player("RB1"), player("RB2"), player("WR1", "WR")]
        amounts = {"QB1": 20, "QB2": 16, "RB1": 15, "RB2": 9, "WR1": 11}
        points = {name: {14: amount} for name, amount in amounts.items()}
        lineup, total = best_lineup(players, points, 14, league(QB=1, RB=1, FLEX=1, SUPERFLEX=1))
        self.assertEqual(
            [(slot, starter["player_name"]) for slot, starter in lineup],
            [("QB", "QB1"), ("RB", "RB1"), ("FLEX", "WR1"), ("SUPERFLEX", "QB2")],
        )
        self.assertEqual(total, 62)

    def test_ir_and_out_players_score_0(self):
        out = {**player("Out"), "out_weeks": parse_weeks("14-15")}
        points = {"Out": by_week(9, 9, 9, 9), "Hurt": by_week(9, 9, 9, 9)}
        zeroed, _ = zero_absences([out, player("Hurt", slot="ir")], points, WEEKS)
        self.assertEqual(zeroed["Out"], by_week(0, 0, 9, 9))
        self.assertEqual(zeroed["Hurt"], by_week(0, 0, 0, 0))


class AvailabilityTests(unittest.TestCase):
    """Teammates are looked up in available_players.csv, so nothing is asked."""

    def recommend_for(self, available, skipped=()):
        teammate = {
            "player_id": "New", "player_name": "New", "position": "RB", "change": 5.0, "flags": [],
        }  # fmt: skip
        rows = [{**teammate, "week": week, "updated_points": 15.0} for week in WEEKS]
        news = [{"week": week, "updated_points": 0.0} for week in WEEKS]
        result = {
            "rows": rows, "news_rows": news, "team": {"news_player": {"player_id": "Hurt"}},
        }  # fmt: skip
        baseline = [
            {"player_id": "Starter", "week": week, "projected_points": 10.0, "expected_points": 10.0}
            for week in WEEKS
        ]
        mine = {
            "settings": league(RB=1), "cutoffs": CUTOFFS, "players": [player("Starter", slot="starter")],
            "open_spots": 0, "available": available, "skipped": list(skipped),
        }  # fmt: skip
        return recommend(mine, result, {"rows": baseline})

    def test_status_comes_from_the_file(self):
        new = {**player("New", slot="available"), "available": "available"}
        [row] = self.recommend_for({"New": new})["candidates"]
        self.assertEqual((row["available"], row["verdict"]), ("available", "YES"))
        self.assertAlmostEqual(row["average"], 5.0)

    def test_out_weeks_from_the_file_count(self):
        new = {**player("New", slot="available"), "available": "available", "out_weeks": {14}}
        [row] = self.recommend_for({"New": new})["candidates"]
        self.assertNotAlmostEqual(row["gains"][14], 5.0)

    def test_player_missing_from_the_file_is_not_recommended(self):
        result = self.recommend_for({})
        self.assertEqual((result["candidates"], result["unavailable"]), ([], ["New"]))

    def test_skipped_line_is_explained(self):
        problem = "New (RB): status 'maybe' should be available, free_agent or waivers"
        self.assertEqual(self.recommend_for({}, [problem])["unavailable"], [problem])


if __name__ == "__main__":
    unittest.main()
