"""Last check before a report is published: no broken numbers on the page."""
import re


def nan_count(html: str) -> int:
    """How many "nan"s a reader would see (scripts and styles excluded)."""
    text = re.sub(r"<(script|style)\b.*?</\1>|<[^>]+>", " ", html, flags=re.S)
    return len(re.findall(r"\bnan\b", text))


def require_numbers(html: str) -> str:
    """`html` unchanged; ValueError when it shows "nan" (2026-12-23)."""
    bad = nan_count(html)
    if bad:
        raise ValueError(f"page has {bad} 'nan' values; not publishing it")
    return html
