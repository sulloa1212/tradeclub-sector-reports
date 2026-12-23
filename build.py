#!/usr/bin/env python3
"""
build.py — Multi-Sector Swing-Trade Report Site builder
=========================================================

What this does, in plain English:
  For each sector listed in `sectors.json`, it asks the Anthropic API (with live
  web search turned on) to run the swing-trade master prompt for that one sector.
  The model hands back a finished, self-contained HTML report plus a small JSON
  "sidecar" (score / label / TL;DR / top tickers). This script then:

    1. saves the report as site/<slug>/<today>.html
    2. copies it to site/<slug>/index.html  (so the folder root = latest report)
    3. keeps only the newest KEEP (=5) dated reports, deleting older ones
    4. rewrites site/<slug>/index.json with metadata for the kept reports
    5. drops a small navigation bar (back-to-hub link + "previous reports" menu)
       into every kept report
  Finally it rebuilds site/index.html (the hub) from every sector's latest entry.

Cloudflare Pages serves the `site/` folder, so once GitHub Actions commits the
changes the site updates automatically. No human is in the loop.

Safety rule: if a sector's API call fails or returns no valid sidecar, that
sector is SKIPPED and yesterday's files are left untouched — we never publish a
broken or empty page.

Requires the environment variable ANTHROPIC_API_KEY.
"""

import json
import os
import re
import sys
import time
import html
import datetime
import urllib.request
from zoneinfo import ZoneInfo
from pathlib import Path

import datebar
import page_check

import pandas_market_calendars as mcal
from anthropic import Anthropic
from jinja2 import Environment, FileSystemLoader, select_autoescape


# ─────────────────────────────────────────────────────────────────────────────
# CONFIG KNOBS — the things you are most likely to change live here.
# ─────────────────────────────────────────────────────────────────────────────

MODEL = "claude-sonnet-4-6"   # the model that writes the reports.
                              # Swap to "claude-opus-4-8" for higher quality at
                              # higher cost — just change this one line.

KEEP = 5                      # how many dated reports to keep per sector.
MAX_SEARCHES = 15             # max web searches the model may run per sector
                              # (caps cost). Raise/lower as needed.
MAX_TOKENS = 64000            # max length of the report the model may write.
                              # Reports are large (full HTML + SVG). Too low and
                              # the model gets cut off before the JSON sidecar,
                              # which makes the sector skip (2026-07-13: gap-risk
                              # hit the old 32000 cap twice on a catalyst-heavy
                              # Monday and published nothing). 64000 is Sonnet
                              # 4.6's output ceiling; billing is per token
                              # actually produced, so the max cap costs nothing
                              # extra on normal runs.

# Sectors are loaded from sectors.json so you can edit that ONE file to change
# what gets reported. (Edit sectors.json, not this list.)

# --- Notifications ---------------------------------------------------------
# When the reports are published, build.py sends ONE notification. It picks the
# channel by which credentials are set in the environment:
#   1. Telegram  — if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set (preferred;
#                  needs no domain or DNS).
#   2. Email via Resend — else if RESEND_API_KEY is set (needs a Resend-verified
#                  sending domain, i.e. DNS access).
#   3. Otherwise the notification is skipped (the build still succeeds).
#
# Telegram: TELEGRAM_BOT_TOKEN is a GitHub secret; TELEGRAM_CHAT_ID is a repo
# variable holding one chat id, or several comma-separated (one message each).

SITE_URL = (os.environ.get("SITE_URL") or "").rstrip("/")     # public hub URL,
#   e.g. https://tradeclub-sector-reports.pages.dev — set via the SITE_URL repo
#   variable so the notification can link to the reports. Empty = links omitted.

# Email (Resend) fallback settings. Only used if Telegram isn't configured.
EMAIL_TO = ["support@mwtradecoach.com", "sulloa@treelink.lat"]   # who gets emailed
EMAIL_FROM = (os.environ.get("EMAIL_FROM")
              or "MW Trade AI Reports <reports@mwtradecoach.com>")
# ^ the "from" address MUST be on a domain you've verified in Resend.

# --- Cost estimation (drives the per-run cost report + the email) ---
# Dollars per 1,000,000 tokens. cache_write = 1.25x input, cache_read = 0.1x
# input (Anthropic prompt-cache pricing). Web search is billed separately.
PRICING = {
    "claude-sonnet-4-6": {"in": 3.0, "out": 15.0, "cache_write": 3.75, "cache_read": 0.30},
    "claude-opus-4-8":   {"in": 5.0, "out": 25.0, "cache_write": 6.25, "cache_read": 0.50},
}
WEB_SEARCH_COST_PER_1K = 10.0   # $10 per 1,000 web searches


# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"                 # build output Cloudflare serves
TEMPLATES = ROOT / "templates"
MASTER_PROMPT_PATH = ROOT / "master_prompt.md"
SECTORS_PATH = ROOT / "sectors.json"

# Markers wrapping the injected navigation bar. They let us strip and re-build
# the bar cleanly on every run without touching the model's report HTML.
NAV_START = "<!--TC_NAV_START-->"
NAV_END = "<!--TC_NAV_END-->"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _overload_pause(e: Exception) -> None:
    """Anthropic 529 'overloaded' lasts minutes, not milliseconds — an instant
    retry just fails again (2026-09-23: both 9:00 AM gap attempts died within
    the same second and the morning edition was lost). Wait it out first."""
    s = str(e).lower()
    if "529" in s or "overloaded" in s or "rate_limit" in s:
        print("  .. API overloaded/rate-limited — waiting 120s before the retry...")
        time.sleep(120)
# The run-time stamp every engine (gap) page prints in its header, e.g.
# "~9:02 AM ET". First match in the file = the header (body prose can also
# contain times); shared meaning with the workflow's pm-window guard.
_STAMP_RE = re.compile(r"~\d{1,2}:\d{2} [AP]M ET")

env = Environment(
    loader=FileSystemLoader(str(TEMPLATES)),
    autoescape=select_autoescape(["html", "xml", "j2"]),
)


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────

def today_str() -> str:
    """Today's date on the US MARKET clock (ET), never UTC. On 2026-08-27 a
    GitHub backup cron fired 8.5h late at 9:04 PM ET — past UTC midnight — so
    the rebuild stamped Thursday's post-market report as 2026-08-28.html and
    Friday's real run then skipped itself as "already built"."""
    return datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def now_stamp() -> str:
    """Human-readable generation timestamp for the hub header (US Eastern —
    the audience's market clock, same clock as file dates / idempotency)."""
    from zoneinfo import ZoneInfo
    now = datetime.datetime.now(ZoneInfo("America/New_York"))
    hour = str((now.hour % 12) or 12)
    return f"{now.strftime('%Y-%m-%d')} {hour}:{now.strftime('%M')} {now.strftime('%p')} ET"


def now_et_line() -> str:
    """The real current date/weekday/time in ET, for anchoring the model's
    run-type and 'today' references. The model must not re-derive the weekday
    itself — a live run mislabeled Wednesday July 8 as 'Tuesday, post-market'."""
    from zoneinfo import ZoneInfo
    now = datetime.datetime.now(ZoneInfo("America/New_York"))
    day = str(now.day)
    hour = str((now.hour % 12) or 12)
    return (f"{now.strftime('%A')}, {now.strftime('%B')} {day}, {now.year}, "
            f"{hour}:{now.strftime('%M')} {now.strftime('%p')} ET")


def market_open_today() -> bool:
    """True if the NYSE holds a regular session today.

    Uses the official NYSE calendar (via pandas_market_calendars), so weekends,
    public holidays and any other non-trading day are handled automatically:
    on a closed day the schedule for that single date comes back empty."""
    today = today_str()
    schedule = mcal.get_calendar("NYSE").schedule(start_date=today, end_date=today)
    return not schedule.empty


def force_run() -> bool:
    """Manual override (FORCE_RUN=1) to run on a closed day. Needed for on-demand
    test runs and for the weekend/holiday Gap Risk Report (which is authored on a
    Friday/pre-holiday session but may be re-run over a closed day). Off by
    default, so scheduled weekday builds are unaffected."""
    return os.environ.get("FORCE_RUN", "").strip().lower() in ("1", "true", "yes")


def slugify(name: str) -> str:
    """'Health Care' -> 'health-care' (lowercase, spaces -> hyphens)."""
    return re.sub(r"\s+", "-", name.strip().lower())


def load_sectors() -> list:
    return json.loads(SECTORS_PATH.read_text(encoding="utf-8"))


# ─────────────────────────────────────────────────────────────────────────────
# Talking to the model
# ─────────────────────────────────────────────────────────────────────────────

# Appended to the prompt on a retry when the first reply couldn't be parsed.
RETRY_REMINDER = (
    "REMINDER — OUTPUT FORMAT IS MANDATORY: a previous attempt could not be "
    "parsed. Produce the full HTML report, then END your reply with a single "
    "fenced ```json code block containing the sidecar object exactly as "
    "specified (keys: sector, date, direction_score, label, conviction, tldr, "
    "top_stocks). That ```json block MUST be the very last thing in your "
    "response — write nothing after its closing ```."
)


def call_model(client: Anthropic, master_prompt: str, sector: str,
               extra_instruction: str = "") -> tuple:
    """Run the master prompt for ONE sector with live web search enabled.

    Returns (text, usage, stop_reason). We return usage even when the reply is
    unusable (e.g. truncated) so the caller can still bill the tokens it cost;
    the caller decides whether the reply is good enough to use.

    The master prompt is sent as its own content block with prompt caching on,
    so after the first sector it is served from cache (it's identical every
    time) — only the short 'SECTOR: <name>' line changes per call.

    `extra_instruction`, if given, is appended after the SECTOR line (used by the
    one-shot retry to force the required format). It stays OUT of the cached
    block so prompt caching on the master prompt still applies.
    """
    resp = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        tools=[{
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": MAX_SEARCHES,
        }],
        messages=[{
            "role": "user",
            "content": [
                # Big, identical-every-time block -> cache it.
                {"type": "text", "text": master_prompt,
                 "cache_control": {"type": "ephemeral"}},
                # The only part that changes per sector (plus an optional
                # one-shot reminder on a retry).
                {"type": "text",
                 "text": f"\n\nSECTOR: {sector}"
                         + (f"\n\n{extra_instruction}" if extra_instruction else "")},
            ],
        }],
    )
    # Stitch together the plain-text blocks (skip web-search tool blocks).
    text = "".join(
        block.text for block in resp.content
        if getattr(block, "type", None) == "text"
    )
    return text, resp.usage, getattr(resp, "stop_reason", None)


# ─────────────────────────────────────────────────────────────────────────────
# Parsing the model's reply: report HTML + JSON sidecar
# ─────────────────────────────────────────────────────────────────────────────

SIDECAR_KEYS = ["sector", "date", "direction_score", "label", "conviction",
                "tldr", "top_stocks"]
VALID_LABELS = {"BULLISH", "BEARISH", "NEUTRAL"}
VALID_CONVICTION = {"High", "Medium", "Low"}


def _iter_balanced_objects(text: str):
    """Yield (start, end) character spans of every top-level ``{...}`` object in
    `text`, correctly ignoring braces that appear inside JSON string literals
    (so a brace in a "tldr" value, or a CSS ``{ }`` block, doesn't fool it).
    Top-level = brace depth returns to zero; nested objects stay part of their
    enclosing span."""
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start != -1:
                    yield (start, i + 1)
                    start = -1


def _find_sidecar(text: str):
    """Locate the JSON sidecar tolerantly and return (sidecar_dict, start_index).

    Two passes:
      1. Preferred — the LAST fenced ```json ... ``` block.
      2. Fallback — the LAST balanced top-level ``{...}`` object that parses as
         JSON (preferring one that actually looks like our sidecar). This
         rescues replies where the model dropped the fence or added trailing
         text after the JSON. CSS/JS braces are skipped automatically because
         they don't parse as JSON."""
    # Pass 1: a properly fenced json block (the normal, happy path).
    for m in reversed(list(re.finditer(r"```json\s*(.*?)```", text, re.DOTALL))):
        try:
            return json.loads(m.group(1).strip()), m.start()
        except Exception:
            break  # fence exists but is malformed -> fall through to pass 2

    # Pass 2: scan for balanced top-level objects and parse them.
    parsed = []  # list of (start_index, dict)
    for s, e in _iter_balanced_objects(text):
        try:
            obj = json.loads(text[s:e])
        except Exception:
            continue
        if isinstance(obj, dict):
            parsed.append((s, obj))
    if parsed:
        # Prefer the last object that looks like the sidecar; else the last dict.
        for s, obj in reversed(parsed):
            if "direction_score" in obj:
                return obj, s
        return parsed[-1][1], parsed[-1][0]

    raise ValueError("no parseable JSON sidecar found in model output")


def extract_parts(text: str):
    """Split the reply into (report_html, sidecar_dict).

    The model emits the HTML report first, then the JSON sidecar last. We locate
    the sidecar tolerantly (see _find_sidecar) and treat everything before it as
    the report HTML (stripping an optional wrapping ```html / ```json fence)."""
    sidecar, start = _find_sidecar(text)

    body = text[:start].strip()
    # The model is told to emit the report first, but it sometimes prefixes the
    # report with reasoning/chatter and wraps the report in a ```html fence. If
    # such a fence exists anywhere, the real report begins right after its opener
    # — drop everything before it (so the preamble never reaches the page). If
    # there is no fence, fall back to trimming any prose before the first HTML
    # tag. Finally strip a dangling closing fence (```html / ```json).
    fence = re.search(r"```html\s*", body)
    if fence:
        body = body[fence.end():]
    else:
        m = re.search(r"(?is)<!doctype\s+html|<html[\s>]|<body[\s>]", body)
        if m:
            body = body[m.start():]
    # The report is a complete HTML document, so drop anything the model appended
    # after the closing </html> (e.g. a stray ``` fence and a citations summary).
    end = body.rfind("</html>")
    if end != -1:
        body = body[:end + len("</html>")]
    body = re.sub(r"\n?```(?:json|html)?\s*$", "", body).strip()
    if not body:
        raise ValueError("report HTML was empty")
    return body, sidecar


def validate_sidecar(s: dict):
    """Fail loudly if the sidecar is missing fields or out of range."""
    missing = [k for k in SIDECAR_KEYS if k not in s]
    if missing:
        raise ValueError(f"sidecar missing fields: {missing}")
    if s["label"] not in VALID_LABELS:
        raise ValueError(f"bad label: {s['label']!r}")
    if s["conviction"] not in VALID_CONVICTION:
        raise ValueError(f"bad conviction: {s['conviction']!r}")
    score = float(s["direction_score"])
    if not (-100 <= score <= 100):
        raise ValueError(f"direction_score out of range: {score}")
    if not isinstance(s["top_stocks"], list) or not s["top_stocks"]:
        raise ValueError("top_stocks must be a non-empty list")


# ─────────────────────────────────────────────────────────────────────────────
# Cost accounting
# ─────────────────────────────────────────────────────────────────────────────

_COUNT_KEYS = ("input", "output", "cache_write", "cache_read", "web_searches")


def usage_counts(usage) -> dict:
    """Pull the token / web-search counts out of one API response's usage."""
    st = getattr(usage, "server_tool_use", None)
    return {
        "input": getattr(usage, "input_tokens", 0) or 0,
        "output": getattr(usage, "output_tokens", 0) or 0,
        "cache_write": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        "cache_read": getattr(usage, "cache_read_input_tokens", 0) or 0,
        "web_searches": (getattr(st, "web_search_requests", 0) or 0) if st else 0,
    }


def add_counts(a: dict, b: dict) -> dict:
    return {k: a.get(k, 0) + b.get(k, 0) for k in _COUNT_KEYS}


def cost_of(counts: dict) -> float:
    """Dollar cost for a bundle of token / web-search counts at MODEL's prices."""
    p = PRICING.get(MODEL, PRICING["claude-sonnet-4-6"])
    tokens = (counts["input"] * p["in"]
              + counts["output"] * p["out"]
              + counts["cache_write"] * p["cache_write"]
              + counts["cache_read"] * p["cache_read"]) / 1_000_000
    return tokens + counts["web_searches"] * WEB_SEARCH_COST_PER_1K / 1000


# ─────────────────────────────────────────────────────────────────────────────
# Navigation bar injection
# ─────────────────────────────────────────────────────────────────────────────

def render_nav(sector: str, slug: str, current_date: str, others: list) -> str:
    """Render the injected nav bar (templates/report.html.j2).

    `others` = the OTHER kept reports for this sector (newest first), each a
    dict with at least 'date' and 'label'."""
    tmpl = env.get_template("report.html.j2")
    return tmpl.render(sector=sector, slug=slug,
                       current_date=current_date, entries=others)


def strip_nav(html: str) -> str:
    """Remove any previously injected nav bar so we can re-insert a fresh one."""
    return re.sub(
        re.escape(NAV_START) + r".*?" + re.escape(NAV_END),
        "", html, flags=re.DOTALL,
    )


def inject_nav(html: str, nav: str) -> str:
    """Insert the nav bar right after the opening <body> tag (or at the very
    top if the document has no <body>)."""
    wrapped = f"{NAV_START}{nav}{NAV_END}"
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    if m:
        return html[:m.end()] + wrapped + html[m.end():]
    return wrapped + html


# ─────────────────────────────────────────────────────────────────────────────
# Per-sector build
# ─────────────────────────────────────────────────────────────────────────────

def _record(sector, slug, status, usages, attempts, sidecar=None, date=None) -> dict:
    """Assemble the per-sector result (status + cost) returned to main()."""
    counts = {k: 0 for k in _COUNT_KEYS}
    for u in usages:
        counts = add_counts(counts, usage_counts(u))
    rec = {"sector": sector, "slug": slug, "status": status,
           "attempts": attempts, "counts": counts, "cost": cost_of(counts)}
    if status == "ok" and sidecar:
        rec.update({
            "date": date,
            "label": sidecar["label"],
            "direction_score": int(round(float(sidecar["direction_score"]))),
            "conviction": sidecar["conviction"],
            "tldr": sidecar["tldr"],
        })
    return rec


def build_sector(client: Anthropic, master_prompt: str, sector: str) -> dict:
    """Build one sector. Returns a result record (status + cost). On a skip,
    yesterday's files are left exactly as they were."""
    slug = slugify(sector)
    print(f"\n=== {sector}  ({slug}) ===")

    # 1) Ask the model, parse, and validate. If anything fails, make ONE
    #    automatic retry with a forceful format reminder before giving up. Only
    #    after the retry ALSO fails do we skip and keep yesterday's report.
    #    Every call's usage is recorded (even failed/truncated ones) so the cost
    #    report counts what the run actually spent, retries included.
    usages = []

    def attempt(extra=""):
        text, usage, stop_reason = call_model(client, master_prompt, sector, extra)
        if usage is not None:
            usages.append(usage)
        if not text.strip():
            raise ValueError("model returned no text")
        if stop_reason == "max_tokens":
            raise ValueError(
                f"report was truncated at MAX_TOKENS={MAX_TOKENS} "
                "(raise MAX_TOKENS so the full report + sidecar fit)")
        body, sidecar = extract_parts(text)
        validate_sidecar(sidecar)
        return body, sidecar

    attempts = 1
    try:
        body, sidecar = attempt()
    except Exception as e:
        print(f"  !! attempt 1 failed — {e}")
        _overload_pause(e)
        print(f"  !! retrying '{sector}' once with a stricter format reminder...")
        attempts = 2
        try:
            body, sidecar = attempt(RETRY_REMINDER)
        except Exception as e2:
            print(f"  !! SKIPPED — {e2}")
            print(f"  !! Keeping yesterday's report for '{sector}'.")
            return _record(sector, slug, "skipped", usages, attempts)
        print(f"  .. retry succeeded for '{sector}'.")

    sector_dir = SITE / slug
    sector_dir.mkdir(parents=True, exist_ok=True)

    # Use the model's date if it looks right, otherwise today's UTC date.
    today = str(sidecar.get("date", "")).strip()
    if not DATE_RE.match(today):
        today = today_str()

    # 2) Save today's raw report (nav bar is added in step 5).
    (sector_dir / f"{today}.html").write_text(body, encoding="utf-8")

    # 3) Carry forward metadata for older dates from the existing index.json,
    #    then add/replace today's entry.
    index_path = sector_dir / "index.json"
    meta_by_date = {}
    if index_path.exists():
        try:
            for e in json.loads(index_path.read_text(encoding="utf-8")):
                if "date" in e:
                    meta_by_date[e["date"]] = e
        except Exception:
            meta_by_date = {}
    meta_by_date[today] = {
        "date": today,
        "label": sidecar["label"],
        "direction_score": int(round(float(sidecar["direction_score"]))),
        "conviction": sidecar["conviction"],
        "tldr": sidecar["tldr"],
    }

    # 4) Prune: keep the newest KEEP dated files, delete the rest.
    dated = sorted(
        (p.stem for p in sector_dir.glob("*.html") if DATE_RE.match(p.stem)),
        reverse=True,
    )
    keep = dated[:KEEP]
    for old in dated[KEEP:]:
        (sector_dir / f"{old}.html").unlink(missing_ok=True)
        meta_by_date.pop(old, None)
        print(f"  pruned old report: {old}.html")

    # Write index.json (newest first) for the kept reports only.
    kept_entries = [meta_by_date[d] for d in keep if d in meta_by_date]
    index_path.write_text(
        json.dumps(kept_entries, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # 5) (Re)build the nav bar on EVERY kept report so each dropdown is current.
    for d in keep:
        f = sector_dir / f"{d}.html"
        raw = strip_nav(f.read_text(encoding="utf-8"))
        others = [e for e in kept_entries if e["date"] != d]
        f.write_text(inject_nav(raw, render_nav(sector, slug, d, others)),
                     encoding="utf-8")

    # 6) The latest report becomes the folder's index.html.
    latest = (sector_dir / f"{today}.html").read_text(encoding="utf-8")
    (sector_dir / "index.html").write_text(latest, encoding="utf-8")

    print(f"  OK — {sidecar['label']} {meta_by_date[today]['direction_score']:+d} "
          f"({sidecar['conviction']} conviction), {len(keep)} report(s) kept")
    return _record(sector, slug, "ok", usages, attempts, sidecar, today)


# ─────────────────────────────────────────────────────────────────────────────
# Hub page
# ─────────────────────────────────────────────────────────────────────────────

def build_hub(sectors: list):
    """Rebuild site/index.html from every sector's latest index.json entry."""
    cards = []
    for sector in sectors:
        slug = slugify(sector)
        idx = SITE / slug / "index.json"
        if not idx.exists():
            continue
        try:
            entries = json.loads(idx.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not entries:
            continue
        latest = entries[0]
        # history = the previously-kept reports (newest first), excluding the
        # latest one the card already links to. Powers the per-card "Previous
        # reports" dropdown on the hub.
        cards.append({"sector": sector, "slug": slug, **latest,
                      "history": entries[1:]})

    html = env.get_template("hub.html.j2").render(
        cards=cards, generated=now_stamp())
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "index.html").write_text(html, encoding="utf-8")
    print(f"\nHub rebuilt with {len(cards)} sector card(s).")


# ─────────────────────────────────────────────────────────────────────────────
# Cost report + email notification
# ─────────────────────────────────────────────────────────────────────────────

def summarize_cost(records: list) -> dict:
    """Print a per-sector + total cost table to the log; return the totals."""
    total = {k: 0 for k in _COUNT_KEYS}
    print(f"\n----- Cost report (model: {MODEL}) -----")
    print(f"  {'sector':<16}{'status':<9}{'input':>9}{'output':>8}"
          f"{'cache_rd':>10}{'web':>5}{'cost':>9}")
    for r in records:
        c = r["counts"]
        total = add_counts(total, c)
        note = f"  (x{r['attempts']})" if r["attempts"] > 1 else ""
        print(f"  {r['sector']:<16}{r['status']:<9}{c['input']:>9}{c['output']:>8}"
              f"{c['cache_read']:>10}{c['web_searches']:>5}{('$%.3f' % r['cost']):>9}{note}")
    total_cost = cost_of(total)
    print(f"  {'TOTAL':<16}{'':<9}{total['input']:>9}{total['output']:>8}"
          f"{total['cache_read']:>10}{total['web_searches']:>5}{('$%.2f' % total_cost):>9}")
    print(f"  Estimated cost for today's run: ${total_cost:.2f}")
    return {"counts": total, "cost": total_cost}


def _label_color(label: str) -> str:
    return {"BULLISH": "#16a34a", "BEARISH": "#dc2626"}.get(label, "#64748b")


def build_email_html(records: list, cost: dict, date: str) -> str:
    """Compose the notification email body (inline-styled HTML)."""
    n_ok = sum(1 for r in records if r["status"] == "ok")
    hub = f'<p><a href="{SITE_URL}/" style="color:#2563eb">Open the hub &rarr;</a></p>' if SITE_URL else ""

    sector_rows = []
    for r in records:
        if r["status"] == "ok":
            link = f'{SITE_URL}/{r["slug"]}/' if SITE_URL else ""
            name = (f'<a href="{link}" style="color:#0f172a;text-decoration:none;font-weight:600">{r["sector"]}</a>'
                    if link else f'<b>{r["sector"]}</b>')
            badge = (f'<span style="background:{_label_color(r["label"])};color:#fff;font-size:11px;'
                     f'font-weight:700;padding:2px 7px;border-radius:4px">{r["label"]}</span>')
            call = f'{badge} &nbsp;<b>{r["direction_score"]:+d}</b> &middot; {r["conviction"]}'
            tldr = r["tldr"]
        else:
            name = r["sector"]
            call = '<span style="color:#b45309">kept yesterday\'s report</span>'
            tldr = '<span style="color:#94a3b8">refresh failed &mdash; skipped</span>'
        sector_rows.append(
            f'<tr><td style="padding:8px 10px;border-bottom:1px solid #eee;vertical-align:top">{name}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;vertical-align:top;white-space:nowrap">{call}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;color:#475569">{tldr}</td></tr>')

    cost_rows = []
    for r in records:
        c = r["counts"]
        cost_rows.append(
            f'<tr><td style="padding:5px 10px;border-bottom:1px solid #f1f5f9">{r["sector"]}</td>'
            f'<td style="padding:5px 10px;border-bottom:1px solid #f1f5f9;text-align:right">{c["input"]:,}</td>'
            f'<td style="padding:5px 10px;border-bottom:1px solid #f1f5f9;text-align:right">{c["output"]:,}</td>'
            f'<td style="padding:5px 10px;border-bottom:1px solid #f1f5f9;text-align:right">{c["web_searches"]}</td>'
            f'<td style="padding:5px 10px;border-bottom:1px solid #f1f5f9;text-align:right">${r["cost"]:.3f}</td></tr>')
    t = cost["counts"]

    return f"""\
<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:640px;margin:0 auto;color:#0f172a">
  <h2 style="margin:0 0 4px">Swing-Trade Sector Reports are live</h2>
  <p style="color:#64748b;margin:0 0 16px">{date} &middot; {n_ok}/{len(records)} sectors refreshed
     &middot; estimated cost <b>${cost['cost']:.2f}</b></p>
  {hub}
  <table style="border-collapse:collapse;width:100%;font-size:14px;margin:8px 0 24px">
    <thead><tr style="text-align:left;color:#64748b;font-size:12px">
      <th style="padding:6px 10px">Sector</th><th style="padding:6px 10px">Call</th><th style="padding:6px 10px">TL;DR</th>
    </tr></thead>
    <tbody>{''.join(sector_rows)}</tbody>
  </table>

  <h3 style="margin:0 0 6px;font-size:15px">Today's cost &mdash; ${cost['cost']:.2f} <span style="color:#94a3b8;font-weight:400">({MODEL})</span></h3>
  <table style="border-collapse:collapse;width:100%;font-size:13px;color:#334155">
    <thead><tr style="text-align:right;color:#94a3b8;font-size:11px">
      <th style="padding:5px 10px;text-align:left">Sector</th><th style="padding:5px 10px">Input tok</th>
      <th style="padding:5px 10px">Output tok</th><th style="padding:5px 10px">Searches</th><th style="padding:5px 10px">Cost</th>
    </tr></thead>
    <tbody>{''.join(cost_rows)}
      <tr style="font-weight:700"><td style="padding:6px 10px">TOTAL</td>
        <td style="padding:6px 10px;text-align:right">{t['input']:,}</td>
        <td style="padding:6px 10px;text-align:right">{t['output']:,}</td>
        <td style="padding:6px 10px;text-align:right">{t['web_searches']}</td>
        <td style="padding:6px 10px;text-align:right">${cost['cost']:.2f}</td></tr>
    </tbody>
  </table>
  <p style="color:#94a3b8;font-size:12px;margin-top:18px">Cost is an estimate from token usage at list prices
     (web search billed at ${WEB_SEARCH_COST_PER_1K:.0f}/1,000). Cloudflare may take a minute to publish.
     Educational analysis, not financial advice.</p>
</div>"""


def send_email_resend(api_key: str, subject: str, html: str):
    """POST the notification to the Resend API."""
    payload = json.dumps({
        "from": EMAIL_FROM, "to": EMAIL_TO, "subject": subject, "html": html,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails", data=payload, method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def build_telegram_message(records: list, cost: dict, date: str) -> str:
    """Compose the notification as a Telegram HTML message (no tables — Telegram
    only supports a small HTML subset, so we use one line per sector)."""
    n_ok = sum(1 for r in records if r["status"] == "ok")
    dot = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "⚪"}
    e = html.escape
    lines = ["<b>📊 Swing-Trade Sector Reports are live</b>",
             f"{date} · {n_ok}/{len(records)} refreshed · est. cost ${cost['cost']:.2f}",
             ""]
    for r in records:
        if r["status"] == "ok":
            lines.append(f"{dot.get(r['label'], '⚪')} <b>{e(r['sector'])}</b> "
                         f"{r['label']} {r['direction_score']:+d} · {e(r['conviction'])}")
            lines.append(f"   <i>{e(r['tldr'])}</i>")
        else:
            lines.append(f"⏭️ <b>{e(r['sector'])}</b> — kept yesterday's (refresh failed)")
    if SITE_URL:
        lines += ["", f'<a href="{e(SITE_URL)}/">Open the hub →</a>']
    per_sector = " · ".join(f"{e(r['sector'])} ${r['cost']:.2f}" for r in records)
    lines += ["", f"<b>Today's cost: ${cost['cost']:.2f}</b> ({e(MODEL)})", per_sector]
    return "\n".join(lines)


def send_telegram(token: str, chat_id: str, text: str):
    """POST one message to the Telegram Bot API."""
    payload = json.dumps({
        "chat_id": chat_id, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def is_preview() -> bool:
    """A preview build publishes nothing, so it must announce nothing."""
    return os.environ.get("PREVIEW", "").strip().lower() in ("1", "true", "yes")


def notify(records: list, cost: dict, date: str):
    """Send ONE notification that the reports are live, with today's cost.
    Channel is chosen by which credentials are configured (Telegram preferred)."""
    if is_preview():
        print("  .. PREVIEW run — no notification sent.")
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        text = build_telegram_message(records, cost, date)
        chat_ids = [c.strip() for c in chat.split(",") if c.strip()]
        for cid in chat_ids:
            send_telegram(token, cid, text)
        print(f"  .. Telegram notification sent to {len(chat_ids)} chat(s).")
        return

    api_key = os.environ.get("RESEND_API_KEY")
    if api_key:
        n_ok = sum(1 for r in records if r["status"] == "ok")
        subject = (f"AI Sector Reports live — {date} "
                   f"({n_ok}/{len(records)} refreshed, ${cost['cost']:.2f})")
        send_email_resend(api_key, subject, build_email_html(records, cost, date))
        print(f"  .. notification email sent to {', '.join(EMAIL_TO)}.")
        return

    print("  .. no notifier configured (set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID, "
          "or RESEND_API_KEY) — skipping notification.")


def build_reports_telegram_message(records: list, cost: dict, date: str) -> str:
    """Report-shaped Telegram message (the registry build's records carry
    status_label/accent/headline, not the sector label/score fields)."""
    n_ok = sum(1 for r in records if r["status"] == "ok")
    dot = {"bull": "🟢", "bear": "🔴", "neutral": "⚪", "warn": "🟠"}
    e = html.escape
    lines = ["<b>🧠 Trade Club AI reports are live</b>",
             f"{date} · {n_ok}/{len(records)} built · est. cost ${cost['cost']:.2f}",
             ""]
    for r in records:
        name = e(str(r.get("sector", "")))  # the record's 'sector' holds the report name
        if r["status"] == "ok":
            lines.append(f"{dot.get(r.get('accent'), '⚪')} <b>{name}</b> — "
                         f"{e(str(r.get('status_label', '')))}")
            if r.get("headline"):
                lines.append(f"   <i>{e(str(r['headline']))}</i>")
        else:
            lines.append(f"⏭️ <b>{name}</b> — kept yesterday's (build failed)")
    if SITE_URL:
        lines += ["", f'<a href="{e(SITE_URL)}/">Open the hub →</a>']
    per = " · ".join(f"{e(str(r.get('sector', '')))} ${r['cost']:.2f}" for r in records)
    lines += ["", f"<b>Today's cost: ${cost['cost']:.2f}</b> ({e(MODEL)})", per]
    return "\n".join(lines)


def notify_reports(records: list, cost: dict, date: str):
    """Notify that the registry reports are live (report-shaped). Telegram
    preferred, then Resend email; skips cleanly if neither is configured."""
    if is_preview():
        print("  .. PREVIEW run — no notification sent.")
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        text = build_reports_telegram_message(records, cost, date)
        chat_ids = [c.strip() for c in chat.split(",") if c.strip()]
        for cid in chat_ids:
            send_telegram(token, cid, text)
        print(f"  .. Telegram notification sent to {len(chat_ids)} chat(s).")
        return
    api_key = os.environ.get("RESEND_API_KEY")
    if api_key:
        n_ok = sum(1 for r in records if r["status"] == "ok")
        names = ", ".join(str(r.get("sector", "")) for r in records if r["status"] == "ok")
        subject = (f"Trade Club AI reports live — {date} "
                   f"({n_ok}/{len(records)}, ${cost['cost']:.2f})")
        body = ("<p>" + html.escape(names or "no reports") + "</p>"
                + f"<p>Estimated cost: ${cost['cost']:.2f} ({html.escape(MODEL)})</p>"
                + (f'<p><a href="{html.escape(SITE_URL)}/">Open the hub</a></p>'
                   if SITE_URL else ""))
        send_email_resend(api_key, subject, body)
        print(f"  .. notification email sent to {', '.join(EMAIL_TO)}.")
        return
    print("  .. no notifier configured — skipping report notification.")


# ─────────────────────────────────────────────────────────────────────────────
# Multi-report mode (report registry — Phase 2)
#
# Opt-in second build path: `python build.py --report <slug>` (or `--reports a,b`)
# generates standalone reports from prompts/<...>.md driven by reports.json, each
# saved to site/<slug>/. The default no-argument invocation (the scheduled sector
# build) is completely untouched. Reports share prompts/_house.md (palette +
# header + JUMP TO nav + sources + disclaimer + the common sidecar contract).
# ─────────────────────────────────────────────────────────────────────────────

REPORTS_PATH = ROOT / "reports.json"
HOUSE_PROMPT_PATH = ROOT / "prompts" / "_house.md"
CONTENT_PROMPT_PATH = ROOT / "prompts" / "_content.md"   # content-fill contract for templated reports
VALID_ACCENTS = {"bull", "bear", "neutral", "warn"}


def load_reports() -> list:
    """Read the report registry (reports.json)."""
    try:
        return json.loads(REPORTS_PATH.read_text(encoding="utf-8")).get("reports", [])
    except Exception as e:
        print(f"ERROR: could not read reports.json — {e}")
        return []


def _clean_report_html(raw: str) -> str:
    """Same body-cleaning as extract_parts: drop any preamble before the document
    and any postamble after </html>, plus a wrapping ```html fence."""
    body = raw.strip()
    fence = re.search(r"```html\s*", body)
    if fence:
        body = body[fence.end():]
    else:
        m = re.search(r"(?is)<!doctype\s+html|<html[\s>]|<body[\s>]", body)
        if m:
            body = body[m.start():]
    end = body.rfind("</html>")
    if end != -1:
        body = body[:end + len("</html>")]
    return re.sub(r"\n?```(?:json|html)?\s*$", "", body).strip()


def extract_report_parts(text: str):
    """Split a report reply into (html, sidecar) using the common contract."""
    sidecar, start = _find_sidecar(text)
    body = _clean_report_html(text[:start])
    if not body:
        raise ValueError("report HTML was empty")
    return body, sidecar


def validate_report_sidecar(s: dict):
    """Fail loudly if the common sidecar is missing fields or malformed."""
    req = ["report", "date", "status_label", "accent", "headline", "metric"]
    missing = [k for k in req if k not in s]
    if missing:
        raise ValueError(f"report sidecar missing fields: {missing}")
    if s["accent"] not in VALID_ACCENTS:
        raise ValueError(f"bad accent: {s['accent']!r} (use {sorted(VALID_ACCENTS)})")
    m = s["metric"]
    if not isinstance(m, dict) or m.get("type") not in {"gauge", "text"}:
        raise ValueError("metric must be an object with type 'gauge' or 'text'")
    if m["type"] == "gauge":
        v = float(m.get("value"))
        if not (-100 <= v <= 100):
            raise ValueError(f"gauge metric value out of range: {v}")
    elif not str(m.get("value", "")).strip():
        raise ValueError("text metric needs a non-empty value")


def call_report_model(client: Anthropic, cached_prompt: str, task_line: str,
                      extra_instruction: str = "") -> tuple:
    """Like call_model, but the cached block is the composed house+report prompt
    and the variable line is a short 'generate today's report' instruction."""
    resp = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        tools=[{"type": "web_search_20250305", "name": "web_search",
                "max_uses": MAX_SEARCHES}],
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": cached_prompt,
                 "cache_control": {"type": "ephemeral"}},
                {"type": "text",
                 "text": f"\n\n{task_line}"
                         + (f"\n\n{extra_instruction}" if extra_instruction else "")},
            ],
        }],
    )
    text = "".join(b.text for b in resp.content
                   if getattr(b, "type", None) == "text")
    return text, resp.usage, getattr(resp, "stop_reason", None)


# A small fixed "back to the hub" button injected into every generated report so
# readers can always jump back to the reports hub (links to "/"). Hidden on print.
HUB_BUTTON = (
    '<style>.tc-hub-btn{position:fixed;left:18px;bottom:18px;z-index:99999;'
    'display:inline-flex;align-items:center;gap:8px;padding:12px 20px;border-radius:999px;'
    'background:#4ea1ff;border:1px solid #7abaff;color:#08131f;'
    'font:800 14px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;'
    'text-decoration:none;box-shadow:0 6px 22px rgba(78,161,255,.45);transition:transform .12s,box-shadow .12s}'
    '.tc-hub-btn:hover{transform:translateY(-2px);box-shadow:0 10px 28px rgba(78,161,255,.6)}'
    '@media print{.tc-hub-btn{display:none}}</style>'
    '<a class="tc-hub-btn" href="/" aria-label="All Trade Club AI reports">&#8962;&nbsp;All Reports</a>'
)


def inject_hub_button(html: str) -> str:
    """Insert the fixed 'All Reports' hub button right after the opening <body>."""
    if "tc-hub-btn" in html:
        return html  # already present — don't double-inject
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    return (html[:m.end()] + HUB_BUTTON + html[m.end():]) if m else (HUB_BUTTON + html)


# Fixed bottom-RIGHT button back to the Trade Club AI dashboard on the main
# MWTC site — carried by the hub and every report page (left corner holds the
# All Reports / Previous / schedule stack). Outline style so the blue "All
# Reports" button stays the primary action.
DASHBOARD_URL = "https://www.mwtradecoach.com/products/mwtc-trade-club-ai"
DASH_BUTTON = (
    '<style>.tc-dash-btn{position:fixed;right:18px;bottom:18px;z-index:99999;'
    'display:inline-flex;align-items:center;gap:8px;padding:12px 20px;border-radius:999px;'
    'background:#10151f;border:1px solid #4ea1ff;color:#4ea1ff;'
    'font:800 14px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;'
    'text-decoration:none;box-shadow:0 6px 22px rgba(0,0,0,.45);transition:transform .12s,box-shadow .12s,background .12s,color .12s}'
    '.tc-dash-btn:hover{background:#4ea1ff;color:#08131f;transform:translateY(-2px);'
    'box-shadow:0 10px 28px rgba(78,161,255,.5)}'
    '@media print{.tc-dash-btn{display:none}}</style>'
    f'<a class="tc-dash-btn" href="{DASHBOARD_URL}" aria-label="Trade Club AI dashboard">'
    '&#8617;&nbsp;TC Dashboard</a>'
)


def inject_dash_button(html: str) -> str:
    """Insert the fixed 'TC Dashboard' button right after the opening <body>."""
    if "tc-dash-btn" in html:
        return html
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    return (html[:m.end()] + DASH_BUTTON + html[m.end():]) if m else (DASH_BUTTON + html)


# First-visit consent gate: an overlay on every report + the hub that requires
# acknowledging the disclaimer / Terms & Conditions before reading. Acceptance
# is remembered in localStorage for the current calendar day (per device, no cookies, nothing
# sent anywhere). Fail-open: if storage is unavailable, the page stays usable.
DISCLAIMER_GATE = (
    '<style>'
    '.tc-gate{position:fixed;inset:0;z-index:100000;display:none;align-items:center;'
    'justify-content:center;padding:20px;background:rgba(4,7,12,.82);'
    'backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px)}'
    '.tc-gate-card{max-width:540px;width:100%;background:#141a24;border:1px solid #26303f;'
    'border-top:4px solid #4ea1ff;border-radius:14px;padding:26px 26px 22px;'
    'box-shadow:0 24px 70px rgba(0,0,0,.6);'
    'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}'
    '.tc-gate-eyebrow{color:#4ea1ff;font-weight:800;letter-spacing:.08em;'
    'text-transform:uppercase;font-size:11px;margin-bottom:8px}'
    '.tc-gate-card h2{color:#e8edf4;font-size:21px;margin:0 0 12px;line-height:1.3}'
    '.tc-gate-card p{color:#9fb0c3;font-size:13.5px;line-height:1.65;margin:0 0 12px}'
    '.tc-gate-card p b{color:#e8edf4}'
    '.tc-gate-card a{color:#4ea1ff;text-decoration:underline}'
    '.tc-gate-btn{display:block;width:100%;margin-top:6px;padding:13px 20px;'
    'border-radius:999px;border:none;background:#4ea1ff;color:#08131f;cursor:pointer;'
    'font:800 15px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;'
    'transition:transform .12s,box-shadow .12s}'
    '.tc-gate-btn:hover{transform:translateY(-1px);box-shadow:0 8px 24px rgba(78,161,255,.45)}'
    '.tc-gate-note{color:#6b7787;font-size:11px;text-align:center;margin-top:10px}'
    '@media print{.tc-gate{display:none!important}}'
    '</style>'
    '<div class="tc-gate" id="tcGate" role="dialog" aria-modal="true" aria-labelledby="tcGateTitle">'
    '<div class="tc-gate-card">'
    '<div class="tc-gate-eyebrow">Trade Club AI &middot; Member Notice</div>'
    '<h2 id="tcGateTitle">Before you continue</h2>'
    '<p>These reports are <b>educational tools only &mdash; not investment advice</b> &mdash; '
    'and they are generated with the assistance of AI, which can make mistakes. Always verify '
    'every price, level and date with your broker before acting.</p>'
    '<p>By continuing, you acknowledge the <b>full disclaimer</b> shown at the bottom of every '
    'report and agree to our '
    '<a href="https://www.mwtradecoach.com/terms-and-conditions" target="_blank" rel="noopener">Terms &amp; Conditions</a> and '
    '<a href="https://www.mwtradecoach.com/privacy-policy" target="_blank" rel="noopener">Privacy Policy</a>.</p>'
    '<button type="button" class="tc-gate-btn" id="tcGateBtn">I Understand &amp; Agree &mdash; Enter</button>'
    '<div class="tc-gate-note">You&rsquo;ll be asked once per day on this device. Nothing is sent anywhere.</div>'
    '</div></div>'
    '<script>(function(){var KEY="tcai_terms_accepted_v2";var g=document.getElementById("tcGate");if(!g)return;var ok=false;try{ok=localStorage.getItem(KEY)===new Date().toDateString();}catch(e){ok=true;}if(ok){g.remove();return;}g.style.display="flex";document.documentElement.style.overflow="hidden";document.getElementById("tcGateBtn").addEventListener("click",function(){try{localStorage.setItem(KEY,new Date().toDateString());}catch(e){}g.remove();document.documentElement.style.overflow="";});})();</script>'
)


def inject_disclaimer_gate(html: str) -> str:
    """Insert the consent gate right after the opening <body>. No-op if present."""
    if "tc-gate" in html:
        return html
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    return (html[:m.end()] + DISCLAIMER_GATE + html[m.end():]) if m else (DISCLAIMER_GATE + html)


def release_badge(run_time_et: str) -> str:
    """Small fixed schedule pill in the bottom-left stack (above the
    previous-reports dropdown): when a fresh edition of this report comes out.
    Pure chrome — non-interactive, hidden on print."""
    if not run_time_et:
        return ""
    return (
        '<style>.tc-sched{position:fixed;right:18px;bottom:74px;z-index:99999;'
        'display:inline-flex;align-items:center;gap:8px;padding:9px 16px;border-radius:999px;'
        'background:#10151f;border:1px solid #26303f;color:#9fb0c3;'
        'font:700 12px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;'
        'pointer-events:none}'
        '@media print{.tc-sched{display:none}}</style>'
        f'<div class="tc-sched">&#128197;&nbsp;New report weekdays &middot; {run_time_et}</div>'
    )


def inject_release_badge(html: str, run_time_et: str) -> str:
    """Insert the schedule pill right after <body>. No-op if already present."""
    badge = release_badge(run_time_et)
    if not badge or "tc-sched" in html:
        return html
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    return (html[:m.end()] + badge + html[m.end():]) if m else (badge + html)


def prune_dead_nav(html: str) -> str:
    """Remove any nav anchor whose #fragment target doesn't exist in the report, so
    a stray/typo jump button never scrolls nowhere. Anchors to real ids are kept
    untouched. Guards against the model inventing a nav button for a section it
    didn't actually render."""
    ids = set(re.findall(r'\bid="([\w-]+)"', html))
    return re.sub(r'<a\b[^>]*href="#([\w-]+)"[^>]*>.*?</a>',
                  lambda m: "" if m.group(1) not in ids else m.group(0),
                  html, flags=re.S)


def previous_reports_widget(slug: str, entries: list) -> str:
    """A floating 'Previous reports' dropdown (pure CSS, no JS) linking each kept
    dated copy. Each entry is (stem, label) — plain dates for single-run reports,
    'date · 9:02 AM ET' style for two-run gap days. Empty when nothing prior.
    Accepts legacy plain-string lists for compatibility."""
    entries = [(e, e) if isinstance(e, str) else e for e in entries]
    if not entries:
        return ""
    items = "".join(f'<li><a href="/{slug}/{s}.html">{l}</a></li>' for s, l in entries)
    return (
        '<style>.tc-prev{position:fixed;left:18px;bottom:74px;z-index:99999;'
        'font:800 14px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}'
        '.tc-prev>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:8px;'
        'padding:11px 18px;border-radius:999px;background:#141a24;border:1.5px solid #4ea1ff;color:#cfe6ff;'
        'box-shadow:0 6px 20px rgba(78,161,255,.28)}'
        '.tc-prev>summary::-webkit-details-marker{display:none}'
        '.tc-prev>summary:hover{background:#1b2740;color:#fff}'
        '.tc-prev[open]>summary{background:#4ea1ff;border-color:#4ea1ff;color:#08131f}'
        '.tc-prev ul{position:absolute;left:0;bottom:calc(100% + 8px);margin:0;padding:6px;list-style:none;'
        'background:#141a24;border:1px solid #26303f;border-radius:10px;min-width:230px;max-height:50vh;'
        'overflow:auto;box-shadow:0 12px 32px rgba(0,0,0,.6)}'
        '.tc-prev li a{display:block;padding:8px 12px;border-radius:7px;color:#e8edf4;text-decoration:none;'
        'font-variant-numeric:tabular-nums;font-weight:600}'
        '.tc-prev li a:hover{background:#1b2740;color:#fff}'
        '@media print{.tc-prev{display:none}}</style>'
        '<details class="tc-prev"><summary>&#128336;&nbsp;Previous reports</summary>'
        f'<ul>{items}</ul></details>'
    )


def inject_previous_reports(html: str, slug: str, dates: list) -> str:
    """Insert the previous-reports dropdown right after <body>. No-op if there
    are no prior dates or it's already present."""
    widget = previous_reports_widget(slug, dates)
    if not widget or "tc-prev" in html:
        return html
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    return (html[:m.end()] + widget + html[m.end():]) if m else (widget + html)


def refresh_previous_reports(html: str, slug: str, dates: list) -> str:
    """Replace (or add) the 'Previous reports' dropdown so it lists the CURRENT set
    of kept reports. Every kept page is refreshed on each build, so opening an older
    report never shows a stale snapshot or a link to a pruned (deleted) report."""
    html = re.sub(r"<style>\.tc-prev\{.*?</details>", "", html, count=1, flags=re.S)
    return inject_previous_reports(html, slug, dates)


def _long_date(d: str) -> str:
    """'2026-06-30' -> 'Monday, June 30, 2026' (no zero-pad on the day)."""
    try:
        dt = datetime.datetime.strptime(d, "%Y-%m-%d")
        return f"{dt.strftime('%A, %B')} {dt.day}, {dt.year}"
    except Exception:
        return d


def _et_time(report: dict) -> str:
    """Human ET time for the stamp, from the report's canonical schedule
    ('8:40am ET' -> '8:40 AM ET'). Deterministic — the runner clock is UTC."""
    t = str(report.get("run_time_et", "")).strip()
    return t.replace("am", " AM").replace("pm", " PM").replace("  ", " ")


def _clean_content(raw: str) -> str:
    """Clean the model's CONTENT reply (inner section HTML only, no page shell).
    Drops a ```html fence and a trailing ```json/``` fence; if the model wrongly
    emitted a full document, keep only what's inside <body>."""
    body = raw.strip()
    m = re.search(r"```html\s*", body)
    if m:
        body = body[m.end():]
    bm = re.search(r"(?is)<body[^>]*>(.*)</body>", body)
    if bm:
        body = bm.group(1)
    else:
        hm = re.search(r"(?i)</head>", body)
        if hm:
            body = body[hm.end():]
        body = re.sub(r"(?is)</?(?:html|body|head)[^>]*>", "", body)
    # The model sometimes writes a decorative header comment that echoes the
    # <!--REPORT-CONTENT--> marker. A nested marker inside an HTML comment closes
    # the comment early (comments don't nest), leaking the rest as visible text.
    # Strip any echoed marker so the surrounding comment stays well-formed.
    body = re.sub(r"<!--\s*REPORT-?CONTENT\s*-->", "", body, flags=re.I)
    # With web search on, the reply concatenates the model's narration BETWEEN
    # searches ("I'll gather the data... Now I'll build the report:") ahead of
    # the actual sections — it leaked visibly into a published gap-risk page.
    # Content must start at the first real content tag; drop any leading prose.
    m = re.search(r"(?i)<(?:div|section|h[1-6]|table|p|ul|ol|figure|article|aside|style)\b", body)
    if m and m.start() > 0:
        body = body[m.start():]
    return re.sub(r"\n?```(?:json|html)?\s*$", "", body).strip()


# Authoritative prose tone (matches the approved gap-risk design): muted body
# copy; bold = a bright weight-600 anchor. Injected LAST in <head> on house-path
# pages so the model's own per-report CSS can never re-brighten the prose
# (2026-07-13: the model restyled `p{color:var(--ink)}` and the page shouted).
_PROSE_TONE_CSS = (
    '<style id="prose-tone">'
    '.wrap p,.wrap li{color:var(--mut,#9fb0c3)}'
    '.wrap p b,.wrap li b,.wrap p strong,.wrap li strong{font-weight:600}'
    '.wrap p b:not([class]),.wrap li b:not([class]),'
    '.wrap p strong:not([class]),.wrap li strong:not([class])'
    '{color:var(--ink,#e8edf4)}'
    '</style>')


def _sort_picks_table(html: str) -> str:
    """Enforce the Picks contract in code: rows ordered strictly by the swing
    score, descending, ranks renumbered. The prompt demands it, but the model
    has shipped out-of-order rows twice (2026-07-22, 2026-08-25) — a table that
    SAYS "ranked strictly by score" and isn't teaches readers not to trust it.
    Fail-safe: any parsing surprise returns the page unchanged."""
    try:
        anchor = html.find('id="picks"')
        if anchor < 0:
            return html
        tstart = html.find("<table", anchor)
        next_h2 = html.find("<h2", anchor + 10)
        if tstart < 0 or (0 < next_h2 < tstart):
            return html
        tend = html.find("</table>", tstart)
        table = html[tstart:tend]
        # score column index from the header row
        header = re.search(r"<tr[^>]*>(.*?)</tr>", table, re.S)
        cells = re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", header.group(1), re.S)
        score_col = next((i for i, c in enumerate(cells)
                          if re.search(r"swing|score|conv", re.sub(r"<[^>]+>", "", c), re.I)), None)
        if score_col is None:
            return html
        rows = re.findall(r"<tr[^>]*>.*?</tr>", table[header.end():], re.S)
        if len(rows) < 2:
            return html
        parsed = []
        for r in rows:
            rc = re.findall(r"<t[hd][^>]*>.*?</t[hd]>", r, re.S)
            if len(rc) <= score_col:
                return html
            m = re.search(r"\b(\d{2,3})\b", re.sub(r"<[^>]+>", "", rc[score_col]))
            if not m:
                return html
            parsed.append((int(m.group(1)), r))
        ordered = sorted(parsed, key=lambda x: -x[0])
        if [p[1] for p in ordered] == rows:
            return html  # already sorted
        out_rows = []
        for rank, (_, r) in enumerate(ordered, 1):
            # renumber the first cell's standalone integer (the RANK column)
            r = re.sub(r"(<t[hd][^>]*>\s*(?:<[^>]+>\s*)*)(\d{1,2})(\s*(?:<[^>]+>\s*)*</t[hd]>)",
                       lambda m: m.group(1) + str(rank) + m.group(3), r, count=1)
            out_rows.append(r)
        new_table = table[:header.end()] + "".join(out_rows)
        print("  [picks] re-sorted rows strictly by score (model shipped them out of order)")
        return html[:tstart] + new_table + html[tend:]
    except Exception as e:
        print(f"  [picks] sort skipped ({e})")
        return html


_LONG_BOLD = re.compile(
    r"<(b|strong)(\s[^>]*)?>((?:(?!</?(?:b|strong)[\s>]).)*?)</\1>",
    re.DOTALL | re.IGNORECASE)


def _unbold_long_runs(html: str, limit: int = 60) -> str:
    """Bold is an anchor (a ticker, a price, a short lead-in label), not a
    highlighter. The prompts say so, but the model still occasionally bolds a
    whole sentence — this pass enforces it: unwrap any <b>/<strong> whose
    visible text exceeds `limit` chars, keeping a color class as a non-bold
    <span>. Everything from the verbatim disclaimer down is left untouched
    (its two long bold spans are required)."""
    m = re.search(r'class="disclaimer"|Educational purposes only', html)
    head, tail = (html[:m.start()], html[m.start():]) if m else (html, "")

    def repl(mo):
        attrs, inner = mo.group(2) or "", mo.group(3)
        if len(re.sub(r"<[^>]+>", "", inner).strip()) <= limit:
            return mo.group(0)
        if re.search(r'class="[^"]+"', attrs):
            return f"<span{attrs}>{inner}</span>"
        return inner

    return _LONG_BOLD.sub(repl, head) + tail


def fill_template(template_html: str, content_html: str, sidecar: dict,
                  report: dict, date: str) -> str:
    """Assemble a templated report: fill the fixed template's chrome placeholders
    from the sidecar + run date, then drop the section content at the marker."""
    run_type = str(sidecar.get("run_type") or "Pre-Open").strip()
    long_date = _long_date(date)
    et = _et_time(report)
    stamp = str(sidecar.get("stamp") or "").strip()
    title = str(sidecar.get("title") or report["name"]).strip()
    # The gap word (Overnight/Weekend/Holiday) in the fixed eyebrow follows the
    # dynamic title — e.g. "Daily AI Overnight Gap Risk Report" -> "Overnight".
    gw = re.search(r"Daily AI (\w+) Gap", title)
    repls = {
        "{{GAP_WORD}}": gw.group(1) if gw else "Overnight",
        "{{TITLE}}": title,
        "{{DATE}}": long_date,
        "{{ET_TIME}}": et,
        "{{RUN_TYPE}}": run_type,
        "{{RUN_TYPE_UPPER}}": run_type.upper(),
        "{{STAMP_TAGLINE}}": stamp,
        "{{STAMP_NOTE}}": stamp,
        "{{GENERATED_LONG}}": " · ".join(x for x in (long_date, et) if x),
    }
    out = template_html
    for k, v in repls.items():
        out = out.replace(k, v)
    return out.replace("<!--REPORT-CONTENT-->", content_html)


def _finalize_report(report: dict, body: str, sidecar: dict,
                     usages: list, attempts: int) -> dict:
    """Shared tail for both report paths: write the dated page + index.html +
    index.json, prune to KEEP, add the hub button + previous-reports dropdown."""
    slug = report["slug"]
    name = report["name"]
    d = SITE / slug
    d.mkdir(parents=True, exist_ok=True)
    # Always name the dated file by the UTC run date (matches the workflow's
    # idempotency guard); the report body still shows the model's own date.
    date = today_str()

    body = _unbold_long_runs(body)
    body = _sort_picks_table(body)
    # Templated/engine reports own their design; only house-path pages get the
    # authoritative prose-tone override (last in <head> wins the cascade).
    if not report.get("template") and not report.get("engine") and "</head>" in body:
        body = body.replace("</head>", _PROSE_TONE_CSS + "\n</head>", 1)
    body = prune_dead_nav(body)
    body = inject_hub_button(body)
    body = inject_dash_button(body)
    body = inject_disclaimer_gate(body)
    body = inject_release_badge(body, report.get("run_time_et", ""))
    # Date bar under the title (since 2026-10-02): day, time and run from the
    # clock at write time, never from the model. The engine draws its own;
    # inject() leaves a page that already has one unchanged.
    try:
        import gap_engine
        now = datetime.datetime.now(ZoneInfo("America/New_York"))
        body = datebar.inject(body, datebar.long_date(now), datebar.clock(now),
                              gap_engine._session_label(now))
    except Exception as e:
        print(f"  !! date bar skipped (non-fatal) — {e}")
    (d / f"{date}.html").write_text(body, encoding="utf-8")
    # Two-run gap days (since 2026-09-15): the 9:00 AM edition also survives as
    # <date>-am.html so the 2:00 PM edition can overwrite the canonical daily
    # file without erasing the morning read. Detected from the page's own
    # header time stamp — the same source the workflow's pm-window guard uses.
    if report.get("engine"):
        st = _STAMP_RE.search(body)
        if st and st.group(0).endswith("AM ET"):
            (d / f"{date}-am.html").write_text(body, encoding="utf-8")

    index_path = d / "index.json"
    meta = {}
    if index_path.exists():
        try:
            for e in json.loads(index_path.read_text(encoding="utf-8")):
                if "date" in e:
                    meta[e["date"]] = e
        except Exception:
            meta = {}
    meta[date] = {
        "date": date, "report": name,
        "status_label": sidecar["status_label"], "accent": sidecar["accent"],
        "headline": sidecar["headline"], "metric": sidecar["metric"],
    }
    dated = sorted((p.stem for p in d.glob("*.html") if DATE_RE.match(p.stem)),
                   reverse=True)
    keep = dated[:KEEP]
    for old in dated[KEEP:]:
        (d / f"{old}.html").unlink(missing_ok=True)
        meta.pop(old, None)
        print(f"  pruned old report: {old}.html")
    # -am morning snapshots ride along with their base date: prune orphans.
    for p in d.glob("*-am.html"):
        if p.stem[:-3] not in keep:
            p.unlink(missing_ok=True)
            print(f"  pruned old report: {p.name}")
    kept = [meta[x] for x in keep if x in meta]
    index_path.write_text(json.dumps(kept, indent=2, ensure_ascii=False),
                          encoding="utf-8")
    # Refresh the 'Previous reports' dropdown in EVERY kept page so they all show
    # the same current list (each excluding itself) — never a stale snapshot, and
    # never a link to a pruned report. Engine (gap) entries are labeled with the
    # page's own run-time stamp so the AM and PM editions are distinguishable;
    # an -am snapshot identical to its canonical (AM-only day) is not repeated.
    def _label(stem: str) -> str:
        if not report.get("engine"):
            return stem
        fp2 = d / f"{stem}.html"
        m2 = _STAMP_RE.search(fp2.read_text(encoding="utf-8")) if fp2.exists() else None
        return f"{stem[:10]} · {m2.group(0)[1:]}" if m2 else stem

    entries = []
    for x in keep:
        can_label = _label(x)
        entries.append((x, can_label))
        if (d / f"{x}-am.html").exists():
            am_label = _label(f"{x}-am")
            if am_label != can_label:
                entries.append((f"{x}-am", am_label))
    for stem, _lab in entries:
        fp = d / f"{stem}.html"
        if not fp.exists():
            continue
        h = refresh_previous_reports(fp.read_text(encoding="utf-8"), slug,
                                     [e for e in entries if e[0] != stem])
        fp.write_text(h, encoding="utf-8")
    # index.html mirrors the newest report.
    (d / "index.html").write_text((d / f"{date}.html").read_text(encoding="utf-8"),
                                  encoding="utf-8")

    print(f"  OK — {sidecar['status_label']} ({sidecar['accent']}), {len(keep)} kept")
    rec = _record(name, slug, "ok", usages, attempts)
    rec.update({"date": date, "status_label": sidecar.get("status_label", ""),
                "accent": sidecar.get("accent", "neutral"),
                "headline": sidecar.get("headline", "")})
    return rec


def build_report_templated(client: Anthropic, report: dict) -> dict:
    """Build a report that has its own approved DESIGN as a fixed template: the AI
    writes ONLY the section content (in the design's exact component markup) and the
    fixed chrome (CSS/header/logos/nav/footer/disclaimer) comes from the template.
    Mirrors how the MWTC bot reproduces its design byte-for-byte."""
    slug = report["slug"]
    name = report["name"]
    print(f"\n=== {name}  ({slug})  [templated] ===")

    tpl_path = ROOT / report["template"]
    bp_path = ROOT / report.get("blueprint", "")
    prompt_path = ROOT / report["prompt"]
    for p in (tpl_path, bp_path, prompt_path):
        if not p.exists():
            print(f"  !! missing {p} — skipping.")
            return _record(name, slug, "skipped", [], 1)
    template_html = tpl_path.read_text(encoding="utf-8")
    if "<!--REPORT-CONTENT-->" not in template_html:
        print("  !! template has no <!--REPORT-CONTENT--> marker — skipping.")
        return _record(name, slug, "skipped", [], 1)

    content_contract = CONTENT_PROMPT_PATH.read_text(encoding="utf-8")
    cached = (content_contract
              + "\n\n---\n\n# BLUEPRINT — the EXACT component markup to reproduce\n\n"
              + bp_path.read_text(encoding="utf-8")
              + "\n\n---\n\n# REPORT METHODOLOGY — research & analysis "
                "(DEFER to the blueprint above for the output structure/markup)\n\n"
              + prompt_path.read_text(encoding="utf-8"))
    today = today_str()
    task_line = (f"Generate today's {name} content for {today}. Right now it is "
                 f"{now_et_line()} — anchor the run-type, the dynamic title, and every "
                 "today/next-open/weekday reference to this exact date and time; do NOT "
                 "re-derive the date or weekday yourself. Do live web research for "
                 "every figure. Output ONLY the inner section HTML (it fills a fixed "
                 "template — no <html>/<head>/<header>/<nav>/<footer>/<script>), then the "
                 "JSON sidecar last, per the content-fill contract. Begin your reply "
                 "directly with the first section's opening tag — no notes, no preamble, "
                 "no progress narration anywhere in the reply.")

    usages = []

    def attempt(extra=""):
        text, usage, stop = call_report_model(client, cached, task_line, extra)
        if usage is not None:
            usages.append(usage)
        if not text.strip():
            raise ValueError("model returned no text")
        if stop == "max_tokens":
            raise ValueError(f"content truncated at MAX_TOKENS={MAX_TOKENS}")
        sidecar, start = _find_sidecar(text)
        validate_report_sidecar(sidecar)
        content = _clean_content(text[:start])
        if len(content) < 200:
            raise ValueError("templated content HTML was empty/too short")
        if re.search(r"(?i)<!doctype|<html[\s>]", content):
            raise ValueError("model emitted full-document chrome; expected inner content only")
        return content, sidecar

    attempts = 1
    try:
        content, sidecar = attempt()
    except Exception as e:
        print(f"  !! attempt 1 failed — {e}")
        _overload_pause(e)
        print(f"  !! retrying '{name}' once (inner-content-only reminder)...")
        attempts = 2
        brevity = ("" if "truncated" not in str(e) else
                   " Your previous reply overran the output-token limit and was cut "
                   "off. Write a TIGHTER report this time: keep every required "
                   "section, table, and row, but trim the prose — shorter sentences, "
                   "no repetition, no tangents.")
        try:
            content, sidecar = attempt(
                RETRY_REMINDER + " Output ONLY the inner section HTML that fills the "
                "template (no <html>/<head>/<header>/<nav>/<footer>/<script>), then the "
                "sidecar JSON last." + brevity)
        except Exception as e2:
            print(f"  !! SKIPPED — {e2}")
            return _record(name, slug, "skipped", usages, attempts)
        print(f"  .. retry succeeded for '{name}'.")

    body = fill_template(template_html, content, sidecar, report, today)
    return _finalize_report(report, body, sidecar, usages, attempts)


def _parse_json_reply(text: str) -> dict:
    """Extract the single JSON object from a model reply (fences/preamble tolerated)."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON object in reply")
    return json.loads(t[i:j + 1])


def _json_objects(text: str) -> list:
    """Every complete top-level JSON object in a model reply, in order.

    The reply is every text block joined, and with web search the model can
    write a draft, search again, then write the final answer: two objects in
    one string, which json.loads rejects as 'Extra data' (2026-10-09: four
    replies in a row, no Gap Scout all morning)."""
    dec, out, i = json.JSONDecoder(), [], text.find("{")
    while i >= 0:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            out.append(obj)
        i = text.find("{", end)
    return out


def _pick_gap_content(text: str, missing: list) -> dict:
    """The gap content from a reply: the LAST object that satisfies the
    contract (the model's final answer). If none does, the error is the one
    from the fullest object, so the retry reminder stays meaningful."""
    cands = _json_objects(text)
    if not cands:
        raise ValueError("no JSON object in reply")
    worst = None
    for n in range(len(cands) - 1, -1, -1):
        c = cands[n]
        # the hub-card one-liner is the only field code can supply itself
        head = (c.get("story") or {}).get("headline") if isinstance(c.get("story"), dict) else None
        if not c.get("sidecar_headline") and head:
            c["sidecar_headline"] = re.sub(r"<[^>]+>", "", str(head)).strip()
            print("  .. sidecar_headline missing — using the story headline")
        try:
            _validate_gap_content(c, missing)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            if worst is None or len(c) > worst[0]:
                worst = (len(c), e)
            continue
        if len(cands) > 1:
            print(f"  .. reply held {len(cands)} JSON objects — using #{n + 1}, "
                  "the last one that meets the contract")
        return c
    e = worst[1]
    raise e if isinstance(e, ValueError) else ValueError(f"gap content malformed — {e}")


def _validate_gap_content(c: dict, missing: list):
    """Fail loudly (-> retry) if the v2 STORY contract is incomplete."""
    for k in ("story", "levels", "clock", "playbook", "sidecar_headline"):
        if not c.get(k):
            raise ValueError(f"gap content missing '{k}'")
    st = c["story"]
    for k in ("headline", "watch"):
        if not st.get(k):
            raise ValueError(f"gap content missing story.{k}")
    for key in ("ndx", "rut", "spx", "djx"):
        si = st.get(key)
        if not si:
            raise ValueError(f"gap content missing story.{key}")
        for f in ("tail", "driver", "gapfill"):
            if not si.get(f):
                raise ValueError(f"gap content missing story.{key}.{f}")
        lv = c["levels"].get(key) or {}
        if len(lv.get("res") or []) < 2 or len(lv.get("sup") or []) < 2:
            raise ValueError(f"gap content levels.{key}: need 2 res + 2 sup")
        if key in missing and (c.get("lvl_est") or {}).get(key) is None:
            raise ValueError(f"gap content: feed had no {key} level — lvl_est.{key} required")
    if len(c.get("clock") or []) < 3:
        raise ValueError("gap content: need >=3 clock rows")
    pb = c.get("playbook") or {}
    if len(pb.get("do") or []) < 3 or len(pb.get("dont") or []) < 3:
        raise ValueError("gap content: need >=3 playbook items per column")
    # Numeric-prose invariant: the engine composes every number; the model
    # writing literal leans/prices invites the exact drift v12 was built to
    # kill. Soft check on the headline only (worst offender historically).
    import re as _re
    if _re.search(r"\d{2,}%|\d,\d{3}", st.get("headline", "")):
        raise ValueError("gap content: story.headline contains literal numbers — use tokens/no numbers")


_DIAL_SEV = {"Calm": 0, "Elevated": 1, "High": 2, "Extreme": 3}


def build_report_gap_engine(client: Anthropic, report: dict) -> dict:
    """Deterministic-engine path (gap-risk): gap_feed pulls live market inputs,
    gap_engine computes ALL math, the model supplies only judgment + narrative
    via a JSON contract, and the engine renders the final page. The model can
    never miscompute a probability — it never computes one."""
    import gap_engine
    import gap_feed
    slug, name = report["slug"], report["name"]
    print(f"\n=== {name}  ({slug})  [deterministic engine] ===")

    prompt_path = ROOT / report["prompt"]
    style_path = ROOT / report["style"]
    for p in (prompt_path, style_path):
        if not p.exists():
            print(f"  !! missing {p} — skipping.")
            return _record(name, slug, "skipped", [], 1)

    ctx = gap_engine.run_context()
    print(f"  [run] {ctx['long_date']} {ctx['time_str']} -> {ctx['label']} | "
          f"{ctx['phrase']} | bump {ctx['weekend']}")
    try:
        feed = gap_feed.fetch_all(premarket=ctx["premarket"])
    except Exception as e:
        print(f"  !! feed failed entirely ({e}) — model estimates will carry the run")
        feed = {k: dict(key=k, nm=gap_engine.NAMES[k][0], vn=gap_feed.INDEXES[k]["vn"],
                        lvl=None, day=None, est=True, vol=None, vol_live=False,
                        fut_pct=None, above_sma20=None, above_sma50=None,
                        ma_rising=None, mom5_pct=None)
                for k in gap_engine.BOARD_ORDER}

    prelim = gap_engine.compute(feed, ctx, tolerant=True)
    missing = [k for k in gap_engine.BOARD_ORDER if k not in prelim]
    packet = gap_engine.data_packet(prelim, ctx)
    cached = prompt_path.read_text(encoding="utf-8")
    task_line = (f"Generate today's {name} content. Right now it is {now_et_line()} — "
                 "anchor every today/next-open/weekday reference to this exact date and "
                 "time; do NOT re-derive the weekday yourself. Do live web research per "
                 "the contract, then reply with ONLY the JSON object — no preamble, no "
                 "fences, no narration.\n\nDATA PACKET (computed by the engine):\n"
                 + packet)

    usages, attempts = [], 1

    def attempt(extra=""):
        text, usage, stop = call_report_model(client, cached, task_line, extra)
        if usage is not None:
            usages.append(usage)
        if not text.strip():
            raise ValueError("model returned no text")
        if stop == "max_tokens":
            raise ValueError(f"content truncated at MAX_TOKENS={MAX_TOKENS}")
        return _pick_gap_content(text, missing)

    try:
        content = attempt()
    except Exception as e:
        print(f"  !! attempt 1 failed — {e}")
        _overload_pause(e)
        print(f"  !! retrying '{name}' once (JSON-contract reminder)...")
        attempts = 2
        try:
            content = attempt(
                "REMINDER: reply with ONLY one JSON object exactly matching the contract "
                "(all four indices, every required field, >=4 tldr bullets, >=3 clock and "
                "calendar rows, >=4 playbook items per column). No fences, no preamble.")
        except Exception as e2:
            print(f"  !! SKIPPED — {e2}")
            return _record(name, slug, "skipped", usages, attempts)
        print(f"  .. retry succeeded for '{name}'.")

    judgment = {k: {"catalyst_adj": (content.get("catalyst_adj") or {}).get(k),
                    "lvl_est": (content.get("lvl_est") or {}).get(k),
                    "day_est": (content.get("day_est") or {}).get(k),
                    "vol_est": (content.get("vol_est") or {}).get(k)}
                for k in gap_engine.BOARD_ORDER}
    IX = gap_engine.compute(feed, ctx, judgment=judgment)
    ln = gap_engine.leans(IX)
    print(f"  [engine] leans {ln['lo']}-{ln['hi']}% down | "
          + " ".join(f"{k}:{IX[k]['on_dial']}" for k in gap_engine.BOARD_ORDER))
    # 'model' = the model's own round numbers were usable; 'converted' = the
    # engine fell back to the index levels. A contract the model never honours
    # would otherwise go unnoticed, because the fallback cannot fail a run.
    print(f"  [engine] etf levels: {gap_engine.etf_level_sources(IX, content)}")
    body = gap_engine.render(IX, content, ctx, style_path.read_text(encoding="utf-8"))
    page_check.require_numbers(body)
    if is_preview():
        # Everything the page was rendered from, next to the preview page in the
        # artifact: a later layout change can be re-rendered from these exact
        # inputs for $0 instead of paying for a new model call.
        out = ROOT / "preview_out"
        out.mkdir(exist_ok=True)
        (out / f"{slug}.inputs.json").write_text(json.dumps(
            {"run_et": ctx["dt"].isoformat(), "feed": feed, "judgment": judgment,
             "content": content},
            default=lambda o: o.item() if hasattr(o, "item") else str(o), indent=1),
            encoding="utf-8")

    # Sidecar derived from the computed stats (not model-authored numbers).
    top = max(IX.values(), key=lambda x: (_DIAL_SEV[x["on_dial"]], x["on_sig"]))
    sidecar = {
        "report": name,
        "date": today_str(),
        "status_label": f"{top['nm']} · {top['on_dial'].upper()}",
        "accent": "warn" if _DIAL_SEV[top["on_dial"]] >= 2 else "neutral",
        "metric": {"type": "text", "value": f"{top['nm']} · {top['on_dial'].upper()}"},
        "headline": str(content.get("sidecar_headline", "")).strip(),
    }
    validate_report_sidecar(sidecar)
    return _finalize_report(report, body, sidecar, usages, attempts)


def build_report(client: Anthropic, report: dict, house_block: str) -> dict:
    """Build ONE registry report → site/<slug>/ (dated + index.html + index.json).
    Returns a cost record. On failure, keeps yesterday's files for that report."""
    # Deterministic-engine reports: code computes the math, the model only writes.
    if report.get("engine") == "gap":
        return build_report_gap_engine(client, report)
    # Reports with an approved DESIGN template fill it via the templated path
    # (fixed chrome + AI-written content) so they match their design exactly.
    if report.get("template"):
        return build_report_templated(client, report)

    slug = report["slug"]
    name = report["name"]
    print(f"\n=== {name}  ({slug}) ===")

    prompt_path = ROOT / report["prompt"]
    if not prompt_path.exists():
        print(f"  !! prompt not found: {report['prompt']} — skipping.")
        return _record(name, slug, "skipped", [], 1)

    cached = (house_block + "\n\n---\n\n# REPORT-SPECIFIC PROMPT\n\n"
              + prompt_path.read_text(encoding="utf-8"))
    today = today_str()
    task_line = (f"Generate today's {name} for {today} (pre-market run). Right now it is "
                 f"{now_et_line()} — anchor every today/weekday reference to this exact "
                 "date and time; do NOT re-derive the weekday yourself. Output the "
                 "full HTML document first, then the JSON sidecar, per the house rules.")
    # Manual runs may carry mode modifiers (SECTOR:/RISK:/EXCLUDE:/WATCHLIST:/HORIZON:)
    # via the workflow's focus_line input — e.g. the on-demand sector deep dive.
    focus = os.environ.get("FOCUS_LINE", "").strip()
    if focus:
        task_line += f"\n\nRUN MODIFIERS (apply per the prompt's MODE rules): {focus}"
        print(f"  [mode] run modifiers: {focus}")

    usages = []

    def attempt(extra=""):
        text, usage, stop = call_report_model(client, cached, task_line, extra)
        if usage is not None:
            usages.append(usage)
        if not text.strip():
            raise ValueError("model returned no text")
        if stop == "max_tokens":
            raise ValueError(f"report truncated at MAX_TOKENS={MAX_TOKENS}")
        body, sidecar = extract_report_parts(text)
        validate_report_sidecar(sidecar)
        return body, sidecar

    attempts = 1
    try:
        body, sidecar = attempt()
    except Exception as e:
        print(f"  !! attempt 1 failed — {e}")
        _overload_pause(e)
        print(f"  !! retrying '{name}' once with a stricter format reminder...")
        attempts = 2
        brevity = ("" if "truncated" not in str(e) else
                   " Your previous reply overran the output-token limit and was cut "
                   "off. Write a TIGHTER report this time: keep every required "
                   "section, table, and row, but trim the prose — shorter sentences, "
                   "no repetition, no tangents.")
        try:
            body, sidecar = attempt(RETRY_REMINDER + brevity)
        except Exception as e2:
            print(f"  !! SKIPPED — {e2}")
            return _record(name, slug, "skipped", usages, attempts)
        print(f"  .. retry succeeded for '{name}'.")

    return _finalize_report(report, body, sidecar, usages, attempts)


def build_reports_hub(out_path=None):
    """Build the report-cards hub (one card per registry report) from reports.json
    + each report's site/<slug>/index.json (latest sidecar) + its description.
    Writes to out_path (default site/index.html); pass a path for a preview."""
    cards = []
    for r in load_reports():
        slug = r["slug"]
        latest = None
        idx = SITE / slug / "index.json"
        if idx.exists():
            try:
                entries = json.loads(idx.read_text(encoding="utf-8"))
                if entries:
                    latest = entries[0]
            except Exception:
                latest = None
        cards.append({
            "slug": slug, "name": r["name"],
            "description": r.get("description", ""),
            "run_time_et": r.get("run_time_et", ""),
            "live": latest is not None,
            "date": (latest or {}).get("date", ""),
            "status_label": (latest or {}).get("status_label", ""),
            "accent": (latest or {}).get("accent", "neutral"),
            "headline": (latest or {}).get("headline", ""),
            "metric": (latest or {}).get("metric", {}),
        })
    html = env.get_template("reports-hub.html.j2").render(
        cards=cards, generated=now_stamp())
    target = Path(out_path) if out_path else (SITE / "index.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    live = sum(1 for c in cards if c["live"])
    print(f"Reports hub → {target} ({live} live / {len(cards)} reports).")


def main_reports(slugs: list):
    """Entry point for `python build.py --report <slug> [...]`."""
    if not market_open_today() and not force_run():
        print("US market closed today — skipping run (set FORCE_RUN=1 to override).")
        sys.exit(0)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ERROR: ANTHROPIC_API_KEY is not set.")
        sys.exit(1)

    by_slug = {r["slug"]: r for r in load_reports()}
    unknown = [s for s in slugs if s not in by_slug]
    if unknown:
        print(f"  !! unknown report slug(s): {unknown}")
    selected = [by_slug[s] for s in slugs if s in by_slug]
    if not selected:
        print("ERROR: no valid report slugs to build.")
        sys.exit(1)

    if not HOUSE_PROMPT_PATH.exists():
        print(f"ERROR: {HOUSE_PROMPT_PATH} not found.")
        sys.exit(1)
    house_block = HOUSE_PROMPT_PATH.read_text(encoding="utf-8")
    client = Anthropic(timeout=900, max_retries=5)

    print(f"Building {len(selected)} report(s) with model {MODEL}.")
    records = [build_report(client, r, house_block) for r in selected]
    cost = summarize_cost(records)
    ok = sum(1 for r in records if r["status"] == "ok")
    print(f"\nDone: {ok}/{len(selected)} report(s) refreshed this run.")
    # Rebuild the report-cards hub at the homepage "/" (site/index.html) so it
    # reflects the latest report data. This is the live hub now. Non-fatal.
    try:
        build_reports_hub()
    except Exception as e:
        print(f"  !! report-hub rebuild failed (non-fatal) — {e}")
    # Notify (Telegram/email) that the reports are live + today's cost. Never let
    # a notification problem fail the build — the reports are already published.
    if ok > 0:
        try:
            notify_reports(records, cost, today_str())
        except Exception as e:
            print(f"  !! notification failed (non-fatal) — {e}")
    # A partial failure still exits 0 so the good report is committed; the
    # workflow's failure alert would miss it, so say it here.
    failed = [r["sector"] for r in records if r["status"] != "ok"]
    if ok and failed and not is_preview():
        try:
            token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
            if token and chat:
                send_telegram(token, chat, "⚠️ Not refreshed today: " + html.escape(", ".join(failed)))
        except Exception as e:
            print(f"  !! failure alert not sent (non-fatal) — {e}")
    if ok == 0:
        print("ERROR: no reports were produced.")
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main():
    # Market-open guard: do nothing on weekends, holidays, or any non-trading
    # day. This runs BEFORE the API key check and any sector loop / API call,
    # so a closed day costs nothing and exits cleanly.
    if not market_open_today() and not force_run():
        print("US market closed today — skipping run (set FORCE_RUN=1 to override).")
        sys.exit(0)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ERROR: ANTHROPIC_API_KEY is not set.")
        sys.exit(1)

    sectors = load_sectors()
    if not sectors:
        print("ERROR: sectors.json is empty.")
        sys.exit(1)

    master_prompt = MASTER_PROMPT_PATH.read_text(encoding="utf-8")
    client = Anthropic(timeout=900, max_retries=5)  # generous timeout: web search can be slow.

    print(f"Building {len(sectors)} sector(s) with model {MODEL}.")
    records = [build_sector(client, master_prompt, sector) for sector in sectors]
    succeeded = sum(1 for r in records if r["status"] == "ok")

    # NOTE: the homepage "/" is now the REPORT-CARDS hub, owned by the report
    # pipeline (build_reports_hub). The old sector-cards hub is retired, so the
    # sector build no longer writes site/index.html. (Sectors are now covered by
    # the consolidated Sector Intelligence report.)

    # Per-run cost report (also drives the email).
    cost = summarize_cost(records)
    print(f"\nDone: {succeeded}/{len(sectors)} sector(s) refreshed this run.")

    have_site = any(
        (SITE / slugify(s) / "index.html").exists() for s in sectors)

    # Notify (Telegram or email) that the reports are live + today's cost. Never
    # let a notification problem fail the build — the reports are published.
    if have_site:
        try:
            notify(records, cost, today_str())
        except Exception as e:
            print(f"  !! notification failed (non-fatal) — {e}")

    # If literally nothing succeeded AND we had no prior site, fail so the
    # operator notices. Otherwise exit cleanly (a partial run still publishes
    # yesterday's good reports for the skipped sectors).
    if succeeded == 0 and not have_site:
        print("ERROR: no reports were produced and there is no prior site.")
        sys.exit(1)


if __name__ == "__main__":
    # Default (no args) = the scheduled sector build. `--report <slug>` /
    # `--reports a,b,...` = the opt-in multi-report build (Phase 2).
    _args = sys.argv[1:]
    if _args and _args[0] == "--rebuild-hub":
        # Regenerate site/index.html from the current registry + each report's
        # index.json. Used by the workflows' race-safe push to rebuild the hub
        # after merging a concurrent build, with no API call. Cheap + offline.
        build_reports_hub()
    elif _args and _args[0] in ("--report", "--reports"):
        _slugs = []
        for _a in _args[1:]:
            _slugs += [x.strip() for x in _a.split(",") if x.strip()]
        main_reports(_slugs)
    else:
        main()
