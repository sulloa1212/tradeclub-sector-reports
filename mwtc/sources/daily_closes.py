"""Daily closes from yfinance with Yahoo's holes filled.

On 2026-12-23 Yahoo served an empty close for the 2026-12-22 session on every US
stock, ETF and index. Gap Scout printed "nan" prices, and Pre-Market dropped the
row and called Monday's close the prior close. A missing session is filled with
Yahoo's own official close for it (quote metadata), else that day's last
regular 5-minute bar; it is never skipped silently.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import re
from typing import Optional
from zoneinfo import ZoneInfo

from . import sessions

log = logging.getLogger("daily_closes")

ET = ZoneInfo("America/New_York")
CLOSE = dt.time(16, 0)
CHECK = 4       # completed sessions checked (what 5 days of 5-minute bars cover)
REQUIRED = 2    # last and prior close: a hole here must be filled
# Only US symbols follow the NYSE calendar: plain tickers and these indexes, not
# futures, crypto, FX or foreign indexes.
SEEN: dict = {}  # {symbol: {date: close}} read this run, for price_check
US_INDEXES = {"^GSPC", "^NDX", "^IXIC", "^DJI", "^RUT", "^VIX", "^VIX1D", "^VXN", "^VXD", "^RVX", "^TNX"}


def _us(sym: str) -> bool:
    s = sym.upper()
    return s in US_INDEXES or re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", s) is not None


def _finite(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def _quote(ticker) -> tuple:
    """(quote's ET date, price, previous close) from Yahoo's quote metadata."""
    ticker.history(period="1d", interval="5m")
    m = ticker.get_history_metadata() or {}
    t = m.get("regularMarketTime")
    if t is None:
        return None, None, None
    when = t if isinstance(t, dt.datetime) else dt.datetime.fromtimestamp(float(t), ET)
    return when.astimezone(ET).date(), _finite(m.get("regularMarketPrice")), _finite(m.get("previousClose"))


def _last_bars(ticker) -> dict:
    """{date: last regular-session 5-minute close} for the past 5 days."""
    s = ticker.history(period="5d", interval="5m", auto_adjust=False)["Close"].dropna()
    out = {}
    for ts, v in s.items():
        t = ts.tz_convert(ET)
        if t.time() < CLOSE:
            out[t.date()] = float(v)
    return out


def fill(sym: str, series, ticker, today: dt.date, strict: bool = False):
    """`series` (daily closes, date-indexed) without holes. Raises ValueError
    when one of the last two sessions has an empty close that cannot be filled;
    `strict` raises for a session that is absent altogether too."""
    import pandas as pd
    if not _us(sym):
        return series.dropna()
    have = {ts.date(): _finite(v) for ts, v in series.items()}
    recent, d = [], today
    for _ in range(CHECK):
        d = sessions.previous_trading_day(d)
        recent.append(d)
    holes = [d for d in recent if have.get(d) is None]
    live_hole = today in have and have[today] is None
    if not holes and not live_hole:
        return series.dropna()

    found = {}
    try:
        when, price, prev = _quote(ticker)
        if when is not None:
            if price and (when in holes or (live_hole and when == today)):
                found[when] = price
            before = sessions.previous_trading_day(when)
            if prev and before in holes:
                found[before] = prev
    except Exception as e:  # noqa: BLE001
        log.warning("%s: quote metadata unavailable: %s", sym, e)
    if any(d not in found for d in holes):
        try:
            bars = _last_bars(ticker)
            found.update({d: bars[d] for d in holes if d not in found and d in bars})
        except Exception as e:  # noqa: BLE001
            log.warning("%s: 5-minute bars unavailable: %s", sym, e)

    for d in holes:
        if d in found:
            log.warning("%s: Yahoo has no daily close for %s; filled with %.2f", sym, d, found[d])
        elif d in recent[:REQUIRED] and (strict or d in have):
            raise ValueError(f"{sym}: no close for {d} and nothing to fill it with")
        else:
            log.warning("%s: no close for %s; left out", sym, d)

    good = series.dropna()
    if not found:
        return good
    tz = series.index.tz
    extra = pd.Series({pd.Timestamp(d, tz=tz): v for d, v in found.items()})
    out = pd.concat([good, extra])
    return out[~out.index.duplicated()].sort_index()


def closes(sym: str, period: str, strict: bool = False, prior_only: bool = False, **kw):
    """Daily closes for `sym` with recent holes filled. prior_only leaves out
    today's bar for US symbols."""
    import yfinance as yf
    t = yf.Ticker(sym)
    h = t.history(period=period, interval="1d", **kw)
    if h is None or h.empty:
        raise ValueError(f"{sym}: no daily history")
    today, s = dt.datetime.now(ET).date(), h["Close"]
    if prior_only and _us(sym):
        s = s[[ts.date() < today for ts in s.index]]
    out = fill(sym, s, t, today, strict)
    if _us(sym) and len(out):
        # An adjusted series matches the traded price only on its last day.
        last = out.tail(3 if kw.get("auto_adjust") is False else 1)
        SEEN.setdefault(sym, {}).update({ts.date(): float(v) for ts, v in last.items()})
    return out
