"""Financial Modeling Prep (FMP) source — premarket movers, analyst actions,
market breadth, and the economic calendar. One key (FMP_API_KEY).

Uses the current **/stable/** API (the legacy /api/v3/ paths are deprecated and
return empty for new keys — confirmed by live testing June 2026). Endpoints and
field names verified live:
  - /stable/biggest-gainers, /stable/biggest-losers   movers
  - /stable/grades-latest-news                        analyst actions
  - /stable/economic-calendar                         econ calendar (tier-gated)
  - /stable/sp500-constituent + /stable/batch-quote   breadth (batch-quote is a
                                                      higher-tier endpoint; falls
                                                      back to the sector proxy)
Everything fails safe to None.
"""
from __future__ import annotations

import logging
import re
import datetime as dt
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests

from .. import config
from . import sessions

log = logging.getLogger("fmp")

BASE = "https://financialmodelingprep.com/stable"
TIMEOUT = 30


def _get(path: str, params: Optional[dict] = None) -> Optional[Any]:
    if not config.FMP_API_KEY:
        log.warning("FMP_API_KEY not set; skipping %s", path)
        return None
    params = {**(params or {}), "apikey": config.FMP_API_KEY}
    try:
        r = requests.get(f"{BASE}{path}", params=params, timeout=TIMEOUT)
        r.raise_for_status()
        body = r.text.strip()
        if not body:  # tier-gated endpoints return an empty body
            log.warning("FMP empty body (likely plan-gated): %s", path)
            return None
        return r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("FMP fetch failed (%s): %s", path, e)
        return None


# Heuristic to keep only optionable common stocks: drop leveraged/inverse ETFs,
# units/rights/warrants, foreign OTC tickers, and sub-$5 microcaps (illiquid or
# no listed options). Not a guarantee — upgrade to a live options-chain check if
# the FMP plan supports it.
_EXCL_NAME = ("2X", "3X", "DAILY TARGET", "LEVERAGE", "PROSHARES", "DIREXION",
              "ULTRASHORT", "ULTRAPRO", "GRANITESHARES", " ETF", "RIGHTS",
              "UNITS", "WARRANT", "ACQUISITION CORP")


def _optionable(r: dict) -> bool:
    name = (r.get("name") or "").upper()
    sym = (r.get("symbol") or "")
    price = r.get("price") or 0
    if any(x in name for x in _EXCL_NAME):
        return False
    if len(sym) == 5 and sym.endswith("F"):   # foreign OTC (e.g. SNMYF)
        return False
    if sym.endswith(("R", "U", "W")) and len(sym) >= 5:  # rights/units/warrants
        return False
    if price and price < 5:
        return False
    return True


def _trim_movers(rows: Any, n: int = 8) -> Optional[list]:
    if not isinstance(rows, list):
        return None
    opt = [r for r in rows if _optionable(r)]
    return [{
        "ticker": r.get("symbol"),
        "name": r.get("name"),
        "price": r.get("price"),
        "pct_change": r.get("changesPercentage"),
        "change": r.get("change"),
        "exchange": r.get("exchange"),
    } for r in opt[:n]]


def gainers(n: int = 10) -> Optional[list]:
    return _trim_movers(_get("/biggest-gainers"), n)


def losers(n: int = 10) -> Optional[list]:
    return _trim_movers(_get("/biggest-losers"), n)


def analyst_actions(limit: int = 25) -> Optional[list]:
    """Market-wide recent upgrades/downgrades/initiations (grades-latest-news)."""
    rows = _get("/grades-latest-news", {"page": 0, "limit": limit})
    if not isinstance(rows, list):
        return None
    return [{
        "ticker": r.get("symbol"),
        "firm": r.get("gradingCompany"),
        "action": r.get("action"),
        "from_grade": r.get("previousGrade"),
        "to_grade": r.get("newGrade"),
        "note": r.get("newsTitle"),
        "price_when_posted": r.get("priceWhenPosted"),
        "date": r.get("publishedDate"),
    } for r in rows[:limit]]


def economic_calendar(days: int = 7) -> Optional[list]:
    """US economic events. NOTE: confirmed plan-gated on the current key (empty
    body) — returns None until the FMP tier includes the economic calendar."""
    today = dt.date.today()
    rows = _get("/economic-calendar",
                {"from": today.isoformat(),
                 "to": (today + dt.timedelta(days=days)).isoformat()})
    if not isinstance(rows, list):
        return None
    us = [r for r in rows if str(r.get("country", "")).upper() in ("US", "USA")]
    return [_current_chair(_to_et(r)) for r in (us or rows)]


def _current_chair(row: dict) -> dict:
    """FMP still titles the press conference 'Fed Chair Powell …' (2026-12-09)."""
    event = str(row.get("event") or "")
    for old in config.FORMER_FED_CHAIRS:
        event = re.sub(rf"\b{old}\b", config.FED_CHAIR.split()[-1], event)
    return {**row, "event": event} if row.get("event") else row


_ET = ZoneInfo("America/New_York")


def _to_et(row: dict) -> dict:
    """FMP stamps events in UTC ('2026-12-09 19:00:00' is the 2 PM ET Fed
    decision). Hand on New York time only — on 2026-12-09 the model printed the
    UTC clock as ET and put the Fed at 7:00 PM."""
    try:
        t = dt.datetime.strptime(str(row.get("date"))[:16], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).astimezone(_ET)
    except ValueError:
        return row
    return {**row, "date": t.strftime("%Y-%m-%d"), "time_et": t.strftime("%-I:%M %p ET")}


def insider_trading(limit: int = 50) -> Optional[list]:
    """Latest market-wide insider Form 4 activity. Open-market buys (P)/sells (S)
    are the high-signal rows; awards/tax-withholding are tagged lower priority."""
    rows = _get("/insider-trading/latest", {"page": 0, "limit": limit})
    if not isinstance(rows, list):
        return None
    out = []
    for r in rows:
        ttype = (r.get("transactionType") or "")
        is_open_market = ttype.startswith(("P-", "S-"))
        out.append({
            "ticker": r.get("symbol"),
            "insider": r.get("reportingName"),
            "role": r.get("typeOfOwner"),
            "buy_sell": "BUY" if r.get("acquisitionOrDisposition") == "A" else "SELL",
            "transaction_type": ttype,
            "open_market": is_open_market,
            "shares": r.get("securitiesTransacted"),
            "price": r.get("price"),
            "date": r.get("transactionDate"),
        })
    # Surface open-market transactions first (higher signal than awards).
    out.sort(key=lambda x: (not x["open_market"]))
    return out


def earnings_calendar(days: int = 7, today: Optional[dt.date] = None) -> Optional[list]:
    """SECOND SOURCE for earnings (cross-check against Finnhub in sources/earnings.py).

    FMP /stable/earnings-calendar returns one row per company per report date with
    epsActual/epsEstimated/revenueActual/revenueEstimated. A non-null epsActual (or
    revenueActual) means the name has ALREADY reported — same deterministic signal
    the Finnhub path uses, from an independent provider. Normalized to a small,
    stable shape so the reconciler can compare apples to apples. Fails safe to None
    (key absent or plan-gated), in which case earnings stay single-source and every
    row is flagged unverified rather than asserted."""
    today = today or dt.date.today()
    # From the PREVIOUS TRADING DAY, matching the Finnhub window: its after-close
    # reporters must exist in BOTH sources or the reconciler withholds them.
    rows = _get("/earnings-calendar",
                {"from": sessions.previous_trading_day(today).isoformat(),
                 "to": (today + dt.timedelta(days=days)).isoformat()})
    if not isinstance(rows, list):
        return None
    out = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("symbol"):
            continue
        eps_act = r.get("epsActual")
        rev_act = r.get("revenueActual")
        out.append({
            "symbol": r.get("symbol"),
            "date": r.get("date"),
            "eps_actual": eps_act,
            "eps_estimate": r.get("epsEstimated"),
            "revenue_actual": rev_act,
            "revenue_estimate": r.get("revenueEstimated"),
            "reported": (eps_act is not None) or (rev_act is not None),
            "source": "FMP earnings-calendar",
        })
    return out or None


def _sp500_symbols() -> Optional[list]:
    rows = _get("/sp500-constituent")
    if not isinstance(rows, list):
        return None
    return [r.get("symbol") for r in rows if r.get("symbol")]


UNIVERSE_FILE = Path(__file__).resolve().parent.parent / "data" / "universe.txt"


def _constituents(path: str) -> Optional[list]:
    rows = _get(path)
    if not isinstance(rows, list):
        return None
    return [{"symbol": r.get("symbol"), "name": r.get("name")}
            for r in rows if isinstance(r, dict) and r.get("symbol")]


def _universe_from_file(path: Optional[Path] = None) -> list:
    path = path or UNIVERSE_FILE
    try:
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            sym, _, name = line.partition("\t")
            if sym.strip():
                out.append({"symbol": sym.strip().upper(), "name": name.strip() or None})
        return out
    except (OSError, ValueError) as e:  # ValueError: undecodable bytes
        log.warning("universe fallback file unreadable (%s)", e)
        return []


def write_universe(rows: list, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{r['symbol']}\t{r.get('name') or ''}\n" for r in rows),
                    encoding="utf-8")


def index_universe() -> list:
    """S&P 500 ∪ Nasdaq-100 as [{symbol, name}], deduplicated, from FMP. The
    committed list is added whenever either FMP list is missing, so the
    pre-market movers never depend on one feed."""
    sp = _constituents("/sp500-constituent")
    nd = _constituents("/nasdaq-constituent")
    rows = (sp or []) + (nd or [])
    if sp is None or nd is None:
        log.warning("FMP index list missing (S&P 500 %s, Nasdaq-100 %s) — adding %s",
                    "ok" if sp is not None else "MISSING",
                    "ok" if nd is not None else "MISSING", UNIVERSE_FILE.name)
        rows += _universe_from_file()
    seen, out = set(), []
    for r in rows:
        s = str(r.get("symbol") or "").strip().upper()
        if s and s not in seen:
            seen.add(s)
            out.append({"symbol": s, "name": r.get("name")})
    log.info("movers universe: %d symbols (S&P 500 %d, Nasdaq-100 %d from FMP)",
             len(out), len(sp or []), len(nd or []))
    return out


def market_breadth() -> Optional[dict]:
    """Full S&P 500 breadth via batch-quote (a higher-tier endpoint). Returns None
    when batch-quote isn't available on the plan — main.py then uses the free
    sector-ETF breadth proxy from macro.py instead."""
    symbols = _sp500_symbols()
    if not symbols:
        return None
    quotes: list[dict] = []
    for i in range(0, len(symbols), 100):
        part = symbols[i:i + 100]
        rows = _get("/batch-quote", {"symbols": ",".join(part)})
        if isinstance(rows, list):
            quotes.extend([r for r in rows if isinstance(r, dict)])
    if not quotes:
        return None  # batch-quote gated -> fall back to sector proxy
    n = adv = dec = a50 = a200 = hi = lo = 0
    for q in quotes:
        p = q.get("price")
        if p is None:
            continue
        n += 1
        c = q.get("change")
        if c is not None:
            adv += c > 0
            dec += c < 0
        if q.get("priceAvg50"):
            a50 += p > q["priceAvg50"]
        if q.get("priceAvg200"):
            a200 += p > q["priceAvg200"]
        if q.get("yearHigh") and p >= q["yearHigh"] * 0.99:
            hi += 1
        if q.get("yearLow") and p <= q["yearLow"] * 1.01:
            lo += 1
    if not n:
        return None
    return {
        "universe": "S&P 500", "count": n,
        "pct_above_50dma": round(a50 / n * 100, 1),
        "pct_above_200dma": round(a200 / n * 100, 1),
        "advancers": adv, "decliners": dec,
        "ad_ratio": round(adv / dec, 2) if dec else None,
        "new_highs_52w": hi, "new_lows_52w": lo,
        "mcclellan": None,
        "source": "FMP full S&P 500",
    }


def collect() -> dict:
    return {
        "available": bool(config.FMP_API_KEY),
        "gainers": gainers(),
        "losers": losers(),
        "analyst_actions": analyst_actions(),
        "breadth": market_breadth(),
        "economic_calendar": economic_calendar(),
        "earnings_calendar": earnings_calendar(),
        "insider": insider_trading(),
    }
