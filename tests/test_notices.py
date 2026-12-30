import unittest
from unittest.mock import patch

from src.ui import notices


class NoticeRulesTest(unittest.TestCase):
    def send(self, store, message="msg", **kwargs):
        with patch.object(notices, "_storage", return_value=store), patch.object(notices, "_show") as show:
            notices.notify(message, **kwargs)
        return show.call_args.kwargs

    def test_timing_and_ok_button_by_type(self):
        expected = {"positive": 6000, "info": 10000, None: 10000, "warning": 0, "negative": 0}
        for kind, timeout in expected.items():
            sent = self.send({}, type=kind)
            self.assertEqual(sent["timeout"], timeout, kind)
            colour = "black" if kind == "warning" else "white"
            self.assertEqual(sent["actions"], [{"label": "OK", "color": colour}])

    def test_check_results_stay_unless_green(self):
        self.assertEqual(self.send({}, type="positive", persist=True)["timeout"], 10000)
        self.assertEqual(self.send({}, type="info", persist=True)["timeout"], 0)
        self.assertNotIn("persist", self.send({}, persist=True))

    def test_keep_all_stays_until_dismissed(self):
        store = {notices.KEEP_ALL_KEY: True}
        self.assertEqual(self.send(store, type="positive")["timeout"], 0)
        self.assertEqual(self.send(store, type="positive", persist=True)["timeout"], 0)

    def test_history_is_newest_first_capped_and_counts_problems(self):
        store = {}
        for number in range(notices.HISTORY_LIMIT + 2):
            self.send(store, str(number), type="positive")
        self.send(store, "careful", type="warning")
        self.send(store, "broken", type="negative")

        history = store[notices.HISTORY_KEY]
        self.assertEqual(len(history), notices.HISTORY_LIMIT)
        self.assertEqual([entry["message"] for entry in history[:2]], ["broken", "careful"])
        self.assertEqual(store[notices.UNREAD_KEY], 2)

    def test_still_shows_outside_a_page(self):
        with patch.object(notices, "_show") as show:
            notices.notify("background", type="positive")
        self.assertEqual(show.call_args.kwargs["timeout"], 6000)


if __name__ == "__main__":
    unittest.main()
