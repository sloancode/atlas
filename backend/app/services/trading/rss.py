"""Free per-stock headline feeds (Yahoo Finance, Google News) as extra news for the runner.

No keys, no cost. Each feed is asked about one ticker at a time, so every headline is already
tied to its stock (Alpaca's own news tags symbols; these feeds don't). Headlines are scored with
the same keyword rules as Alpaca news (news.py) and come back in the same
{SYMBOL: {"score": -2..2, "why": str}} shape, so engine.merge_scores() adds them up.

Which feeds: ATLAS_RSS_SOURCES, comma separated, default "yahoo,google"; "none" turns them off.

Rules that keep this safe and cheap:
  * only the hosts in FEEDS are ever called; a small time budget per run; a few at a time;
  * only headlines published inside the lookback window count (old stories don't re-trigger);
  * a headline already seen in Alpaca's news (or another feed) is not counted twice;
  * any error just skips that feed for that symbol: these feeds are optional.
"""

from __future__ import annotations

import html
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus

import httpx

from app.services.trading.news import score_text

FEEDS = {
    "yahoo": "https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region=US&lang=en-US",
    "google": "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en",
}
ALLOWED_PREFIXES = ("https://feeds.finance.yahoo.com/", "https://news.google.com/")
DEFAULT_SOURCES = ("yahoo", "google")
MAX_SYMBOLS = 25  # tickers asked about per run
WORKERS = 8
TIMEOUT_S = 6.0
USER_AGENT = "Mozilla/5.0 (compatible; ATLAS-paper-bot/1.0)"

_ITEM = re.compile(r"<item\b[^>]*>(.*?)</item>", re.S | re.I)
_NORM = re.compile(r"[^a-z0-9]+")


class RssError(RuntimeError):
    pass


def sources_from_env() -> tuple[str, ...]:
    raw = os.environ.get("ATLAS_RSS_SOURCES")
    if raw is None:
        return DEFAULT_SOURCES
    names = [s.strip().lower() for s in raw.split(",") if s.strip()]
    if not names or names == ["none"] or names == ["off"]:
        return ()
    unknown = [n for n in names if n not in FEEDS]
    if unknown:
        raise RssError(f"ATLAS_RSS_SOURCES: unknown feed(s) {', '.join(unknown)}")
    return tuple(dict.fromkeys(names))


def feed_url(source: str, sym: str) -> str:
    if source == "google":  # when:1d keeps the search recent; the lookback filter does the rest
        return FEEDS["google"].format(q=quote_plus(f'"{sym}" stock when:1d'))
    return FEEDS[source].format(sym=quote_plus(sym))


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}\b[^>]*>(.*?)</{name}>", block, re.S | re.I)
    if not m:
        return ""
    text = m.group(1).strip()
    if text.startswith("<![CDATA[") and text.endswith("]]>"):
        text = text[9:-3]
    text = html.unescape(text)
    return re.sub(r"<[^>]+>", " ", text).strip()  # descriptions can carry HTML


def parse_rss(xml_text: str) -> list[dict]:
    """[{"title", "summary", "published"}] from an RSS 2.0 feed (plain regexes, like edgar.py:
    only three fields are needed and remote XML never reaches an XML parser)."""
    if "<rss" not in xml_text[:2000].lower() and "<channel" not in xml_text.lower():
        raise RssError("not an RSS feed")
    out = []
    for block in _ITEM.findall(xml_text):
        title = _tag(block, "title")
        try:
            published = parsedate_to_datetime(_tag(block, "pubDate"))
        except (TypeError, ValueError, IndexError):
            continue
        if not title or published is None or published.tzinfo is None:
            continue
        out.append({"title": title, "summary": _tag(block, "description"), "published": published})
    return out


def headline_key(title: str) -> str:
    """Comparable form of a headline: Google appends " - Source"; case and punctuation vary."""
    title = re.sub(r"\s+-\s+[^-]{2,40}$", "", title.strip())
    return _NORM.sub(" ", title.lower()).strip()


def score_items(
    sym: str, items: list[dict], since: datetime, seen: set[str]
) -> tuple[int, str, list[str]]:
    """(summed score clamped to -2..2, strongest headline, counted headlines) for one ticker.
    Adds every recent headline's key to `seen` so the same story is never counted twice."""
    total, why, used = 0, (0, ""), []
    for it in items:
        if it["published"] < since:
            continue
        key = headline_key(it["title"])
        if not key or key in seen:
            continue
        seen.add(key)
        s = score_text(f"{it['title']}. {it['summary']}")
        used.append(it["title"][:120])
        if s == 0:
            continue
        total += s
        if abs(s) > why[0]:
            why = (abs(s), it["title"][:80])
    return max(-2, min(2, total)), why[1], used


def fetch_scores(
    symbols: list[str],
    since: datetime,
    seen_headlines: set[str] | None = None,
    sources: tuple[str, ...] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, dict], dict[str, str], list[dict]]:
    """({SYMBOL: {"score", "why"}}, per-feed status, recent headlines for the report).

    `seen_headlines`: headlines already counted elsewhere this run (e.g. Alpaca's).
    """
    sources = sources_from_env() if sources is None else sources
    seen = {headline_key(h) for h in (seen_headlines or set())}
    syms = list(dict.fromkeys(s for s in symbols if s))[:MAX_SYMBOLS]
    status = {f"rss_{s}": "" for s in sources}
    if not sources or not syms:
        return {}, {k: "skipped (no symbols)" for k in status}, []

    jobs = [(src, sym) for sym in syms for src in sources]
    fetched: dict[tuple[str, str], list[dict]] = {}
    errors: dict[str, int] = {s: 0 for s in sources}
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT_S,
        follow_redirects=False,
        transport=transport,
    ) as http:

        def get(src: str, sym: str) -> list[dict]:
            url = feed_url(src, sym)
            if not url.startswith(ALLOWED_PREFIXES):
                raise RssError("refusing a non-feed host")
            resp = http.get(url)
            if resp.status_code >= 400:
                raise RssError(f"HTTP {resp.status_code}")
            return parse_rss(resp.text)

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(get, src, sym): (src, sym) for src, sym in jobs}
            for fut in as_completed(futs):
                src, sym = futs[fut]
                try:
                    fetched[(src, sym)] = fut.result()
                except Exception:  # noqa: BLE001 - optional source: any failure just skips it
                    errors[src] += 1

    scores: dict[str, dict] = {}
    headlines: list[dict] = []
    counted = {s: 0 for s in sources}
    # Fixed order (sources in priority order, then symbols) so dedupe is deterministic.
    for src in sources:
        for sym in syms:
            items = fetched.get((src, sym))
            if items is None:
                continue
            score, why, used = score_items(sym, items, since, seen)
            counted[src] += len(used)
            headlines.extend({"symbol": sym, "source": src, "headline": h} for h in used)
            if score == 0:
                continue
            prev = scores.get(sym)
            total = max(-2, min(2, (prev["score"] if prev else 0) + score))
            keep_why = prev["why"] if prev and abs(prev["score"]) >= abs(score) else why
            if total:
                scores[sym] = {"score": total, "why": keep_why}
            else:
                scores.pop(sym, None)
    for src in sources:
        ok = len(syms) - errors[src]
        status[f"rss_{src}"] = f"{ok}/{len(syms)} tickers read, {counted[src]} new headlines" + (
            f", {errors[src]} failed" if errors[src] else ""
        )
    return scores, status, headlines
