"""The sitting Fed Chair (2026-12-09: Pre-Market and the Wrap called Powell the Chair)."""
import unittest

from mwtc import config
from mwtc.report import generator, prompt
from mwtc.sources import fmp


class FedChair(unittest.TestCase):
    def test_prompt_names_the_sitting_chair(self):
        self.assertIn(f"The Federal Reserve Chair is {config.FED_CHAIR}.", prompt.SYSTEM)
        self.assertNotIn("{fed_chair}", prompt.SYSTEM)

    def test_feed_event_names_the_sitting_chair(self):
        row = fmp._current_chair({"date": "2026-12-09", "event": "Fed Chair Powell Press Conference"})
        self.assertEqual(row["event"], "Fed Chair Warsh Press Conference")
        self.assertEqual(fmp._current_chair({"event": "Fed Interest Rate Decision"})["event"], "Fed Interest Rate Decision")
        self.assertEqual(fmp._current_chair({"date": "x"}), {"date": "x"})

    def test_former_chair_in_visible_text_is_found(self):
        self.assertEqual(generator.former_chairs("<p>Watch <b>Powell</b>'s tone at 2:30.</p>"), ["Powell"])
        self.assertEqual(generator.former_chairs('<p>Chair Warsh speaks.</p><script>var Powell=1</script>'), [])


if __name__ == "__main__":
    unittest.main()
