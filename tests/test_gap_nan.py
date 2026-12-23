"""Gap Scout never prints 'nan' (2026-12-23)."""
import os
import subprocess
import unittest
from pathlib import Path

import yaml

import gap_engine
import page_check

ROOT = Path(__file__).resolve().parents[1]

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
        self.assertEqual(page_check.nan_count("<b>nan</b> (+nan%) <script>if(x==='nan'){}</script>"), 2)
        self.assertEqual(page_check.nan_count("<p>financing, NAN fund</p>"), 0)
        with self.assertRaises(ValueError):
            page_check.require_numbers("<td>±nan pts</td>")


class FailureAlert(unittest.TestCase):
    def test_every_report_workflow_ends_with_the_alert(self):
        for name in ("report", "mwtc", "brief"):
            wf = yaml.safe_load((ROOT / ".github" / "workflows" / f"{name}.yml").read_text())
            step = list(wf["jobs"].values())[0]["steps"][-1]
            self.assertIn("failure_alert.sh", step["run"])
            self.assertTrue(step["if"].startswith("failure() && inputs.preview != true"))

    def test_alert_without_credentials_is_quiet(self):
        r = subprocess.run(["bash", str(ROOT / ".github" / "failure_alert.sh"), "Gap Scout"],
                           capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "no Telegram credentials"))


if __name__ == "__main__":
    unittest.main()
