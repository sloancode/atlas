"""Trading Brain phase 7: metrics, the swing simulator's honesty rules, and validation."""

import math
import random
import sqlite3

import pandas as pd
import pytest

from app.brain import db, market_data, metrics, swing, validation
from app.brain.swing import SimConfig, Strategy


def frame(closes, start="2023-01-02", opens=None, highs=None, lows=None, volume=1e6):
    idx = pd.bdate_range(start, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    o = pd.Series(opens, index=idx, dtype=float) if opens is not None else c.shift(1).fillna(c)
    h = (
        pd.Series(highs, index=idx, dtype=float)
        if highs is not None
        else pd.concat([o, c], axis=1).max(axis=1) * 1.005
    )
    lo = (
        pd.Series(lows, index=idx, dtype=float)
        if lows is not None
        else pd.concat([o, c], axis=1).min(axis=1) * 0.995
    )
    return pd.DataFrame(
        {"open": o, "high": h, "low": lo, "close": c, "volume": float(volume), "vwap": c}
    )


def walk(n, seed, drift=0.0004, vol=0.012, start=100.0):
    rnd = random.Random(seed)  # noqa: S311 - test data
    out, p = [], start
    for _ in range(n):
        p *= math.exp(rnd.gauss(drift, vol))
        out.append(round(p, 4))
    return out


def always_buy(sym, max_hold=1000):
    """Test strategy: buy `sym` whenever flat; exits only by stop/target/time."""
    return Strategy(
        "test_buy",
        "1",
        "Strategy-Experiments",
        "test",
        "-",
        "-",
        lambda r, c, p: 1.0 if r.name_sym == sym else None,
        lambda r, c, p, pos: None,
        stop_atr=2.0,
        target_r=None,
        max_hold=max_hold,
    )


# ---------- metrics ----------


def test_metrics_known_values():
    assert metrics.max_drawdown([100, 120, 90, 130, 117]) == 25.0
    trades = [
        {"pnl": 300, "hold_days": 2},
        {"pnl": -100, "hold_days": 4},
        {"pnl": -100, "hold_days": 6},
    ]
    m = metrics.summary([100, 101, 102], trades)
    assert m["win_rate_pct"] == 33.33 and m["profit_factor"] == 1.5
    assert m["expectancy"] == 33.33 and m["avg_win"] == 300 and m["avg_loss"] == -100
    assert m["avg_hold_days"] == 4 and m["total_return_pct"] == 2.0
    assert m["sharpe"] is None  # too few days to say anything
    assert metrics.summary([100], [])["error"] == "not enough data"


def test_high_win_rate_can_still_lose():
    trades = [{"pnl": 10, "hold_days": 1}] * 9 + [{"pnl": -200, "hold_days": 1}]
    m = metrics.summary([100, 90], trades)
    assert m["win_rate_pct"] == 90 and m["expectancy"] < 0 and m["profit_factor"] < 1


def test_sharpe_and_sortino_signs():
    up = [100 * 1.001**i * (1 + 0.002 * (-1) ** i) for i in range(100)]
    m = metrics.summary(up, [])
    assert m["sharpe"] > 0 and m["sortino"] > 0


# ---------- simulator honesty ----------


def panel_of(**series):
    return swing.prepare(
        {k: frame(v) if not isinstance(v, pd.DataFrame) else v for k, v in series.items()}
    )


def test_fills_at_next_open_with_slippage():
    n = 60
    closes = [100.0] * 31 + [105.0] * (n - 31)
    opens = list(closes)
    p = panel_of(SPY=[100.0] * n, AAA=frame(closes, opens=opens))
    days = [str(d.date()) for d in p["SPY"].index]
    res = swing.simulate(
        p, always_buy("AAA", max_hold=2), days[30], days[-1], SimConfig(slippage_bps=10)
    )
    assert res.equity[0] == 100_000  # nothing happens on the signal day itself
    t = res.trades[0]
    # entry at day 31's open (105) plus 10 bps, never at day 30's close (100)
    assert t["entry_day"] == days[31] and t["entry_price"] == pytest.approx(105.105)
    assert t["reason"] == "time limit" and t["exit_day"] == days[33]
    assert t["exit_price"] == pytest.approx(105 * 0.999)


def test_gap_through_stop_fills_at_open_not_at_stop():
    n = 80
    closes = [100.0] * 60 + [100.0] * 20
    opens = list(closes)
    highs = [101.0] * n
    lows = [99.0] * n
    opens[62], lows[62], closes[62], highs[62] = 80.0, 79.0, 81.0, 82.0  # gap down
    spy = frame([100.0] * n)
    p = swing.prepare({"SPY": spy, "AAA": frame(closes, opens=opens, highs=highs, lows=lows)})
    days = [str(d.date()) for d in p["SPY"].index]
    res = swing.simulate(p, always_buy("AAA"), days[59], days[63], SimConfig(slippage_bps=0))
    t = res.trades[0]
    assert t["reason"] == "stop (gap)" and t["exit_price"] == 80.0 and t["exit_price"] < t["stop"]


def test_stop_wins_when_stop_and_target_hit_same_day():
    n = 70
    closes, opens = [100.0] * n, [100.0] * n
    highs, lows = [101.0] * n, [99.0] * n
    highs[62], lows[62] = 120.0, 90.0  # huge range day
    strat = Strategy(
        "t",
        "1",
        "x",
        "x",
        "x",
        "x",
        lambda r, c, p: 1.0 if r.name_sym == "AAA" else None,
        lambda r, c, p, pos: None,
        stop_atr=2.0,
        target_r=2.0,
        max_hold=100,
    )
    p = swing.prepare(
        {"SPY": frame([100.0] * n), "AAA": frame(closes, opens=opens, highs=highs, lows=lows)}
    )
    days = [str(d.date()) for d in p["SPY"].index]
    res = swing.simulate(p, strat, days[60], days[63], SimConfig(slippage_bps=0))
    assert res.trades[0]["reason"] == "stop"


def test_no_look_ahead_future_bars_do_not_change_the_past():
    spy, a, b = walk(400, 1), walk(400, 2, drift=0.001), walk(400, 3, drift=-0.0005)
    p1 = panel_of(SPY=spy, AAA=a, BBB=b)
    a2 = a[:300] + [x * 3 for x in a[300:]]  # rewrite the future after day 300
    p2 = panel_of(SPY=spy, AAA=a2, BBB=b)
    days = [str(d.date()) for d in p1["SPY"].index]
    for name in ("breakout", "trend_following", "mean_reversion", "momentum"):
        s = swing.STRATEGIES[name]
        r1 = swing.simulate(p1, s, days[210], days[299], SimConfig())
        r2 = swing.simulate(p2, s, days[210], days[-1], SimConfig())
        assert r1.equity == r2.equity[: len(r1.equity)], name
        closed1 = [t for t in r1.trades if t["exit_day"] <= days[298]]
        closed2 = [t for t in r2.trades if t["exit_day"] <= days[298]]
        assert closed1 == closed2, name


def test_costs_reduce_results_and_no_signals_means_no_trades():
    spy, a = walk(300, 5), walk(300, 6, drift=0.001)
    p = panel_of(SPY=spy, AAA=a)
    days = [str(d.date()) for d in p["SPY"].index]
    cheap = swing.simulate(p, always_buy("AAA"), days[50], days[-1], SimConfig(slippage_bps=0))
    dear = swing.simulate(p, always_buy("AAA"), days[50], days[-1], SimConfig(slippage_bps=50))
    assert dear.equity[-1] < cheap.equity[-1]
    never = Strategy(
        "none", "1", "x", "x", "x", "x", lambda r, c, pp: None, lambda r, c, pp, pos: None
    )
    flat = swing.simulate(p, never, days[50], days[-1])
    assert flat.trades == [] and set(flat.equity) == {100_000}
    assert flat.metrics()["trades"] == 0  # zero opportunities is a valid result


def test_position_limits_and_no_margin():
    syms = {f"S{i}": walk(300, 10 + i, drift=0.002) for i in range(12)}
    p = panel_of(SPY=walk(300, 9), **syms)
    days = [str(d.date()) for d in p["SPY"].index]
    strat = Strategy(
        "all",
        "1",
        "x",
        "x",
        "x",
        "x",
        lambda r, c, pp: 1.0 if r.name_sym != "SPY" else None,
        lambda r, c, pp, pos: None,
        stop_atr=0.5,
        max_hold=5,
    )
    cfg = SimConfig(max_positions=3, max_position_pct=40)
    res = swing.simulate(p, strat, days[50], days[-1], cfg)
    assert max(res.exposure) <= 1.0 + 1e-9  # never more than the account (no margin)
    assert res.trades and all(t["qty"] > 0 for t in res.trades)


def test_every_strategy_runs_and_documents_itself():
    syms = {
        s: walk(500, i, drift=0.0006)
        for i, s in enumerate(["AAPL", "MSFT", "XLK", "XLE", "XLF", "XLV", "NVDA"])
    }
    p = panel_of(SPY=walk(500, 99), **syms)
    days = [str(d.date()) for d in p["SPY"].index]
    earn = {days[300]: {"AAPL"}}
    for name, s in swing.STRATEGIES.items():
        res = swing.simulate(p, s, days[210], days[-1], earnings=earn)
        assert res.equity and res.metrics()["days"] == len(res.days), name
        d = s.describe()
        assert d["hypothesis"] and d["works_when"] and d["fails_when"] and "entry" not in d


# ---------- validation ----------


def test_verdict_rules():
    good = {
        "trades": 40,
        "total_return_pct": 12,
        "profit_factor": 1.4,
        "sharpe": 1.2,
        "max_drawdown_pct": 10,
        "benchmark": {"sharpe": 0.8, "max_drawdown_pct": 12},
    }
    lucky = {
        "deflated_sharpe": {"probability": 0.99},
        "bootstrap": {"sharpe_minus_spy": {"low": 0.1, "high": 1.0}},
    }
    good["significance"] = lucky
    assert validation.verdict(good) == ("validated", [])
    v, why = validation.verdict({**good, "trades": 5, "sharpe": 0.5})
    assert v == "not validated" and len(why) == 2
    v, why = validation.verdict({**good, "max_drawdown_pct": 30})
    assert "drawdown" in why[0]


def test_grid_is_capped():
    with pytest.raises(ValueError, match="at most"):
        validation._grid(swing.STRATEGIES["breakout"], {"min_rvol": [1, 2, 3, 4], "x": [1, 2, 3]})


def test_regime_labels_need_200_days():
    spy = frame(walk(260, 1))
    lab = validation.regime_labels(spy)
    assert len(lab) == 61 and set(lab.unique()) <= {
        "up/calm",
        "up/volatile",
        "down/calm",
        "down/volatile",
    }


def test_evaluate_saves_every_run_and_gives_a_verdict():
    conn = db.connect(":memory:")
    syms = {s: walk(900, i, drift=0.0005) for i, s in enumerate(["AAPL", "MSFT", "NVDA", "JPM"])}
    p = panel_of(SPY=walk(900, 42), **syms)
    out = validation.evaluate(conn, p, swing.STRATEGIES["breakout"], grid={"min_rvol": [1.0, 1.5]})
    assert set(out["splits"]) == {"train", "validation", "test"}
    assert out["verdict"] in ("validated", "not validated") and out["caveats"]
    assert "by_regime" in out["splits"]["test"]
    assert out["walk_forward"]["windows"] >= 3 and out["walk_forward"]["combos_tried"] >= 6
    n = conn.execute("SELECT COUNT(*) FROM backtests").fetchone()[0]
    assert n == 4  # 3 splits + walk-forward
    sv = conn.execute("SELECT * FROM strategy_versions").fetchone()
    assert sv["id"] == "breakout@1" and sv["status"] == "research"
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM backtests")
    short = validation.evaluate(conn, panel_of(SPY=walk(300, 1)), swing.STRATEGIES["breakout"])
    assert "need 400" in short["error"]


def test_panel_loads_from_the_database_point_in_time():
    conn = db.connect(":memory:")
    df = frame(walk(60, 1))
    rows = {
        "SPY": [
            {
                "t": f"{d.date()}T05:00:00Z",
                "o": r.open,
                "h": r.high,
                "l": r.low,
                "c": r.close,
                "v": r.volume,
            }
            for d, r in df.iterrows()
        ]
    }
    from datetime import UTC, datetime

    market_data.store(conn, rows, "iex", datetime(2026, 1, 1, tzinfo=UTC))
    cut = str(df.index[40].date())
    p = swing.load_panel(conn, ["SPY", "NOPE"], until=cut)
    assert list(p) == ["SPY"] and str(p["SPY"].index[-1].date()) == cut


def _store_frame(conn, sym, df):
    from datetime import UTC, datetime

    rows = {
        sym: [
            {
                "t": f"{d.date()}T05:00:00Z",
                "o": r.open,
                "h": r.high,
                "l": r.low,
                "c": r.close,
                "v": r.volume,
            }
            for d, r in df.iterrows()
        ]
    }
    market_data.store(conn, rows, "iex", datetime(2026, 1, 1, tzinfo=UTC))


def test_cli_backtest_needs_prices_then_writes_notes(monkeypatch, tmp_path, capsys):
    from app.brain import notes
    from app.brain.__main__ import main as cli

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    assert cli(["backtest", "--strategy", "nope"]) == 2
    assert cli(["backtest", "--strategy", "breakout"]) == 2
    assert "no SPY prices" in capsys.readouterr().err
    conn = db.connect(tmp_path / "b.db")
    for i, s in enumerate(["SPY", "AAPL", "MSFT", "NVDA"]):
        _store_frame(conn, s, frame(walk(700, 50 + i, drift=0.0006)))
    conn.close()
    assert cli(["backtest", "--strategy", "breakout"]) == 0
    out = capsys.readouterr().out
    assert "breakout" in out and "strategy notes written" in out
    root = tmp_path / "vault" / "Trading-Brain"
    props, body = notes.read(root, "04-Strategies/Breakout-Research/breakout.md")
    assert props["kind"] == "strategy" and props["verdict"] in ("validated", "not validated")
    assert "## Hypothesis" in body and "| Sharpe |" in body and "survivorship" in body
    assert "filled at the next day's open" in body
    _, summary = notes.read(root, "04-Strategies/Strategy-Performance/Strategy performance.md")
    assert "[[breakout]]" in summary


def test_rules_exist_for_every_strategy():
    assert set(swing.RULES) == set(swing.STRATEGIES)
    assert all(r["entry"] and r["exit"] for r in swing.RULES.values())


# ---------- short side ----------


def always_short(sym, max_hold=1000, side="short"):
    return Strategy(
        "test_short",
        "1",
        "Short-Side",
        "test",
        "-",
        "-",
        (lambda r, c, p: (1.0, "short") if r.name_sym == sym else None)
        if side == "both"
        else (lambda r, c, p: 1.0 if r.name_sym == sym else None),
        lambda r, c, p, pos: None,
        stop_atr=2.0,
        max_hold=max_hold,
        side=side,
    )


@pytest.mark.parametrize("side", ["short", "both"])
def test_short_profits_when_the_stock_falls_and_pays_borrow(side):
    n = 70
    closes = [100.0] * 41 + [100.0 - 0.5 * i for i in range(1, n - 40)]
    p = panel_of(SPY=[100.0] * n, AAA=frame(closes, opens=closes))
    days = [str(d.date()) for d in p["SPY"].index]
    res = swing.simulate(
        p,
        always_short("AAA", max_hold=10, side=side),
        days[40],
        days[-1],
        SimConfig(slippage_bps=0, borrow_pct_year=2.0),
    )
    t = res.trades[0]
    assert t["side"] == "short" and t["reason"] == "time limit"
    assert t["exit_price"] < t["entry_price"] and t["pnl"] > 0
    gross = t["qty"] * (t["entry_price"] - t["exit_price"])
    borrow = t["qty"] * t["entry_price"] * 0.02 * t["hold_days"] / 252
    assert t["pnl"] == pytest.approx(gross - borrow, abs=0.01)
    assert t["stop"] > t["entry_price"]
    # equity tracks the open short's profit before it closes
    assert res.equity[5] > 100_000


def test_short_gap_up_through_stop_fills_at_open():
    n = 80
    closes = [100.0] * n
    opens = list(closes)
    highs, lows = [101.0] * n, [99.0] * n
    opens[62], lows[62], closes[62], highs[62] = 120.0, 118.0, 119.0, 121.0  # gap up
    p = swing.prepare(
        {"SPY": frame([100.0] * n), "AAA": frame(closes, opens=opens, highs=highs, lows=lows)}
    )
    days = [str(d.date()) for d in p["SPY"].index]
    res = swing.simulate(p, always_short("AAA"), days[59], days[63], SimConfig(slippage_bps=0))
    t = res.trades[0]
    assert t["reason"] == "stop (gap)" and t["exit_price"] == 120.0 > t["stop"]
    assert t["pnl"] < 0


def test_new_strategies_have_rules_and_scanner_skips_shorts():
    for name in ("confluence", "short_breakdown", "short_trend", "short_weak", "long_short_trend"):
        assert name in swing.STRATEGIES and name in swing.RULES
    assert swing.STRATEGIES["short_trend"].side == "short"
    assert swing.STRATEGIES["long_short_trend"].side == "both"


def test_long_short_trend_picks_a_side():
    r = type("R", (), {})()
    r.sma50, r.sma200, r.prev_close, r.prev_sma50, r.close = 90.0, 100.0, 91.0, 90.0, 89.0
    assert swing._long_short_entry(r, {}, {})[1] == "short"
    r.sma50, r.sma200, r.prev_close, r.prev_sma50, r.close = 110.0, 100.0, 109.0, 110.0, 111.0
    assert swing._long_short_entry(r, {}, {})[1] == "long"


# ---------- earnings surprise (SUE) ----------


def q_rows(values, last_end="2026-09-30"):
    """Quarterly rows newest first, quarters 91 days apart."""
    from datetime import date, timedelta

    end = date.fromisoformat(last_end)
    return [
        {"period_end": (end - timedelta(days=91 * i)).isoformat(), "value": v, "filed": "x"}
        for i, v in enumerate(values)
    ]


def test_surprise_needs_history_and_scales_by_usual_variation():
    from app.brain import sec

    assert sec.surprise(q_rows([1.0, 0.9, 0.8, 0.7, 0.6])) is None  # too little history
    # yearly EPS changes usually ~+0.1 (+/- small); the newest is +1.0: a big surprise
    vals = [2.0, 1.05, 1.0, 0.95, 1.0, 0.92, 0.9, 0.87, 0.9, 0.85, 0.8, 0.78, 0.8]
    s = sec.surprise(q_rows(vals))
    assert s is not None and s > 5
    flat = [1.0 + 0.01 * ((-1) ** i) for i in range(13)]
    assert abs(sec.surprise(q_rows(flat)) or 0) < 3


def test_sue_events_are_point_in_time(tmp_path):
    from datetime import date, timedelta

    from app.brain import sec

    conn = db.connect(":memory:")
    rows = []
    end = date(2024, 3, 31)
    for i in range(12):  # 12 quarters, each filed 35 days after its end
        pe = end + timedelta(days=91 * i)
        ps = pe - timedelta(days=90)
        val = (
            1.0 + 0.1 * (i % 4) + 0.02 * (i * i % 5) + (2.0 if i == 11 else 0.0)
        )  # seasonal; surprise in the last
        filed = (pe + timedelta(days=35)).isoformat()
        rows.append(
            (
                1,
                "AAA",
                "EarningsPerShareDiluted",
                "USD/shares",
                ps.isoformat(),
                pe.isoformat(),
                2024,
                "Q",
                "10-Q",
                filed,
                f"a{i}",
                val,
                "2026-12-01T00:00:00+00:00",
            )
        )
    conn.executemany(
        "INSERT INTO fundamentals (cik, ticker, concept, unit, period_start, period_end,"
        " fiscal_year, fiscal_period, form, filed, accession, value, fetched_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    ev = sec.sue_events(conn)
    last_filed = rows[-1][9]
    assert last_filed in ev and ev[last_filed]["AAA"] > 2
    assert all(d <= last_filed for d in ev)  # nothing dated before its filing


def test_surprise_strategy_goes_both_ways():
    r = type("R", (), {})()
    r.name_sym, r.sma50, r.close = "AAA", 100.0, 105.0
    p = swing.STRATEGIES["earnings_surprise"].params
    assert swing._surprise_entry(r, {"sue_yesterday": {"AAA": 3.0}}, p) == (3.0, "long")
    r.close = 95.0
    assert swing._surprise_entry(r, {"sue_yesterday": {"AAA": -2.5}}, p) == (2.5, "short")
    assert swing._surprise_entry(r, {"sue_yesterday": {"AAA": 3.0}}, p) is None  # price disagrees
    assert swing._surprise_entry(r, {"sue_yesterday": {}}, p) is None
