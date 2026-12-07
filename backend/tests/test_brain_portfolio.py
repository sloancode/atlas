"""Trading Brain phase 2-G: portfolio stress tests and the pre-trade portfolio check."""

import json
import math
import random
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from app.brain import agents, db, market_data, news_ingest, portfolio, risk, universe

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)
DAY = "2026-05-29"


def series(n, seed, vol=0.012, start=100.0, base=None, beta=1.0):
    rnd = random.Random(seed)  # noqa: S311 - test data
    out, p = [], start
    for i in range(n):
        m = base[i] if base is not None else 0.0
        p *= math.exp(beta * m + rnd.gauss(0.0003, vol))
        out.append(p)
    return out


def put(conn, sym, closes, end=DAY):
    idx = pd.bdate_range(end=end, periods=len(closes))
    rows = []
    prev = closes[0]
    for d, c in zip(idx, closes, strict=True):
        rows.append(
            {
                "t": f"{d.date()}T04:00:00Z",
                "o": prev,
                "h": max(prev, c) * 1.005,
                "l": min(prev, c) * 0.995,
                "c": c,
                "v": 3e6,
            }
        )
        prev = c
    market_data.store(conn, {sym: rows}, "iex", NOW)


_rnd = random.Random(7)  # noqa: S311 - test data
SPY_MOVES = [_rnd.gauss(0.0004, 0.01) for _ in range(300)]


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    news_ingest.register_sources(c)
    spy, p = [], 400.0
    for m in SPY_MOVES:
        p *= math.exp(m)
        spy.append(p)
    put(c, "SPY", spy)
    return c


def tech_pair():
    techs = [s for s, sec in universe.STOCKS.items() if sec == "Technology"]
    other = next(s for s, sec in universe.STOCKS.items() if sec not in ("Technology", "Unknown"))
    return techs[0], techs[1], other


def test_empty_book_has_no_scenarios(conn):
    a = portfolio.assess(conn, {}, 100_000, DAY)
    assert a["scenarios"] == {} and a["breaches"] == [] and a["exposure"]["gross_pct"] == 0


def test_market_shock_uses_beta(conn):
    t1, _, _ = tech_pair()
    put(conn, t1, series(300, 1, vol=0.005, base=SPY_MOVES, beta=2.0))
    a = portfolio.assess(conn, {t1: 50_000}, 100_000, DAY)
    m = a["scenarios"]["market_shock"]
    beta = a["by_position"][0]["beta"]
    assert 1.7 < beta < 2.3
    assert m["loss_pct"] == pytest.approx(50 * beta * 0.10, abs=0.05)
    assert a["by_position"][0]["beta_known"] and not a["missing_data"]


def test_short_hedges_market_shock(conn):
    t1, _, _ = tech_pair()
    put(conn, t1, series(300, 1, vol=0.005, base=SPY_MOVES, beta=1.0))
    long_only = portfolio.assess(conn, {t1: 50_000}, 100_000, DAY)
    hedged = portfolio.assess(conn, {t1: 50_000, "SPY": -50_000}, 100_000, DAY)
    assert hedged["scenarios"]["market_shock"]["loss_pct"] < (
        long_only["scenarios"]["market_shock"]["loss_pct"] / 3
    )
    assert hedged["exposure"]["net_pct"] == 0 and hedged["exposure"]["gross_pct"] == 100


def test_unknown_history_assumes_the_worse_beta(conn):
    t1, _, _ = tech_pair()
    put(conn, t1, series(20, 1))
    a = portfolio.assess(conn, {t1: 10_000}, 100_000, DAY)
    assert a["missing_data"] == [t1]
    assert a["by_position"][0]["beta"] == portfolio.UNKNOWN_BETA_LONG
    assert any("assumed beta" in w for w in a["warnings"])


def test_sector_shock_and_breach(conn):
    t1, t2, other = tech_pair()
    for i, t in enumerate((t1, t2, other)):
        put(conn, t, series(300, 10 + i, base=SPY_MOVES))
    a = portfolio.assess(conn, {t1: 25_000, t2: 20_000, other: 10_000}, 100_000, DAY)
    s = a["scenarios"]["sector_shock"]
    assert s["worst_sector"] == "Technology" and s["loss_pct"] == pytest.approx(9.0)
    assert any("Technology -20%" in b for b in a["breaches"])


def test_volatility_and_worst_five_days(conn):
    t1, _, _ = tech_pair()
    put(conn, t1, series(300, 3, vol=0.03))
    a = portfolio.assess(conn, {t1: 100_000}, 100_000, DAY)
    v = a["scenarios"]["volatility"]
    assert 3.0 < v["var_1d_95_pct"] < 7.0  # 1.645 x ~3% daily
    assert v["worst_5d_pct"] > v["var_1d_95_pct"]
    assert any("value at risk" in b for b in a["breaches"])


def test_event_concentration_from_earnings_filings(conn):
    t1, _, _ = tech_pair()
    put(conn, t1, series(300, 4, base=SPY_MOVES))
    # past quarterly earnings filings: last one ~91 days before the next estimated date
    for i, d in enumerate(("2025-11-27", "2026-02-26")):
        conn.execute(
            "INSERT INTO records (id, root_id, version, created_at, category, event_type, "
            "ticker, title, published_at, retrieved_at, evidence) "
            "VALUES (?,?,1,?,?,?,?,?,?,?,?)",
            (
                f"r{i}",
                f"r{i}",
                NOW.isoformat(),
                "filing",
                "earnings",
                t1,
                "8-K 2.02",
                f"{d}T21:00:00+00:00",
                NOW.isoformat(),
                "verified",
            ),
        )
    nxt, known = risk.estimate_next_earnings(["2025-11-27", "2026-02-26"], date(2026, 5, 29))
    assert known and nxt <= date(2026, 6, 5)
    a = portfolio.assess(conn, {t1: 30_000}, 100_000, DAY)
    e = a["scenarios"]["event_concentration"]
    assert e["tickers"] == [t1] and e["gross_pct"] == 30
    assert any("earnings within" in b for b in a["breaches"])


def test_pretrade_rejects_only_what_the_trade_breaks_or_worsens(conn):
    t1, t2, other = tech_pair()
    for i, t in enumerate((t1, t2, other)):
        put(conn, t, series(300, 20 + i, base=SPY_MOVES))
    book = {t1: 30_000}
    # adding more Technology pushes the sector shock past 7%
    r = portfolio.pretrade(conn, book, 100_000, DAY, t2, 10_000)
    assert not r["passed"] and any("Technology" in x for x in r["reasons"])
    # a different sector doesn't touch the Technology breach
    ok = portfolio.pretrade(conn, book, 100_000, DAY, other, 10_000)
    assert ok["passed"], ok["reasons"]
    # already breaching: a trade that doesn't worsen it is allowed, one that does is not
    big = {t1: 40_000}
    assert portfolio.pretrade(conn, big, 100_000, DAY, other, 5_000)["passed"]
    assert not portfolio.pretrade(conn, big, 100_000, DAY, t2, 5_000)["passed"]


def test_pretrade_takes_no_confidence():
    import inspect

    params = set(inspect.signature(portfolio.pretrade).parameters)
    assert not params & {"confidence", "score", "verdict", "stance"}


def test_risk_analyst_adds_portfolio_rejection(conn):
    t1, t2, _ = tech_pair()
    for i, t in enumerate((t1, t2)):
        put(conn, t, series(300, 30 + i, base=SPY_MOVES))
    px = float(market_data.bars(conn, t2).iloc[-1]["close"])
    p = risk.Proposal(t2, "long", px, DAY, px * 0.95, "close below the stop", 20)
    loose = risk.RiskLimits(max_sector_pct=100, max_correlated_pct=100)
    rep, chk = agents.risk_analyst(conn, p, date(2026, 5, 29), 100_000, {t1: 30_000}, 0.0, loose)
    assert not chk.passed and any(x.startswith("portfolio:") for x in chk.reasons)
    assert rep.stance == "rejected" and rep.metrics["portfolio"]["after"]["sector"] > 7
    rep2, chk2 = agents.risk_analyst(conn, p, date(2026, 5, 29), 100_000, {}, 0.0, loose)
    assert not any(x.startswith("portfolio:") for x in chk2.reasons)


def test_record_is_append_only_and_dashboard(conn, tmp_path):
    t1, _, _ = tech_pair()
    put(conn, t1, series(300, 5, base=SPY_MOVES))
    a = portfolio.assess(conn, {t1: 10_000}, 100_000, DAY)
    portfolio.record(conn, "research", a, NOW)
    lat = portfolio.latest(conn)
    assert lat["research"]["positions"] == 1
    with pytest.raises(Exception, match="append-only"):
        conn.execute("DELETE FROM portfolio_risk")
    path = portfolio.write_dashboard(tmp_path, conn, NOW)
    text = (tmp_path / path).read_text()
    assert "SPY -10%" in text and "Simulated research ledger" in text


class FakeBroker:
    def get(self, base, path, params=None):
        if path == "/v2/account":
            return {"equity": "95000"}
        return [
            {"symbol": "SPY", "market_value": "-9500", "asset_class": "us_equity"},
            {"symbol": "BTCUSD", "market_value": "2000", "asset_class": "crypto"},
        ]


def test_run_covers_research_and_live(conn):
    res = portfolio.run(conn, FakeBroker(), DAY, NOW)
    assert res["research"]["positions"] == 0
    live = res["live"]
    assert live["equity"] == 95000 and live["exposure"]["short_pct"] == 10
    assert (
        json.loads(
            conn.execute("SELECT breaches FROM portfolio_risk WHERE scope='live'").fetchone()[0]
        )
        == live["breaches"]
    )
    assert portfolio.run(conn, None, DAY, NOW).get("live") is None
