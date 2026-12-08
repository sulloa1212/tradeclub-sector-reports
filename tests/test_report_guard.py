"""Runs report.yml's 'already built?' guard in bash against a fake clock and site.

2026-12-08: GitHub fired the 3:30 PM backup at 12:43 AM ET; it built a "Dec 8"
Gap Scout from overnight data, which would have made the 9:00 AM run skip.
"""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "report.yml"

# `date` stand-in: the guard asks for %F, %-H and %H:%M in ET, and %H in UTC.
SHIM = """#!/bin/sh
case "$*" in
  *"-u +%H"*) echo "$FAKE_UTC_H" ;;
  *"+%-H"*) echo "$FAKE_ET_H" ;;
  *"+%H:%M"*) echo "$FAKE_ET_H:43" ;;
  *"+%F"*) echo "$FAKE_DATE" ;;
  *) /bin/date "$@" ;;
esac
"""


def guard_script() -> str:
    steps = yaml.safe_load(WF.read_text())["jobs"]["report"]["steps"]
    return next(s for s in steps if s.get("id") == "guard")["run"]


class Guard(unittest.TestCase):
    def run_guard(self, event, et_h, utc_h, pages=None):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "bin").mkdir()
            (d / "bin" / "date").write_text(SHIM)
            (d / "bin" / "date").chmod(stat.S_IRWXU)
            (d / "site" / "gap-risk").mkdir(parents=True)
            for name, stamp in (pages or {}).items():
                (d / "site" / "gap-risk" / name).write_text(f"<h1>Gap Scout</h1><span>{stamp}</span>")
            out = d / "out"
            env = {**os.environ, "PATH": f"{d / 'bin'}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out),
                   "GITHUB_EVENT_NAME": event, "GITHUB_REF_NAME": "main", "REPORTS_IN": "gap-risk",
                   "SLUG_IN": "", "FORCE_IN": "false", "PREVIEW_IN": "false", "WINDOW_IN": "",
                   "FAKE_DATE": "2026-12-08", "FAKE_ET_H": str(et_h), "FAKE_UTC_H": str(utc_h)}
            r = subprocess.run(["bash", "-e", "-c", guard_script()], cwd=d, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return "already_built=true" in out.read_text(), r.stdout

    def test_backup_after_midnight_does_nothing(self):
        built, log = self.run_guard("schedule", et_h=0, utc_h=5)
        self.assertTrue(built)
        self.assertIn("yesterday's slot", log)

    def test_nine_am_run_rebuilds_over_an_overnight_page(self):
        built, log = self.run_guard("workflow_dispatch", et_h=9, utc_h=14,
                                    pages={"2026-12-08.html": "~12:43 AM ET"})
        self.assertFalse(built)
        self.assertIn("overnight edition", log)

    def test_nine_am_edition_still_counts(self):
        built, _ = self.run_guard("workflow_dispatch", et_h=10, utc_h=15,
                                  pages={"2026-12-08.html": "~9:02 AM ET"})
        self.assertTrue(built)

    def test_daytime_backup_still_works(self):
        self.assertFalse(self.run_guard("schedule", et_h=12, utc_h=17)[0])          # nothing built yet → build
        self.assertTrue(self.run_guard("schedule", et_h=15, utc_h=20,
                                       pages={"2026-12-08.html": "~2:01 PM ET"})[0])  # PM edition exists → skip


if __name__ == "__main__":
    unittest.main()
