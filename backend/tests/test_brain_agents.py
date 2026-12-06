"""Trading Brain phase 6: research agents, the independent risk layer, and the research run."""

import math
import random
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from app.brain import agents, db, market_data, news_ingest, research, risk, sec
from app.brain.agents import Report

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)


def walk(n, seed, drift=0.0004, vol=0.012, start=100.0):
    rnd = random.Random(seed)  # noqa: S311 - test data
    out, p = [], start
    for _ in range(n):
        p *= math.exp(rnd.gauss(drift, vol))
        out.append(p)
    return out


def frame(closes, end="2026-05-29", volume=2e6, spread=0.01):
    idx = pd.bdate_range(end=end, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    o = c.shift(1).fillna(c)
    h = pd.concat([o, c], axis=1).max(axis=1) * (1 + spread / 2)
    lo = pd.concat([o, c], axis=1).min(axis=1) * (1 - spread / 2)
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
    c = db.connect(":memory:")
    news_ingest.register_sources(c)
    return c


LAST = "2026-05-29"  # a Friday


# ---------- regime ----------


def test_regime_needs_200_days_then_reports(conn):
    put(conn, "SPY", frame(walk(150, 1)))
    rep = agents.regime_analyst(conn, LAST)
    assert rep.stance == "unavailable" and "200 days" in rep.warnings[0]

    put(conn, "SPY", frame(walk(400, 2, drift=0.002, vol=0.006)))
    put(conn, "QQQ", frame(walk(400, 3, drift=0.002, vol=0.008)))
    rep = agents.regime_analyst(conn, LAST)
    assert rep.metrics["label"] == "strong uptrend" and rep.stance == "supportive"
    assert any("breadth unavailable" in w for w in rep.warnings)
    assert any("macro data unavailable" in w for w in rep.warnings)


def test_regime_is_point_in_time(conn):
    up = walk(300, 4, drift=0.002, vol=0.005)
    down = walk(100, 5, drift=-0.01, vol=0.005, start=up[-1])
    put(conn, "SPY", frame(up + down))
    cut = str(frame(up + down).index[299].date())
    assert agents.regime_analyst(conn, cut).metrics["label"] == "strong uptrend"
    assert agents.regime_analyst(conn, LAST).metrics["label"] == "downtrend"


# ---------- technical ----------


def test_technical_gives_invalidation_below_price_and_features(conn):
    put(conn, "SPY", frame(walk(300, 6)))
    put(conn, "AAPL", frame(walk(300, 7, drift=0.002, vol=0.01)))
    rep = agents.technical_analyst(conn, "AAPL", LAST)
    m = rep.metrics
    assert m["invalidation"] < m["close"]
    assert m["invalidation"] >= round(m["close"] - 2 * m["atr14"], 2) - 0.01
    assert set(m["features"]) >= {"rsi14", "atr_pct", "dist_sma50_pct", "ret20_pct"}
    assert rep.data_used == ["prices:AAPL"]
    assert agents.technical_analyst(conn, "NOPE", LAST).stance == "unavailable"


# ---------- stock (SEC numbers) ----------


def fact(conn, concept, start, end, value, filed, form="10-Q", fp="Q1"):
    conn.execute(
        "INSERT INTO fundamentals (cik, ticker, concept, unit, period_start, period_end, "
        "fiscal_year, fiscal_period, form, filed, accession, value, fetched_at) "
        "VALUES (1, 'AAPL', ?, 'USD', ?, ?, 2025, ?, ?, ?, ?, ?, ?)",
        (
            concept,
            start,
            end,
            fp,
            form,
            filed,
            f"acc-{concept}-{start}-{end}-{filed}",
            value,
            db.iso(NOW),
        ),
    )


def test_quarters_derive_from_year_to_date_and_respect_filing_dates(conn):
    c = "NetCashProvidedByUsedInOperatingActivities"
    fact(conn, c, "2025-01-01", "2025-03-31", 10, "2025-05-01")
    fact(conn, c, "2025-01-01", "2025-06-30", 25, "2025-08-01", fp="Q2")
    fact(conn, c, "2025-01-01", "2025-09-30", 45, "2025-11-01", fp="Q3")
    fact(conn, c, "2025-01-01", "2025-12-31", 70, "2026-02-01", form="10-K", fp="FY")
    q = sec.quarters(conn, "AAPL", c, "2026-03-01")
    assert [r["value"] for r in q] == [25, 20, 15, 10]
    assert [r["derived"] for r in q] == [True, True, True, False]
    assert sec.ttm(q) == 70
    # before the 10-K was filed, Q4 isn't known and there's no full year
    q_before = sec.quarters(conn, "AAPL", c, "2026-01-15")
    assert [r["value"] for r in q_before] == [20, 15, 10] and sec.ttm(q_before) is None


def test_stock_analyst_unavailable_without_numbers_and_for_etfs(conn):
    assert agents.stock_analyst(conn, "AAPL", LAST, 100).stance == "unavailable"
    assert "ETF" in agents.stock_analyst(conn, "SPY", LAST, 100).warnings[0]


def test_stock_analyst_growth_uses_only_what_was_filed(conn):
    r = "Revenues"
    fact(conn, r, "2025-01-01", "2025-03-31", 100e9, "2025-05-01")
    fact(conn, r, "2026-01-01", "2026-03-31", 130e9, "2026-05-01")
    rep = agents.stock_analyst(conn, "AAPL", LAST, 100)
    assert rep.metrics["revenue_growth_yoy_pct"] == 30.0
    assert any("revenue growth" in t for t in rep.metrics["thesis"])
    early = agents.stock_analyst(conn, "AAPL", "2026-04-15", 100)
    assert "revenue_growth_yoy_pct" not in early.metrics  # the 2026 quarter wasn't filed yet


# ---------- catalyst ----------


def test_catalyst_counts_one_story_once(conn):
    put(conn, "AAPL", frame(walk(60, 8)))
    pub = datetime(2026, 5, 27, 14, tzinfo=UTC)
    for src in ("alpaca_news", "yahoo_rss", "google_rss"):
        news_ingest.store_article(
            conn, src, "Apple beats estimates, raises outlook", "", None, pub, ["AAPL"], NOW
        )
    news_ingest.store_article(
        conn, "yahoo_rss", "Apple opens new store", "", None, pub, ["AAPL"], NOW
    )
    rep = agents.catalyst_analyst(conn, "AAPL", LAST)
    assert rep.metrics["stories"] == 2
    assert any("(3 outlets)" in f for f in rep.findings)
    assert rep.stance != "supportive"  # no verified filing behind the good news
    assert "No news" in agents.catalyst_analyst(conn, "MSFT", LAST).findings[0]


# ---------- history ----------


def test_history_counts_observations_and_needs_complete_features(conn):
    for i, s in enumerate(("AAPL", "MSFT", "NVDA")):
        put(conn, s, frame(walk(400, 20 + i)))
    assert agents.history_analyst(conn, "AAPL", LAST, {"rsi14": 50}).stance == "unavailable"
    feats = {"rsi14": 50.0, "dist_sma50_pct": 0.0, "ret20_pct": 1.0, "atr_pct": 1.5}
    rep = agents.history_analyst(conn, "AAPL", LAST, feats, k=40, symbols=("AAPL", "MSFT", "NVDA"))
    assert rep.metrics["observations"] == 40
    assert rep.metrics["edge_t_stat"] is not None
    assert rep.metrics["memory"]["found"] == 0
    assert rep.stance in ("neutral", "supportive", "against")


# ---------- risk ----------


def proposal(price, day=LAST, stop=None, **kw):
    return risk.Proposal(
        ticker=kw.pop("ticker", "AAPL"),
        side=kw.pop("side", "long"),
        price=price,
        price_day=day,
        stop=price * 0.95 if stop is None else stop,
        invalidation="close below stop",
        hold_days=20,
        **kw,
    )


def run_check(p, df, **kw):
    args = dict(
        expected_day=date(2026, 5, 29),
        equity=100_000.0,
        positions={},
        position_bars={},
        next_earnings=None,
        earnings_known=True,
    )
    args.update(kw)
    return risk.check(p, df, **args)


def test_risk_passes_a_clean_proposal_and_sizes_it():
    df = frame(walk(300, 9), volume=5e6)
    p = proposal(float(df["close"].iloc[-1]))
    c = run_check(p, df)
    assert c.passed, c.reasons
    assert c.downside["stop_loss_pct"] == pytest.approx(5.0)
    assert c.size["pct_of_equity"] <= 15.0
    assert c.downside["planned_loss_usd"] <= 1000.0 + 1e-6


@pytest.mark.parametrize(
    "case, needle",
    [
        ("stale", "stale prices"),
        ("illiquid", "too illiquid"),
        ("volatile", "too volatile"),
        ("incomplete", "incomplete"),
        ("earnings", "earnings expected"),
        ("short", "only long"),
        ("drawdown", "below its peak"),
    ],
)
def test_risk_rejects(case, needle):
    df = frame(walk(300, 10), volume=5e6)
    price = float(df["close"].iloc[-1])
    p = proposal(price)
    kw = {}
    if case == "stale":
        kw["expected_day"] = date(2026, 6, 1)
    elif case == "illiquid":
        df = frame(walk(300, 10), volume=1_000)
    elif case == "volatile":
        df = frame(walk(300, 10), volume=5e6, spread=0.12)
    elif case == "incomplete":
        p.invalidation = None
    elif case == "earnings":
        kw["next_earnings"] = date(2026, 6, 1)
    elif case == "short":
        p.side = "short"
    elif case == "drawdown":
        kw["drawdown_pct"] = 20.0
    c = run_check(p, df, **kw)
    assert not c.passed and any(needle in r for r in c.reasons), c.reasons


def test_risk_limits_sector_and_correlated_positions():
    df = frame(walk(300, 11), volume=5e6)
    p = proposal(float(df["close"].iloc[-1]))
    c = run_check(p, df, positions={"MSFT": 30_000.0})  # same sector (Technology)
    assert any("Technology" in r for r in c.reasons)
    twin = df.copy()
    c = run_check(p, df, positions={"JPM": 30_000.0}, position_bars={"JPM": twin})
    assert any("move together" in r for r in c.reasons)


def test_unknown_earnings_is_a_flag_not_a_pass_through():
    df = frame(walk(300, 12), volume=5e6)
    c = run_check(proposal(float(df["close"].iloc[-1])), df, earnings_known=False)
    assert c.passed and any("earnings date unknown" in f for f in c.flags)


def test_estimate_next_earnings():
    assert risk.estimate_next_earnings(["2026-01-30"], date(2026, 3, 1)) == (None, False)
    est, known = risk.estimate_next_earnings(["2025-10-30", "2026-01-30"], date(2026, 3, 1))
    assert known and est == date(2026, 5, 1)
    # filings after "today" are ignored (point in time)
    assert risk.estimate_next_earnings(["2025-10-30", "2026-04-30"], date(2026, 3, 1))[1] is False


# ---------- reviewer ----------


def rep(agent, stance, data):
    return Report(agent, "AAPL", LAST, stance, data_used=data)


def test_reviewer_risk_rejection_wins():
    out = agents.reviewer(
        [
            rep("technical", "supportive", ["prices:AAPL"]),
            rep("stock", "supportive", ["sec_facts:AAPL"]),
            rep("validation", "supportive", ["backtests"]),
            rep("risk", "rejected", ["prices:AAPL"]),
        ]
    )
    assert out["conclusion"] == "rejected"


def test_reviewer_counts_shared_data_once():
    same = agents.reviewer(
        [
            rep("technical", "supportive", ["prices:AAPL"]),
            rep("history", "supportive", ["prices:universe_history"]),
            rep("validation", "supportive", ["backtests"]),
        ]
    )
    # technical and history both read prices: one group, plus backtests = 2
    assert same["independent_support_groups"] == 2
    apart = agents.reviewer(
        [
            rep("technical", "supportive", ["prices:AAPL"]),
            rep("stock", "supportive", ["sec_facts:AAPL"]),
            rep("catalyst", "supportive", ["news:AAPL", "filings:AAPL"]),
            rep("validation", "supportive", ["backtests"]),
        ]
    )
    assert apart["independent_support_groups"] == 4
    assert apart["conclusion"] == "strong_candidate"


def test_reviewer_without_validated_strategy_is_at_most_watchlist():
    out = agents.reviewer(
        [
            rep("technical", "supportive", ["prices:AAPL"]),
            rep("stock", "supportive", ["sec_facts:AAPL"]),
            rep("validation", "unavailable", ["backtests"]),
        ]
    )
    assert out["conclusion"] == "watchlist"
    none = agents.reviewer([rep("technical", "unavailable", ["prices:AAPL"])])
    assert none["conclusion"] == "insufficient_evidence"


def test_reviewer_names_disagreements():
    out = agents.reviewer(
        [
            rep("technical", "supportive", ["prices:AAPL"]),
            rep("stock", "against", ["sec_facts:AAPL"]),
        ]
    )
    assert out["disagreements"] and "stock" in out["disagreements"][0]


# ---------- the research run ----------


def test_research_saves_a_derived_record_and_a_note_once(conn, tmp_path):
    from app.brain import memory, notes

    put(conn, "SPY", frame(walk(300, 30)))
    put(conn, "AAPL", frame(walk(300, 31, drift=0.001), volume=5e6))
    out = research.research(conn, "aapl", date(2026, 5, 29), now=NOW)
    assert out["ticker"] == "AAPL" and out["conclusion"] in agents.CONCLUSIONS
    agents_run = [r["agent"] for r in out["reports"]]
    assert agents_run[:6] == ["regime", "technical", "stock", "catalyst", "history", "validation"]
    assert "risk" in agents_run and out["proposal"]["stop"] < out["proposal"]["price"]
    rec = memory.get(conn, out["record_id"])
    assert rec["category"] == "research" and rec["evidence"] == "derived"
    assert rec["meta"]["model_version"] == research.MODEL_VERSION

    root = tmp_path / "Trading-Brain"
    rel = research.write_note(root, out)
    props, body = notes.read(root, rel)
    assert props["kind"] == "research" and props["record"] == out["record_id"]
    assert "## Technical" in body and "no AI model" in body
    research.write_note(root, dict(out, conclusion="rejected"))
    assert notes.read(root, rel)[0]["conclusion"] == out["conclusion"]  # written once


def test_last_close_day_without_a_broker_falls_back_to_weekdays():
    # Saturday afternoon -> Friday
    assert research.last_close_day(None, datetime(2026, 5, 30, 18, tzinfo=UTC)) == date(2026, 5, 29)


def test_cli_research_prints_conclusion_and_writes_note(monkeypatch, tmp_path, capsys):
    from app.brain import pipeline
    from app.brain.__main__ import main as cli

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    monkeypatch.setattr(pipeline, "broker_from_env", lambda: None)
    monkeypatch.setattr(research, "last_close_day", lambda broker=None, now=None: date(2026, 5, 29))
    assert cli(["research"]) == 2
    assert cli(["research", "AAPL", "--strategy", "nope"]) == 2
    c = db.connect(tmp_path / "b.db")
    put(c, "SPY", frame(walk(300, 40)))
    put(c, "AAPL", frame(walk(300, 41), volume=5e6))
    c.close()
    capsys.readouterr()
    assert cli(["research", "aapl"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("AAPL as of 2026-05-29:") and "technical" in out
    assert "note: 02-Company-Research/Company-Profiles/2026-05-29 AAPL research.md" in out


def test_catalyst_counts_weekend_news_only_in_a_live_run(conn):
    put(conn, "AAPL", frame(walk(60, 50)))
    sat = datetime(2026, 5, 30, 15, tzinfo=UTC)
    news_ingest.store_article(
        conn, "yahoo_rss", "Apple wins big contract", "", None, sat, ["AAPL"], NOW
    )
    assert "No news" in agents.catalyst_analyst(conn, "AAPL", LAST).findings[0]  # replay
    live = agents.catalyst_analyst(conn, "AAPL", LAST, until=NOW)
    assert live.metrics["stories"] == 1
