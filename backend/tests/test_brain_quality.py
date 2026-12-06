"""Research quality: claim labels, primary confirmation, conflicts, freshness, agent use."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.brain import agents, db, llm, memory, notes, quality
from tests.test_brain_llm import FakeClient, resp

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)
DAY = "2026-06-01"


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ATLAS_BRAIN_QUALITY_MAX", raising=False)
    c = db.connect(":memory:")
    yield c
    c.close()


def add(conn, title, days_ago=0.5, category="news", ticker="ACME", body="", **kw):
    when = NOW - timedelta(days=days_ago)
    rec = memory.NewRecord(
        category=category,
        title=title,
        body=body,
        ticker=ticker,
        retrieved_at=kw.pop("retrieved_at", when),
        published_at=when,
        evidence="verified" if category == "filing" else "reported",
        story_key=memory.story_key(title, ticker),
        **kw,
    )
    return memory.add(conn, rec, now=NOW)[0]


@pytest.mark.parametrize(
    ("title", "kind", "verifiable"),
    [
        ("Acme reportedly in talks to buy Widgetco, people familiar say", "rumor", False),
        ("Why Acme could double next year", "opinion", False),
        ("Analyst raises Acme price target to $90", "opinion", False),
        ("Acme reports record quarterly revenue", "fact", True),
        ("Acme margin breakdown explained", "analysis", True),
        ("Acme in focus", "unclear", False),
    ],
)
def test_rule_labels(title, kind, verifiable):
    lab = quality.rule_label(title)
    assert lab["claim_type"] == kind and lab["verifiable"] is verifiable
    assert lab["why"].startswith("keyword rules")


def test_event_dates_from_text():
    pub = datetime(2026, 1, 5, tzinfo=UTC)
    assert quality.event_date("Results for 2025-12-30 out", pub) == "2025-12-30"
    assert quality.event_date("On Dec. 20 the company said", pub) == "2025-12-20"
    assert quality.event_date("On Jan 3 the company said", pub) == "2026-01-03"
    assert quality.event_date("No date here", pub) is None


def answer(ids, conflict=True):
    items = [
        {
            "id": ids[0],
            "claim_type": "fact",
            "key_claim": "Acme beat earnings",
            "event_date": "2026-05-31",
            "verifiable": True,
            "why": "reported results",
        },
        {
            "id": ids[1],
            "claim_type": "fact",
            "key_claim": "Acme missed earnings",
            "event_date": "2026-05-31",
            "verifiable": True,
            "why": "reported results",
        },
        {
            "id": ids[2],
            "claim_type": "rumor",
            "key_claim": "Acme takeover talk",
            "event_date": "",
            "verifiable": False,
            "why": "unnamed sources",
        },
        {
            "id": "not-a-story",
            "claim_type": "fact",
            "key_claim": "x",
            "event_date": "",
            "verifiable": True,
            "why": "",
        },
    ]
    conflicts = [{"a": ids[0], "b": ids[1], "what": "beat vs miss"}] if conflict else []
    return json.dumps(
        {"items": items, "conflicts": conflicts + [{"a": ids[0], "b": "zz", "what": "x"}]}
    )


def test_claude_labels_conflicts_and_primary_confirmation(conn):
    a = add(conn, "Acme beats estimates", days_ago=0.5)
    b = add(conn, "Acme misses estimates", days_ago=0.4)
    c = add(conn, "Acme takeover chatter", days_ago=0.3)
    add(conn, "8-K: Acme results of operations", category="filing", days_ago=1.0)
    client = FakeClient([resp(answer([a, b, c]))])
    out = quality.assess_ticker(conn, "ACME", DAY, llm.Claude(conn, client, now=NOW), NOW)
    assert out == {"labelled": 3, "source": "claude", "status": "ok", "conflicts": 1}
    labels = quality.latest(conn, [a, b, c])
    assert labels[a]["claim_type"] == "fact" and labels[a]["confirmed_by"]  # filing within 3 days
    assert labels[c]["claim_type"] == "rumor" and not labels[c]["verifiable"]
    assert labels[a]["event_date"] == "2026-05-31" and labels[a]["freshness"] == "fresh"
    assert quality.conflicts_among(conn, [a, b, c]) == [(a, b)]
    # the filing itself is not labelled (it is the primary source), and nothing twice
    assert quality.assess_ticker(conn, "ACME", DAY, llm.Claude(conn, client, now=NOW), NOW) == {
        "labelled": 0,
        "source": None,
    }
    sent = client.calls[0]["messages"][0]["content"]
    assert "Acme beats estimates" in sent and "8-K" not in sent


def test_without_claude_rules_label_everything(conn, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    a = add(conn, "Acme reportedly exploring a sale")
    out = quality.assess_ticker(conn, "ACME", DAY, None, NOW)
    assert out["source"] == "rules" and out["status"] == "no_key"
    lab = quality.latest(conn, [a])[a]
    assert lab["source"] == "rules" and lab["claim_type"] == "rumor"


def test_daily_limit_falls_back_to_rules(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_QUALITY_MAX", "1")
    a = add(conn, "Acme beats estimates", ticker="ACME")
    client = FakeClient([resp(json.dumps({"items": [], "conflicts": []}))])
    quality.assess_ticker(conn, "ACME", DAY, llm.Claude(conn, client, now=NOW), NOW)
    # Claude answered without labels, so the rules filled in; it still counts as a Claude stock
    assert quality.latest(conn, [a])[a]["source"] == "rules"
    add(conn, "Beta announces buyback", ticker="BETA")
    conn.execute(
        "INSERT INTO record_quality (at, record_id, ticker, source, model, prompt_version,"
        " claim_type, verifiable, freshness) VALUES (?, ?, 'ZZZ', 'claude', 'm', 'v', 'fact',"
        " 1, 'fresh')",
        (quality.iso(NOW), a),
    )
    out = quality.assess_ticker(conn, "BETA", DAY, llm.Claude(conn, FakeClient([]), now=NOW), NOW)
    assert out["status"] == "quality_limit" and out["source"] == "rules"


def test_freshness_stale_and_old_events(conn):
    old_pub = add(conn, "Acme announces new plant", days_ago=6)
    reheated = add(conn, "Acme announced on 2026-05-01 a recall", days_ago=0.5)
    late = add(conn, "Acme posts update", days_ago=0.5, retrieved_at=NOW)
    quality.assess_ticker(conn, "ACME", DAY, llm.Claude(conn, FakeClient([RuntimeError()])), NOW)
    labels = quality.latest(conn, [old_pub, reheated, late])
    assert labels[old_pub]["freshness"] == "stale"
    assert labels[reheated]["freshness"] == "old event"
    assert labels[reheated]["detail"]["event_to_publish_days"] == 31
    assert labels[late]["detail"]["retrieve_lag_hours"] == 12.0


def test_labels_are_append_only(conn, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    add(conn, "Acme beats estimates")
    quality.assess_ticker(conn, "ACME", DAY, None, NOW)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE record_quality SET claim_type = 'opinion'")


def test_catalyst_agent_discounts_opinions_and_flags_conflicts(conn):
    a = add(conn, "Acme beats estimates and raises outlook", days_ago=0.5)
    b = add(conn, "Acme misses estimates", days_ago=0.4)
    c = add(conn, "Why Acme stock could soar, strong buy", days_ago=0.3)
    client = FakeClient([resp(answer([a, b, c], conflict=True))])
    quality.assess_ticker(conn, "ACME", DAY, llm.Claude(conn, client, now=NOW), NOW)
    rep = agents.catalyst_analyst(conn, "ACME", DAY, until=NOW)
    text = "\n".join(rep.findings)
    assert "News quality (claude labels)" in text and "1 rumor" in text
    assert any("Conflicting reports" in w for w in rep.warnings)
    assert rep.metrics["quality"]["labelled"] == 3
    assert any("[reported, fact" in f for f in rep.findings)


def test_dashboard(conn, tmp_path, monkeypatch):
    root = tmp_path / "Trading-Brain"
    rel = quality.write_dashboard(root, conn, NOW)
    assert "No news labelled yet" in notes.read(root, rel)[1]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    add(conn, "Acme reportedly in talks", source_id=None)
    add(conn, "Acme reports results")
    quality.assess_ticker(conn, "ACME", DAY, None, NOW)
    body = notes.read(root, quality.write_dashboard(root, conn, NOW))[1]
    assert "Stories labelled: 2 (0 by Claude, 2 by rules)" in body
    assert "fact 1 (50%)" in body and "rumor 1 (50%)" in body
