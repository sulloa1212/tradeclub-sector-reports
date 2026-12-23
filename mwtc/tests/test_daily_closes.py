"""Yahoo's empty daily close for 2026-12-22, seen on the morning of 12-23."""
import datetime as dt
import unittest
from unittest import mock

import pandas as pd

from mwtc.sources import daily_closes as dc

ET = dc.ET
NAN = float("nan")
TODAY = dt.date(2026, 12, 23)


def daily(rows):
    return pd.Series({pd.Timestamp(f"2026-12-{d}", tz=ET): v for d, v in rows})


class FakeTicker:
    def __init__(self, when=None, price=None, prev=None, bars=()):
        self.meta = {"regularMarketTime": when and int(when.timestamp()),
                     "regularMarketPrice": price, "previousClose": prev}
        self.bars, self.calls = bars, 0

    def history(self, period=None, interval=None, **kw):
        self.calls += 1
        return pd.DataFrame({"Close": [v for _, v in self.bars]},
                            index=pd.DatetimeIndex([t for t, _ in self.bars], tz=ET))

    def get_history_metadata(self):
        return self.meta


BEFORE_OPEN = dict(when=dt.datetime(2026, 12, 22, 16, 0, tzinfo=ET), price=7318.07, prev=7349.16)
IN_SESSION = dict(when=dt.datetime(2026, 12, 23, 14, 0, tzinfo=ET), price=7345.5, prev=7318.07)
WEEK = [(17, 7196.6), (18, 7301.33), (21, 7349.16)]


class Fill(unittest.TestCase):
    def last(self, s, n=2):
        return [(i.day, round(v, 2)) for i, v in s.tail(n).items()]

    def test_before_the_open_the_empty_close_is_filled(self):
        s = dc.fill("^GSPC", daily([(16, 7200.0)] + WEEK + [(22, NAN)]), FakeTicker(**BEFORE_OPEN), TODAY)
        self.assertEqual(self.last(s), [(21, 7349.16), (22, 7318.07)])

    def test_a_dropped_row_is_filled_too(self):
        s = dc.fill("^GSPC", daily([(16, 7200.0)] + WEEK), FakeTicker(**BEFORE_OPEN), TODAY)
        self.assertEqual(self.last(s), [(21, 7349.16), (22, 7318.07)])

    def test_in_session_the_prior_close_is_filled(self):
        s = dc.fill("^GSPC", daily(WEEK + [(22, NAN), (23, 7345.5)]), FakeTicker(**IN_SESSION), TODAY)
        self.assertEqual(self.last(s), [(22, 7318.07), (23, 7345.5)])

    def test_last_regular_bar_when_the_quote_does_not_help(self):
        t = FakeTicker(bars=[(pd.Timestamp("2026-12-22 15:55"), 7315.88), (pd.Timestamp("2026-12-22 16:30"), 9.0)])
        s = dc.fill("SPY", daily(WEEK + [(22, NAN)]), t, TODAY)
        self.assertEqual(self.last(s, 1), [(22, 7315.88)])

    def test_an_unfillable_close_is_an_error_not_an_older_price(self):
        with self.assertRaises(ValueError):
            dc.fill("SPY", daily(WEEK + [(22, NAN)]), FakeTicker(), TODAY)
        with self.assertRaises(ValueError):
            dc.fill("SPY", daily(WEEK), FakeTicker(), TODAY, strict=True)

    def test_complete_history_makes_no_extra_calls(self):
        t = FakeTicker()
        s = dc.fill("SPY", daily(WEEK + [(22, 728.7)]), t, TODAY)
        self.assertEqual((t.calls, self.last(s, 1)), (0, [(22, 728.7)]))

    def test_christmas_is_not_a_hole(self):
        s = daily([(21, 1.0), (22, 2.0), (23, 3.0), (24, 4.0)])
        t = FakeTicker()
        dc.fill("SPY", s, t, dt.date(2026, 12, 28))
        self.assertEqual(t.calls, 0)

    def test_foreign_indexes_keep_their_own_calendar(self):
        t = FakeTicker(**BEFORE_OPEN)
        for sym in ("^N225", "^GDAXI", "000001.SS", "DX-Y.NYB", "BTC-USD", "JPY=X"):
            self.assertEqual(self.last(dc.fill(sym, daily(WEEK), t, TODAY), 1), [(21, 7349.16)])
        self.assertEqual(t.calls, 0)
        self.assertTrue(all(dc._us(s) for s in ("SPY", "BRK-B", "^GSPC", "^TNX")))

    def test_prior_only_leaves_todays_live_bar_out(self):
        class T(FakeTicker):
            def history(self, period=None, interval=None, **kw):
                if interval == "1d":
                    return pd.DataFrame({"Close": daily([(17, 1.0), (18, 2.0), (21, 3.0), (22, 7318.07), (23, 7345.5)])})
                return super().history(period, interval, **kw)
        clock = mock.Mock(wraps=dt.datetime)
        clock.now.return_value = dt.datetime(2026, 12, 23, 10, 30, tzinfo=ET)
        fake = mock.Mock(Ticker=lambda s: T())
        with mock.patch.dict("sys.modules", yfinance=fake), \
             mock.patch.object(dc.dt, "datetime", clock):
            self.assertEqual(self.last(dc.closes("^GSPC", "6mo", prior_only=True), 1), [(22, 7318.07)])
            self.assertEqual(self.last(dc.closes("^GSPC", "6mo"), 1), [(23, 7345.5)])

    def test_futures_keep_their_own_calendar(self):
        t = FakeTicker()
        self.assertEqual(len(dc.fill("ES=F", daily([(18, 1.0), (21, NAN)]), t, TODAY)), 1)
        self.assertEqual(t.calls, 0)


if __name__ == "__main__":
    unittest.main()
