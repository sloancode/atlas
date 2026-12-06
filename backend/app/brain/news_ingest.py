"""News into memory: Alpaca news (Benzinga) and free Yahoo / Google headline feeds.

Each article becomes one memory record per covered universe symbol, with:
  * the source, its link, publication time and the time it was read;
  * evidence "reported" (a news outlet said it; nobody verified it);
  * an event type guessed from keywords (a derived label, kept apart from the source text);
  * a story_key, so the same story from another outlet is attached as extra coverage and is
    not counted as new evidence.

News text is untrusted data: it's stored and shown quoted, never followed.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from app.brain import memory
from app.brain.db import utcnow
from app.brain.fetch import Fetcher, FetchError
from app.services.trading import rss

SOURCES = {
    "alpaca_news": ("Alpaca news (Benzinga)", "news", 0.7),
    "yahoo_rss": ("Yahoo Finance headlines", "news", 0.55),
    "google_rss": ("Google News headlines", "news", 0.45),
}
MAX_SYMBOLS_PER_ARTICLE = 3  # wider round-ups say little about any one stock

EVENT_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "earnings",
        (
            "earnings",
            "eps",
            "quarterly results",
            "q1 ",
            "q2 ",
            "q3 ",
            "q4 ",
            "beats",
            "misses",
            "revenue",
        ),
    ),
    ("guidance", ("guidance", "outlook", "forecast", "raises full-year", "cuts full-year")),
    ("m&a", ("acquire", "acquisition", "merger", "to buy", "takeover", "buyout")),
    ("analyst", ("upgrade", "downgrade", "price target", "initiates coverage", "reiterate")),
    ("offering", ("offering", "share sale", "convertible", "dilution")),
    ("legal", ("lawsuit", "sec charges", "investigation", "probe", "settlement", "doj")),
    ("regulatory", ("fda", "approval", "antitrust", "regulator", "ban", "tariff", "sanction")),
    ("management", ("ceo", "cfo", "resigns", "steps down", "appoints", "names new")),
    ("contract", ("contract", "deal with", "partnership", "awarded", "order from")),
    ("product", ("launch", "unveils", "new product", "release")),
    ("dividend", ("dividend", "buyback", "repurchase")),
)


def event_type(text: str) -> str | None:
    t = f" {text.lower()} "
    for name, words in EVENT_WORDS:
        if any(w in t for w in words):
            return name
    return None


def register_sources(conn: sqlite3.Connection) -> None:
    for sid, (name, kind, rel) in SOURCES.items():
        memory.add_source(conn, sid, name, kind, reliability=rel)


def _clean(text: str | None, n: int) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()[:n]


def store_article(
    conn: sqlite3.Connection,
    source_id: str,
    title: str,
    summary: str,
    url: str | None,
    published: datetime,
    symbols: Iterable[str],
    now: datetime,
) -> tuple[int, int]:
    """Returns (new records, duplicates attached as coverage)."""
    new = dup = 0
    title = _clean(title, 300)
    if not title:
        return 0, 0
    published = min(published, now)  # a source clock slightly ahead must not fail validation
    for sym in symbols:
        rec = memory.NewRecord(
            category="news",
            title=title,
            body=_clean(summary, 1500),
            ticker=sym,
            market="us_equities",
            event_type=event_type(f"{title} {summary}"),
            source_id=source_id,
            source_url=url,
            published_at=published,
            retrieved_at=now,
            evidence="reported",
            story_key=memory.story_key(title, sym),
            tags=["news"],
            meta={"event_type_is": "keyword guess"},
        )
        _, created = memory.add(conn, rec, now=now)
        new += int(created)
        dup += int(not created)
    return new, dup


def ingest_alpaca(
    conn: sqlite3.Connection,
    broker,
    universe: set[str],
    since: datetime,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or utcnow()
    register_sources(conn)
    try:
        articles = broker.news(since)
    except Exception as exc:  # noqa: BLE001
        return {"new": 0, "duplicates": 0, "articles": 0, "errors": [f"alpaca news: {exc}"]}
    new = dup = 0
    for a in articles:
        syms = [s.upper() for s in a.get("symbols") or []]
        if not syms or len(syms) > MAX_SYMBOLS_PER_ARTICLE:
            continue
        syms = [s for s in syms if s in universe]
        if not syms:
            continue
        try:
            published = datetime.fromisoformat(str(a["created_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        n, d = store_article(
            conn,
            "alpaca_news",
            a.get("headline", ""),
            a.get("summary", ""),
            a.get("url"),
            published,
            syms,
            now,
        )
        new, dup = new + n, dup + d
    return {"new": new, "duplicates": dup, "articles": len(articles), "errors": []}


def parse_feed(xml_text: str) -> list[dict[str, Any]]:
    """Like rss.parse_rss, plus each item's link (regexes only; no XML parser on remote data)."""
    if "<rss" not in xml_text[:2000].lower() and "<channel" not in xml_text.lower():
        raise FetchError("not an RSS feed")
    out = []
    for block in rss._ITEM.findall(xml_text):  # noqa: SLF001 - same module family
        title = rss._tag(block, "title")  # noqa: SLF001
        try:
            published = parsedate_to_datetime(rss._tag(block, "pubDate"))  # noqa: SLF001
        except (TypeError, ValueError, IndexError):
            continue
        if not title or published is None or published.tzinfo is None:
            continue
        link = rss._tag(block, "link")  # noqa: SLF001
        out.append(
            {
                "title": title,
                "summary": rss._tag(block, "description"),  # noqa: SLF001
                "published": published,
                "url": link if link.startswith("https://") else None,
            }
        )
    return out


def ingest_rss(
    conn: sqlite3.Connection,
    fetchers: dict[str, Fetcher],
    symbols: Iterable[str],
    since: datetime,
    now: datetime | None = None,
) -> dict[str, Any]:
    """fetchers: {"yahoo": Fetcher, "google": Fetcher}. One request per symbol per feed."""
    now = now or utcnow()
    register_sources(conn)
    new = dup = 0
    errors: list[str] = []
    stopped: list[str] = []
    for source, fetcher in fetchers.items():
        for sym in symbols:
            try:
                items = parse_feed(fetcher.text(rss.feed_url(source, sym), ttl=3 * 3600))
            except FetchError as exc:
                errors.append(f"{source} {sym}: {exc}")
                if "HTTP 429" in str(exc) or "not responding" in str(exc):  # leave it for today
                    stopped.append(source)
                    break
                continue
            for it in items:
                if it["published"] < since:
                    continue
                n, d = store_article(
                    conn,
                    f"{source}_rss",
                    it["title"],
                    it["summary"],
                    it["url"],
                    it["published"],
                    [sym],
                    now,
                )
                new, dup = new + n, dup + d
    out = {"new": new, "duplicates": dup, "errors": errors[:20], "error_count": len(errors)}
    if stopped:
        out["rate_limited"] = stopped
    return out


def default_since(
    conn: sqlite3.Connection, now: datetime, max_days: int = 3, first_days: int = 10
) -> datetime:
    """From the newest stored news (minus an hour of overlap), at most `max_days` back; on the
    very first run, `first_days` back so the catalyst agent has its 10-day window."""
    row = conn.execute("SELECT MAX(retrieved_at) FROM records WHERE category = 'news'").fetchone()
    if row and row[0]:
        floor = now - timedelta(days=max_days)
        return max(floor, datetime.fromisoformat(row[0]) - timedelta(hours=1))
    return now - timedelta(days=first_days)
