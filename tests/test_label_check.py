import os
import types
import unittest
from unittest import mock

import brief
from label_check import label_problems


def ev(event, consensus, actual):
    return {"time": "8:30 AM", "event": event, "importance": "", "consensus": consensus, "actual": actual,
            "status": "released", "source": "pre-market"}


# 2026-12-23, as the Brief had it.
FACTS = {
    "calendar": [
        ev("Core PCE Price Index YoY (Nov)", "3.4%", "3.4%"), ev("Core PCE Price Index MoM (Nov)", "0.2%", "0.2%"),
        ev("PCE Price Index YoY (Nov)", "3.7%", "3.8%"), ev("Durable Goods Orders MoM (Nov)", "–0.6%", "–1.6%"),
        ev("Durable Goods Ex-Defense MoM (Nov)", "+0.2%", "–2.1%"),
        ev("Non-Defense Goods Ex-Air (Nov)", "+0.6%", "–1.5%"),
        ev("Initial Jobless Claims (Dec/19)", "190K", "181K"),
        ev("MBA 30-Year Mortgage Rate (Dec/18)", "—", "7.32%"), ev("MBA Mortgage Applications (Dec/18)", "—", "–6.0%")],
    "board": [{"index": "NDX", "etf": "QQQ", "move": "±1.05%", "points": "291 pts", "lean": "50% down"},
              {"index": "SPX", "etf": "SPY", "move": "±0.51%", "points": "37 pts", "lean": "53% down"}],
    "earnings": [{"symbol": "CHWY", "eps": "EPS beat +106.0%", "reaction": "+18.6%"},
                 {"symbol": "MAMA", "eps": "EPS miss −154.1%", "reaction": "−18.8%"}],
}
BAD = ("Core PCE YoY for November came in at 3.8% against a consensus of 3.7%, while the MoM reading matched "
       "consensus at 0.2%; Core PCE YoY held at 3.4%, also in line. Durable Goods Orders MoM dropped –1.6% versus "
       "a –0.6% consensus, and Non-Defense Goods Ex-Air fell –1.5% against a +0.6% forecast. Initial Jobless "
       "Claims printed 181K, tighter than the 190K consensus.")
GOOD = ("Core PCE Price Index YoY for November came in at 3.4%, matching consensus, while the headline PCE Price "
        "Index YoY printed 3.8% against a 3.7% consensus. Durable Goods Orders MoM dropped –1.6% versus a –0.6% "
        "consensus, and Non-Defense Goods Ex-Air fell –1.5% against a +0.6% forecast. The pre-market setup carries "
        "a bearish lean, with NDX options pricing a ±1.05% move worth 291 pts.")


class Labels(unittest.TestCase):
    def ok(self, s):
        self.assertEqual(label_problems(s, FACTS), [])

    def bad(self, s, *parts):
        p = " | ".join(label_problems(s, FACTS))
        self.assertTrue(p, s)
        for x in parts:
            self.assertIn(x, p)

    def test_2026_12_23_paragraphs(self):
        self.bad(BAD, "3.8% is not Core PCE Price Index YoY", "it belongs to PCE Price Index YoY")
        self.assertEqual(len(label_problems(BAD, FACTS)), 2)       # 3.8 and 3.7, nothing else
        self.ok(GOOD)

    def test_actual_and_consensus_swapped(self):
        self.bad("PCE YoY came in at 3.7% against a consensus of 3.8%.")
        self.bad("Initial Jobless Claims printed 190K.")

    def test_yoy_and_mom_swapped(self):
        self.bad("Core PCE rose 3.4% month-over-month.")
        self.ok("Core PCE rose 0.2% month-over-month and 3.4% year-over-year.")

    def test_wrong_direction(self):
        self.bad("Durable Goods Orders came in at +1.6%.")
        self.ok("Durable Goods Orders fell 1.6%.")

    def test_number_of_something_else(self):
        self.bad("Core PCE YoY came in at 1.05%.")

    def test_short_forms(self):
        self.ok("Durable Goods Orders fell −1.6%, with the ex-defense reading dropping −2.1% against a +0.2% expected.")
        self.ok("PCE data showed 3.4% year-over-year on the core reading.")
        self.ok("The MBA 30-Year Mortgage Rate was 7.32%, with Applications down 6.0%.")

    def test_indexes(self):
        self.ok("NDX gap risk is High, with implied moves of ±1.05% for QQQ and ±0.51% for SPY.")
        self.ok("SPX sits at 53% down and NDX at 50% down.")
        self.bad("SPX is priced for ±1.05%.", "belongs to NDX")
        self.bad("NDX sits at 53% down.")

    def test_companies(self):
        self.ok("CHWY surged +18.6% on an EPS beat of +106.0%, while MAMA fell −18.8%.")
        self.bad("CHWY fell −18.8%.", "belongs to MAMA")

    def test_no_facts(self):
        self.assertEqual(label_problems(BAD, {}), [])
        self.assertEqual(label_problems(BAD, {"calendar": [{}], "board": [{"index": "NDX"}], "earnings": [{}]}), [])


class Wired(unittest.TestCase):
    def run_with(self, *replies):
        sent, left = [], list(replies)

        def create(**kw):
            sent.append(kw["messages"])
            return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=left.pop(0))])
        client = types.SimpleNamespace(messages=types.SimpleNamespace(create=create))
        fake = types.SimpleNamespace(Anthropic=lambda **kw: client)
        facts = dict(FACTS, built_at="9:05 AM ET", fresh={"gap-risk": True},
                     sidecars={"gap-risk": {"headline": "NDX extreme."}})
        with mock.patch.dict("sys.modules", {"anthropic": fake}), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}):
            return brief.big_picture(facts), sent

    def test_rewrite_is_asked_for_and_used(self):
        out, sent = self.run_with(BAD, GOOD)
        self.assertEqual(out, (GOOD, "ai"))
        self.assertIn("3.8% is not Core PCE", sent[1][-1]["content"])

    def test_wrong_twice_uses_code_paragraph(self):
        out, _ = self.run_with(BAD, BAD)
        self.assertEqual(out, ("NDX extreme.", "code"))


if __name__ == "__main__":
    unittest.main()
