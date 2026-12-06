"""Adversarial reviewer: independence, one-way effects, rebuttal, fallback, storage, notes."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from app.brain import adversary, db, journal, llm, notes
from tests.test_brain_journal import fake_result
from tests.test_brain_llm import FakeClient, resp

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    for k in ("ATLAS_BRAIN_CLAUDE", "ATLAS_BRAIN_ADVERSARY_MAX", "ATLAS_BRAIN_CLAUDE_DAILY_USD"):
        monkeypatch.delenv(k, raising=False)
    c = db.connect(":memory:")
    yield c
    c.close()


def result(conclusion="strong_candidate"):
    r = fake_result(conclusion=conclusion, hist={"worst_similar": []})
    r["reports"].append(
        {
            "agent": "technical",
            "stance": "supportive",
            "findings": ["Close 100.0 above the 50-day (92.1); RSI 58"],
            "interpretation": ["Uptrend intact, pullback to support"],
            "metrics": {},
            "data_used": ["prices:AAPL"],
            "warnings": ["Earnings in 6 trading days"],
        }
    )
    r["review"] = {"reasons": ["2 independent kinds of evidence agree"], "disagreements": []}
    return r


def review_json(rec="reject", severity="substantial"):
    checks = {k: {"answer": "no", "evidence": "nothing found"} for k in adversary.CHECKS}
    checks["hidden_risks"] = {"answer": "yes", "evidence": "Earnings in 6 trading days"}
    return json.dumps(
        {
            "checks": checks,
            "strongest_argument": "Earnings in 6 trading days can gap through the 95 stop",
            "overlooked_risk": "Earnings gap",
            "invalidation_evidence": "Close below 95",
            "alternative_interpretation": "The pullback may be the start of a reversal",
            "similar_failures": [],
            "severity": severity,
            "recommendation": rec,
            "reasoning": "The stop can't protect against an earnings gap",
        }
    )


def rebuttal_json(view="unchanged"):
    return json.dumps(
        {
            "responses": [
                {
                    "objection": "earnings gap",
                    "response": "partly",
                    "evidence": "Earnings in 6 trading days",
                }
            ],
            "revised_view": view,
            "summary": "The gap risk is real but sized for",
        }
    )


def run(c, res, answers):
    client = FakeClient(answers)
    adv = adversary.review(c, res, llm.Claude(c, client, now=NOW), NOW)
    return adversary.apply(res, adv), client


def test_reviewer_never_sees_the_verdict_or_confidence():
    pkg = json.dumps(adversary.evidence_package(result()))
    for word in ("strong_candidate", "stance", "conclusion", "confidence", "independent kinds"):
        assert word not in pkg
    assert "Earnings in 6 trading days" in pkg and "Uptrend intact" in pkg


def test_reject_downgrades_strong_and_keeps_the_disagreement(conn):
    out, client = run(conn, result(), [resp(review_json()), resp(rebuttal_json())])
    assert out["conclusion"] == "watchlist"
    assert "stays open" in out["review"]["reasons"][-1]
    adv = out["adversary"]
    assert adv["source"] == "claude" and adv["conclusion_before"] == "strong_candidate"
    assert adv["rebuttal"]["revised_view"] == "unchanged"
    assert len(client.calls) == 2
    # the rebuttal does see the verdict and the objections
    assert "strong_candidate" in client.calls[1]["messages"][0]["content"]
    assert "Earnings in 6 trading days can gap" in client.calls[1]["messages"][0]["content"]


def test_rebuttal_that_abandons_rejects(conn):
    out, _ = run(conn, result("watchlist"), [resp(review_json()), resp(rebuttal_json("abandon"))])
    assert out["conclusion"] == "rejected"
    assert "abandoned" in out["review"]["reasons"][-1]


def test_minor_objections_change_nothing_and_skip_the_rebuttal(conn):
    out, client = run(conn, result(), [resp(review_json("monitor", "minor"))])
    assert out["conclusion"] == "strong_candidate" and out["adversary"]["rebuttal"] is None
    assert len(client.calls) == 1


def test_watchlist_stays_watchlist_on_reject_without_abandon(conn):
    out, _ = run(conn, result("watchlist"), [resp(review_json()), resp(rebuttal_json("weaker"))])
    assert out["conclusion"] == "watchlist" and out["adversary"]["conclusion_after"] == "watchlist"


def test_rejected_or_thin_ideas_are_not_reviewed(conn):
    for c in ("rejected", "insufficient_evidence"):
        assert adversary.review(conn, result(c), llm.Claude(conn, FakeClient([])), NOW) is None
    r = result()
    r["proposal"] = None
    assert adversary.review(conn, r, llm.Claude(conn, FakeClient([])), NOW) is None


def test_no_claude_falls_back_to_rules_without_changing_the_verdict(conn, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    res = result()
    out = adversary.apply(res, adversary.review(conn, res, None, NOW))
    adv = out["adversary"]
    assert adv["source"] == "rules" and adv["status"] == "no_key"
    assert out["conclusion"] == "strong_candidate"
    assert adv["review"]["strongest_argument"] == "Earnings in 6 trading days"
    assert adv["review"]["invalidation_evidence"] == "close below 95.0"
    assert "not an independent review" in adv["review"]["reasoning"]


def test_api_failure_falls_back(conn):
    out, _ = run(conn, result(), [RuntimeError("boom")])
    assert out["adversary"]["source"] == "rules" and out["adversary"]["status"] == "error"
    assert out["conclusion"] == "strong_candidate"


def test_failed_rebuttal_is_marked_unavailable(conn):
    out, _ = run(conn, result(), [resp(review_json()), RuntimeError("boom")])
    assert out["adversary"]["rebuttal"] == {"unavailable": "error"}
    assert out["conclusion"] == "watchlist"


def test_daily_review_limit(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_ADVERSARY_MAX", "1")
    out, _ = run(conn, result(), [resp(review_json("monitor", "minor"))])
    adversary.record(conn, out, None, NOW)
    out2, client = run(conn, result(), [])
    assert out2["adversary"]["source"] == "rules"
    assert out2["adversary"]["status"] == "review_limit" and client.calls == []


def test_record_is_append_only_and_linked_to_the_journal(conn):
    out, _ = run(conn, result(), [resp(review_json()), resp(rebuttal_json())])
    jid = journal.record(conn, out, NOW)
    rid = adversary.record(conn, out, jid, NOW)
    row = conn.execute("SELECT * FROM adversarial_reviews WHERE id = ?", (rid,)).fetchone()
    assert row["journal_id"] == jid and row["source"] == "claude"
    assert row["conclusion_before"] == "strong_candidate" and row["conclusion_after"] == "watchlist"
    assert json.loads(row["rebuttal"])["revised_view"] == "unchanged" and row["cost_usd"] > 0
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE adversarial_reviews SET recommendation = 'monitor'")
    # the journal got the verdict after the review
    jrow = conn.execute("SELECT * FROM proposals WHERE id = ?", (jid,)).fetchone()
    assert "watchlist" in json.dumps(dict(jrow))
    assert adversary.record(conn, result(), None, NOW) is None  # nothing to record


def test_notes_show_both_sides(conn, tmp_path):
    out, _ = run(conn, result(), [resp(review_json()), resp(rebuttal_json())])
    adversary.record(conn, out, None, NOW)
    body = "\n".join(adversary.note_lines(out["adversary"]))
    assert "## Adversarial review" in body and "## Research side's rebuttal" in body
    assert "Strongest argument against:" in body and "Revised view: unchanged" in body
    assert "| hidden risks | yes |" in body and "disagreement is kept" in body
    root = tmp_path / "Trading-Brain"
    rel = adversary.write_index(root, conn, NOW)
    _, idx = notes.read(root, rel)
    assert "| AAPL | claude | reject | substantial | strong_candidate → watchlist |" in idx
    assert "1 changed the verdict" in idx


def test_empty_index_note(conn):
    _, body = adversary.index_note(conn, NOW)
    assert "No reviews yet." in body


def test_model_text_is_kept_harmless_in_notes(conn):
    bad = json.loads(review_json())
    bad["strongest_argument"] = "line one\n```dataviewjs\n[[link]] <script>"
    client = FakeClient([resp(json.dumps(bad)), resp(rebuttal_json())])
    adv = adversary.review(conn, result(), llm.Claude(conn, client, now=NOW), NOW)
    body = "\n".join(adversary.note_lines(adv))
    assert "```" not in body and "<script>" not in body and "[[link]]" not in body
