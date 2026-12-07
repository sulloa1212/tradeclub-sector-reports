import datetime as dt
import unittest
from unittest import mock

from mwtc.report import earnings_claims as ec
from mwtc.report import generator as g

MON = dt.date(2026, 12, 7)          # the 2026-12-07 Pre-Market: NVDA "reports Tuesday" (it reported Nov 17)
CAL = [{"symbol": "AVGO", "date": "2026-12-09"}, {"symbol": "ADBE", "date": "2026-12-09"},
       {"symbol": "COST", "date": "2026-12-10"},
       {"symbol": "TOL", "date": "2026-12-07"}, {"symbol": "ORCL", "date": "2026-12-14"}]
SEC = {"NVDA": dt.date(2026, 11, 17)}


def page(*paras):
    return "<html><head><style>p{color:red}</style></head><body>" + "".join(f"<p>{p}</p>" for p in paras) + "</body></html>"


def problems(*paras, sec=SEC):
    with mock.patch.object(ec, "last_results_filing", side_effect=lambda s: sec.get(s)):
        return ec.problems(page(*paras), CAL, MON)


class Claims(unittest.TestCase):
    def test_finds_the_2026_12_07_shapes(self):
        found = {(c["symbol"], c["day"]) for c in ec.claims(page(
            "The complex is under pressure ahead of NVDA's earnings on Tuesday evening and Wednesday's FOMC decision.",
            "Risk: NVDA earnings Tuesday after close could gap the entire sector.",
            "Thu eve — COST earnings AMC.",
            "TOL reports after the close tonight."), MON)}
        self.assertEqual(found, {("NVDA", dt.date(2026, 12, 8)), ("COST", dt.date(2026, 12, 10)),
                                 ("TOL", dt.date(2026, 12, 7))})

    def test_past_results_are_not_claims(self):
        self.assertEqual(ec.claims(page(
            "INTU reported last night and beat on EPS.",
            "BJ beat by 34% and still traded down after its earnings.",
            "NVDA's earnings yesterday disappointed."), MON), [])

    def test_table_row_uses_the_row_day(self):
        html = "<table><tr><td>Tue Dec 8</td><td><b>NVDA Earnings (AMC)</b> · 10-Year Note Auction</td></tr></table>"
        self.assertEqual([(c["symbol"], c["day"]) for c in ec.claims(html, MON)], [("NVDA", dt.date(2026, 12, 8))])


class Problems(unittest.TestCase):
    def test_already_reported_per_sec(self):
        p = problems("Risk: NVDA earnings Tuesday after close could gap the entire sector.")
        self.assertEqual(len(p), 1)
        self.assertIn("NVDA", p[0])
        self.assertIn("Nov 17", p[0])

    def test_wrong_weekday_against_the_calendar(self):
        p = problems("AVGO reports Tuesday after the close.")
        self.assertEqual(len(p), 1)
        self.assertIn("Wed Dec 9", p[0])

    def test_right_day_and_named_day_pass(self):
        self.assertEqual(problems("AVGO and ADBE earnings Wednesday after close.",
                                  "Thu eve — COST earnings AMC.",
                                  "TOL reports after the close tonight."), [])

    def test_off_calendar_without_a_filing_is_only_logged(self):
        # The feeds can miss a small reporter; a full retry is not worth a guess.
        with self.assertLogs("mwtc.earnings_claims", "INFO") as logs:
            self.assertEqual(problems("ZZZ reports Thursday before the open.", sec={}), [])
        self.assertIn("ZZZ", logs.output[-1])

    def test_same_day_filing_is_todays_report(self):
        # DOCU 2026-12-03: "reports tonight", 8-K dated the same day — correct.
        self.assertEqual(problems("DOCU reports tonight after the close.", sec={"DOCU": MON}), [])

    def test_older_quarter_filing_is_not_this_quarter(self):
        # AZO filed Sep 22 and reported again Dec 8: 76 days is the previous quarter.
        self.assertEqual(problems("AZO reports Tuesday before the open.", sec={"AZO": dt.date(2026, 9, 22)}), [])

    def test_caps_words_are_not_tickers(self):
        self.assertEqual(ec.claims(page("Do NOT buy calls into earnings tonight."), MON), [])


class Wiring(unittest.TestCase):
    def test_coverage_check_reports_it(self):
        data = {"earnings": {"calendar": CAL, "overnight_results": []}, "movers": {}, "report_date": "2026-12-07"}
        with mock.patch.object(ec, "last_results_filing", side_effect=lambda s: SEC.get(s)):
            gaps = g._coverage_gaps(page("Risk: NVDA earnings Tuesday after close."), data)
        self.assertTrue(any("NVDA" in x and "earnings" in x for x in gaps))

    def test_banner_names_each_claim(self):
        html = page("x")
        out = ec.add_banner(html, ["NVDA is not on the earnings calendar and already reported Nov 17"])
        self.assertIn("NVDA is not on the earnings calendar", out)
        self.assertLess(out.find("Earnings-date check"), out.find("<p>x</p>"))


if __name__ == "__main__":
    unittest.main()
