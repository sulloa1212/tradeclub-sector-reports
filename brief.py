"""Morning Brief — a 2-minute summary of the four morning reports.

Runs after the morning batch (~9:05 AM ET). Code reads the pages the other
reports already published and copies their key facts; one short AI call
writes the 3–4 sentence "Big Picture", and every number in it is checked
against those facts (a paragraph with a number that isn't in them is
replaced by a code-written one). Nothing here re-derives a figure.

  python brief.py                # build today's brief if it is due
  python brief.py --should-run   # exit 0 if due, 3 if not (workflow guard)
  python brief.py --force        # build even if already built / not due
  python brief.py --preview      # write to site/preview/morning-brief/ only
  python brief.py --preview --as-of 9:03   # …as if built at 9:03 AM ET today
"""
from __future__ import annotations

import argparse
import html as _html
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import label_check
import page_check

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
SLUG = "morning-brief"
NAME = "Morning Brief"
KEEP = 5
ET = ZoneInfo("America/New_York")
MORNING = ("pre-market", "gap-risk", "sector-intelligence", "mean-reversion")
MODEL = os.environ.get("BRIEF_MODEL", os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")).strip()

log = logging.getLogger("brief")


# ── reading the published reports ────────────────────────────────────────

def now_et() -> datetime:
    return datetime.now(ET)


def sidecar(slug: str) -> dict | None:
    """Latest hub entry for a report, or None."""
    try:
        entries = json.loads((SITE / slug / "index.json").read_text(encoding="utf-8"))
        return entries[0] if entries else None
    except Exception:  # noqa: BLE001
        return None


def page(slug: str) -> str:
    try:
        return (SITE / slug / "index.html").read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""


def text(fragment: str) -> str:
    fragment = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", fragment, flags=re.S | re.I)
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _cells(row_html: str) -> list:
    return [text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)]


def _rows(table_html: str) -> list:
    return [_cells(r) for r in re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, re.S)]


def section_by_title(html: str, words: str) -> str:
    """The <section> whose heading contains `words` (case-insensitive) —
    model-written pages vary their ids, never their section titles."""
    for m in re.finditer(r"<section[^>]*>(.*?)</section>", html, re.S):
        head = re.search(r'class="sec-title"[^>]*>(.*?)</div>|<h2[^>]*>(.*?)</h2>', m.group(1), re.S)
        if head and words.lower() in text(head.group(1) or head.group(2) or "").lower():
            return m.group(1)
    return ""


def gap_board(html: str) -> list:
    """Gap Scout's code-built board: one dict per index."""
    i = html.find("The Gap Board")
    t = re.search(r"<table[^>]*>(.*?)</table>", html[i:], re.S) if i >= 0 else None
    out = []
    for c in _rows(t.group(1)) if t else []:
        if len(c) < 7 or c[0].lower().startswith("index"):
            continue
        m = re.match(r"(\w+)\s*\((\w+)\)", c[0])
        mv = re.search(r"([\d.]+%)\s*(\S+)?", c[3])
        ln = re.match(r"(\d+%)\s*(\w+)", c[4])
        out.append({"index": m.group(1) if m else c[0], "etf": m.group(2) if m else "",
                    "move": "±" + mv.group(1) if mv else c[3],
                    "points": re.sub(r"p$", " pts", mv.group(2) or "") if mv else "",
                    "lean": f"{ln.group(1)} {ln.group(2)}" if ln else c[4],
                    "lean_dir": ln.group(2).lower() if ln else "", "dial": c[5], "levels": c[6]})
    return out


# The code-built result line, as a paragraph ('<b>SYM</b> — EPS …') or as a
# table cell or div ('SYM — EPS …', 2026-12-01) — the model chooses the layout,
# and may bold parts of the line (2026-12-08), so read to the block's end.
_EARN = re.compile(r"<b>([A-Z][A-Z.]{0,6})</b>\s*—\s*EPS(.*?)</p>"
                   r"|>\s*([A-Z][A-Z.]{0,6})\s*—\s*EPS(.*?)</(?:td|div|li|p)>", re.S)


def pm_earnings(html: str, limit: int = 3) -> list:
    """Overnight results from Pre-Market's code-built result lines: biggest
    pre-market reactions first, then names with no reaction yet."""
    sec = section_by_title(html, "Earnings") or html
    i = sec.find("Reported Since Last Close")
    block = sec[i:] if i >= 0 else sec
    j = block.find("<h3", 10)
    block = block[:j] if j > 0 else block
    found = [(m.group(1) or m.group(3), text(m.group(2) or m.group(4))) for m in _EARN.finditer(block)]
    # Or split into columns — ticker | result | '−5.8% at 8:40 ET' (2026-12-02).
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", block, re.S):
        cells = [text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if (len(cells) > 1 and re.fullmatch(r"[A-Z][A-Z.]{0,6}", cells[0]) and "EPS" in cells[1]
                and cells[0] not in {s for s, _ in found}):
            found.append((cells[0], " · ".join(cells[1:])))
    rows = []
    for sym, line in found:
        eps = re.search(r":\s*(BEAT|MISS|IN LINE)\s*([+\-−]?[\d.]+%)?", line)
        rev = re.search(r"(?:revenue|Rev)\b.*?:\s*(BEAT|MISS|IN LINE)", line)
        react = re.search(r"(?:pre-market\s*)?([+\-−][\d.]+%)\s*at\s*([\d:]+\s*(?:[AP]M\s*)?ET)", line)
        pct = float(react.group(1).replace("−", "-").rstrip("%")) if react else None
        rows.append({"symbol": sym, "eps": f"EPS {eps.group(1).lower()} {eps.group(2) or ''}".strip() if eps else "",
                     "revenue": f"revenue {rev.group(1).lower()}" if rev else "",
                     "reaction": react.group(1) if react else None, "pct": pct,
                     "unverified": "sources disagree" in line or "unconfirmed" in line})
    rows = [r for r in rows if not r["unverified"]]
    rows.sort(key=lambda r: (r["pct"] is None, -abs(r["pct"] or 0)))
    return rows[:limit]


_IMPORTANCE = re.compile(r"\s+(HIGH|MEGA|MEDIUM|LOW)$")
_CLOCK = re.compile(r"(\d{1,2}:\d{2}\s*[AP]M)")


def pm_calendar(html: str) -> dict:
    """Every row of Pre-Market's calendar: {'today': [...], 'tomorrow': [...]}.
    'Actual' is blank where the page said Awaiting (refresh_calendar fills it)."""
    sec = section_by_title(html, "Economic Calendar")
    t = re.search(r"<table[^>]*>(.*?)</table>", sec, re.S)
    out = {"today": [], "tomorrow": []}
    for c in _rows(t.group(1)) if t else []:
        clock = _CLOCK.search(c[0]) if c else None
        if len(c) < 2 or not clock or not re.match(r"(Tomorrow\s+)?\d{1,2}:\d{2}", c[0], re.I):
            continue
        imp = _IMPORTANCE.search(c[1])
        actual = c[3] if len(c) > 3 and re.search(r"\d", c[3]) else ""
        row = {"time": clock.group(1), "event": _IMPORTANCE.sub("", c[1]).strip(),
               "importance": imp.group(1) if imp else "",
               "consensus": re.sub(r"\s*est\.?$", "", c[2]).strip() if len(c) > 2 else "", "actual": actual}
        out["tomorrow" if c[0].lower().startswith("tomorrow") else "today"].append(row)
    return out


# ── released numbers the Pre-Market page did not have yet ────────────────
# Pre-Market collects at ~8:40 and its feed can lag the 8:30 releases
# (2026-12-03: both claims rows said 'Awaiting'). By ~9:05 the feed usually
# has them, so the Brief asks again for released rows only. Values come from
# the feed as published; the log records counts, never values.

def feed_calendar(day: str) -> list | None:
    """Today's US rows from the FMP economic calendar, or None on any failure."""
    try:
        from mwtc.sources import fmp
        rows = fmp.economic_calendar(days=1)
    except Exception as e:  # noqa: BLE001
        log.warning("calendar feed unavailable (%s)", type(e).__name__)
        return None
    if rows is None:
        return None
    return [r for r in rows if str(r.get("date", "")).startswith(day)]


def _tokens(name: str) -> set:
    name = re.sub(r"\([^)]*\)", " ", name.lower())
    return set(re.findall(r"[a-z0-9]+", name)) - {"the", "of", "s", "u"}


def _feed_match(event: str, feed: list) -> dict | None:
    want, best, score = _tokens(event), None, 0.0
    for r in feed:
        have = _tokens(str(r.get("event", "")))
        if not want or not have:
            continue
        s = 1.0 if want <= have and len(have) - len(want) <= 1 else len(want & have) / len(want | have)
        if s > score:
            best, score = r, s
    return best if score >= 0.6 else None


def _format_like(value, consensus: str, estimate) -> str:
    """The feed's number in the page's own units: '195K' + estimate 195000
    → actual 181000 shows as '181K'. Without a usable estimate to scale
    against, the feed's raw number is shown."""
    m = re.match(r"\s*([+\-−]?)\$?([\d,]*\.?\d+)\s*([A-Za-z%]*)", consensus or "")
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if m and estimate not in (None, "", 0):
        page = float(m.group(2).replace(",", "")) * (-1 if m.group(1) in "-−" and m.group(1) else 1)
        if page:
            ratio = float(estimate) / page
            for f in (1, 1e3, 1e6, 1e9, 1e-3):
                if abs(ratio - f) <= 0.02 * f:
                    v /= f
                    decimals = len(m.group(2).split(".")[1]) if "." in m.group(2) else 0
                    num = f"{abs(v):,.{decimals}f}"
                    sign = "−" if v < 0 else ("+" if m.group(1) == "+" else "")
                    return f"{sign}{num}{m.group(3)}"
    return f"{v:,.10g}"


def refresh_calendar(rows: list, t: datetime, feed: list | None) -> list:
    """Mark each of today's rows released/upcoming at time `t`, and fill a
    released row's blank actual from the feed when the feed has it. The feed's
    New York time wins over the page's (2026-12-09: Pre-Market printed UTC
    clocks as ET and put the 2 PM Fed decision at 7:00 PM)."""
    out, filled, missing, retimed = [], 0, 0, 0
    for r in rows:
        r = dict(r, status="upcoming", source="pre-market" if r.get("actual") else "")
        hit = _feed_match(r["event"], feed) if feed else None
        clock = (hit or {}).get("time_et", "").replace(" ET", "")
        if clock and clock != r["time"]:
            r["time"], retimed = clock, retimed + 1
        try:
            at = datetime.strptime(r["time"].replace(" ", ""), "%I:%M%p").replace(
                year=t.year, month=t.month, day=t.day, tzinfo=t.tzinfo)
            r["status"] = "released" if at <= t else "upcoming"
        except ValueError:
            pass
        if r["status"] == "released" and not r["actual"] and feed:
            hit = _feed_match(r["event"], feed)
            if hit and hit.get("actual") not in (None, ""):
                r["actual"] = _format_like(hit["actual"], r.get("consensus", ""), hit.get("estimate"))
                r["source"] = "feed" if r["actual"] else ""
        if r["status"] == "released" and not r["actual"]:
            missing += 1
        filled += r["source"] == "feed"
        out.append(r)
    log.info("calendar refresh: %d times corrected from the feed, %d released rows filled from the feed, "
             "%d released rows still without a number%s",
             retimed, filled, missing, "" if feed is not None else " (feed unavailable)")
    return out


_PENDING = re.compile(r"\b(pending|awaiting|still to come|yet to|due at|due out|scheduled for|on deck|ahead at|will (?:be )?(?:release|print|report|hit))\b", re.I)


def timing_problems(paragraph: str, rows: list) -> list:
    """Released events the paragraph calls pending (clause by clause)."""
    released = [r for r in rows if r.get("status") == "released"]
    bad = []
    for clause in re.split(r"[.;:,]\s+|\s+while\s+|\s+but\s+", paragraph):
        if not _PENDING.search(clause):
            continue
        for r in released:
            name = re.sub(r"\s*\([^)]*\)", "", r["event"])
            if r["time"].split()[0] in clause or name.lower() in clause.lower():
                bad.append(name)
    return sorted(set(bad))


def pm_bottom_line(html: str) -> dict:
    """Bias and primary risk from the Morning Playbook (key/value rows or
    'Label: text' paragraphs — the page uses both)."""
    sec = section_by_title(html, "Bottom Line")
    kv = {text(k).lower(): text(v) for k, v in re.findall(
        r'class="k"[^>]*>(.*?)</span>\s*<span class="v[^"]*"[^>]*>(.*?)</span>', sec, re.S)}
    flat = text(sec)
    def pick(*keys):
        for k in keys:
            for kk, v in kv.items():
                if kk.startswith(k):
                    return v
            # The stop labels are case-sensitive: "Event risk stacks up" is prose,
            # "Risk:" is the next label (2026-12-07 cut the line at "Event").
            m = re.search(r"(?i:" + re.escape(k) + r")\s*:\s*(.*?)(?=\s(?:Best|Strongest|Weak|Weakest|Opportunity|Risk|"
                          r"Primary risk|\d Key|Key levels|Level 1|\w+ takeaways)\b|$)", flat)
            if m:
                return m.group(1).strip()
        return ""
    return {"bias": pick("bias"), "risk": _clip(pick("primary risk", "risk"))}


def _clip(s: str, limit: int = 240) -> str:
    """Whole sentences up to `limit` characters (the first one always kept)."""
    out = ""
    for sent in re.split(r"(?<=[.!?])\s+", s):
        if out and len(out) + 1 + len(sent) > limit:
            break
        out = f"{out} {sent}".strip()
    return out


def si_picks(html: str, limit: int = 3) -> list:
    i = html.find('id="picks"')
    t = re.search(r"<table[^>]*>(.*?)</table>", html[i:], re.S) if i >= 0 else None
    out = []
    for c in _rows(t.group(1)) if t else []:
        if len(c) < 6 or not c[0].strip().isdigit():
            continue
        sym = re.match(r"([A-Z][A-Z.]{0,6})", c[1])
        out.append({"symbol": sym.group(1) if sym else c[1], "company": c[1].split("—", 1)[-1].strip(),
                    "direction": c[2], "score": re.sub(r"\D", "", c[3]), "catalyst": c[5]})
    return out[:limit]


def _first_clause(s: str, n: int = 90) -> str:
    s = re.split(r"[;.](?:\s|$)", s)[0].strip()
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + "…"


def mr_list(html: str, sid: str, limit: int = 4) -> list:
    i = html.find(f'id="{sid}"')
    t = re.search(r"<table[^>]*>(.*?)</table>", html[i:], re.S) if i >= 0 else None
    out = []
    rows = _rows(t.group(1)) if t else []
    head = [h.lower() for h in rows[0]] if rows else []
    why = next((k for k, h in enumerate(head) if h.startswith("why")), None)
    for c in rows[1:]:
        if len(c) < 3 or not re.match(r"[A-Z]", c[1] or ""):
            continue
        sym = re.match(r"([A-Z][A-Z.\-]{0,8})", c[1])
        out.append({"symbol": sym.group(1) if sym else c[1],
                    "why": _first_clause(c[why]) if why is not None and why < len(c) else ""})
    return out[:limit]


def gather(today: str, t: datetime | None = None) -> dict:
    """Everything the brief shows, read from today's published pages; `t` is
    the build time that decides which calendar rows are already released."""
    t = t or now_et()
    cars = {s: sidecar(s) for s in MORNING + ("market-wrap",)}
    fresh = {s: bool(cars[s] and cars[s].get("date") == today) for s in MORNING}
    pm = page("pre-market") if fresh["pre-market"] else ""
    gs = page("gap-risk") if fresh["gap-risk"] else ""
    si = page("sector-intelligence") if fresh["sector-intelligence"] else ""
    mr = page("mean-reversion") if fresh["mean-reversion"] else ""
    cal = pm_calendar(pm) if pm else {"today": [], "tomorrow": []}
    rows = refresh_calendar(cal["today"], t, [])
    if any(r["status"] == "released" and not r["actual"] for r in rows):
        rows = refresh_calendar(cal["today"], t, feed_calendar(today))
    return {
        "date": today, "built_at": t.strftime("%-I:%M %p ET"), "fresh": fresh, "sidecars": cars,
        "board": gap_board(gs) if gs else [],
        "earnings": pm_earnings(pm) if pm else [],
        "calendar": rows,
        "tomorrow": cal["tomorrow"],
        "bottom_line": pm_bottom_line(pm) if pm else {},
        "picks": si_picks(si) if si else [],
        "oversold": mr_list(mr, "oversold") if mr else [],
        "overbought": mr_list(mr, "overbought") if mr else [],
    }


# ── the agreement line ───────────────────────────────────────────────────

def _lean_of(car: dict | None) -> int | None:
    m = (car or {}).get("metric") or {}
    return m.get("value") if m.get("type") == "gauge" and isinstance(m.get("value"), (int, float)) else None


def agreement(facts: dict) -> dict:
    """Directional reads: Pre-Market, Sector Intelligence and Gap Scout's
    majority lean. Mean Reversion measures stretch, so it is reported apart."""
    votes = []
    for s in ("pre-market", "sector-intelligence"):
        v = _lean_of(facts["sidecars"].get(s)) if facts["fresh"].get(s) else None
        if v is not None:
            votes.append("bearish" if v <= -10 else "bullish" if v >= 10 else "mixed")
    dirs = [r["lean_dir"] for r in facts["board"] if r.get("lean_dir")]
    if dirs:
        down = sum(d == "down" for d in dirs)
        votes.append("bearish" if down > len(dirs) / 2 else "bullish" if down < len(dirs) / 2 else "mixed")
    bear, bull = votes.count("bearish"), votes.count("bullish")
    tone = "bearish" if bear > bull else "bullish" if bull > bear else "mixed"
    return {"n": len(votes), "bearish": bear, "bullish": bull, "tone": tone}


# ── the Big Picture paragraph ────────────────────────────────────────────

_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


_ROUNDED = re.compile(r"(?:\bnear|\babout|\baround|\broughly|\bapproximately|\bnearly|\balmost|~)\s*\$?\d", re.I)


def numbers_ok(paragraph: str, facts_text: str) -> bool:
    """Every number in the AI paragraph must appear in the facts it was given,
    and none may be a rounding ('VIX near 24' when the reports say 23.8 —
    2026-11-30, the first live run). Rounding words before a number fail."""
    if _ROUNDED.search(paragraph):
        return False
    have = {n.replace(",", "") for n in _NUM.findall(facts_text)}
    return all(n.replace(",", "") in have for n in _NUM.findall(paragraph))


def fallback_paragraph(facts: dict) -> str:
    cars = facts["sidecars"]
    parts = [((cars.get(s) or {}).get("headline") or "").strip() for s in ("sector-intelligence", "gap-risk")
             if facts["fresh"].get(s)]
    parts = [p if p.endswith((".", "!", "?")) else p + "." for p in parts if p]
    return " ".join(parts) or "Today’s morning reports are summarized below."


def big_picture(facts: dict) -> tuple[str, str]:
    """(paragraph, source) — source is 'ai' or 'code'."""
    facts_text = json.dumps({k: v for k, v in facts.items() if k != "fresh"}, ensure_ascii=False, default=str)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return fallback_paragraph(facts), "code"
    try:
        from anthropic import Anthropic
        client = Anthropic(max_retries=3, timeout=120)
        system = ("You write the opening paragraph of a 2-minute morning brief for options traders, "
                  "in Michael Wade's calm, risk-first voice. Use ONLY the facts provided. Every number "
                  "you write must appear in the facts exactly as given; never compute, round or add "
                  "numbers, and never write 'near', 'about', 'around', 'roughly', 'nearly', 'almost' or '~' "
                  "before a number. No greeting, no predictions, no trade instructions, no hype. "
                  f"The brief is published at {facts.get('built_at', 'the open')}: calendar events with "
                  "status 'released' have already happened — give their actual if one is listed, and never "
                  "call them pending, awaiting or upcoming. "
                  "Name each event the way the facts name it: Core PCE and PCE are different events, and so are "
                  "MoM and YoY; give each its own actual and consensus. "
                  "Plain text, 3-4 sentences, under 90 words.")
        messages = [{"role": "user", "content": "Facts from today's published reports (JSON):\n" + facts_text}]
        have = {n.replace(",", "") for n in _NUM.findall(facts_text)}
        for attempt in (1, 2):                       # one corrective retry, then code text
            resp = client.messages.create(model=MODEL, max_tokens=400, system=system, messages=messages)
            para = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            bad = [n for n in _NUM.findall(para) if n.replace(",", "") not in have]
            rounded = bool(_ROUNDED.search(para))
            words = len(para.split())
            late = timing_problems(para, facts.get("calendar") or [])
            wrong = label_check.label_problems(para, facts)
            if para and not bad and not rounded and words <= 110 and not late and not wrong:
                return para, "ai"
            log.warning("big-picture attempt %d rejected (numbers not in facts: %s; rounding word: %s; "
                        "words: %d; released events called pending: %s; numbers on the wrong name: %s)",
                        attempt, bad, rounded, words, late, wrong)
            problems = []
            if late:
                problems.append(f"these were already released before {facts.get('built_at')}, so do not call them "
                                "pending: " + ", ".join(late))
            if wrong:
                problems.append("these numbers are attached to the wrong name: " + "; ".join(wrong))
            if bad:
                problems.append("these numbers are not in the facts: " + ", ".join(bad))
            if rounded:
                problems.append("you used a rounding word before a number; quote the exact figure instead")
            if words > 110:
                problems.append(f"it is {words} words; keep it under 90")
            messages = messages + [{"role": "assistant", "content": para},
                                   {"role": "user", "content": "Rewrite it. Problems: " + "; ".join(problems) + "."}]
    except Exception as e:  # noqa: BLE001
        log.warning("big-picture call failed (%s) — using the code fallback", type(e).__name__)
    return fallback_paragraph(facts), "code"


# ── output ───────────────────────────────────────────────────────────────

def lean_cards(facts: dict) -> list:
    cars, fresh = facts["sidecars"], facts["fresh"]
    out = []
    for slug, name in (("pre-market", "Pre-Market"), ("sector-intelligence", "Sector Intel"),
                       ("gap-risk", "Gap Scout"), ("mean-reversion", "Mean Reversion"),
                       ("market-wrap", "Last Wrap")):
        car = cars.get(slug)
        ok = fresh.get(slug, True) and car
        v = _lean_of(car) if ok else None
        label = (car or {}).get("status_label", "") if ok else "not yet published"
        head_word = label.split("·")[0].strip()[:10]
        label = re.sub(r"^(PRE-MARKET|MARKET WRAP)\s*·\s*", "", label)
        if slug == "gap-risk" and "·" in label:          # 'NDX · EXTREME' → big NDX, label EXTREME RISK
            label = label.split("·", 1)[1].strip() + " RISK"
        label = " · ".join(p.strip() for p in label.split("·")[:2])
        if v is not None:
            big, tone = f"{v:+d}".replace("-", "−"), "neg" if v <= -10 else "pos" if v >= 10 else "wrn"
        elif ok:
            big, tone = head_word or "—", "wrn"
        else:
            big, tone = "—", "mut"
        out.append({"slug": slug, "name": name, "big": big, "label": label, "tone": tone})
    return out


def render(facts: dict, paragraph: str, t: datetime) -> str:
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    env = Environment(loader=FileSystemLoader(str(ROOT / "templates")), autoescape=select_autoescape(["html", "j2"]))
    agree = agreement(facts)
    tone_tag = {"bearish": ("RISK-OFF", "t-bear"), "bullish": ("RISK-ON", "t-bull")}.get(agree["tone"], ("MIXED", "t-neut"))
    html = env.get_template("morning-brief.html.j2").render(
        f=facts, paragraph=paragraph, agree=agree, cards=lean_cards(facts), tag=tone_tag,
        date_long=t.strftime("%A, %B %-d, %Y"))
    import datebar
    html = datebar.inject(html, datebar.long_date(t), datebar.clock(t), "2-MINUTE READ")
    return html


def sidecar_entry(facts: dict, t: datetime) -> dict:
    agree = agreement(facts)
    label = {"bearish": "RISK-OFF", "bullish": "RISK-ON"}.get(agree["tone"], "MIXED")
    head = f"{agree['bearish']} of {agree['n']} directional reads bearish" if agree["tone"] == "bearish" else \
           f"{agree['bullish']} of {agree['n']} directional reads bullish" if agree["tone"] == "bullish" else \
           "The morning reports are split"
    top = facts["board"][0] if facts["board"] else None
    if top:
        head += f" · {top['index']} gap risk {top['dial'].lower()} ({top['move']})"
    return {"date": facts["date"], "report": NAME, "status_label": f"2-MINUTE READ · {label}",
            "accent": {"bearish": "bear", "bullish": "bull"}.get(agree["tone"], "neutral"),
            "headline": head + ".", "metric": {"type": "text", "value": label}}


def publish(html: str, entry: dict, preview: bool = False) -> Path:
    if preview:
        out = SITE / "preview" / SLUG
        out.mkdir(parents=True, exist_ok=True)
        html = html.replace("<head>", '<head>\n<meta name="robots" content="noindex, nofollow">', 1)
        (out / "index.html").write_text(html, encoding="utf-8")
        return out / "index.html"
    import build
    d = SITE / SLUG
    d.mkdir(parents=True, exist_ok=True)
    idx_path = d / "index.json"
    try:
        entries = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        entries = []
    entries = [entry] + [e for e in entries if e.get("date") != entry["date"]]
    dated = sorted({e["date"] for e in entries}, reverse=True)[:KEEP]
    entries = [e for e in entries if e["date"] in dated]
    for f in d.glob("20??-??-??.html"):
        if f.stem not in dated:
            f.unlink()
    try:
        from mwtc import publish as mp
        html = mp.inject_previous_reports(html, SLUG, dated)
    except Exception as e:  # noqa: BLE001
        log.warning("previous-reports widget skipped (%s)", e)
    html = build.inject_dash_button(build.inject_hub_button(html))
    (d / f"{entry['date']}.html").write_text(html, encoding="utf-8")
    (d / "index.html").write_text(html, encoding="utf-8")
    idx_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    build.build_reports_hub()
    return d / "index.html"


# ── scheduling guard ─────────────────────────────────────────────────────

def due(t: datetime, force: bool = False) -> tuple[bool, str]:
    today = t.date().isoformat()
    if force:
        return True, "forced"
    try:
        import build
        if not build.market_open_today():
            return False, "market closed today"
    except Exception:  # noqa: BLE001
        if t.weekday() >= 5:
            return False, "weekend"
    if (SITE / SLUG / f"{today}.html").exists():
        return False, "today's brief already built"
    if t.hour < 8 or t.hour >= 16:
        return False, "outside the morning window"
    missing = [s for s in MORNING if (sidecar(s) or {}).get("date") != today]
    if missing:
        return False, "waiting for: " + ", ".join(missing)
    return True, "all four morning reports are in"


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--should-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--as-of", help="preview only: build as if at this ET clock time today, e.g. 9:03")
    a = ap.parse_args(argv)
    t = now_et()
    if a.as_of and a.preview:
        h, m = (int(x) for x in a.as_of.split(":"))
        t = t.replace(hour=h, minute=m, second=0, microsecond=0)
    ok, why = due(t, force=a.force or a.preview)
    print(f"Morning Brief: {why}")
    if a.should_run:
        return 0 if ok else 3
    if not ok:
        return 0
    facts = gather(t.date().isoformat(), t)
    para, src = big_picture(facts)
    print(f"Big Picture written by {src}")
    html = page_check.require_numbers(render(facts, para, t))
    out = publish(html, sidecar_entry(facts, t), preview=a.preview)
    print(f"Morning Brief → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
