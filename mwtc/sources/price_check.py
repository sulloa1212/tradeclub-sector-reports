"""Second opinion on the closes every report prints.

Yahoo is the only price source for the indexes and ETFs, so a wrong but
plausible close would go straight to the page. FMP's daily closes are compared
with it, session by session: same date, unadjusted, completed sessions only.

A difference never changes or blocks a report (neither source can say which of
them is wrong). It is logged and sent to the owner on Telegram. The log is
public, so it never shows FMP's prices."""
from __future__ import annotations

import datetime as dt
import logging
import os
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("price_check")

TOLERANCE = 0.001                # 0.1%: a one-day-stale close is usually further off
SETTLED = dt.time(16, 20)        # today's close counts from here
# FMP has no Nasdaq-100 index, so its day move is held against QQQ's. The two
# were never more than 0.28 points apart in the 500 sessions to 2026-12-23.
PROXY = {"^NDX": "QQQ"}
PROXY_TOLERANCE = 0.003
SKIP = {"^TNX"}                  # a yield, not a price


def _fmp(sym: str, start: dt.date, end: dt.date) -> dict:
    """{date: close} from FMP, or {} when it has none."""
    from . import fmp
    rows = fmp._get("/historical-price-eod/light", {"symbol": sym, "from": start.isoformat(), "to": end.isoformat()})
    out = {}
    for r in rows if isinstance(rows, list) else []:
        try:
            d, p = dt.date.fromisoformat(str(r.get("date"))[:10]), float(r.get("price") or r.get("close"))
        except (TypeError, ValueError, AttributeError):
            continue
        if p > 0:
            out[d] = p
    return out


def compare(seen: dict, now: dt.datetime, fetch=_fmp) -> dict:
    """seen: {symbol: {date: Yahoo close}}. Returns {checked, uncovered, problems}
    where a problem is (symbol, date, Yahoo close, FMP close); for a PROXY symbol
    the FMP side is the close its ETF's move implies."""
    def done(d):
        return d < now.date() or (d == now.date() and now.time() >= SETTLED)
    want = {s: {d: p for d, p in days.items() if done(d)} for s, days in seen.items() if s not in SKIP}
    want = {s: days for s, days in want.items() if days}

    def one(sym):
        try:
            return sym, fetch(sym, min(want[sym]) - dt.timedelta(days=1), now.date())
        except Exception as e:  # noqa: BLE001
            log.warning("price check: %s failed: %s", sym, type(e).__name__)
            return sym, {}
    out, fetched = {"checked": 0, "uncovered": [], "problems": []}, {}
    with ThreadPoolExecutor(5) as pool:
        for sym, other in pool.map(one, sorted(want)):
            fetched[sym] = other
            both = [d for d in want[sym] if d in other]
            if not both:
                out["uncovered"].append(sym)
            for d in sorted(both):
                out["checked"] += 1
                if abs(want[sym][d] / other[d] - 1) > TOLERANCE:
                    out["problems"].append((sym, d, want[sym][d], other[d]))
    for sym in [s for s in out["uncovered"] if s in PROXY]:
        mine, etf = want[sym], fetched.get(PROXY[sym]) or {}
        days = sorted(mine)[-2:]
        if len(days) < 2 or any(d not in etf for d in days):
            continue
        a, b = days
        expected = mine[a] * etf[b] / etf[a]       # the index, had it moved like the ETF
        out["uncovered"].remove(sym)
        out["checked"] += 1
        if abs(mine[b] - expected) / mine[a] > PROXY_TOLERANCE:
            out["problems"].append((sym, b, mine[b], expected))
    return out


def _alert(report: str, problems: list) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return
    import requests
    lines = [f"⚠️ {report}: the two price sources disagree. Check before relying on these:"]
    lines += [f"{s} {d:%b %-d} close: Yahoo {y:,.2f}, "
              f"{'implied by ' + PROXY[s] if s in PROXY else 'FMP'} {f:,.2f} ({(y / f - 1) * 100:+.2f}%)"
              for s, d, y, f in problems[:10]]
    if len(problems) > 10:
        lines.append(f"… and {len(problems) - 10} more")
    for cid in filter(None, (c.strip() for c in chat.split(","))):
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": cid, "text": "\n".join(lines)}, timeout=30).raise_for_status()
        except Exception as e:  # noqa: BLE001 — never print the URL, it holds the token
            log.warning("price check: Telegram alert failed: %s", type(e).__name__)


def run(report: str, now: dt.datetime | None = None) -> dict | None:
    """Check every close read so far this run. Never raises."""
    from .. import config
    from . import daily_closes
    if not config.FMP_API_KEY:
        log.warning("price check: skipped, FMP_API_KEY not set")
        return None
    try:
        res = compare(daily_closes.SEEN, now or dt.datetime.now(daily_closes.ET))
        log.info("price check: %d closes compared with FMP, %d differ by more than %.1f%%%s", res["checked"],
                 len(res["problems"]), TOLERANCE * 100,
                 f"; FMP has none for {', '.join(res['uncovered'])}" if res["uncovered"] else "")
        for s, d, y, f in res["problems"]:
            log.warning("price check: %s %s close differs by %+.2f%%", s, d, (y / f - 1) * 100)
        if res["problems"]:
            _alert(report, res["problems"])
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("price check failed (report continues): %s", type(e).__name__)
        return None
