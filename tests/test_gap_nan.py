"""Gap Scout never prints 'nan' (2026-12-23)."""
import unittest

import gap_engine

NAN = float("nan")


class Nan(unittest.TestCase):
    def feed(self, lvl):
        return {k: dict(key=k, nm=k, vn="VIX", lvl=lvl, day=NAN, est=False, vol=16.0, vol_live=True,
                        fut_pct=NAN, above_sma20=False, above_sma50=False, ma_rising=True, mom5_pct=NAN)
                for k in gap_engine.BOARD_ORDER}

    def test_nan_level_counts_as_missing(self):
        ctx = gap_engine.run_context()
        self.assertEqual(gap_engine.compute(self.feed(NAN), ctx, tolerant=True), {})
        with self.assertRaises(ValueError):
            gap_engine.compute(self.feed(NAN), ctx)

    def test_nan_change_never_reaches_the_odds(self):
        IX = gap_engine.compute(self.feed(7318.07), gap_engine.run_context())
        self.assertNotIn("nan", repr(IX).lower())

    def test_nan_count_sees_text_not_scripts(self):
        self.assertEqual(gap_engine.nan_count("<b>nan</b> (+nan%) <script>if(x==='nan'){}</script>"), 2)
        self.assertEqual(gap_engine.nan_count("<p>financing, NAN fund</p>"), 0)


if __name__ == "__main__":
    unittest.main()
