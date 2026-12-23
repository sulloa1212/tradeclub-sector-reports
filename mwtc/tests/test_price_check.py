import datetime as dt
import unittest
from unittest import mock

from mwtc.sources import price_check as pc
from mwtc.sources.daily_closes import ET

MON, TUE, WED = dt.date(2026, 12, 21), dt.date(2026, 12, 22), dt.date(2026, 12, 23)


def at(h, m=0):
    return dt.datetime(2026, 12, 23, h, m, tzinfo=ET)


class Compare(unittest.TestCase):
    def go(self, seen, other, now=at(8, 40)):
        return pc.compare(seen, now, lambda s, a, b: other.get(s, {}))

    def test_agree_within_tolerance(self):
        r = self.go({"SPY": {MON: 731.0, TUE: 728.0}}, {"SPY": {MON: 731.05, TUE: 728.1}})
        self.assertEqual((r["checked"], r["problems"], r["uncovered"]), (2, [], []))

    def test_one_day_stale_close_is_caught(self):
        # Monday's close served as Tuesday's: 0.42% off, plausible on its own
        r = self.go({"^GSPC": {TUE: 7348.9}}, {"^GSPC": {TUE: 7318.07}})
        self.assertEqual([p[:2] for p in r["problems"]], [("^GSPC", TUE)])

    def test_live_price_is_not_compared_until_settled(self):
        seen, other = {"SPY": {TUE: 728.0, WED: 732.9}}, {"SPY": {TUE: 728.0, WED: 700.0}}
        self.assertEqual(self.go(seen, other, at(14))["checked"], 1)
        self.assertEqual(len(self.go(seen, other, at(16, 30))["problems"]), 1)

    def test_no_second_price_is_reported_not_passed(self):
        r = self.go({"^NDX": {TUE: 27530.0}, "^TNX": {TUE: 5.0}}, {})
        self.assertEqual((r["checked"], r["uncovered"]), (0, ["^NDX"]))

    def test_ndx_is_held_against_qqq(self):
        qqq = {"QQQ": {MON: 680.0, TUE: 668.1}}                        # -1.75%
        seen = {"QQQ": {MON: 680.0, TUE: 668.1}, "^NDX": {MON: 28000.0, TUE: 27512.0}}   # -1.74%
        r = self.go(seen, qqq)
        self.assertEqual((r["checked"], r["uncovered"], r["problems"]), (3, [], []))
        seen["^NDX"][TUE] = 28000.0                                    # Monday's close again
        r = self.go(seen, qqq)
        self.assertEqual([p[:2] for p in r["problems"]], [("^NDX", TUE)])

    def test_source_error_does_not_stop_the_others(self):
        def fetch(s, a, b):
            if s == "QQQ":
                raise RuntimeError
            return {TUE: 728.0}
        r = pc.compare({"QQQ": {TUE: 1.0}, "SPY": {TUE: 728.0}}, at(9), fetch)
        self.assertEqual((r["checked"], r["uncovered"]), (1, ["QQQ"]))


class Run(unittest.TestCase):
    def run_it(self, seen, other):
        with mock.patch("mwtc.config.FMP_API_KEY", "k"), \
                mock.patch("mwtc.sources.daily_closes.SEEN", seen), \
                mock.patch.object(pc, "compare", lambda s, n: self.compare(s, n, lambda *a: other)), \
                mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}), \
                mock.patch("requests.post") as post, self.assertLogs("price_check") as logs:
            pc.run("Gap Scout", at(9))
        return post, "\n".join(logs.output)

    compare = staticmethod(pc.compare)

    def test_alert_has_prices_and_public_log_does_not(self):
        post, logs = self.run_it({"SPY": {TUE: 731.09}}, {TUE: 728.02})
        self.assertIn("728.02", post.call_args.kwargs["json"]["text"])
        self.assertNotIn("728.02", logs)
        self.assertIn("+0.42%", logs)

    def test_no_alert_when_prices_agree(self):
        post, _ = self.run_it({"SPY": {TUE: 728.02}}, {TUE: 728.02})
        post.assert_not_called()

    def test_no_key_is_skipped(self):
        with mock.patch("mwtc.config.FMP_API_KEY", ""):
            self.assertIsNone(pc.run("Gap Scout", at(9)))


if __name__ == "__main__":
    unittest.main()
