import json
import unittest
from unittest import mock

import brief

GAP = """<h2>The Gap Board</h2><table class="board"><tr><th>Index (ETF)</th><th>Live</th><th>Day %</th><th>Impl</th><th>Lean</th><th>Dial</th><th>Levels</th></tr>
<tr><td><a href="#ndx"><b>NDX</b> <small>(QQQ)</small></a></td><td>27,087</td><td>+1.4%</td><td>&plusmn;1.06% <small>288p</small></td><td><b>54%</b> <small>down</small></td><td><span>Extreme</span></td><td>S 26,750 / 27,000 &middot; R 27,250 / 27,500</td></tr></table>"""

PM = """<section id="x"><div class="sec-title">Bottom Line — Morning Playbook</div>
<div class="kv-row"><span class="k">Bias</span><span class="v pos">Cautiously Bullish</span></div>
<div class="kv-row"><span class="k">Primary risk</span><span class="v neg">Fed hike priced for Dec 9</span></div></section>
<section id="e"><div class="sec-title">Economic Calendar — Today</div><table><tr><th>Time ET</th><th>Event</th><th>Consensus</th><th>Actual</th></tr>
<tr><td>8:30 AM</td><td>Core PCE</td><td>0.3%</td><td>0.4%</td></tr><tr><td>10:00 AM</td><td>ISM</td><td>49</td><td>awaiting</td></tr></table></section>
<section id="earn"><div class="sec-title">Earnings Calendar</div><h3>Reported Since Last Close</h3>
<p><b>AAA</b> — EPS (provider figure, may be adjusted) $1 vs est. $0.9: BEAT +11.1% · revenue $2B vs est. $2B: BEAT +1.0% · pre-market <b class="pos">+2.8%</b> at 8:40 AM ET</p>
<p><b>BBB</b> — EPS $1 vs est. $1.2: MISS -16.7% · revenue $1B vs est. $1B: MISS -2.0% · pre-market <b class="neg">−9.5%</b> at 8:35 AM ET</p>
<p><b>CCC</b> — EPS $1 vs est. $1: sources disagree — verify</p>
<p><b>DDD</b> — EPS $1 vs est. $0.5: BEAT +100% · revenue $1B vs est. $1B: BEAT +1% · pre-market reaction not available — verify live</p>
<h3>Upcoming</h3><p><b>EEE</b> — EPS later</p></section>"""


class Extract(unittest.TestCase):
    def test_gap_board(self):
        r = brief.gap_board(GAP)[0]
        self.assertEqual((r["index"], r["etf"], r["move"], r["points"], r["lean"], r["lean_dir"], r["dial"]),
                         ("NDX", "QQQ", "±1.06%", "288 pts", "54% down", "down", "Extreme"))
        self.assertIn("R 27,250", r["levels"])

    def test_earnings_biggest_reaction_first_and_unverified_dropped(self):
        rows = brief.pm_earnings(PM)
        self.assertEqual([r["symbol"] for r in rows], ["BBB", "AAA", "DDD"])
        self.assertEqual(rows[0]["reaction"], "−9.5%")
        self.assertIsNone(rows[2]["reaction"])

    def test_calendar_and_bottom_line(self):
        cal = brief.pm_calendar(PM)["today"]
        self.assertEqual(cal[0], {"time": "8:30 AM", "event": "Core PCE", "importance": "", "consensus": "0.3%",
                                  "actual": "0.4%"})
        self.assertEqual(cal[1]["actual"], "")
        bl = brief.pm_bottom_line(PM)
        self.assertEqual(bl, {"bias": "Cautiously Bullish", "risk": "Fed hike priced for Dec 9"})

    def test_bottom_line_paragraph_shape(self):
        html = '<section><div class="sec-title">Bottom Line</div><p>Bias: BEARISH — sharp open. Risk: hot PCE extends selling. 3 Key Levels: x</p></section>'
        self.assertEqual(brief.pm_bottom_line(html)["risk"], "hot PCE extends selling.")

    def test_earnings_table_shape(self):
        # 2026-12-01: Pre-Market printed the result lines in a table, and the box came out empty.
        html = """<section><div class="sec-title">Earnings Calendar</div><h3>Reported Since Last Close — Freshest Results</h3><table>
<tr><th>Ticker</th><th>Result Line</th><th>Read</th></tr>
<tr><td><b class="neg">RBRK</b></td><td>RBRK — EPS $0.27 vs est. $0.08: BEAT +222.2% · revenue $461.5M vs est. $439.0M: BEAT +5.1% · pre-market −15.8% at 8:40 AM ET</td><td>Beat, trading down.</td></tr>
<tr><td><b class="neg">CPRT</b></td><td>CPRT — EPS $0.37 vs est. $0.41: MISS −8.8% · revenue $1.2B vs est. $1.2B: MISS −0.4% · pre-market −4.1% at 8:35 AM ET</td><td>Clean miss.</td></tr>
<tr><td><b>NIO</b></td><td>NIO — EPS $−0.07 vs est. $−0.09: sources disagree — verify · pre-market −4.8% at 8:40 AM ET</td><td>x</td></tr>
<tr><td><b>VSTS</b></td><td>VSTS — EPS $0.21 vs est. $0.17: BEAT +22.7% · revenue $661.8M vs est. $679.2M: MISS −2.6% · pre-market −0.1% at 8:33 AM ET</td><td>x</td></tr>
</table><h3>Upcoming Today</h3></section>"""
        rows = brief.pm_earnings(html)
        self.assertEqual([r["symbol"] for r in rows], ["RBRK", "CPRT", "VSTS"])
        self.assertEqual((rows[0]["eps"], rows[0]["revenue"], rows[0]["reaction"]), ("EPS beat +222.2%", "revenue beat", "−15.8%"))
        self.assertEqual(rows[1]["eps"], "EPS miss −8.8%")

    def test_earnings_reaction_inside_bold_tag(self):
        # 2026-12-08: Pre-Market bolded the reaction, and the box said "pre-market reaction not available".
        html = """<section><div class="sec-title">Earnings Calendar</div><h3>Reported Since Last Close</h3>
<div class="ern-row"><span class="ern-sym">TOL</span><span class="tag t-bear">MISS / MISS</span>
<div class="ern-line">TOL — EPS (provider figure, may be adjusted) $4.11 vs est. $4.95: MISS -17.0% · revenue $3.6B vs est. $3.6B: BEAT +2.4% · <b class="neg">pre-market -7.1% at 8:40 AM ET</b></div>
<div>Read: severe miss.</div></div>
<div class="ern-row"><span class="ern-sym">ASO</span>
<div class="ern-line">ASO — EPS (provider figure, may be adjusted) $1.29 vs est. $1.33: MISS -2.8% · revenue $1.4B vs est. $1.5B: MISS -0.9% · <b class="neg">pre-market -11.2% at 8:40 AM ET</b></div></div>
<div class="ern-row"><span class="ern-sym">SUNB</span>
<div class="ern-line">SUNB — EPS (provider figure, may be adjusted) $1.42 vs est. $1.30: BEAT +9.4% · revenue $3.3B vs est. $3.3B: BEAT +1.3% · <b class="pos">pre-market +3.8% at 8:40 AM ET</b></div></div>
<h3>Upcoming Today</h3></section>"""
        rows = brief.pm_earnings(html)
        self.assertEqual([(r["symbol"], r["reaction"]) for r in rows], [("ASO", "-11.2%"), ("TOL", "-7.1%"), ("SUNB", "+3.8%")])
        self.assertEqual((rows[1]["eps"], rows[1]["revenue"]), ("EPS miss -17.0%", "revenue beat"))

    def test_earnings_split_into_columns(self):
        # 2026-12-02: ticker, result and reaction each in their own cell.
        html = """<section><div class="sec-title">Earnings Calendar</div><h3>Reported Since Last Close (Overnight Results)</h3><table>
<tr><th>Ticker</th><th>Result</th><th>Pre-Mkt Reaction</th><th>Read</th></tr>
<tr><td class="dt"><b>MRVL</b></td><td>EPS $1.11 vs est. $1.11: MISS −0.3% · Rev $3.2B vs est. $3.2B: MISS −2.0%</td><td><b class="neg">−5.8% at 8:40 ET</b></td><td>Negative catalyst</td></tr>
<tr><td class="dt"><b>GTLB</b></td><td>EPS $0.24 vs est. $0.20: BEAT +17.9% · Rev $293.6M vs est. $288.0M: BEAT +1.9%</td><td><b class="pos">+25.9% at 8:40 ET</b></td><td>Constructive</td></tr>
</table><h3>Upcoming Today</h3></section>"""
        rows = brief.pm_earnings(html)
        self.assertEqual([(r["symbol"], r["eps"], r["revenue"], r["reaction"]) for r in rows],
                         [("GTLB", "EPS beat +17.9%", "revenue beat", "+25.9%"), ("MRVL", "EPS miss −0.3%", "revenue miss", "−5.8%")])

    def test_bottom_line_risk_stops_before_levels_and_takeaways(self):
        # 2026-12-01: 'Risk:' ran on through 'Key levels:' and '3 takeaways:'.
        html = ('<section><div class="sec-title">Bottom Line — Morning Playbook</div><p>Opportunity: spreads on MRVL. '
                "Risk: RBRK's beat-and-fall pre-market (-15.8%) is a warning shot. CPRT also missed and is down 4.1%. "
                "Earnings season isn't rewarding beats uniformly. Don't assume a good number = a gap up. "
                "Key levels: SPX pivot 7,358 · support 6,897 3 takeaways: (1) Treat RBRK's reaction as a sector read.</p></section>")
        risk = brief.pm_bottom_line(html)["risk"]
        self.assertTrue(risk.startswith("RBRK's beat-and-fall"))
        self.assertNotIn("Key levels", risk)
        self.assertNotIn("takeaways", risk)
        self.assertLessEqual(len(risk), 240)
        self.assertTrue(risk.endswith("."))

    def test_risk_line_keeps_lowercase_risk_words(self):
        html = ('<section><div class="sec-title">Bottom Line</div><p>Risk: AVGO and ADBE earnings Wednesday after close '
                "could gap the AI/software complex. CPI Thursday. Event risk stacks up all week.</p></section>")
        self.assertTrue(brief.pm_bottom_line(html)["risk"].endswith("Event risk stacks up all week."))

    def test_missing_sections_are_empty_not_errors(self):
        self.assertEqual(brief.gap_board("<p>nothing</p>"), [])
        self.assertEqual(brief.pm_earnings("<p>nothing</p>"), [])
        self.assertEqual(brief.pm_calendar(""), {"today": [], "tomorrow": []})
        self.assertEqual(brief.si_picks(""), [])
        self.assertEqual(brief.mr_list("", "oversold"), [])


class BigPicture(unittest.TestCase):
    def test_number_check(self):
        facts = '{"move": "±1.06%", "levels": "S 26,750"}'
        self.assertTrue(brief.numbers_ok("NDX could move 1.06% with support at 26,750.", facts))
        self.assertFalse(brief.numbers_ok("NDX could fall 3% today.", facts))
        # 2026-11-30: 'VIX near 24' passed because 24 was elsewhere in the facts
        self.assertFalse(brief.numbers_ok("VIX is running near 24.", '{"vix": "23.8", "date": "Nov 24"}'))
        self.assertFalse(brief.numbers_ok("about $3.15B", '{"x": "$3.15B"}'))

    def test_no_key_uses_code_paragraph(self):
        f = {"sidecars": {"sector-intelligence": {"headline": "Staples lead"}, "gap-risk": {"headline": "NDX extreme."}},
             "fresh": {"sector-intelligence": True, "gap-risk": True}}
        with mock.patch.dict("os.environ", {}, clear=True):
            para, src = brief.big_picture(f)
        self.assertEqual((para, src), ("Staples lead. NDX extreme.", "code"))


# Pre-Market's calendar on 2026-12-03, trimmed: the 8:30 claims rows still said
# 'Awaiting' when the page was built, and the Brief copied that at 9:03.
CAL = """<section><div class="sec-title">Economic Calendar — Today</div><table>
<tr><th>Time (ET)</th><th>Event</th><th>Consensus</th><th>Actual</th><th>Read</th></tr>
<tr><td class="dt">8:30 AM</td><td><b>Challenger Job Cuts (Nov)</b></td><td>48K est.</td><td><b class="neg">75.3K</b></td><td>Already released.</td></tr>
<tr><td class="dt">8:30 AM</td><td><b>Initial Jobless Claims (Nov/28)</b> <span class="tag t-warn">HIGH</span></td><td>195K est.</td><td style="color:var(--faint)">Awaiting</td><td>x</td></tr>
<tr><td class="dt">8:30 AM</td><td><b>Continuing Claims (Nov/21)</b> <span class="tag t-warn">HIGH</span></td><td>1,720K est.</td><td style="color:var(--faint)">Awaiting</td><td>x</td></tr>
<tr><td class="dt">10:00 AM</td><td><b>ISM Services PMI (Nov)</b> <span class="tag t-warn">HIGH</span></td><td>54.5 est.</td><td style="color:var(--faint)">Awaiting</td><td>x</td></tr>
<tr><td class="dt">10:00 AM</td><td><b>Factory Orders MoM (Oct)</b></td><td>+0.4% est.</td><td style="color:var(--faint)">Awaiting</td><td>x</td></tr>
<tr><td class="dt">10:30 AM</td><td><b>EIA Nat Gas Storage Change (Nov/27)</b></td><td>−23B est.</td><td style="color:var(--faint)">Awaiting</td><td>x</td></tr>
<tr><td class="dt" style="color:var(--warn)">Tomorrow 8:30 AM</td><td><b>Non-Farm Payrolls (Nov)</b> <span class="tag t-warn">MEGA</span></td><td>90K est.</td><td style="color:var(--faint)">Friday</td><td>x</td></tr>
</table></section>"""

# Feed rows in FMP's economic-calendar shape (values made up for the test).
FEED = [
    {"date": "2026-12-03 13:30:00", "event": "Initial Jobless Claims", "estimate": 195000, "actual": 181000, "unit": ""},
    {"date": "2026-12-03 13:30:00", "event": "Jobless Claims 4-week Average", "estimate": None, "actual": 194000, "unit": ""},
    {"date": "2026-12-03 13:30:00", "event": "Continuing Jobless Claims", "estimate": 1720000, "actual": 1730000, "unit": ""},
    {"date": "2026-12-03 15:00:00", "event": "ISM Services PMI", "estimate": 54.5, "actual": None, "unit": ""},
]


class Calendar(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        self.t = datetime(2026, 12, 3, 9, 3, tzinfo=brief.ET)

    def test_every_row_kept_and_tomorrow_split_off(self):
        cal = brief.pm_calendar(CAL)
        self.assertEqual(len(cal["today"]), 6)
        self.assertEqual(cal["today"][1], {"time": "8:30 AM", "event": "Initial Jobless Claims (Nov/28)", "importance": "HIGH",
                                           "consensus": "195K", "actual": ""})
        self.assertEqual(cal["today"][0]["actual"], "75.3K")
        self.assertEqual([(r["time"], r["event"], r["importance"]) for r in cal["tomorrow"]],
                         [("8:30 AM", "Non-Farm Payrolls (Nov)", "MEGA")])

    def test_released_rows_filled_from_the_feed(self):
        rows = brief.refresh_calendar(brief.pm_calendar(CAL)["today"], self.t, FEED)
        by = {r["event"].split(" (")[0]: r for r in rows}
        self.assertEqual((by["Initial Jobless Claims"]["actual"], by["Initial Jobless Claims"]["source"]), ("181K", "feed"))
        self.assertEqual(by["Continuing Claims"]["actual"], "1,730K")
        self.assertEqual((by["Challenger Job Cuts"]["actual"], by["Challenger Job Cuts"]["source"]), ("75.3K", "pre-market"))
        self.assertEqual([r["status"] for r in rows], ["released"] * 3 + ["upcoming"] * 3)
        self.assertEqual(by["ISM Services PMI"]["actual"], "")           # not released yet: never filled

    def test_released_but_not_in_the_feed_says_so(self):
        rows = brief.refresh_calendar(brief.pm_calendar(CAL)["today"], self.t, [])
        claims = rows[1]
        self.assertEqual((claims["status"], claims["actual"], claims["source"]), ("released", "", ""))

    def test_feed_failure_leaves_the_page_as_published(self):
        rows = brief.refresh_calendar(brief.pm_calendar(CAL)["today"], self.t, None)
        self.assertEqual(rows[0]["actual"], "75.3K")
        self.assertEqual(rows[1]["status"], "released")

    def test_pending_wording_for_a_released_event_fails(self):
        rows = brief.refresh_calendar(brief.pm_calendar(CAL)["today"], self.t, FEED)
        bad = ("Challenger job cuts for November came in at 75.3K, with Initial Jobless Claims, Continuing Claims, "
               "and ISM Services PMI still pending at 8:30 and 10:00 AM.")
        self.assertTrue(brief.timing_problems(bad, rows))
        good = "Initial Jobless Claims came in at 181K at 8:30, while ISM Services PMI is still pending at 10:00 AM."
        self.assertEqual(brief.timing_problems(good, rows), [])

    def test_feed_time_wins_over_a_utc_clock_on_the_page(self):
        # 2026-12-09: Pre-Market printed FMP's UTC clocks as ET — Fed decision at 7:00 PM instead of 2:00 PM.
        from datetime import datetime
        from mwtc.sources.fmp import _to_et
        page = """<section><div class="sec-title">Economic Calendar — Today</div><table>
<tr><th>Time (ET)</th><th>Event</th><th>Consensus</th><th>Actual</th><th>Read</th></tr>
<tr><td class="dt">3:00 PM</td><td><b>Existing Home Sales (Nov)</b></td><td>Est. 3.65M</td><td>Awaiting</td><td>x</td></tr>
<tr><td class="dt">7:00 PM</td><td><b>⚑ Fed Interest Rate Decision</b></td><td>Est. 4.25%</td><td>Awaiting</td><td>x</td></tr>
</table></section>"""
        feed = [_to_et({"date": "2026-12-09 15:00:00", "event": "Existing Home Sales", "estimate": 3.65, "actual": None}),
                _to_et({"date": "2026-12-09 19:00:00", "event": "Fed Interest Rate Decision", "estimate": 4.25, "actual": None})]
        rows = brief.refresh_calendar(brief.pm_calendar(page)["today"], datetime(2026, 12, 9, 10, 5, tzinfo=brief.ET), feed)
        self.assertEqual([(r["time"], r["status"]) for r in rows], [("10:00 AM", "released"), ("2:00 PM", "upcoming")])


class FeedClock(unittest.TestCase):
    def test_fmp_utc_stamps_become_new_york_time(self):
        from mwtc.sources.fmp import _to_et
        self.assertEqual(_to_et({"date": "2026-12-09 19:00:00"}), {"date": "2026-12-09", "time_et": "2:00 PM ET"})
        self.assertEqual(_to_et({"date": "2026-07-29 18:00:00"})["time_et"], "2:00 PM ET")      # summer: UTC-4
        self.assertEqual(_to_et({"date": "2026-12-10 01:30:00"}), {"date": "2026-12-09", "time_et": "8:30 PM ET"})
        self.assertEqual(_to_et({"date": "soon"}), {"date": "soon"})


class Cards(unittest.TestCase):
    def test_gap_card_shows_index_and_risk(self):
        f = {"sidecars": {"gap-risk": {"status_label": "NDX · EXTREME", "metric": {"type": "text"}}},
             "fresh": {"gap-risk": True}}
        c = [c for c in brief.lean_cards(f) if c["slug"] == "gap-risk"][0]
        self.assertEqual((c["big"], c["label"]), ("NDX", "EXTREME RISK"))

    def test_missing_report_says_so(self):
        c = brief.lean_cards({"sidecars": {}, "fresh": {}})[0]
        self.assertEqual((c["big"], c["label"]), ("—", "not yet published"))


class Agreement(unittest.TestCase):
    def test_votes(self):
        f = {"sidecars": {"pre-market": {"metric": {"type": "gauge", "value": -38}},
                          "sector-intelligence": {"metric": {"type": "gauge", "value": 18}}},
             "fresh": {"pre-market": True, "sector-intelligence": True},
             "board": [{"lean_dir": "down"}, {"lean_dir": "down"}, {"lean_dir": "up"}]}
        a = brief.agreement(f)
        self.assertEqual((a["n"], a["bearish"], a["bullish"], a["tone"]), (3, 2, 1, "bearish"))


class Due(unittest.TestCase):
    def test_waits_for_all_four(self):
        from datetime import datetime
        t = datetime(2026, 11, 30, 9, 5, tzinfo=brief.ET)
        cars = {"pre-market": {"date": "2026-11-30"}, "gap-risk": {"date": "2026-11-27"},
                "sector-intelligence": {"date": "2026-11-30"}, "mean-reversion": {"date": "2026-11-30"}}
        with mock.patch.object(brief, "sidecar", side_effect=lambda s: cars.get(s)), \
             mock.patch("build.market_open_today", return_value=True), \
             mock.patch.object(brief, "SITE", brief.Path("/nonexistent")):
            ok, why = brief.due(t)
            self.assertFalse(ok)
            self.assertIn("gap-risk", why)
            cars["gap-risk"]["date"] = "2026-11-30"
            self.assertTrue(brief.due(t)[0])
            self.assertFalse(brief.due(t.replace(hour=17))[0])


if __name__ == "__main__":
    unittest.main()


class Retry(unittest.TestCase):
    def test_one_corrective_retry_then_ai_text(self):
        import types
        replies = iter(["VIX is near 24 today and NDX is Extreme.", "NDX gap risk is Extreme at ±1.06%."])
        def create(**kw):
            return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=next(replies))])
        client = mock.MagicMock()
        client.return_value.messages.create.side_effect = create
        f = {"date": "2026-11-30", "fresh": {}, "sidecars": {}, "board": [{"move": "±1.06%", "dial": "Extreme"}]}
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "x"}), mock.patch("anthropic.Anthropic", client):
            para, src = brief.big_picture(f)
        self.assertEqual((para, src), ("NDX gap risk is Extreme at ±1.06%.", "ai"))
        second = client.return_value.messages.create.call_args_list[1].kwargs["messages"]
        self.assertIn("rounding word", second[-1]["content"])
