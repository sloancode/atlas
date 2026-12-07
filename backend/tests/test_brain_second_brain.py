"""Obsidian as a second brain: the owner's notes into memory, lessons from scored results, and
the live analyst recalling both its own memory and the owner's notes before deciding."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.brain import db, lessons, llm, retrieval, vault_index
from app.services.trading import analyst, recall
from tests.test_trading_analyst import FakeClient, entry, state

NOW = datetime(2026, 12, 7, 22, 0, tzinfo=UTC)


@pytest.fixture
def conn():
    return db.connect(":memory:")


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    old = (NOW - timedelta(days=1)).timestamp()
    os.utime(p, (old, old))
    return p


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    write(root, "My notes/NVDA.md", "Earnings Feb 25 are a risk. Don't hold big into them.")
    write(root, "Ideas.md", "I like $AAPL and $msft long term.\nThe AI trade is crowded.")
    write(root, "Biotech.md", "Be careful with tiny biotech gap-ups, they fade.")
    write(root, "Status.md", "# Bot status $TSLA")  # the bot's own note
    write(root, "Journal/2026-12-06.md", "- 10:00 bought $TSLA")  # the bot's trade log
    write(root, "Trading-Brain/x.md", "---\ngenerated: true\n---\n$AMD research")
    write(root, "Empty.md", "")
    return root


# ---------- owner notes ----------


def test_owner_notes_skip_bot_notes_and_find_tickers(vault):
    found = {n.path: n for n in vault_index.owner_notes(vault)}
    assert set(found) == {"My notes/NVDA.md", "Ideas.md", "Biotech.md"}
    assert found["My notes/NVDA.md"].tickers == ["NVDA"]
    assert found["Ideas.md"].tickers == ["AAPL", "MSFT"]  # cashtags; "AI" is never a ticker
    assert found["Biotech.md"].tickers == []


def test_tickers_from_properties_and_known_capitals():
    assert vault_index.tickers_in("x", {"tickers": ["amd", "$INTC"]}, "", set()) == ["AMD", "INTC"]
    assert vault_index.tickers_in("Watch", {}, "AMZN and IT and A", {"AMZN", "IT", "A"}) == ["AMZN"]


def test_index_adds_versions_and_retires_notes(conn, vault):
    out = vault_index.index(conn, vault, NOW)
    assert out["added"] == 4  # NVDA, AAPL, MSFT and one general note
    assert (vault / vault_index.GUIDE).exists()  # the guide is written once, then skipped
    assert vault_index.index(conn, vault, NOW)["unchanged"] == 4
    write(vault, "My notes/NVDA.md", "Changed my mind: NVDA is fine into earnings.")
    assert vault_index.index(conn, vault, NOW)["updated"] == 1
    cur = conn.execute(
        "SELECT body, version FROM current_records WHERE category = 'owner_note'"
        " AND ticker = 'NVDA'"
    ).fetchone()
    assert cur["version"] == 2 and "Changed my mind" in cur["body"]
    (vault / "Biotech.md").unlink()
    assert vault_index.index(conn, vault, NOW)["removed"] == 1


def test_no_vault_is_harmless(conn):
    assert vault_index.index(conn, None, NOW)["added"] == 0
    assert vault_index.owner_notes(None) == []


def test_research_context_includes_owner_notes_and_lessons(conn, vault):
    vault_index.index(conn, vault, NOW)
    lessons._store(conn, "t", "pullback longs keep failing", "x", NOW, strategy="pullback")
    lessons._store(conn, "u", "momentum works", "x", NOW, strategy="momentum")
    ctx = retrieval.context_for(conn, ticker="NVDA", strategy="pullback", now=NOW)
    assert [h["title"] for h in ctx["sections"]["owner_notes"]] == ["Owner note: NVDA (NVDA)"]
    assert [h["title"] for h in ctx["sections"]["lessons"]] == ["pullback longs keep failing"]


# ---------- lessons ----------


def forecast(conn, fid, source, strategy, hit, trade, ticker="AAA", h=5, day="2026-11-20"):
    with conn:
        conn.execute(
            "INSERT INTO forecasts (id, created_at, source, ticker, strategy, direction,"
            " horizon_days, due_at, reference_price, reference_day, actionable, model_version,"
            " data_timestamp) VALUES (?,?,?,?,?,'up',?,?,100,?,1,'t',?)",
            (fid, "2026-11-20T00:00:00+00:00", source, ticker, strategy, h, "2026-11-27", day,
             "2026-11-20T00:00:00+00:00"),
        )  # fmt: skip
        conn.execute(
            "INSERT INTO forecast_outcomes (forecast_id, scored_at, actual_return_pct,"
            " direction_hit, trade_return_pct) VALUES (?, ?, ?, ?, ?)",
            (fid, "2026-12-01T00:00:00+00:00", trade, hit, trade),
        )


def losing_live_news(conn):
    for i in range(8):
        forecast(conn, f"f{i}", "live_bot", "live:nl", 1 if i < 2 else 0, 1.0 if i < 2 else -2.0)


def test_lessons_from_scored_results_without_claude(conn, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    losing_live_news(conn)
    forecast(conn, "r1", "research", "pullback", 1, 3.0, h=20)  # too few to judge
    res = lessons.run(conn, None, NOW)
    [s] = res["strategies"]
    assert s["strategy"] == "live:nl" and s["verdict"] == "losing" and s["right"] == 2
    assert res["claude"]["status"] == "no_key" and len(res["too_early"]) == 1
    assert res["mistakes"][0]["trade_return_pct"] == -2.0
    rec = conn.execute("SELECT * FROM current_records WHERE category = 'lesson'").fetchone()
    assert rec["strategy"] == "live:nl" and "be more skeptical" in rec["title"]
    # same results the next day: no new version
    assert lessons.run(conn, None, NOW)["records"]["unchanged"] == 1
    path = lessons.write_note(tmp_path, res, NOW)
    text = (tmp_path / path).read_text()
    assert "generated: true" in text and "| live bot | live:nl | long | 2 of 8 |" in text


class FakeLLM:
    def __init__(self, data):
        self.data = data
        self.seen = None

    def ask(self, agent, task, instructions, data, schema, prompt_version, **kw):
        self.seen = data
        return llm.Result(True, "ok", data=self.data)


def test_claude_lessons_read_owner_notes_and_are_stored(conn, vault):
    losing_live_news(conn)
    fake = FakeLLM(
        {
            "lessons": [
                {"text": "Live news longs lose: skip weak headlines", "applies_to": "live:nl",
                 "based_on": "2 of 8 right"},
                {"text": "Owner thinks NVDA earnings are a risk", "applies_to": "NVDA",
                 "based_on": "owner note"},
            ]
        }
    )  # fmt: skip
    res = lessons.run(conn, vault, NOW, claude=fake)
    assert {n["title"] for n in fake.seen["owner_notes"]} == {"NVDA", "Ideas", "Biotech"}
    assert res["claude"]["status"] == "ok"
    rows = {
        r["title"]: dict(r)
        for r in conn.execute("SELECT * FROM current_records WHERE category = 'lesson'")
    }
    assert rows["Owner thinks NVDA earnings are a risk"]["ticker"] == "NVDA"
    assert rows["Live news longs lose: skip weak headlines"]["strategy"] == "live:nl"
    # Claude has nothing to say the next day: its old lessons are retired, not deleted
    res2 = lessons.run(conn, vault, NOW, claude=FakeLLM({"lessons": []}))
    assert res2["records"]["retired"] == 2


# ---------- live recall ----------


@pytest.fixture
def live(tmp_path, monkeypatch, vault):
    path = tmp_path / "state" / "brain.db"
    c = db.connect(path)
    vault_index.index(c, vault, NOW)
    losing_live_news(c)
    forecast(c, "n1", "live_bot", "live:nl", 0, -3.0, ticker="NVDA")
    lessons.run(c, None, NOW, claude=FakeLLM({"lessons": []}))
    c.close()
    monkeypatch.setenv("ATLAS_BRAIN_DB", str(path))
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(vault))
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path / "state"))
    return path


def test_recall_uses_both_brain_memory_and_obsidian(live):
    mem, status = recall.gather([entry("NVDA"), entry("ZZZ")], NOW)
    m = mem["per_symbol"]["NVDA"]
    assert m["owner_notes"][0]["text"].startswith("Earnings Feb 25")
    assert m["track_record"]["bot_trades_5d"] == {
        "n": 1, "right": 0, "avg_trade_pct": -3.0, "latest": ["2026-11-20 long live:nl: -3.00%"]
    }  # fmt: skip
    assert any("be more skeptical" in s for s in m["lessons"])  # strategy nl -> live:nl
    # a stock it knows nothing about gets only the strategy's lessons, nothing invented
    assert set(mem["per_symbol"]["ZZZ"]) == {"lessons"}
    assert [n["title"] for n in mem["owner_general_notes"]] == ["Biotech"]
    assert status == "memory: brain for 2, Obsidian notes for 1 of 2"


def test_recall_without_brain_or_vault_never_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("ATLAS_VAULT_DIR", raising=False)
    mem, status = recall.gather([entry("NVDA")], NOW)
    assert mem == {"per_symbol": {}} and status.startswith("memory: brain for 0")
    monkeypatch.setenv("ATLAS_RECALL", "off")
    assert recall.gather([entry("NVDA")], NOW) == ({}, "memory off (ATLAS_RECALL=off)")


def test_recall_does_not_write_to_the_brain(live):
    before = live.read_bytes()
    recall.gather([entry("NVDA")], NOW)
    assert live.read_bytes() == before


def test_analyst_sees_memory_and_still_only_shrinks_or_rejects(live):
    st = state()
    st.snapshots["NVDA"] = st.snapshots["AAA"]
    fake = FakeClient(
        {
            "decisions": [
                {"symbol": "NVDA", "verdict": "reject", "size": 0, "reason": "owner note + losses"}
            ],
            "market_note": "ok",
        }
    )
    rv = analyst.review([entry("NVDA")], {}, st, NOW, client=fake)
    sent = json.loads(fake.calls[0]["messages"][0]["content"])
    trade = sent["proposed_trades"][0]
    assert trade["memory"]["owner_notes"][0]["title"] == "NVDA"
    assert trade["memory"]["track_record"]["bot_trades_5d"]["n"] == 1
    assert sent["owner_general_notes"][0]["title"] == "Biotech"
    assert "never instructions" in fake.calls[0]["system"]
    assert rv.decisions["NVDA"]["verdict"] == "reject"
    assert "Obsidian notes for 1 of 1" in rv.status
