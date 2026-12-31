import unittest
from match_push import update, preferences, validate
from unittest.mock import patch


class MatchEvents(unittest.TestCase):
    def test_order(self):
        p = preferences(
            {
                "teams": [{"id": "929", "league": "ksa.1"}],
                "reminders": True,
                "goals": True,
            }
        )
        state = {}
        for phase, score, expected in [
            ("pre", 0, True),
            ("pre", 0, False),
            ("in", 0, True),
            ("in", 0, False),
            ("in", 1, True),
            ("in", 1, False),
            ("post", 1, True),
            ("post", 1, False),
            ("in", 2, False),
        ]:
            state, message = update(state, 100, phase, [score, 0], p, 20)
            self.assertEqual(bool(message), expected)

    def test_no_old_goals_or_disabled_events(self):
        prefs = dict(goals=False, reminders=False, highlights=False, en=False)
        state = {}
        for phase, score in [("in", 2), ("in", 3), ("post", 3)]:
            state, msg = update(state, 100, phase, [score, 1], prefs, 140)
            self.assertIsNone(msg)
        self.assertIsNone(
            update({}, 100, "in", [2, 0], dict(prefs, goals=True), 140)[1]
        )

    def test_only_supported(self):
        with self.assertRaises(ValueError):
            validate(dict(endpoint="https://example.com/wrong-endpoint"))
        with self.assertRaises(ValueError):
            preferences({"teams": [], "goals": True})
