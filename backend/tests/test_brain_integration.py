"""Phase 2-J: the whole daily cycle end to end, when things work and when they go wrong.

No network: no Alpaca keys, and Claude is a local fake that answers by the requested schema
(or fails, or is capped). Each test checks the run finishes, the right thing was skipped or
limited, and nothing stored was changed or deleted.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.brain import automation, dashboards, db, llm, memory
from tests.test_brain_llm import resp
from tests.test_brain_reports import NOW, seeded

CLAUDE_ENV = (
    "ATLAS_BRAIN_CLAUDE",
    "ATLAS_BRAIN_CLAUDE_DAILY_USD",
    "ATLAS_BRAIN_CLAUDE_MONTHLY_USD",
    "ATLAS_BRAIN_CLAUDE_MAX_CALLS",
    "ATLAS_BRAIN_ADVERSARY_MAX",
    "ATLAS_BRAIN_QUALITY_MAX",
)


class APIConnectionError(Exception):  # same class name as the SDK's: classified as an outage
    pass


class SchemaClient:
    """Answers each request with valid JSON for the schema it asked for."""

    def __init__(self, recommendation="reject", revised="abandon", fail=False):
        self.recommendation, self.revised, self.fail = recommendation, revised, fail
        self.calls: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._beta))

    def _beta(self, **kw):
        kw.pop("fallbacks"), kw.pop("betas")
        return self._create(**kw)

    def _create(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise APIConnectionError("network down")
        props = kw["output_config"]["format"]["schema"]["properties"]
        data = json.loads(re.search(r"<data>(.*)</data>", kw["messages"][0]["content"], re.S)[1])
        if "items" in props:  # news quality labels
            ans = {
                "items": [
                    {
                        "id": s["id"],
                        "claim_type": "rumor" if "reportedly" in s["title"] else "fact",
                        "key_claim": s["title"][:60],
                        "event_date": "",
                        "verifiable": "reportedly" not in s["title"],
                        "why": "test",
                    }
                    for s in data["stories"]
                ],
                "conflicts": [],
            }
        elif "checks" in props:  # adversarial review
            ans = {
                "checks": {
                    k: {"answer": "yes", "evidence": "test"} for k in props["checks"]["properties"]
                },
                "strongest_argument": "the move is already priced in",
                "overlooked_risk": "earnings gap",
                "invalidation_evidence": "close below the 50-day average",
                "alternative_interpretation": "late-stage rally",
                "similar_failures": [],
                "severity": "substantial",
                "recommendation": self.recommendation,
                "reasoning": "test",
            }
        else:  # rebuttal
            ans = {"responses": [], "revised_view": self.revised, "summary": "test"}
        return resp(json.dumps(ans))


@pytest.fixture
def env(monkeypatch):
    for k in CLAUDE_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ATLAS_BRAIN_UNIVERSE", "core")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return monkeypatch


def use_client(monkeypatch, client):
    real = llm.Claude
    monkeypatch.setattr(llm, "Claude", lambda conn, c=None, now=None: real(conn, client, now))


def add_news(conn, ticker, title, hours_ago=6):
    when = NOW - timedelta(hours=hours_ago)
    rec = memory.NewRecord(
        category="news",
        title=title,
        ticker=ticker,
        retrieved_at=when,
        published_at=when,
        evidence="reported",
        story_key=memory.story_key(title, ticker),
    )
    memory.add(conn, rec, now=NOW)


def run(conn, tmp_path, now=NOW):
    return automation.run_daily(
        conn, None, tmp_path / "vault", tmp_path / "brain.db", now=now, steps=()
    )


def snapshot(conn):
    """Every append-only row as it is now, to prove later runs only add."""
    return {
        t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]  # noqa: S608
        for t in db.APPEND_ONLY
    }


def assert_only_added(before, after):
    for t, rows in before.items():
        assert after[t][: len(rows)] == rows, f"{t} rows were changed or removed"


def test_full_day_with_claude_working_and_disagreeing(env, tmp_path):
    conn = seeded(tmp_path)
    add_news(conn, "NVDA", "Nvidia reports record data center revenue")
    add_news(conn, "NVDA", "Nvidia reportedly in talks to buy a chip startup")
    client = SchemaClient(recommendation="reject", revised="abandon")
    use_client(env, client)
    out = run(conn, tmp_path)
    assert set(out["steps"].values()) == {"ok"}
    assert out["researched"] and all(r["adversary_source"] == "claude" for r in out["researched"])
    # the research side abandoned the thesis after the review: the verdict became rejected
    assert all(r["conclusion"] == "rejected" for r in out["researched"])
    rows = conn.execute(
        "SELECT conclusion_before, conclusion_after, recommendation FROM adversarial_reviews"
    ).fetchall()
    assert rows and all(r[0] != r[1] == "rejected" and r[2] == "reject" for r in rows)
    verdicts = {r[0] for r in conn.execute("SELECT verdict FROM proposals")}
    assert verdicts == {"rejected"}
    labels = conn.execute("SELECT claim_type, source FROM record_quality").fetchall()
    assert {tuple(r) for r in labels} == {("fact", "claude"), ("rumor", "claude")}
    spent = llm.status(conn, NOW)
    assert 0 < spent["today"]["usd"] <= llm.caps()["daily_usd"]
    assert db.check(conn) == []


def test_claude_outage_pauses_after_three_errors_and_rules_take_over(env, tmp_path):
    conn = seeded(tmp_path)
    for t in ("AAPL", "MSFT", "NVDA"):
        add_news(conn, t, f"{t} reports quarterly results")
    client = SchemaClient(fail=True)
    use_client(env, client)
    out = run(conn, tmp_path)
    assert set(out["steps"].values()) == {"ok"}
    assert len(client.calls) == 3  # then paused for the rest of the run
    assert all(r["adversary_source"] == "rules" for r in out["researched"])
    # rule fallback never changes a verdict
    for r in conn.execute("SELECT conclusion_before, conclusion_after FROM adversarial_reviews"):
        assert r[0] == r[1]
    statuses = [r[0] for r in conn.execute("SELECT status FROM llm_calls ORDER BY id")]
    assert statuses[:3] == ["error"] * 3 and set(statuses[3:]) == {"paused"}
    assert {r[0] for r in conn.execute("SELECT source FROM record_quality")} == {"rules"}


def test_spending_cap_blocks_every_call_but_the_run_finishes(env, tmp_path):
    env.setenv("ATLAS_BRAIN_CLAUDE_DAILY_USD", "0.0001")
    conn = seeded(tmp_path)
    client = SchemaClient()
    use_client(env, client)
    out = run(conn, tmp_path)
    assert set(out["steps"].values()) == {"ok"} and out["researched"]
    assert client.calls == []
    assert conn.execute("SELECT SUM(reached_api) FROM llm_calls").fetchone()[0] == 0
    assert conn.execute("SELECT SUM(cost_usd) FROM llm_calls").fetchone()[0] == 0


def test_stale_prices_skip_research_and_are_flagged(env, tmp_path):
    conn = seeded(tmp_path)  # prices end 2026-05-29
    use_client(env, SchemaClient())
    later = datetime(2026, 6, 10, 22, 30, tzinfo=UTC)
    out = run(conn, tmp_path, later)
    assert out["stale_prices"] == "last stored day 2026-05-29, expected 2026-06-10"
    assert out["researched"] == [] and set(out["steps"].values()) == {"ok"}
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0
    master = (tmp_path / "vault" / dashboards.MASTER).read_text()
    assert "Prices are stale: last SPY bar 2026-05-29" in master


def test_ingest_failure_is_isolated_and_reported(env, tmp_path):
    conn = seeded(tmp_path)
    use_client(env, SchemaClient(recommendation="monitor", revised="unchanged"))
    out = automation.run_daily(
        conn, None, tmp_path / "vault", tmp_path / "brain.db", now=NOW, steps=("prices", "rss")
    )
    assert out["steps"]["ingest"] == "ok" and out["steps"]["reports"] == "ok"
    system = (tmp_path / "vault" / dashboards.SYSTEM).read_text()
    assert "## Last daily run" in system


def test_reruns_only_add_and_never_duplicate_the_day(env, tmp_path):
    conn = seeded(tmp_path)
    use_client(env, SchemaClient(recommendation="further_review", revised="weaker"))
    run(conn, tmp_path)
    before = snapshot(conn)
    counts = {t: len(v) for t, v in before.items()}
    run(conn, tmp_path)
    after = snapshot(conn)
    assert_only_added(before, after)
    for t in ("forecasts", "proposals", "predictions"):
        assert len(after[t]) == counts[t], f"{t} duplicated by a second run the same day"
    # a later day: scoring adds outcomes, history stays as it was
    run(conn, tmp_path, NOW + timedelta(days=3))
    assert_only_added(after, snapshot(conn))
    assert db.check(conn) == []


def test_no_key_runs_on_rules_everywhere(env, tmp_path):
    env.delenv("ANTHROPIC_API_KEY")
    conn = seeded(tmp_path)
    add_news(conn, "AAPL", "Apple reportedly plans a new device")
    out = run(conn, tmp_path)
    assert set(out["steps"].values()) == {"ok"}
    assert {r[0] for r in conn.execute("SELECT source FROM record_quality")} <= {"rules"}
    assert conn.execute("SELECT COALESCE(SUM(reached_api), 0) FROM llm_calls").fetchone()[0] == 0
    master = (tmp_path / "vault" / dashboards.MASTER).read_text()
    assert "Claude research layer off" in master
