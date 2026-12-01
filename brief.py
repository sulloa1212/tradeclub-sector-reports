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
# table cell ('SYM — EPS …', 2026-12-01) — the model chooses the layout.
_EARN = re.compile(r"<b>([A-Z][A-Z.]{0,6})</b>\s*—\s*EPS(.*?)</p>|>\s*([A-Z][A-Z.]{0,6})\s*—\s*EPS([^<]*)<", re.S)


def pm_earnings(html: str, limit: int = 3) -> list:
    """Overnight results from Pre-Market's code-built result lines: biggest
    pre-market reactions first, then names with no reaction yet."""
    sec = section_by_title(html, "Earnings") or html
    i = sec.find("Reported Since Last Close")
    block = sec[i:] if i >= 0 else sec
    j = block.find("<h3", 10)
    block = block[:j] if j > 0 else block
    rows = []
    for m in _EARN.finditer(block):
        sym, line = m.group(1) or m.group(3), text(m.group(2) or m.group(4))
        eps = re.search(r":\s*(BEAT|MISS|IN LINE)\s*([+\-−]?[\d.]+%)?", line)
        rev = re.search(r"revenue.*?:\s*(BEAT|MISS|IN LINE)", line)
        react = re.search(r"pre-market\s*([+\-−][\d.]+%)\s*at\s*([\d:]+\s*[AP]M ET)", line)
        pct = float(react.group(1).replace("−", "-").rstrip("%")) if react else None
        rows.append({"symbol": sym, "eps": f"EPS {eps.group(1).lower()} {eps.group(2) or ''}".strip() if eps else "",
                     "revenue": f"revenue {rev.group(1).lower()}" if rev else "",
                     "reaction": react.group(1) if react else None, "pct": pct,
                     "unverified": "sources disagree" in line or "unconfirmed" in line})
    rows = [r for r in rows if not r["unverified"]]
    rows.sort(key=lambda r: (r["pct"] is None, -abs(r["pct"] or 0)))
    return rows[:limit]


def pm_calendar(html: str, limit: int = 4) -> list:
    sec = section_by_title(html, "Economic Calendar")
    t = re.search(r"<table[^>]*>(.*?)</table>", sec, re.S)
    out = []
    for c in _rows(t.group(1)) if t else []:
        if len(c) >= 2 and re.match(r"\d{1,2}:\d{2}\s*[AP]M", c[0]):
            actual = c[3] if len(c) > 3 and c[3] and c[3].lower() not in ("awaiting", "—", "-") else ""
            out.append({"time": c[0], "event": c[1], "actual": actual})
    return out[:limit]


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
            m = re.search(re.escape(k) + r"\s*:\s*(.*?)(?=\s(?:Best|Strongest|Weak|Weakest|Opportunity|Risk|Primary risk|"
                          r"\d Key|Key levels|Level 1|\w+ takeaways)\b|$)", flat, re.I)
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


def gather(today: str) -> dict:
    """Everything the brief shows, read from today's published pages."""
    cars = {s: sidecar(s) for s in MORNING + ("market-wrap",)}
    fresh = {s: bool(cars[s] and cars[s].get("date") == today) for s in MORNING}
    pm = page("pre-market") if fresh["pre-market"] else ""
    gs = page("gap-risk") if fresh["gap-risk"] else ""
    si = page("sector-intelligence") if fresh["sector-intelligence"] else ""
    mr = page("mean-reversion") if fresh["mean-reversion"] else ""
    return {
        "date": today, "fresh": fresh, "sidecars": cars,
        "board": gap_board(gs) if gs else [],
        "earnings": pm_earnings(pm) if pm else [],
        "calendar": pm_calendar(pm) if pm else [],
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
                  "Plain text, 3-4 sentences, under 90 words.")
        messages = [{"role": "user", "content": "Facts from today's published reports (JSON):\n" + facts_text}]
        have = {n.replace(",", "") for n in _NUM.findall(facts_text)}
        for attempt in (1, 2):                       # one corrective retry, then code text
            resp = client.messages.create(model=MODEL, max_tokens=400, system=system, messages=messages)
            para = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            bad = [n for n in _NUM.findall(para) if n.replace(",", "") not in have]
            rounded = bool(_ROUNDED.search(para))
            words = len(para.split())
            if para and not bad and not rounded and words <= 110:
                return para, "ai"
            log.warning("big-picture attempt %d rejected (numbers not in facts: %s; rounding word: %s; "
                        "words: %d)", attempt, bad, rounded, words)
            problems = []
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
    a = ap.parse_args(argv)
    t = now_et()
    ok, why = due(t, force=a.force or a.preview)
    print(f"Morning Brief: {why}")
    if a.should_run:
        return 0 if ok else 3
    if not ok:
        return 0
    facts = gather(t.date().isoformat())
    para, src = big_picture(facts)
    print(f"Big Picture written by {src}")
    html = render(facts, para, t)
    out = publish(html, sidecar_entry(facts, t), preview=a.preview)
    print(f"Morning Brief → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
