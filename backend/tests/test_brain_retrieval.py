"""Trading Brain search: keyword, filters, similar setups, combined ranking, honest empties."""

from datetime import UTC, datetime, timedelta

import pytest

from app.brain import db, memory, retrieval
from app.brain.retrieval import Filters

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)


def add(conn, title, days_ago=0.0, body="", source=None, **kw):
    when = NOW - timedelta(days=days_ago)
    rec = memory.NewRecord(
        category=kw.pop("category", "news"),
        title=title,
        body=body,
        retrieved_at=when,
        published_at=when,
        evidence=kw.pop("evidence", "reported"),
        source_id=source,
        story_key=kw.pop("story_key", memory.story_key(title, kw.get("ticker"))),
        **kw,
    )
    rid, _ = memory.add(conn, rec, now=when)
    return rid


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    memory.add_source(c, "sec", "SEC EDGAR", "filing", reliability=0.95)
    memory.add_source(c, "blog", "Some blog", "news", reliability=0.2)
    yield c
    c.close()


def test_keyword_search_ranks_and_filters(conn):
    a = add(
        conn,
        "Nvidia raises data center guidance",
        ticker="NVDA",
        event_type="guidance",
        body="Data center revenue guidance raised for the quarter",
    )
    add(conn, "Nvidia launches new gaming card", ticker="NVDA")
    add(conn, "AMD raises guidance", ticker="AMD", event_type="guidance")
    hits = retrieval.keyword(conn, "data center guidance")
    assert hits[0][0]["id"] == a and hits[0][1] == 1.0
    assert all(0 < s <= 1 for _, s in hits)
    only_amd = retrieval.keyword(conn, "guidance", Filters(ticker="amd"))
    assert [r["ticker"] for r, _ in only_amd] == ["AMD"]


@pytest.mark.parametrize("text", ['" OR 1=1 --', "NEAR(a b)", "title:x*", "", "  ", "a"])
def test_query_syntax_cannot_break_or_inject(conn, text):
    add(conn, "Plain record")
    retrieval.keyword(conn, text)  # must not raise
    q = retrieval.fts_query(text)
    assert q is None or all(part.startswith('"') for part in q.split(" OR "))


def test_date_ticker_and_category_filters(conn):
    old = add(conn, "Old ACME note", days_ago=100, ticker="ACME", category="lesson")
    new = add(conn, "New ACME note", days_ago=1, ticker="ACME")
    add(conn, "Other ticker", days_ago=1, ticker="ZZZ")
    got = retrieval.recent(conn, Filters(ticker="ACME"))
    assert [r["id"] for r in got] == [new, old]  # newest first
    got = retrieval.recent(conn, Filters(ticker="ACME", since=NOW - timedelta(days=30)))
    assert [r["id"] for r in got] == [new]
    got = retrieval.recent(conn, Filters(until=NOW - timedelta(days=30)))
    assert [r["id"] for r in got] == [old]
    assert [r["id"] for r in retrieval.recent(conn, Filters(category="lesson"))] == [old]


def test_only_latest_version_unless_asked(conn):
    rid = add(conn, "Acme guidance raised", ticker="ACME")
    v2 = memory.correct(
        conn,
        rid,
        memory.NewRecord(
            category="news",
            title="Acme guidance kept",
            retrieved_at=NOW,
            evidence="verified",
            ticker="ACME",
        ),
        reason="misread",
        now=NOW,
    )
    assert [r["id"] for r, _ in retrieval.keyword(conn, "Acme guidance")] == [v2]
    both = retrieval.keyword(conn, "Acme guidance", Filters(all_versions=True))
    assert {r["id"] for r, _ in both} == {rid, v2}


def test_similar_setups_by_numeric_features(conn):
    near = add(conn, "Breakout A", meta={"features": {"rsi": 62, "atr_pct": 2.1, "gap": 3.0}})
    far = add(conn, "Breakout B", meta={"features": {"rsi": 30, "atr_pct": 6.0, "gap": -4.0}})
    add(conn, "No features at all")
    add(conn, "One shared feature", meta={"features": {"rsi": 61}})  # too little to compare
    add(conn, "Bad values", meta={"features": {"rsi": "x", "gap": float("nan")}})
    got = retrieval.similar(conn, {"rsi": 60, "atr_pct": 2.0, "gap": 2.5})
    assert [r["id"] for r, _ in got] == [near, far]
    assert got[0][1] > got[1][1]
    assert retrieval.similar(conn, {}) == []


def test_relevant_old_note_beats_irrelevant_recent_note(conn):
    old = add(
        conn,
        "Semiconductor export ban hits chip stocks",
        days_ago=200,
        body="export restrictions on semiconductor sales to China",
    )
    add(conn, "Coffee prices rise", days_ago=0, body="semiconductor mention once")
    hits = retrieval.search(conn, "semiconductor export ban", now=NOW)
    assert hits[0].record["id"] == old
    assert hits[0].age == "historical (200 days old)"


def test_reliable_source_ranks_above_unreliable_one_when_equally_relevant(conn):
    sec = add(conn, "Acme 8-K: CEO resigns", source="sec", story_key="k1")
    blog = add(conn, "Acme 8-K: CEO resigns", source="blog", story_key="k2")
    hits = retrieval.search(conn, "Acme CEO resigns", now=NOW)
    assert [h.record["id"] for h in hits] == [sec, blog]


def test_flagged_records_rank_lower_or_can_be_excluded(conn):
    a = add(conn, "Acme guidance raised", story_key="a")
    b = add(conn, "Acme guidance raised", story_key="b")
    memory.flag(conn, a, "outdated", "superseded by new guidance")
    hits = retrieval.search(conn, "Acme guidance", now=NOW)
    assert [h.record["id"] for h in hits] == [b, a] and hits[1].flags == ["outdated"]
    hits = retrieval.search(conn, "Acme guidance", f=Filters(include_flagged=False), now=NOW)
    assert [h.record["id"] for h in hits] == [b]


def test_hybrid_needs_both_parts_to_score_fully(conn):
    both = add(conn, "Earnings gap up breakout", meta={"features": {"gap": 8, "rvol": 3}})
    text_only = add(conn, "Earnings gap up commentary")
    hits = retrieval.search(conn, "earnings gap", {"gap": 8, "rvol": 3}, now=NOW)
    assert hits[0].record["id"] == both
    assert "similarity" in hits[0].parts and "keyword" in hits[0].parts
    assert next(h for h in hits if h.record["id"] == text_only).parts["relevance"] <= 0.5


def test_empty_memory_never_invents_history(conn):
    assert retrieval.search(conn, "anything", now=NOW) == []
    ctx = retrieval.context_for(conn, ticker="ACME", text="earnings", now=NOW)
    assert ctx["found"] == 0 and ctx["hits"] == [] and "Do not assume" in ctx["note"]
    assert ctx["semantic"]["available"] is False


def test_context_warns_about_small_samples_duplicates_and_old_data(conn):
    title = "Acme beats estimates"
    a = add(conn, title + " - Reuters", ticker="ACME", days_ago=60)
    add(conn, title + " - Yahoo", ticker="ACME", days_ago=60)  # same story
    add(conn, "Acme raises guidance", ticker="ACME", days_ago=1)
    ctx = retrieval.context_for(conn, ticker="ACME", text="Acme estimates guidance", now=NOW)
    assert ctx["found"] == 2 and ctx["observations"] == 2
    assert any("not a statistical pattern" in w for w in ctx["warnings"])
    assert any("historical" in w for w in ctx["warnings"])
    assert memory.coverage(conn, a) == 2


def test_cli_search(monkeypatch, tmp_path, capsys):
    from app.brain.__main__ import main as cli

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    assert cli(["search", "anything"]) == 0
    assert "Nothing found in memory." in capsys.readouterr().out
    c = db.connect(tmp_path / "b.db")
    add(c, "Acme raises guidance", ticker="ACME", days_ago=0)
    c.close()
    assert cli(["search", "guidance", "--ticker", "ACME", "--days", "30"]) == 0
    out = capsys.readouterr().out
    assert "ACME Acme raises guidance" in out and "semantic search: unavailable" in out
