"""Attribution: market vs sector vs stock-specific, and alpha/beta with HAC t-stats."""

import random
from datetime import UTC, datetime

import pytest

from app.brain import attribution, db, swing, truth, validation
from tests.test_brain_backtest import panel_of, walk
from tests.test_brain_journal import frame, put

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)


def noise(n, seed, mean=0.0, sd=0.01):
    rnd = random.Random(seed)  # noqa: S311 - test data
    return [rnd.gauss(mean, sd) for _ in range(n)]


def test_pure_market_rider_has_beta_one_and_no_edge():
    spy = noise(500, 1, mean=0.0004)
    rider = [1.5 * s for s in spy]
    a = attribution.alpha_beta(rider, spy)
    assert a["beta"] == pytest.approx(1.5) and a["r2"] == pytest.approx(1.0)
    assert abs(a["alpha_annual_pct"]) < 1e-6 and a["edge"] == "not shown"


def test_real_edge_shows_a_big_t_stat():
    spy = noise(750, 2)
    edge = [0.8 * s + 0.001 + e for s, e in zip(spy, noise(750, 3, sd=0.003), strict=True)]
    a = attribution.alpha_beta(edge, spy)
    assert a["beta"] == pytest.approx(0.8, abs=0.05)
    assert a["alpha_t"] > 3 and a["edge"] == "likely"
    assert a["alpha_annual_pct"] == pytest.approx(25.2, abs=6)


def test_too_little_data_is_refused():
    assert "too few" in attribution.alpha_beta([0.01] * 10, [0.01] * 10)["error"]
    assert "variation" in attribution.alpha_beta([0.0] * 100, noise(100, 1))["error"]


def test_predictions_split_into_market_sector_and_stock():
    conn = db.connect(":memory:")
    # AAPL +10%, XLK +4%, SPY +1% over the 20 days -> market 1, sector 3, stock 6
    put(conn, "AAPL", frame([100.0] * 30 + [110.0] * 100, end="2026-09-30"))
    put(conn, "XLK", frame([100.0] * 30 + [104.0] * 100, end="2026-09-30"))
    df = frame([100.0] * 30 + [101.0] * 100, end="2026-09-30")
    put(conn, "SPY", df)
    ref = str(df.index[29].date())
    truth._insert(  # noqa: SLF001
        conn,
        truth._expand(  # noqa: SLF001
            {
                "id": "f:live:a",
                "created_at": NOW.isoformat(),
                "source": "live_bot",
                "ticker": "AAPL",
                "strategy": "nl",
                "direction": "up",
                "reference_price": 100.0,
                "reference_day": ref,
                "actionable": True,
                "model_version": "live-bot",
                "data_timestamp": ref,
            },
            None,
        ),
    )
    truth.score(conn, datetime(2026, 12, 1, tzinfo=UTC))
    rep = attribution.run(conn)
    g = rep["predictions"]["groups"]["live_bot / nl"]
    assert g["avg_market_pct"] == pytest.approx(1.0)
    assert g["avg_sector_pct"] == pytest.approx(3.0)
    assert g["avg_stock_pct"] == pytest.approx(6.0)
    assert g["wins_by_cause"] == {"stock": 1} and g["enough"] is False
    (live,) = rep["predictions"]["live_recent"]
    assert live["cause"] == "stock" and live["ticker"] == "AAPL"


def test_backtests_store_attribution_and_the_note_shows_it(tmp_path):
    conn = db.connect(":memory:")
    syms = {s: walk(900, i, drift=0.0005) for i, s in enumerate(["AAPL", "MSFT", "NVDA", "JPM"])}
    p = panel_of(SPY=walk(900, 42), **syms)
    out = validation.evaluate(conn, p, swing.STRATEGIES["breakout"])
    assert (
        "beta" in out["splits"]["test"]["attribution"]
        or "error" in out["splits"]["test"]["attribution"]
    )
    rep = attribution.run(conn)
    assert rep["strategies"][0]["strategy_version"] == "breakout@1"
    text = (tmp_path / attribution.write_note(tmp_path, rep, NOW)).read_text()
    assert "# Attribution" in text and "breakout@1" in text
    empty = attribution.note_body(
        {"strategies": [], "predictions": attribution.predictions(db.connect(":memory:"))}, NOW
    )[1]
    assert "No backtests stored yet" in empty and "No scored 20-day" in empty
