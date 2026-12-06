"""Trading Brain phase 8: opportunity scanner, journal, prediction scoring, simulated ledger."""

import json
import math
import random
import sqlite3
from datetime import UTC, datetime

import pandas as pd
import pytest

from app.brain import db, journal, market_data, research, scanner

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)


def walk(n, seed, drift=0.0004, vol=0.012, start=100.0):
    rnd = random.Random(seed)  # noqa: S311 - test data
    out, p = [], start
    for _ in range(n):
        p *= math.exp(rnd.gauss(drift, vol))
        out.append(p)
    return out


def frame(closes, end="2026-05-29", volume=5e6, spread=0.01, opens=None, lows=None):
    idx = pd.bdate_range(end=end, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    o = pd.Series(opens, index=idx, dtype=float) if opens is not None else c.shift(1).fillna(c)
    h = pd.concat([o, c], axis=1).max(axis=1) * (1 + spread / 2)
    lo = (
        pd.Series(lows, index=idx, dtype=float)
        if lows is not None
        else pd.concat([o, c], axis=1).min(axis=1) * (1 - spread / 2)
    )
    return pd.DataFrame({"open": o, "high": h, "low": lo, "close": c, "volume": float(volume)})


def put(conn, sym, df):
    rows = {
        sym: [
            {
                "t": f"{d.date()}T04:00:00Z",
                "o": r.open,
                "h": r.high,
                "l": r.low,
                "c": r.close,
                "v": r.volume,
            }
            for d, r in df.iterrows()
        ]
    }
    market_data.store(conn, rows, "iex", NOW)


@pytest.fixture
def conn():
    return db.connect(":memory:")


def fake_result(
    ticker="AAPL",
    day="2026-05-01",
    price=100.0,
    stop=95.0,
    conclusion="watchlist",
    risk="supportive",
    hist=None,
    strategy="pullback",
):
    reports = [
        {
            "agent": "regime",
            "stance": "neutral",
            "findings": [],
            "interpretation": [],
            "metrics": {"label": "sideways"},
            "data_used": ["prices:index_etfs"],
            "warnings": [],
        },
        {
            "agent": "history",
            "stance": "neutral",
            "findings": [],
            "interpretation": [],
            "metrics": hist or {},
            "data_used": ["prices:universe_history"],
            "warnings": [],
        },
        {
            "agent": "risk",
            "stance": risk,
            "findings": [] if risk == "supportive" else ["Rejected: too volatile"],
            "interpretation": [],
            "metrics": {"size": {"qty": 10}},
            "data_used": [f"prices:{ticker}"],
            "warnings": [],
        },
    ]
    return {
        "ticker": ticker,
        "as_of": day,
        "price": price,
        "strategy": strategy,
        "model_version": research.MODEL_VERSION,
        "conclusion": conclusion,
        "review": {"reasons": [], "disagreements": [], "note": ""},
        "proposal": {
            "ticker": ticker,
            "side": "long",
            "price": price,
            "price_day": day,
            "stop": stop,
            "invalidation": f"close below {stop}",
            "hold_days": 20,
            "strategy": strategy,
        },
        "reports": reports,
        "record_id": None,
    }


# ---------- journal ----------


def test_record_writes_proposal_risk_check_and_two_predictions_once(conn):
    res = fake_result(hist={"observations": 60, "hit_rate_pct": 58.0})
    pid = journal.record(conn, res, NOW)
    assert pid == "p:2026-05-01:AAPL:pullback"
    assert journal.record(conn, res, NOW) == pid  # same day, ticker, strategy: no duplicate
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 1
    preds = {r["id"].split(":")[-1]: r for r in conn.execute("SELECT * FROM predictions")}
    assert set(preds) == {"up20", "stop20"}
    assert preds["up20"]["confidence"] == 0.58 and preds["stop20"]["threshold"] == 95.0
    assert preds["up20"]["due_at"] == "2026-05-29"  # 20 weekdays later
    rc = conn.execute("SELECT * FROM risk_checks").fetchone()
    assert rc["passed"] == 1
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE predictions SET confidence = 0.9")


def test_record_skips_incomplete_ideas_and_uses_half_without_history(conn):
    res = fake_result()
    res["proposal"] = None
    assert journal.record(conn, res, NOW) == ""
    pid = journal.record(conn, fake_result(ticker="MSFT"), NOW)
    conf = conn.execute(
        "SELECT confidence FROM predictions WHERE id = ?", (f"{pid}:up20",)
    ).fetchone()[0]
    assert conf == 0.5


def test_predictions_are_scored_only_when_prices_exist(conn):
    closes = [100.0] * 5 + [100 + i for i in range(1, 26)]  # rises after the reference day
    df = frame(closes, end="2026-06-05")
    put(conn, "AAPL", df)
    ref = str(df.index[4].date())
    journal.record(conn, fake_result(day=ref), NOW)
    early = journal.score_predictions(conn, datetime(2026, 5, 1, tzinfo=UTC))
    assert early["scored"] == 0
    out = journal.score_predictions(conn, datetime(2026, 6, 6, tzinfo=UTC))
    assert out["scored"] == 2
    rows = {
        r["prediction_id"].split(":")[-1]: r
        for r in conn.execute("SELECT * FROM prediction_outcomes")
    }
    assert rows["up20"]["hit"] == 1 and rows["up20"]["actual"] == pytest.approx(20.0)
    assert rows["stop20"]["hit"] == 1
    cal = journal.calibration(conn)
    assert cal["scored"] == 2 and cal["hit_rate_pct"] == 100.0
    assert cal["by_verdict"]["watchlist"]["n"] == 2 and "too few" in cal["warning"]


def test_missing_prices_become_unscorable_after_a_grace_period(conn):
    journal.record(conn, fake_result(ticker="ZZZZ", day="2026-01-02"), NOW)
    out = journal.score_predictions(conn, datetime(2026, 2, 3, tzinfo=UTC))
    assert out == {"scored": 0, "missing_data": 0, "waiting_for_prices": 2}
    out = journal.score_predictions(conn, datetime(2026, 3, 1, tzinfo=UTC))
    assert out["missing_data"] == 2
    assert journal.calibration(conn)["scored"] == 0


# ---------- simulated ledger ----------


def test_only_strong_candidates_that_passed_risk_are_traded(conn):
    put(conn, "AAPL", frame([100.0] * 40, end="2026-06-05"))
    day = "2026-04-24"
    journal.record(conn, fake_result(day=day, conclusion="watchlist"), NOW)
    journal.record(
        conn,
        fake_result(ticker="MSFT", day=day, conclusion="strong_candidate", risk="rejected"),
        NOW,
    )
    assert journal.run_ledger(conn, NOW) == {"opened": 0, "closed": 0}


def test_ledger_enters_next_open_and_stop_gap_fills_at_the_open(conn):
    closes = [100.0] * 10 + [101, 102, 103, 85, 86]
    opens = [100.0] * 10 + [100.5, 101.5, 102.5, 80.0, 85.5]  # gaps below the 95 stop
    df = frame(closes, end="2026-05-29", opens=opens)
    put(conn, "AAPL", df)
    ref = str(df.index[9].date())
    journal.record(conn, fake_result(day=ref, conclusion="strong_candidate"), NOW)
    assert journal.run_ledger(conn, NOW) == {"opened": 1, "closed": 1}
    ev = {r["kind"]: r for r in conn.execute("SELECT * FROM trade_events")}
    assert ev["open"]["price"] == pytest.approx(100.5 * 1.001)
    assert ev["open"]["at"].startswith(str(df.index[10].date()))
    # sized by risk: 1% of 100k / (100.6 - 95) ~ 178 shares, under the 15% cap (149 shares)
    assert ev["open"]["qty"] == math.floor(15_000 / (100.5 * 1.001))
    assert ev["close"]["price"] == pytest.approx(80.0 * 0.999)
    assert json.loads(ev["close"]["detail"])["reason"] == "gapped below the stop"
    led = journal.ledger(conn)
    assert led["closed_trades"] == 1 and led["realized_pnl"] < 0 and led["drawdown_pct"] > 0
    assert journal.run_ledger(conn, NOW) == {"opened": 0, "closed": 0}  # nothing twice


def test_ledger_holds_open_positions_and_exits_after_20_days(conn):
    closes = [100.0] * 5 + [100 + i * 0.2 for i in range(1, 30)]
    df = frame(closes, end="2026-06-05")
    put(conn, "AAPL", df)
    ref = str(df.index[4].date())
    journal.record(conn, fake_result(day=ref, conclusion="strong_candidate"), NOW)
    journal.run_ledger(conn, NOW)
    close = conn.execute("SELECT * FROM trade_events WHERE kind = 'close'").fetchone()
    assert json.loads(close["detail"])["reason"] == "20 trading days"
    assert close["at"].startswith(str(df.index[24].date()))


def test_review_and_notes(conn, tmp_path):
    from app.brain import notes

    out = journal.review(conn, NOW)
    assert out["calibration"]["note"].startswith("no predictions scored")
    root = tmp_path / "Trading-Brain"
    paths = journal.write_notes(root, out, NOW)
    _, body = notes.read(root, paths[1])
    assert "no orders go to any broker" in body and "$100,000" in body


# ---------- scanner ----------


def test_scan_uses_backtested_entry_rules_and_reports_verdicts(conn):
    put(conn, "SPY", frame(walk(300, 1)))
    # a steady riser that pulls back to its 20-day average on the last day (pullback rule)
    up = [100 * 1.004**i for i in range(299)]
    last = up[-1] * 0.985
    df = frame([*up, last])
    sma20 = df["close"].tail(20).mean()
    df.iloc[-1, df.columns.get_loc("low")] = sma20 * 0.99
    put(conn, "AAPL", df)
    put(conn, "MSFT", frame([100.0 * 0.999**i for i in range(300)]))
    res = scanner.scan(conn, symbols=["SPY", "AAPL", "MSFT"])
    assert res["day"] == "2026-05-29"
    tickers = {c["ticker"]: c for c in res["candidates"]}
    assert "AAPL" in tickers and "MSFT" not in tickers
    assert any(s["name"] == "pullback" for s in tickers["AAPL"]["strategies"])
    assert res["strategies"]["pullback"] == "not backtested"
    assert scanner.scan(db.connect(":memory:"))["error"].startswith("no SPY")


def test_cli_scan_and_journal(monkeypatch, tmp_path, capsys):
    from app.brain import pipeline
    from app.brain.__main__ import main as cli

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    monkeypatch.setattr(pipeline, "broker_from_env", lambda: None)
    assert cli(["scan"]) == 2
    c = db.connect(tmp_path / "b.db")
    put(c, "SPY", frame(walk(300, 3)))
    for i, s in enumerate(["AAPL", "MSFT", "NVDA", "JPM"]):
        put(c, s, frame(walk(300, 10 + i, drift=0.002)))
    c.close()
    capsys.readouterr()
    assert cli(["scan", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("scan 2026-05-29:") and "Opportunity-Scanner" in out
    assert cli(["journal"]) == 0
    out = capsys.readouterr().out
    assert "paper ledger (simulated)" in out and "Prediction accuracy.md" in out
