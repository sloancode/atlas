"""Trading Brain phases 10-11: replay evaluation and paper-trading readiness."""

import math
import random
from datetime import UTC, date, datetime

import pandas as pd

from app.brain import agents, db, evaluate, market_data, memory, research

NOW = datetime(2026, 5, 29, 22, 0, tzinfo=UTC)


def walk(n, seed, drift=0.0006, vol=0.012, start=100.0):
    rnd = random.Random(seed)  # noqa: S311 - test data
    out, p = [], start
    for _ in range(n):
        p *= math.exp(rnd.gauss(drift, vol))
        out.append(p)
    return out


def put(conn, sym, closes, end="2026-05-29"):
    idx = pd.bdate_range(end=end, periods=len(closes))
    rows, prev = {sym: []}, closes[0]
    for d, c in zip(idx, closes, strict=True):
        rows[sym].append(
            {
                "t": f"{d.date()}T04:00:00Z",
                "o": prev,
                "h": max(prev, c) * 1.006,
                "l": min(prev, c) * 0.994,
                "c": c,
                "v": 5e6,
            }
        )
        prev = c
    market_data.store(conn, rows, "iex", NOW)


def seeded():
    conn = db.connect(":memory:")
    put(conn, "SPY", walk(420, 1))
    for i, s in enumerate(["AAPL", "MSFT", "NVDA", "JPM", "XOM"]):
        put(conn, s, walk(420, 20 + i, drift=0.001 * (i - 1)))
    return conn


def test_replay_is_point_in_time_and_saves_nothing():
    conn = seeded()
    before = db.counts(conn)
    out = evaluate.replay(conn, days=60, every=20, top=2)
    assert out["days_replayed"] == 3
    assert out["spy"]["n"] == 3
    assert "strong_candidate" not in out["by_conclusion"]  # validation is left out
    assert any("validation agent left out" in c for c in out["caveats"])
    after = db.counts(conn)
    assert after["records"] == before["records"] and after["proposals"] == 0
    # the last replayed day is at least 20 trading days before the newest stored day
    last = pd.Timestamp(out["period"][1])
    spy = market_data.bars(conn, "SPY")
    assert len(spy[spy.index > last]) >= 20


def test_replay_needs_enough_history():
    conn = db.connect(":memory:")
    put(conn, "SPY", walk(100, 1))
    assert "not enough SPY history" in evaluate.replay(conn)["error"]


def test_replay_research_excludes_backtests_and_later_news():
    conn = seeded()
    day = date(2026, 3, 2)
    r = research.research(
        conn, "AAPL", day, "momentum", now=NOW, replay=True, frames=agents.feature_frames(conn)
    )
    val = next(x for x in r["reports"] if x["agent"] == "validation")
    assert val["stance"] == "unavailable" and "backtests saw" in val["warnings"][0]
    assert r["record_id"] is None


def test_precomputed_frames_give_the_same_history_answer():
    conn = seeded()
    feats = {"rsi14": 55.0, "dist_sma50_pct": 1.0, "ret20_pct": 2.0, "atr_pct": 1.5}
    syms = ("AAPL", "MSFT", "NVDA")
    a = agents.history_analyst(conn, "AAPL", "2026-03-02", feats, k=30, symbols=syms)
    b = agents.history_analyst(
        conn,
        "AAPL",
        "2026-03-02",
        feats,
        k=30,
        symbols=syms,
        frames=agents.feature_frames(conn, syms),
    )
    assert a.metrics["avg_fwd20_pct"] == b.metrics["avg_fwd20_pct"]
    assert a.metrics["observations"] == b.metrics["observations"]


def test_memory_context_never_sees_later_records():
    from app.brain import retrieval

    conn = db.connect(":memory:")
    rec = memory.NewRecord(
        category="research",
        title="AAPL research later",
        evidence="derived",
        retrieved_at=NOW,
        ticker="AAPL",
    )
    memory.add(conn, rec, now=NOW)
    early = retrieval.context_for(
        conn, ticker="AAPL", text="research", now=datetime(2026, 1, 5, tzinfo=UTC)
    )
    assert early["found"] == 0
    assert retrieval.context_for(conn, ticker="AAPL", text="research", now=NOW)["found"] == 1


def test_readiness_gates_start_closed_and_owner_gate_never_opens():
    conn = db.connect(":memory:")
    out = evaluate.readiness(conn, NOW)
    assert out["ready"] is False
    gates = {g["gate"]: g for g in out["gates"]}
    owner = next(g for k, g in gates.items() if "owner has approved" in k)
    assert owner["passed"] is False and "never automatic" in owner["value"]
    assert next(g for k, g in gates.items() if "drawdown" in k)["passed"] is True
    rel, _, body = evaluate.readiness_note(out, NOW)
    assert rel.endswith("Paper readiness.md") and "Live trading stays locked" in body


def test_cli_replay_and_readiness(monkeypatch, tmp_path, capsys):
    from app.brain.__main__ import main as cli

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    assert cli(["replay"]) == 2
    c = db.connect(tmp_path / "b.db")
    put(c, "SPY", walk(420, 1))
    put(c, "AAPL", walk(420, 5))
    c.close()
    capsys.readouterr()
    assert cli(["replay", "--days", "40", "--every", "20", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("replay ") and "Model-Evaluations" in out
    assert cli(["readiness"]) == 0
    assert "ready for paper orders: no" in capsys.readouterr().out
