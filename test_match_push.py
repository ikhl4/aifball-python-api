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

    @patch("match_push.requests.get")
    def test_single_day_and_cross_midnight(self, get):
        from datetime import datetime
        from unittest.mock import Mock
        import requests
        from match_push import matches

        start = datetime.fromisoformat("2027-01-01T00:05:00+00:00").timestamp()
        event = dict(id="12", date="2027-01-01T00:05Z",
                     status={"type": {"state": "pre", "name": "STATUS_SCHEDULED"}},
                     competitions=[{"competitors": [
                         {"homeAway": side, "team": {"id": side, "displayName": side}}
                         for side in ("home", "away")]}])
        reply = Mock()
        reply.json.return_value = {"events": [event, event]}
        get.return_value = reply
        self.assertEqual(len(list(matches("ksa.1", start-600))), 1)
        self.assertEqual([x.kwargs['params']['dates'] for x in get.call_args_list],
                         ["20261231", "20270101"])
        get.reset_mock()
        self.assertFalse(list(matches("ksa.1", start+36000)))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs['params']['dates'], "20270101")
        get.side_effect = [requests.Timeout(), reply]
        self.assertEqual(len(list(matches("ksa.1", start-600))), 1)
