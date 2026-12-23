"""Does each number in the Brief's paragraph belong to the name beside it?

2026-12-23: "Core PCE YoY for November came in at 3.8%" went live. 3.8% was a
real number in the facts, but it was headline PCE's; Core was 3.4%. Checking
that a number exists somewhere is not enough, so this checks whose it is.

Three kinds of names carry numbers: calendar events (actual, consensus), the
four indexes (expected move, points, lean) and companies (EPS surprise,
reaction). A number is a problem when the name it is attached to does not own
it. Names or numbers the check cannot place are left alone."""
from __future__ import annotations

import re

_FILLER = {"the", "of", "s", "u", "a", "price", "index", "orders", "change", "rate", "growth", "data",
           "reading", "final", "prelim", "report", "stocks", "stock"}
_PERIODS = {"yoy", "mom", "qoq"}
_NORMAL = ((r"year[- ]over[- ]year|year[- ]on[- ]year", "YoY"), (r"month[- ]over[- ]month|month[- ]on[- ]month", "MoM"),
           (r"quarter[- ]over[- ]quarter", "QoQ"), (r"\bMfg\b", "Manufacturing"), (r"\bAvg\b\.?", "Average"),
           (r"\bPhilly\b", "Philadelphia"), (r"\bLabour\b", "Labor"), (r"\bGov['’]t\b", "Government"), (r"\bTransp\b", "Transportation"),
           (r"[−–](?=\s?[$\d.])", "-"))
_VALUE = re.compile(r"(?<![\w.,:/])(?P<sign>[+\-±]?)\s?\$?(?P<num>\d[\d,]*(?:\.\d+)?)\s?"
                    r"(?P<unit>%|[KMBT]\b|pts?\b|points?\b|percent\b)?(?![\d:]|\.\d)")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_CLAUSE = re.compile(r"[;:,—]\s+|\s—\s|\s+(?:while|but|with|as|though|although)\s+")
_EXPECTED_BEFORE = re.compile(r"(?:consensus|estimate|forecast|expectations?|expected)(?: estimate)?(?: of| at| was| for)?(?: an?)?\s*$", re.I)
_VERSUS = re.compile(r"\b(?:vs\.?|versus|against|above|below|than|missing|beating|topping)\s+(?:an?\s+|the\s+)?$", re.I)
_EXPECTED_AFTER = re.compile(r"^\s*(?:consensus|estimate|forecast|expected)", re.I)
_PRIOR = re.compile(r"\b(?:prior|previous|from)(?: an?| of)?\s*$", re.I)
_REPORTED = re.compile(r"\b(?:came in|printed|prints|posted|rose|fell|dropped|held|hit|landed|registered)\b", re.I)


def _norm(s: str) -> str:
    for pat, rep in _NORMAL:
        s = re.sub(pat, rep, s, flags=re.I)
    return s


def _words(s: str) -> list:
    return re.findall(r"[a-z0-9]+", s.lower())


def _values(s: str) -> list:
    """[(start, end, sign, number, unit)] for each value in `s`."""
    out = []
    for m in _VALUE.finditer(s):
        unit = (m["unit"] or "").lower()
        unit = "%" if unit == "percent" else "pts" if unit[:1] == "p" else unit
        out.append((m.start(), m.end(), m["sign"], float(m["num"].replace(",", "")), unit))
    return out


def _first(s) -> tuple | None:
    v = _values(_norm(str(s or "")))
    return v[0][2:] if v else None


class _Name:
    """One thing that owns numbers."""

    def __init__(self, kind: str, label: str, actual=(), expected=(), aliases=()):
        self.kind, self.label = kind, label
        words = _words(re.sub(r"\([^)]*\)|—.*", " ", _norm(label)))
        self.period = next((w for w in words if w in _PERIODS), None)
        self.key = [w for w in words if w not in _FILLER | _PERIODS]
        self.actual = [v for v in map(_first, actual) if v]
        self.expected = [v for v in map(_first, expected) if v]
        if self.key == ["non", "farm", "payrolls"]:
            aliases = [r"(?:non-?farm )?payrolls"]
        gap = r"\W+(?:(?:%s)\W+)?" % "|".join(sorted(_FILLER | _PERIODS))
        pats = list(aliases) or [gap.join(map(re.escape, self.key))]
        self.pattern = re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(pats), re.I) if self.key else None


def _names(facts: dict) -> list:
    out = [_Name("event", r.get("event") or "", [r.get("actual")], [r.get("consensus")]) for r in facts.get("calendar") or []]
    for r in facts.get("board") or []:
        out.append(_Name("index", r.get("index") or "", [r.get("move"), r.get("points"), r.get("lean")],
                         aliases=[re.escape(a) for a in (r.get("index"), r.get("etf")) if a]))
    for r in facts.get("earnings") or []:
        sym = r.get("symbol") or ""
        out.append(_Name("company", sym, [r.get("eps"), r.get("reaction")], aliases=[re.escape(sym)]))
    return [n for n in out if n.pattern]


def _same(value: tuple, owned: tuple) -> bool:
    (sign, num, unit), (osign, onum, ounit) = value, owned
    if num != onum or unit != ounit:
        return False
    # an explicit sign must agree; an unsigned number ("fell 1.6%") may be either
    return not (sign in "+-" and sign and num and (sign == "-") != (osign == "-") and osign != "±")


def _period_at(sentence: str, start: int, end: int, since: int) -> str | None:
    """The YoY/MoM that goes with the number: right after it, else the last one before it."""
    after = re.match(r"\s*(YoY|MoM|QoQ)\b", sentence[end:], re.I)
    if after:
        return after[1].lower()
    before = re.findall(r"\b(YoY|MoM|QoQ)\b", sentence[since:start], re.I)
    return before[-1].lower() if before else None


def label_problems(paragraph: str, facts: dict) -> list:
    """Plain-words problems, e.g. "3.8% is not Core PCE YoY (3.4%); it belongs
    to PCE Price Index YoY (Nov)". Empty when every placed number is right."""
    names, problems = _names(facts), []
    for sentence in _SENTENCE.split(_norm(paragraph)):
        # every place a name appears; the longest name wins ("Core PCE" over "PCE")
        hits = [(m.start(), m.end(), n) for n in names for m in n.pattern.finditer(sentence)]
        hits = [h for h in hits if not any(o[0] <= h[0] and h[1] <= o[1] and o[1] - o[0] > h[1] - h[0] for o in hits)]
        cuts = [0] + [m.end() for m in _CLAUSE.finditer(sentence)] + [len(sentence)]
        for start, end, sign, num, unit in _values(sentence):
            value, before, after = (sign, num, unit), sentence[:start], sentence[end:]
            if not unit and not sign and num == int(num) and num < 32 and re.search(
                    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\.?\s$", before):
                continue                                       # a date
            if _PRIOR.search(before) or "respectively" in after:
                continue
            c0 = max(c for c in cuts if c <= start)
            c1 = min(c for c in cuts if c >= end)
            clause = sentence[c0:c1]
            earlier = [h for h in hits if h[1] <= start]
            # "±0.51% for SPY": the name after the number is the one it belongs to
            to = re.match(r"\s*(?:down |up |move )?(?:for|on|in) (?:the )?", after)
            near = [h for h in hits if to and h[0] == end + to.end()] or \
                   [h for h in earlier if h[0] == max(e[0] for e in earlier)] or \
                   [h for h in hits if end <= h[0] < c1]
            if not near:
                continue
            at, at_end, kind = near[0][0], near[0][1], near[0][2].kind
            mine = [h[2] for h in near]
            period = _period_at(sentence, start, end, min(at, start)) if kind == "event" else None
            if period and any(n.period == period for n in mine):
                mine = [n for n in mine if n.period == period]
            expected = kind == "event" and bool(_EXPECTED_BEFORE.search(before) or _VERSUS.search(before)
                                                or _EXPECTED_AFTER.search(after))

            def owns(n):
                if kind == "index" and unit == "%":            # lean and expected move are both %
                    lean = re.match(r"\s*(?:down|up)(?:side)?\b(?! move)", after)
                    if lean or sign == "±":
                        return any(_same(value, v) and (v[0] == "±") == (sign == "±") for v in n.actual)
                if expected:
                    return any(_same(value, v) for v in n.expected)
                return any(_same(value, v) for v in n.actual or n.expected)

            if any(owns(n) for n in mine):
                continue
            # a sibling named by a short form in the same clause: "PCE … 3.4% YoY on
            # the core reading", "Durable Goods …, the ex-defense reading −2.1%",
            # "MBA 30-Year Mortgage Rate 7.32%, with Applications down 0.9%"
            said, key = set(_words(clause)), set(mine[0].key)
            siblings = [n for n in names if n.kind == kind and key & set(n.key) and set() < set(n.key) - key <= said
                        and (not period or n.period in (None, period))]
            if any(owns(n) for n in siblings):
                continue
            others = [n for n in names if n not in mine
                      and any(_same(value, v) for v in n.actual + n.expected)]
            mixed = any(_same(value, v) for n in mine for v in n.actual + n.expected)
            reported = kind == "event" and at_end <= start and any(n.actual for n in mine) \
                and at_end >= c0 and _REPORTED.search(sentence[at_end:start])
            if not (mixed or reported or any(o.kind == kind for o in others)):
                continue                                       # not a number this check can place
            shown = sentence[start:end].strip()
            line = f"{shown} is not {mine[0].label}'s " + ("consensus" if expected else "number")
            line += _truth(mine[0])
            if others and not mixed:
                line += f"; it belongs to {others[0].label}"
            if line not in problems:
                problems.append(line)
    return problems


def _truth(n: _Name) -> str:
    def show(v):
        sign, num, unit = v
        return f"{sign}{num:g}{unit if unit in ('%', 'pts') else unit.upper()}"
    parts = []
    if n.kind == "event":
        if n.actual:
            parts.append("actual " + show(n.actual[0]))
        if n.expected:
            parts.append("consensus " + show(n.expected[0]))
    else:
        parts = [show(v) for v in n.actual]
    return f" ({', '.join(parts)})" if parts else ""
