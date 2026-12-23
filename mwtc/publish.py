"""Publish a MWTC report into the Trade Club AI reports hub.

Runs the bot for one mode, then writes the finished HTML to site/<slug>/ (the
same place the other registry reports live) plus a sidecar so the hub card picks
it up. premarket -> site/pre-market/ ; postmarket -> site/market-wrap/.

  python -m mwtc.publish --mode premarket          # real run (needs ANTHROPIC_API_KEY)
  python -m mwtc.publish --mode premarket --stub    # offline: placeholder HTML, no API
  python -m mwtc.publish --mode premarket --dry-run  # collect + print the sidecar only

The shared hub itself is rebuilt separately by `python build.py --rebuild-hub`.
"""
from __future__ import annotations

import os
import sys
import json
import html as _html
import argparse
import datetime as dt
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import page_check
from . import config, main as mwtc_main
from .report import generator, gauges

REPO_ROOT = Path(__file__).resolve().parent.parent
SITE = REPO_ROOT / "site"
KEEP = 5  # dated copies kept per slug (matches the rest of the site)

# Each run's trace file (+ the preview page): uploaded as a GitHub artifact,
# never published or committed. The repo is PUBLIC, so its artifacts are too:
# only the earnings + movers slice is kept (enough to tell whether a wrong
# figure came from the feed or from the model) — no Unusual Whales, CME
# FedWatch, analyst or insider payloads.
OUT = REPO_ROOT / "mwtc_out"
TRACE_KEYS = ("generated_at_et", "report_date", "mode", "movers",
              "premarket_reactions", "earnings", "notes")


def dump_trace(data: dict, mode: str) -> Path:
    trace = {k: data.get(k) for k in TRACE_KEYS}
    trace["earnings"] = {k: v for k, v in (data.get("earnings") or {}).items()
                         if k != "focus_detail"}   # focus_detail is UW data
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / f"{mode}-{utc_date()}.json"
    p.write_text(json.dumps(trace, default=str, indent=1), encoding="utf-8")
    return p

SLUG = {"premarket": "pre-market", "postmarket": "market-wrap"}
NAME = {"premarket": "Pre-Market Report", "postmarket": "Market Wrap Report"}
EDITION = {"premarket": "PRE-MARKET EDITION", "postmarket": "CLOSING BELL EDITION"}

# The same fixed "All Reports" hub button the other reports carry (links to "/").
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

STUB_HTML = ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>MWTC stub</title>"
             "</head><body><h1>MWTC stub report</h1><p>Placeholder for offline "
             "publish-path validation (no Anthropic call).</p></body></html>")


def utc_date() -> str:
    """ET (market-clock) date, matching today_str() in build.py and the site's
    dated files. Was UTC until 2026-08-28: a run fired after 8 PM ET crosses
    UTC midnight and steals the NEXT day's file slot, making the next morning's
    real run skip itself as already-built."""
    return dt.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def inject_hub_button(html: str) -> str:
    if "tc-hub-btn" in html:
        return html
    low = html.lower()
    i = low.find("<body")
    if i == -1:
        return HUB_BUTTON + html
    j = html.find(">", i)
    return html[:j + 1] + HUB_BUTTON + html[j + 1:] if j != -1 else HUB_BUTTON + html


def _previous_reports_widget(slug: str, dates: list) -> str:
    """Floating 'Previous reports' dropdown (pure CSS) linking each kept dated
    copy. Mirrors build.py so MWTC reports match the registry reports."""
    if not dates:
        return ""
    items = "".join(f'<li><a href="/{slug}/{d}.html">{d}</a></li>' for d in dates)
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
        'background:#141a24;border:1px solid #26303f;border-radius:10px;min-width:190px;max-height:50vh;'
        'overflow:auto;box-shadow:0 12px 32px rgba(0,0,0,.6)}'
        '.tc-prev li a{display:block;padding:8px 12px;border-radius:7px;color:#e8edf4;text-decoration:none;'
        'font-variant-numeric:tabular-nums;font-weight:600}'
        '.tc-prev li a:hover{background:#1b2740;color:#fff}'
        '@media print{.tc-prev{display:none}}</style>'
        '<details class="tc-prev"><summary>&#128336;&nbsp;Previous reports</summary>'
        f'<ul>{items}</ul></details>'
    )


def inject_previous_reports(html: str, slug: str, dates: list) -> str:
    widget = _previous_reports_widget(slug, dates)
    if not widget or "tc-prev" in html:
        return html
    low = html.lower()
    i = low.find("<body")
    if i == -1:
        return widget + html
    j = html.find(">", i)
    return html[:j + 1] + widget + html[j + 1:] if j != -1 else widget + html


def refresh_previous_reports(html: str, slug: str, dates: list) -> str:
    """Replace (or add) the 'Previous reports' dropdown so it lists the CURRENT set
    of kept reports — an older report never shows a stale list or a link to a
    pruned report."""
    import re
    html = re.sub(r"<style>\.tc-prev\{.*?</details>", "", html, count=1, flags=re.S)
    return inject_previous_reports(html, slug, dates)


def derive_sidecar(data: dict, mode: str) -> dict:
    """Build the hub sidecar from the data packet, reusing the report's own
    directional-bias heuristic so the card matches the in-report dials. Works
    from the free macro technicals even when the UW layer is absent."""
    tech = (data.get("macro") or {}).get("technicals") or {}
    vix = gauges._vix(data)
    keys = ["S&P 500", "Nasdaq Composite", "Dow Jones", "Russell 2000"]
    biases = [gauges.directional_bias(tech.get(k), vix) for k in keys if tech.get(k)]
    value = int(round(sum(biases) / len(biases))) if biases else 0

    if vix is not None and vix >= 25:
        accent = "warn"
    elif value >= 10:
        accent = "bull"
    elif value <= -10:
        accent = "bear"
    else:
        accent = "neutral"

    word = "BULLISH" if value >= 10 else "BEARISH" if value <= -10 else "MIXED"
    label = "PRE-MARKET" if mode == "premarket" else "MARKET WRAP"
    status_label = f"{label} · {word} LEAN"

    vix_txt = f", VIX ~{vix:.0f}" if isinstance(vix, (int, float)) else ""
    if mode == "premarket":
        headline = f"Pre-market setup — {word.lower()} lean across the major indexes{vix_txt}."
    else:
        headline = f"Closing recap — {word.lower()} tone across the major indexes{vix_txt}."

    return {
        "report": NAME[mode],
        "date": utc_date(),
        "status_label": status_label,
        "accent": accent,
        "headline": headline,
        "metric": {"type": "gauge", "value": value, "min": -100, "max": 100},
    }


# Fixed bottom-RIGHT button back to the Trade Club AI dashboard on the main
# MWTC site (same chrome the build.py reports carry).
DASH_BUTTON = (
    '<style>.tc-dash-btn{position:fixed;right:18px;bottom:18px;z-index:99999;'
    'display:inline-flex;align-items:center;gap:8px;padding:12px 20px;border-radius:999px;'
    'background:#10151f;border:1px solid #4ea1ff;color:#4ea1ff;'
    'font:800 14px/1 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;'
    'text-decoration:none;box-shadow:0 6px 22px rgba(0,0,0,.45);transition:transform .12s,box-shadow .12s,background .12s,color .12s}'
    '.tc-dash-btn:hover{background:#4ea1ff;color:#08131f;transform:translateY(-2px);'
    'box-shadow:0 10px 28px rgba(78,161,255,.5)}'
    '@media print{.tc-dash-btn{display:none}}</style>'
    '<a class="tc-dash-btn" href="https://www.mwtradecoach.com/products/mwtc-trade-club-ai" '
    'aria-label="Trade Club AI dashboard">&#8617;&nbsp;TC Dashboard</a>'
)


def inject_dash_button(html: str) -> str:
    """Insert the fixed 'TC Dashboard' button right after the opening <body>."""
    if "tc-dash-btn" in html:
        return html
    j = html.lower().find("<body")
    j = html.find(">", j) if j != -1 else -1
    return html[:j + 1] + DASH_BUTTON + html[j + 1:] if j != -1 else DASH_BUTTON + html


# First-visit consent gate (same chrome the build.py reports carry): overlay
# requiring disclaimer/T&C acknowledgment; re-shown once per calendar day.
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
    j = html.lower().find("<body")
    j = html.find(">", j) if j != -1 else -1
    return html[:j + 1] + DISCLAIMER_GATE + html[j + 1:] if j != -1 else DISCLAIMER_GATE + html


def _run_time_et(slug: str) -> str:
    """This report's scheduled release time, from the registry (reports.json)."""
    try:
        reg = json.loads((REPO_ROOT / "reports.json").read_text(encoding="utf-8"))
        for r in reg.get("reports", []):
            if r.get("slug") == slug:
                return r.get("run_time_et", "")
    except Exception:
        pass
    return ""


def _release_badge(run_time_et: str) -> str:
    """Small fixed schedule pill in the bottom-left stack (above the
    previous-reports dropdown) — same chrome the build.py reports carry."""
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


def inject_release_badge(html: str, slug: str) -> str:
    """Insert the schedule pill right after <body>. No-op if already present."""
    badge = _release_badge(_run_time_et(slug))
    if not badge or "tc-sched" in html:
        return html
    j = html.lower().find("<body")
    j = html.find(">", j) if j != -1 else -1
    return html[:j + 1] + badge + html[j + 1:] if j != -1 else badge + html


def publish_html(html: str, data: dict, mode: str) -> Path:
    """Write the report + sidecar into site/<slug>/, prune to KEEP, refresh
    index.html. Returns the dated file path."""
    slug = SLUG[mode]
    d = SITE / slug
    d.mkdir(parents=True, exist_ok=True)
    date = utc_date()

    body = inject_hub_button(html)
    body = inject_dash_button(body)
    body = inject_disclaimer_gate(body)
    body = inject_release_badge(body, slug)
    # Date bar under the title (since 2026-10-02): day, time and edition from
    # the clock at publish time, never from the model. Non-fatal by design.
    try:
        import datebar
        now = dt.datetime.now(ZoneInfo("America/New_York"))
        body = datebar.inject(body, datebar.long_date(now), datebar.clock(now),
                              EDITION[mode])
    except Exception as e:
        print(f"  !! date bar skipped (non-fatal) — {e}")
    (d / f"{date}.html").write_text(body, encoding="utf-8")

    index_path = d / "index.json"
    meta = {}
    if index_path.exists():
        try:
            for e in json.loads(index_path.read_text(encoding="utf-8")):
                if "date" in e:
                    meta[e["date"]] = e
        except Exception:
            meta = {}
    meta[date] = derive_sidecar(data, mode)

    import re
    DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    dated = sorted((p.stem for p in d.glob("*.html") if DATE_RE.match(p.stem)), reverse=True)
    keep = dated[:KEEP]
    for old in dated[KEEP:]:
        (d / f"{old}.html").unlink(missing_ok=True)
        meta.pop(old, None)
    kept = [meta[x] for x in keep if x in meta]
    index_path.write_text(json.dumps(kept, indent=2, ensure_ascii=False), encoding="utf-8")
    # Refresh the 'Previous reports' dropdown in EVERY kept page so they all show
    # the same current list (each excluding itself) — never a stale snapshot or a
    # link to a pruned report.
    for kd in keep:
        fp = d / f"{kd}.html"
        if not fp.exists():
            continue
        h = refresh_previous_reports(fp.read_text(encoding="utf-8"), slug,
                                     [x for x in keep if x != kd])
        fp.write_text(h, encoding="utf-8")
    (d / "index.html").write_text((d / f"{date}.html").read_text(encoding="utf-8"),
                                  encoding="utf-8")
    return d / f"{date}.html"


# --- Telegram notification (stdlib only; reuses the repo's TELEGRAM_* / SITE_URL) -
PRICING = {  # per-million-token list prices ($)
    "claude-sonnet-4-6": {"in": 3.0, "out": 15.0},
    "claude-opus-4-8": {"in": 15.0, "out": 75.0},
    "claude-haiku-4-5": {"in": 1.0, "out": 5.0},
}
_DOT = {"bull": "🟢", "bear": "🔴", "neutral": "⚪", "warn": "🟠"}


def _est_cost() -> float:
    """Estimate the Anthropic cost from the usage stashed on generator.generate
    (0.0 if unavailable, e.g. a stub run)."""
    u = getattr(generator.generate, "last_usage", None)
    if u is None:
        return 0.0
    rate = PRICING.get(config.ANTHROPIC_MODEL, PRICING["claude-sonnet-4-6"])
    cin = (getattr(u, "input_tokens", 0) or 0) / 1e6 * rate["in"]
    cout = (getattr(u, "output_tokens", 0) or 0) / 1e6 * rate["out"]
    return round(cin + cout, 4)


def _telegram_message(sidecar: dict, mode: str, cost: float) -> str:
    e = _html.escape
    site = (os.environ.get("SITE_URL") or "").rstrip("/")
    lines = [
        f"<b>🧠 {e(NAME[mode])} is live</b>",
        f"{e(str(sidecar.get('date', '')))} · est. cost ${cost:.2f}",
        "",
        f"{_DOT.get(sidecar.get('accent'), '⚪')} <b>{e(str(sidecar.get('status_label', '')))}</b>",
    ]
    if sidecar.get("headline"):
        lines.append(f"   <i>{e(str(sidecar['headline']))}</i>")
    if site:
        lines += ["", f'<a href="{e(site)}/{SLUG[mode]}/">Open the report →</a>']
    return "\n".join(lines)


def _send_telegram(token: str, chat_id: str, text: str) -> None:
    payload = json.dumps({"chat_id": chat_id, "text": text,
                          "parse_mode": "HTML", "disable_web_page_preview": True}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def notify(sidecar: dict, mode: str) -> None:
    """Send one Telegram message that the report is live (non-fatal). Uses the
    same TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets as the other reports."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print("  .. no Telegram credentials — skipping notification.")
        return
    text = _telegram_message(sidecar, mode, _est_cost())
    ids = [c.strip() for c in chat.split(",") if c.strip()]
    for cid in ids:
        _send_telegram(token, cid, text)
    print(f"  .. Telegram notification sent to {len(ids)} chat(s).")


def _packet_probe(data: dict) -> None:
    """Dry-run diagnostics: what the model WOULD be sent, measured on live data,
    with no model call and nothing published. Lets a change to the collectors
    or the size governor be checked against real payloads for $0."""
    try:
        size = lambda v: len(json.dumps(v, default=str))  # noqa: E731
        inst = data.get("institutional") or {}
        print("packet probe — top-level sizes (compact chars):")
        for k, v in sorted(data.items(), key=lambda kv: -size(kv[1])):
            print(f"  {k:<22}{size(v):>10,}")
        if isinstance(inst, dict):
            print("packet probe — institutional children:")
            for k, v in sorted(inst.items(), key=lambda kv: -size(kv[1])):
                rows = f"{len(v)} rows" if isinstance(v, list) else type(v).__name__
                print(f"  {k:<22}{size(v):>10,}  {rows}")
            for t, blk in (inst.get("per_ticker") or {}).items():
                if not isinstance(blk, dict):
                    continue
                w, rows = blk.get("gex_window"), blk.get("gex_by_strike")
                if isinstance(w, dict) and isinstance(rows, list) and rows:
                    print(f"  GEX {t}: {w.get('rows_kept')} of {w.get('rows_returned_by_uw')} strikes, "
                          f"{w.get('strike_min')}..{w.get('strike_max')} around spot {w.get('spot_used')} "
                          f"(-{w.get('pct_below_spot')}% / +{w.get('pct_above_spot')}%), "
                          f"fields={sorted(rows[0]) if isinstance(rows[0], dict) else '?'}")
                else:
                    print(f"  GEX {t}: NOT AVAILABLE (window={w!r}, rows={type(rows).__name__})")
            npt = (inst.get("options_intel") or {}).get("net_prem_ticks") or {}
            for t, v in list(npt.items())[:3]:
                if isinstance(v, dict):
                    print(f"  net_prem {t}: session {v.get('session_date')}, {v.get('ticks')} ticks, "
                          f"{v.get('first_tick_et')} -> {v.get('last_tick_et')}, "
                          f"{len(v.get('buckets') or [])} buckets, total={v.get('session_total')}")
                else:
                    print(f"  net_prem {t}: RAW {type(v).__name__} of {len(v) if hasattr(v, '__len__') else '?'} "
                          f"(bucketing did not apply) sample={json.dumps(v[0], default=str)[:300] if isinstance(v, list) and v else v!r}")
            tide = inst.get("market_tide")
            if isinstance(tide, list) and tide:
                print(f"  market_tide: {len(tide)} rows, first={json.dumps(tide[0], default=str)[:160]} "
                      f"last={json.dumps(tide[-1], default=str)[:160]}")
        mv = data.get("movers") or {}
        print(f"pre-market movers: as of {mv.get('as_of_et')}, universe {mv.get('universe_size')}, "
              f"priced {mv.get('priced')}, qualified {mv.get('qualified')}, "
              f"unavailable={mv.get('unavailable')!r}")
        for grp in ("gainers", "losers"):
            print(f"  {grp}: " + ", ".join(
                f"{r.get('ticker')} {r.get('pct_change'):+.1f}% ({r.get('last_print_et')}, "
                f"{r.get('trade_windows')} windows)" for r in (mv.get(grp) or [])[:10]))
        print(f"focus reactions: {data.get('premarket_reactions')}")
        for r in ((data.get("earnings") or {}).get("overnight_results") or []):
            print(f"  overnight: {r.get('result_line')}")
        try:
            from .sources import fmp as _fmp
            u = _fmp.index_universe()
            _fmp.write_universe(u, OUT / "universe.txt")
            print(f"universe: {len(u)} symbols -> {OUT / 'universe.txt'}")
        except Exception as e:  # noqa: BLE001
            print(f"universe dump failed (non-fatal): {e}")
        governed = generator._cap_packet(json.loads(json.dumps(data, default=str)))
        total = size(governed)
        print(f"packet probe — after governor: {total:,} compact chars, "
              f"~{int(total * 0.524) + 11_000:,} input tokens (model limit 1,000,000); "
              f"governor {'SILENT' if size(data) == total else 'FIRED'}")
    except Exception as e:  # noqa: BLE001 — diagnostics must never fail a run
        print(f"packet probe failed (non-fatal): {e}")


def run(mode: str, dry_run: bool = False, stub: bool = False, preview: bool = False) -> int:
    data = mwtc_main.collect_data(mode=mode)
    data["mode"] = mode
    try:
        print(f"trace saved -> {dump_trace(data, mode)}")
    except Exception as e:  # noqa: BLE001 — the trace must never cost the report
        print(f"  !! trace not saved (non-fatal) — {e}")
    sidecar = derive_sidecar(data, mode)
    print("sidecar:", json.dumps(sidecar, ensure_ascii=False))

    if dry_run:
        _packet_probe(data)
        print("DRY RUN — collected data + derived sidecar; no report written.")
        return 0

    if stub:
        html = STUB_HTML
    else:
        html = page_check.require_numbers(generator.generate(data, data["report_date"], mode=mode))

    if preview:
        OUT.mkdir(parents=True, exist_ok=True)
        p = OUT / f"{mode}-{utc_date()}.html"
        p.write_text(html, encoding="utf-8")
        print(f"PREVIEW — report written to {p}; nothing published, nobody notified.")
        return 0

    out = publish_html(html, data, mode)
    print(f"Published {NAME[mode]} -> {out}")
    if not stub:  # don't notify on a stub/test render
        try:
            notify(sidecar, mode)
        except Exception as e:
            print(f"  !! notification failed (non-fatal) — {e}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["premarket", "postmarket"],
                    default=config.REPORT_MODE or "premarket")
    ap.add_argument("--dry-run", action="store_true",
                    help="Collect data + print the sidecar; write nothing (no Anthropic call).")
    ap.add_argument("--stub", action="store_true",
                    help="Use placeholder HTML instead of calling Anthropic (publish-path test).")
    ap.add_argument("--preview", action="store_true",
                    help="Generate the report into mwtc_out/ only: no publish, no notification.")
    a = ap.parse_args(argv)
    return run(a.mode, dry_run=a.dry_run, stub=a.stub, preview=a.preview)


if __name__ == "__main__":
    sys.exit(main())
