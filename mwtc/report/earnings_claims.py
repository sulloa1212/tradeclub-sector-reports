"""Earnings-date claims in the model's text, checked against data.

2026-12-07: the Pre-Market built its week on "NVDA earnings Tuesday" from a
news headline. Neither earnings feed listed NVDA that week, and NVIDIA had
filed its earnings 8-K (Item 2.02) on 2026-11-17. The same report put AVGO on
Tuesday while its own table said Dec 9.

A claim is a sentence saying a ticker has earnings coming up (tonight,
Tuesday, AMC, "ahead of X's earnings", a week-ahead table row). Each one must
match the run's two-source earnings calendar, weekday included. A ticker the
calendar does not have is looked up on SEC EDGAR (free, public): an earnings
8-K in the last 50 days (before today) means it already reported this quarter.
Only those two — a wrong weekday, or already reported — count as problems
(they trigger the report's one corrective retry, then a visible banner).
"""
from __future__ import annotations

import datetime as dt
import functools
import html as _html
import logging
import re
from typing import Optional

import requests

log = logging.getLogger("mwtc.earnings_claims")

# SEC asks automated clients to identify themselves; the search and filing
# endpoints used here accept a plain name, so no contact address is published.
_SEC_UA = {"User-Agent": "TradeClub AI Reports (tradeclub-ai-reports.mwtradecoaching.com)"}
# Companies report about every 91 days, so an earnings filing in the last 50
# days means this quarter is done (75 days flagged AZO and COST, both due).
_RECENT_DAYS = 50

_DAYS = {"mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
         "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4}
_DAY_RX = re.compile(r"(?i)\b(tonight|today|tomorrow|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|"
                     r"thu(?:rs?(?:day)?)?|fri(?:day)?)\b(?:'s)?(?:\s+(?:dec(?:ember)?|nov(?:ember)?|jan(?:uary)?)\s+\d{1,2})?")
_EARN = re.compile(r"(?i)\b(?:earnings|reports?\b(?=\s+(?:after|before|tonight|tomorrow|on|this|mon|tue|wed|thu|fri|amc|bmo))|"
                   r"print\b(?=\s+(?:after|before|tonight|tomorrow|on|this)))")
_FUTURE = re.compile(r"(?i)\b(tonight|tomorrow|this week|next week|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|"
                     r"thu(?:rs?(?:day)?)?|fri(?:day)?|amc|bmo|after (?:the )?close|before (?:the )?(?:open|bell)|"
                     r"ahead of|before|pre-|into|upcoming|going into)\b")
# Capitalized words for emphasis ("Do NOT buy"). NOW stays a ticker (ServiceNow).
_WORDS = frozenset({"NOT", "ALL", "ANY", "ONE", "TWO", "BIG", "TODAY"})
_PAST = re.compile(r"(?i)\b(reported|yesterday|last (?:night|week|quarter|month)|beat|missed|after its|"
                   r"post-earnings|reaction|sympathy|since|said|earlier version|outdated|corrected|correction)\b")


def _tickers(text: str) -> list:
    from .generator import _TICKERISH, _NOT_TICKERS          # one ticker vocabulary for every check
    return [t for t in dict.fromkeys(_TICKERISH.findall(text)) if t not in _NOT_TICKERS and t not in _WORDS]


def _resolve_day(word: str, today: dt.date) -> Optional[dt.date]:
    w = word.lower().rstrip("'s")
    if w in ("tonight", "today"):
        return today
    if w == "tomorrow":
        return today + dt.timedelta(days=1)
    w = re.sub(r"\s.*", "", w)
    if w in _DAYS:
        ahead = (_DAYS[w] - today.weekday()) % 7
        return today + dt.timedelta(days=ahead)
    return None


def _scan(sent: str, lead: str, today: dt.date, out: list, seen: set) -> None:
    for m in _EARN.finditer(sent):
        a, b = max(0, m.start() - 45), min(len(sent), m.end() + 45)
        while a > 0 and not sent[a - 1].isspace():      # never cut a word: "UNFI" is not "UN"
            a -= 1
        while b < len(sent) and not sent[b].isspace():
            b += 1
        window = sent[a:b]
        if _PAST.search(window) or not (_FUTURE.search(window) or lead):
            continue
        days = [(abs(d.start() - (m.start() - a)), d.group(1)) for d in _DAY_RX.finditer(window)]
        word = min(days)[1] if days else (_DAY_RX.match(lead).group(1) if lead else "")
        day = _resolve_day(word, today) if word else None
        for sym in _tickers(window):
            if (sym, day) not in seen:
                seen.add((sym, day))
                out.append({"symbol": sym, "day": day, "text": sent.strip()[:200]})


def claims(html: str, today: dt.date) -> list:
    """[{symbol, day, text}] — upcoming-earnings statements in the visible text.
    `day` is the date the sentence gives (None when it names none); a table
    row that starts with a day ("Tue Dec 8") lends it to the rest of the row."""
    from .generator import _visible_blocks
    out, seen = [], set()
    for row in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", html):
        cells = [re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                 for c in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", row)]
        if len(cells) > 1 and _DAY_RX.match(cells[0]) and len(cells[0]) <= 16:
            for cell in cells[1:]:
                _scan(cell, cells[0], today, out, seen)
    for block in _visible_blocks(html):
        for sent in block:
            _scan(sent, "", today, out, seen)
    dated = {(c["symbol"], c["text"]) for c in out if c["day"]}
    return [c for c in out if c["day"] or (c["symbol"], c["text"]) not in dated]


@functools.lru_cache(maxsize=256)
def last_results_filing(symbol: str) -> Optional[dt.date]:
    """Date of the company's latest earnings 8-K (Item 2.02) on SEC EDGAR, or
    None (not found, foreign filer, or EDGAR unreachable)."""
    try:
        r = requests.get("https://efts.sec.gov/LATEST/search-index", params={"keysTyped": symbol},
                         headers=_SEC_UA, timeout=10)
        cik = None
        for h in (r.json().get("hits") or {}).get("hits") or []:
            tickers = str((h.get("_source") or {}).get("tickers") or "").replace(" ", "").split(",")
            if symbol.upper() in tickers:
                cik = int(h["_id"])
                break
        if not cik:
            return None
        sub = requests.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=_SEC_UA, timeout=10).json()
        rec = (sub.get("filings") or {}).get("recent") or {}
        for form, items, filed in zip(rec.get("form", []), rec.get("items", []), rec.get("filingDate", [])):
            if form in ("8-K", "6-K") and "2.02" in str(items):
                return dt.date.fromisoformat(filed)
    except Exception as e:  # noqa: BLE001 — a lookup failure must never cost the report
        log.warning("SEC lookup failed for %s (%s)", symbol, type(e).__name__)
    return None


def _fmt(d: dt.date) -> str:
    return f"{d:%a %b} {d.day}"


def problems(html: str, calendar: list, today: dt.date) -> list:
    """Human-readable problems for every earnings claim the data contradicts."""
    on_cal = {}
    for r in calendar or []:
        try:
            d = dt.date.fromisoformat(str(r.get("date"))[:10])
        except ValueError:
            continue
        on_cal.setdefault(str(r.get("symbol") or "").upper(), set()).add(d)
    out, soft, found, done = [], [], claims(html, today), set()
    for c in found:
        sym, day = c["symbol"], c["day"]
        dates = {d for d in on_cal.get(sym, ()) if -3 <= (d - today).days <= 21}
        if dates:
            if day and day not in dates and day >= today:
                out.append(f"{sym} reports {_fmt(min(dates))} per the earnings calendar, not {_fmt(day)} — "
                           f"fix the day in: \"{c['text']}\"")
            continue
        if sym in done:
            continue
        done.add(sym)
        filed = last_results_filing(sym)
        # A filing dated today IS today's report, not an earlier one.
        if filed and 0 < (today - filed).days <= _RECENT_DAYS:
            out.append(f"{sym} is not on the earnings calendar and already reported this quarter "
                       f"(SEC earnings filing {filed:%b} {filed.day}) — remove EVERY statement that {sym} has "
                       f"earnings coming up, for example: \"{c['text']}\"")
        else:
            soft.append(sym)
    # Off the calendar but no recent filing: logged, not acted on. The feeds can
    # miss a small reporter, and a retry costs a full report call (~10 min).
    log.info("earnings-claim check: %d claims, %d problems; off-calendar, unconfirmed: %s",
             len(found), len(out), ", ".join(soft) or "none")
    return out


def add_banner(html: str, found: list) -> str:
    """Visible notice when the rewrite still left a contradicted claim."""
    items = "".join(f"<li>{p.split(' — ')[0]}.</li>" for p in found)
    note = ('<div class="panel warn" style="margin:12px 0"><b>Earnings-date check:</b> this report mentions '
            "earnings dates that our data does not confirm. Treat these as unverified:<ul>" + items + "</ul></div>\n")
    m = re.search(r"</h1>.*?</(?:div|header)>", html, re.S)
    if m and m.end() < len(html) // 3:
        return html[:m.end()] + "\n" + note + html[m.end():]
    m = re.search(r"<body[^>]*>", html)
    return html[:m.end()] + note + html[m.end():] if m else note + html
