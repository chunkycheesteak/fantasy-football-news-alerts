"""Check the moves for an injured player on your own roster, with made-up data."""

import io
import unittest
from contextlib import redirect_stdout

from recommend import best_option, decide, explain
from roster_moves import best_move, build_pool, can_move_to_ir, load_pool_sizes, print_roster_moves
from test_recommend import CUTOFFS, WEEKS, by_week, league, player


def available(name, position="RB", points=5.0, status="free agent"):
    return {**player(name, position, "available"), "team": "XXX", "available": status, "points": points}


def pool_for(news_position, players, teammates=(), superflex=0):
    settings = league(SUPERFLEX=superflex)
    points = {p["player_id"]: by_week(*[p["points"]] * 4) for p in players}
    sizes = load_pool_sizes(news_position, settings)
    return build_pool(news_position, players, set(teammates), points, WEEKS, settings, sizes)


def many_players():
    """Twenty-five available players at each position, RB1 being the best RB."""
    return [
        available(f"{position}{rank}", position, 30 - rank)
        for position in ("QB", "RB", "WR", "TE")
        for rank in range(1, 26)
    ]


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.hurt = player("Hurt", slot="starter")
        self.players = [self.hurt, player("Backup")]
        self.points = {
            "Hurt": by_week(0, 0, 0, 12),
            "Backup": by_week(4, 4, 4, 4),
            "New": by_week(9, 9, 9, 9),
        }
        self.settings = league(RB=2)

    def test_ir_move_is_chosen_when_it_beats_every_drop(self):
        args = (self.players, 0, self.points, WEEKS, self.settings)
        move = best_move(player("New"), self.hurt, True, *args)
        drop = best_option(player("New"), *args)
        self.assertEqual(move["action"], "nobody (move Hurt to IR)")
        self.assertIsNone(move["drop"])
        self.assertGreater(move["average"], drop["average"])

    def test_injured_player_himself_can_be_dropped(self):
        points = {**self.points, "Hurt": by_week(0, 0, 0, 0)}
        move = best_move(player("New"), self.hurt, False, self.players, 0, points, WEEKS, self.settings)
        self.assertEqual(move["drop"]["player_name"], "Hurt")
        self.assertAlmostEqual(move["average"], 9.0)

    def test_open_spot_needs_no_drop(self):
        move = best_move(
            player("New"), self.hurt, False, self.players, 1, self.points, WEEKS, self.settings
        )
        self.assertIsNone(move["drop"])
        self.assertNotIn("action", move)

    def test_ir_needs_an_eligible_status_and_an_open_slot(self):
        settings = {**self.settings, "ir_eligible_statuses": ["IR", "Out"]}
        full = [*self.players, player("Other", slot="ir")]
        self.assertTrue(can_move_to_ir(self.hurt, "IR", self.players, settings))
        self.assertTrue(can_move_to_ir(self.hurt, "Out", self.players, settings))
        self.assertFalse(can_move_to_ir(self.hurt, None, self.players, settings))
        self.assertFalse(can_move_to_ir(self.hurt, "IR", full, settings))
        only_ir = {**settings, "ir_eligible_statuses": ["IR"]}
        self.assertFalse(can_move_to_ir(self.hurt, "Out", self.players, only_ir))

    def test_non_teammate_on_waivers_can_be_the_top_move(self):
        choices = [
            available("Teammate", points=7.0),
            available("Stranger", points=11.0, status="waivers"),
        ]
        pool = pool_for("RB", choices, teammates=["Teammate"])
        points = {**self.points, "Hurt": by_week(0, 0, 0, 0)}
        points.update({p["player_id"]: by_week(*[p["points"]] * 4) for p in choices})
        moves = []
        for candidate in pool:
            option = best_move(candidate, self.hurt, False, self.players, 0, points, WEEKS, self.settings)
            verdict, note = decide(option["gains"], CUTOFFS)
            reason = explain(option, WEEKS)
            moves.append(
                {**candidate, **option, "verdict": verdict, "note": note, "reason": reason, "flags": []}
            )
        moves.sort(key=lambda row: -row["average"])
        self.assertEqual(moves[0]["player_name"], "Stranger")
        self.assertEqual(moves[0]["why"], ["top RB"])

        output = io.StringIO()
        with redirect_stdout(output):
            print_roster_moves(
                {
                    "news_player": self.hurt,
                    "status": "IR",
                    "to_ir": False,
                    "may_return": False,
                    "open_spots": 0,
                    "weeks": WEEKS,
                    "notes": [],
                    "skipped": [],
                    "unavailable": [],
                    "loss": {week: (20.0, 10.0) for week in WEEKS},
                    "pool": pool,
                    "moves": moves,
                }
            )
        self.assertIn("Add:          Stranger (RB, waivers)", output.getvalue())
        self.assertIn("Drop:         Hurt (RB)", output.getvalue())


class PoolTests(unittest.TestCase):
    def names(self, pool):
        return [row["player_name"] for row in pool]

    def test_rb_pool_is_ten_ranked_players_plus_teammates(self):
        pool = pool_for("RB", many_players(), teammates=["RB2", "WR1", "TE24"])
        names = self.names(pool)
        self.assertEqual(len(names), len(set(names)))
        ranked = [row for row in pool if row["why"] != ["affected teammate"]]
        self.assertEqual(len(ranked), 10)
        self.assertEqual(names[:5], ["RB1", "RB2", "RB3", "RB4", "RB5"])
        self.assertEqual(len(pool), 11)
        why = {row["player_name"]: row["why"] for row in pool}
        self.assertEqual(why["RB2"], ["top RB", "affected teammate"])
        self.assertEqual(why["WR1"], ["top flex", "affected teammate"])
        self.assertEqual(why["TE24"], ["affected teammate"])

    def test_qb_without_superflex_gives_only_qbs_and_teammates(self):
        pool = pool_for("QB", many_players(), teammates=["WR9"])
        self.assertEqual(self.names(pool), ["QB1", "QB2", "QB3", "QB4", "QB5", "WR9"])

    def test_qb_with_superflex_adds_flex_players(self):
        pool = pool_for("QB", many_players(), superflex=1)
        self.assertEqual([row["why"] for row in pool], [["top QB"]] * 5 + [["top flex"]] * 5)

    def test_teammate_ranked_20th_is_still_included(self):
        pool = pool_for("RB", many_players(), teammates=["RB20"])
        self.assertEqual(pool[-1]["player_name"], "RB20")
        self.assertEqual(pool[-1]["why"], ["affected teammate"])

    def test_players_out_every_week_are_left_out(self):
        players = many_players()
        players[25]["roster_status"] = "RES"  # RB1
        players[26]["out_weeks"] = set(WEEKS)  # RB2
        players[27]["out_weeks"] = {14}  # RB3
        names = self.names(pool_for("RB", players))
        self.assertNotIn("RB1", names)
        self.assertNotIn("RB2", names)
        self.assertIn("RB3", names)


if __name__ == "__main__":
    unittest.main()
