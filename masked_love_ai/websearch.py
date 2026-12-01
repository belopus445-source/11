"""Tiny web search for the AIs (stdlib only, DuckDuckGo HTML endpoint).

No API key needed. Failures return an empty list — the bot simply
answers without fresh facts. `fetcher` is injectable for tests.
"""
from __future__ import annotations

import html
import re
import urllib.parse
import urllib.request

SEARCH_TRIGGERS = (
    "поищи", "найди в интернете", "погугли", "загугли", "поиск в интернете",
    "что такое", "кто такой", "кто такая", "новости", "погода", "курс ",
    "сколько стоит", "когда выйдет", "что сейчас", "последние новости",
)


def detect_search_intent(text: str) -> bool:
    low = (text or "").lower()
    return any(t in low for t in SEARCH_TRIGGERS)


def _fetch(url: str, timeout: float = 8.0) -> str:
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (MaskedLoveAI search)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _strip(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def parse_duckduckgo(html_text: str, max_results: int = 5) -> list[dict]:
    """Parse html.duckduckgo.com/html results page."""
    results: list[dict] = []
    blocks = re.split(r'class="result ', html_text or "")[1:]
    for block in blocks[:max_results * 2]:
        title_m = re.search(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        snip_m = re.search(r'class="result__snippet"[^>]*>(.*?)</a>|class="result__snippet"[^>]*>(.*?)</td>', block, re.DOTALL)
        if not title_m:
            continue
        url = html.unescape(title_m.group(1))
        if "uddg=" in url:  # unwrap DuckDuckGo redirect
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            url = parsed.get("uddg", [url])[0]
        snippet = _strip(next((g for g in snip_m.groups() if g), "")) if snip_m else ""
        results.append({"title": _strip(title_m.group(2)), "url": url, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


def search(query: str, max_results: int = 5, fetcher=None) -> list[dict]:
    """Search the web; [] on any failure (offline, blocked, timeout)."""
    fetch = fetcher or _fetch
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
    try:
        page = fetch(url)
    except Exception:
        return []
    return parse_duckduckgo(page, max_results=max_results)


def format_results(results: list[dict]) -> str:
    lines = []
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title']} — {r['snippet']} ({r['url']})".strip())
    return "\n".join(lines)
