"""Hybrid memory: meaning-based search (fake local model), ranking, explanations, context."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from app.brain import db, embeddings, memory, retrieval
from app.brain.retrieval import Context, Filters

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)

# A tiny "meaning" space: words with the same meaning share a dimension.
CONCEPTS = {
    "chip": 0,
    "chips": 0,
    "semiconductor": 0,
    "semiconductors": 0,
    "export": 1,
    "ban": 1,
    "restriction": 1,
    "restricted": 1,
    "china": 2,
    "chinese": 2,
    "bakery": 3,
    "bread": 3,
    "earnings": 4,
    "profit": 4,
    "results": 4,
}


class FakeModel:
    name = "fake-meaning-v1"

    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        out = np.full((len(texts), 6), 0.05, dtype=np.float32)
        for i, t in enumerate(texts):
            for w in t.lower().replace(",", " ").split():
                if w in CONCEPTS:
                    out[i, CONCEPTS[w]] += 1.0
        return embeddings.normalize(out)


@pytest.fixture
def model(monkeypatch):
    monkeypatch.delenv("ATLAS_BRAIN_EMBEDDINGS")
    m = FakeModel()
    embeddings.set_embedder(m)
    yield m
    embeddings.set_embedder(None, "reset after test")
    embeddings._state["tried"] = False  # noqa: SLF001


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    memory.add_source(c, "sec", "SEC EDGAR", "filing", reliability=0.95)
    memory.add_source(c, "blog", "Some blog", "news", reliability=0.2)
    yield c
    c.close()


def add(conn, title, days_ago=0.0, body="", **kw):
    when = NOW - timedelta(days=days_ago)
    rec = memory.NewRecord(
        category=kw.pop("category", "news"),
        title=title,
        body=body,
        retrieved_at=when,
        published_at=when,
        evidence=kw.pop("evidence", "reported"),
        story_key=kw.pop("story_key", memory.story_key(title, kw.get("ticker"))),
        **kw,
    )
    return memory.add(conn, rec, now=when)[0]


def test_index_embeds_each_record_once(conn, model):
    add(conn, "Chip export ban widens", ticker="NVDA")
    add(conn, "Bakery sales rise")
    out = embeddings.index(conn, now=NOW)
    assert out == {"embedded": 2, "total": 2, "model": "fake-meaning-v1"}
    assert embeddings.index(conn, now=NOW)["embedded"] == 0
    assert embeddings.available() == {"available": True, "model": "fake-meaning-v1"}


def test_off_or_missing_model_is_reported_not_faked(conn):
    add(conn, "Chip export ban widens")
    assert embeddings.index(conn)["skipped"].startswith("turned off")
    assert retrieval.semantic(conn, "semiconductor restriction") == []
    hits = retrieval.search(conn, "semiconductor restriction", now=NOW)
    assert hits == []  # no shared words, and no pretend meaning match


def test_model_download_failure_reason(monkeypatch):
    monkeypatch.delenv("ATLAS_BRAIN_EMBEDDINGS")
    embeddings.set_embedder(None, "model not available: ValueError: no network")
    try:
        st = embeddings.available()
        assert st == {"available": False, "reason": "model not available: ValueError: no network"}
    finally:
        embeddings._state["tried"] = False  # noqa: SLF001


def test_meaning_finds_what_keywords_miss_and_says_why(conn, model):
    hit_id = add(conn, "Chip export ban widens to more Chinese buyers", ticker="NVDA")
    add(conn, "Bakery chain bread prices climb")
    embeddings.index(conn, now=NOW)
    assert retrieval.keyword(conn, "semiconductor restriction china") == []
    hits = retrieval.search(conn, "semiconductor restriction china", now=NOW)
    assert [h.record["id"] for h in hits] == [hit_id]  # the bakery is left out
    assert any(w.startswith("close in meaning") for w in hits[0].why)
    assert hits[0].parts["semantic"] > 0.5 and hits[0].period == "current"


def test_context_boost_and_reasons(conn, model):
    a = add(conn, "Chip export ban hits Nvidia", ticker="NVDA")
    b = add(conn, "Chip export ban hits a bank", ticker="JPM")
    embeddings.index(conn, now=NOW)
    ctx = Context(ticker="AMD", sector="Semiconductors")
    hits = retrieval.search(conn, "chip export ban", now=NOW, ctx=ctx)
    assert [h.record["id"] for h in hits] == [a, b]
    assert "same sector (Semiconductors)" in hits[0].why
    assert hits[0].parts["context"] > hits[1].parts["context"]


def test_one_story_counts_once_and_no_ticker_floods(conn, model):
    add(conn, "Chip export ban update", ticker="NVDA", story_key="s1")
    add(conn, "Chip export ban update (copy)", ticker="NVDA", story_key="s1", days_ago=0.1)
    for i in range(5):
        add(conn, f"Chip export ban note {i}", ticker="MU", story_key=f"mu{i}")
    embeddings.index(conn, now=NOW)
    hits = retrieval.search(conn, "chip export ban", now=NOW, limit=20)
    keys = [h.record["story_key"] for h in hits]
    assert keys.count("s1") == 1
    assert sum(1 for h in hits if h.record["ticker"] == "MU") == retrieval.MAX_PER_TICKER
    # with a ticker filter, the cap doesn't apply
    mu = retrieval.search(conn, "chip export ban", f=Filters(ticker="MU"), now=NOW, limit=20)
    assert len(mu) == 5


def add_forecast(conn, fid, ticker, sector, strategy, day, hit, trade, regime="up/calm"):
    with conn:
        conn.execute(
            "INSERT INTO forecasts (id, created_at, source, ticker, sector, strategy, regime,"
            " direction, horizon_days, due_at, reference_price, reference_day, actionable,"
            " model_version, data_timestamp) VALUES (?, ?, 'research', ?, ?, ?, ?, 'up', 20,"
            " ?, 100, ?, 0, 'rules-v1', ?)",
            (fid, f"{day}T22:00:00Z", ticker, sector, strategy, regime, day, day, day),
        )
        conn.execute(
            "INSERT INTO forecast_outcomes (forecast_id, scored_at, exit_day, actual_return_pct,"
            " direction_hit, trade_return_pct) VALUES (?, ?, ?, ?, ?, ?)",
            (fid, f"{day}T23:00:00Z", day, trade + 0.2, hit, trade),
        )


def test_context_for_sections_predictions_and_mistakes(conn, model):
    add(conn, "Nvidia research: watchlist", ticker="NVDA", category="research", days_ago=40)
    add(conn, "Nvidia chip export ban", ticker="NVDA")
    add(conn, "AMD chip earnings results beat", ticker="AMD", event_type="earnings", days_ago=10)
    add(conn, "Micron chip export ban too", ticker="MU", days_ago=2)
    add(conn, "Future record", ticker="NVDA", days_ago=-5)  # after `now`: never seen
    embeddings.index(conn, now=NOW + timedelta(days=6))
    add_forecast(conn, "f1", "NVDA", "Semiconductors", "pullback", "2026-10-01", 1, 3.0)
    add_forecast(conn, "f2", "NVDA", "Semiconductors", "pullback", "2026-10-15", 0, -4.0)
    add_forecast(conn, "f3", "MU", "Semiconductors", "breakout", "2026-09-01", 0, -9.0)
    add_forecast(conn, "f4", "JPM", "Financials", "momentum", "2026-09-01", 0, -12.0)
    ctx = retrieval.context_for(conn, ticker="NVDA", now=NOW, strategy="pullback")
    titles = {k: [h["title"] for h in v] for k, v in ctx["sections"].items()}
    assert "Future record" not in str(titles)
    assert set(titles["company"]) == {"Nvidia research: watchlist", "Nvidia chip export ban"}
    assert titles["earnings"] == ["AMD chip earnings results beat"]
    assert all("NVDA" not in t for t in titles["sector"])
    assert ctx["past_predictions"]["n"] == 2 and ctx["past_predictions"]["direction_right"] == 1
    worst = [(m["ticker"], m["trade_return_pct"]) for m in ctx["past_mistakes"]]
    assert worst == [("MU", -9.0), ("NVDA", -4.0)]  # JPM is another sector and strategy
    assert ctx["historical"] >= 1 and ctx["current"] >= 1
    assert any("historical" in w for w in ctx["warnings"])
    assert ctx["semantic"]["available"] is True
    hist = next(h for h in ctx["sections"]["company"] if h["title"].startswith("Nvidia research"))
    assert hist["period"] == "historical" and "same stock (NVDA)" in hist["why"]


def test_empty_memory_says_so(conn):
    ctx = retrieval.context_for(conn, ticker="NVDA", now=NOW)
    assert ctx["found"] == 0 and "Do not assume any" in ctx["note"]
    assert ctx["semantic"]["available"] is False
