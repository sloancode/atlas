"""Free per-ticker news feeds (rss.py) against mocked Yahoo/Google responses."""

from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.core.config import ALPACA_DATA_BASE_URL as D
from app.core.config import ALPACA_PAPER_BASE_URL as T
from app.services.trading import engine, rss

NOW = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)
SINCE = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)


def feed(*items: tuple[str, str]) -> str:
    body = "".join(
        f"<item><title><![CDATA[{t}]]></title><link>https://x/</link>"
        f"<pubDate>{d}</pubDate><description>&lt;p&gt;text&lt;/p&gt;</description></item>"
        for t, d in items
    )
    head = '<?xml version="1.0"?><rss version="2.0"><channel><title>f</title>'
    return f"{head}{body}</channel></rss>"


RECENT = "Mon, 30 Nov 2026 15:30:00 +0000"
OLD = "Sun, 29 Nov 2026 12:00:00 +0000"


def test_parse_rss_reads_items_and_strips_html():
    items = rss.parse_rss(feed(("ACME beats estimates", RECENT), ("No date", "garbage")))
    assert len(items) == 1
    assert items[0]["title"] == "ACME beats estimates" and items[0]["summary"] == "text"
    assert items[0]["published"] == datetime(2026, 11, 30, 15, 30, tzinfo=UTC)


def test_parse_rss_rejects_non_feeds():
    with pytest.raises(rss.RssError):
        rss.parse_rss("<html><body>blocked</body></html>")


def test_headline_key_ignores_google_source_suffix_and_case():
    assert rss.headline_key("ACME Beats Estimates - Reuters") == rss.headline_key(
        "acme beats estimates!"
    )


def test_score_items_skips_old_and_already_seen_headlines():
    items = rss.parse_rss(
        feed(
            ("ACME beats estimates", RECENT),
            ("ACME downgraded", OLD),  # too old: ignored
            ("ACME raises guidance", RECENT),  # already in Alpaca news: ignored
        )
    )
    seen = {rss.headline_key("ACME raises guidance")}
    score, why, used = rss.score_items("ACME", items, SINCE, seen)
    assert (score, why) == (2, "ACME beats estimates") and len(used) == 1


def test_sources_from_env(monkeypatch):
    monkeypatch.delenv("ATLAS_RSS_SOURCES", raising=False)
    assert rss.sources_from_env() == ("yahoo", "google")
    monkeypatch.setenv("ATLAS_RSS_SOURCES", "none")
    assert rss.sources_from_env() == ()
    monkeypatch.setenv("ATLAS_RSS_SOURCES", "yahoo")
    assert rss.sources_from_env() == ("yahoo",)
    monkeypatch.setenv("ATLAS_RSS_SOURCES", "yahoo,myspace")
    with pytest.raises(rss.RssError):
        rss.sources_from_env()


@respx.mock
def test_fetch_scores_combines_feeds_dedupes_and_survives_failures():
    yahoo = respx.get(url__startswith="https://feeds.finance.yahoo.com/")
    yahoo.side_effect = lambda req: (
        httpx.Response(200, text=feed(("ACME beats estimates", RECENT)))
        if req.url.params["s"] == "ACME"
        else httpx.Response(429)
    )
    google = respx.get(url__startswith="https://news.google.com/")
    google.side_effect = lambda req: httpx.Response(
        200,
        text=feed(("ACME beats estimates - Reuters", RECENT))  # same story as Yahoo's
        if "ACME" in req.url.params["q"]
        else feed(("ZZZ plunges after recall", RECENT)),
    )
    scores, status, headlines = rss.fetch_scores(["ACME", "ZZZ"], SINCE, set(), ("yahoo", "google"))
    assert scores["ACME"] == {"score": 2, "why": "ACME beats estimates"}  # counted once
    assert scores["ZZZ"]["score"] == -2
    assert "1 failed" in status["rss_yahoo"] and "2/2" in status["rss_google"]
    assert {h["source"] for h in headlines} == {"yahoo", "google"}


def test_fetch_scores_without_sources_does_nothing():
    assert rss.fetch_scores(["ACME"], SINCE, set(), ())[0] == {}


@respx.mock
def test_engine_adds_feed_news_to_candidates(monkeypatch):
    """A mover with no Alpaca news gets its Yahoo headline scored before the plan."""
    monkeypatch.setenv("ATLAS_RSS_SOURCES", "yahoo")
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    respx.get(f"{T}/v2/account").respond(
        json={
            "account_number": "PA1",
            "equity": "100000",
            "last_equity": "100000",
            "cash": "100000",
            "non_marginable_buying_power": "100000",
            "buying_power": "200000",
            "shorting_enabled": True,
        }
    )
    respx.get(f"{T}/v2/clock").respond(json={"is_open": True})
    respx.get(f"{T}/v2/account/portfolio/history").respond(json={"equity": [100000]})
    respx.get(f"{T}/v2/orders").respond(json=[])
    respx.get(f"{T}/v2/positions").respond(json=[])
    respx.get(f"{T}/v2/assets").respond(500)
    respx.get(url__regex=rf"{T}/v2/assets/.+").respond(json={"symbol": "BIG"})
    respx.get(f"{D}/v1beta3/crypto/us/bars").respond(json={"bars": {}})
    respx.get(f"{D}/v1beta1/news").respond(json={"news": []})
    respx.get(f"{D}/v1beta1/screener/stocks/most-actives").respond(
        json={"most_actives": [{"symbol": "BIG"}]}
    )
    respx.get(f"{D}/v1beta1/screener/stocks/movers").respond(json={"gainers": [], "losers": []})
    snap = {
        "latestTrade": {"p": 50},
        "dailyBar": {"t": NOW.isoformat(), "o": 50, "h": 50, "l": 50, "c": 50, "v": 1e7, "vw": 50},
        "prevDailyBar": {"t": "2026-11-27T05:00:00Z", "c": 50, "v": 1e7},
    }
    respx.get(f"{D}/v2/stocks/snapshots").respond(json={"BIG": snap})
    respx.get(f"{D}/v2/stocks/bars").respond(json={"bars": {}})
    respx.get(url__startswith="https://feeds.finance.yahoo.com/").respond(
        text=feed(("BIG faces SEC charges", RECENT))
    )
    report = engine.run(engine.PaperBroker("PK", "S"), dry_run=True, now=NOW)
    assert report["news_scores"]["BIG"]["score"] == -2
    assert report["news_sources"]["rss_yahoo"].startswith("1/1")
    assert report["feed_headlines"][0]["headline"] == "BIG faces SEC charges"
