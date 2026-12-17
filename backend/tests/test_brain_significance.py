"""Multiple-testing guard: deflated Sharpe, trial ledger, paired bootstrap, Monte Carlo."""

import json
import random

from app.brain import db, significance, swing, validation
from tests.test_brain_backtest import panel_of, walk

PASSING = {
    "ledger": {"trials": 3, "strategy_versions": 3},
    "deflated_sharpe": {"probability": 0.99, "luck_hurdle_sharpe": 0.5},
    "bootstrap": {
        "sharpe_minus_spy": {"low": 0.1, "mid": 0.6, "high": 1.2, "share_above_zero": 0.99}
    },
}


def noise(n, seed, mean=0.0, sd=0.01):
    rnd = random.Random(seed)  # noqa: S311 - test data
    return [rnd.gauss(mean, sd) for _ in range(n)]


def test_luck_hurdle_grows_with_tries():
    assert significance.expected_max_sharpe(1, 0.5) == 0
    assert significance.expected_max_sharpe(20, None) == 0
    h10, h100 = (significance.expected_max_sharpe(n, 0.5) for n in (10, 100))
    assert 0 < h10 < h100


def test_deflated_sharpe_punishes_many_tries():
    rets = noise(500, 1, mean=0.0008)
    one = significance.deflated_sharpe(rets, 1, None)
    many = significance.deflated_sharpe(rets, 500, 1.0)
    assert one["probability"] > many["probability"]
    assert many["luck_hurdle_sharpe"] > one["luck_hurdle_sharpe"] == 0
    assert significance.deflated_sharpe([0.0] * 100, 5, 1)["probability"] is None
    assert significance.deflated_sharpe(rets[:10], 1, None)["probability"] is None


def test_bootstrap_is_paired_and_repeatable():
    bench = noise(400, 2, mean=0.0003)
    better = [b + 0.002 for b in bench]  # same days, always a bit better
    a = significance.bootstrap(better, bench, reps=300)
    assert a == significance.bootstrap(better, bench, reps=300)
    assert a["sharpe_minus_spy"]["low"] > 0 and a["sharpe_minus_spy"]["share_above_zero"] == 1
    mc = a["monte_carlo"]
    assert mc["return_pct"]["p5"] <= mc["return_pct"]["p50"] <= mc["return_pct"]["p95"]
    assert 0 <= mc["max_drawdown_pct"]["p50"] <= mc["max_drawdown_pct"]["p95"]
    worse = significance.bootstrap([b - 0.002 for b in bench], bench, reps=300)
    assert worse["sharpe_minus_spy"]["high"] < 0
    assert "error" in significance.bootstrap(bench[:20], bench[:20])


def test_reasons():
    assert significance.reasons(PASSING) == []
    assert "re-run" in significance.reasons(None)[0]
    low = {**PASSING, "deflated_sharpe": {"probability": 0.4, "luck_hurdle_sharpe": 1.1}}
    assert "could be luck after 3 tries" in significance.reasons(low)[0]
    weak = {**PASSING, "bootstrap": {"sharpe_minus_spy": {"low": -0.2, "high": 0.9}}}
    assert "not reliable" in significance.reasons(weak)[0]


def test_verdict_needs_the_luck_check():
    good = {
        "trades": 40,
        "total_return_pct": 12,
        "profit_factor": 1.4,
        "sharpe": 1.2,
        "max_drawdown_pct": 10,
        "benchmark": {"sharpe": 0.8, "max_drawdown_pct": 12},
    }
    assert validation.verdict({**good, "significance": PASSING}) == ("validated", [])
    v, why = validation.verdict(good)
    assert v == "not validated" and "multiple-testing" in why[0]


def test_ledger_counts_every_version_and_its_grid():
    conn = db.connect(":memory:")
    assert significance.ledger(conn)["trials"] == 1
    strat = swing.STRATEGIES["breakout"]
    validation.save(
        conn, strat, "test", "2024-01-01", "2024-06-01", {"sharpe": 0.4}, swing.SimConfig()
    )
    validation.save(
        conn,
        strat,
        "walk_forward",
        "2024-01-01",
        "2024-06-01",
        {},
        swing.SimConfig(),
        {"grid": {"a": [1, 2], "b": [1, 2, 3]}},
    )
    led = significance.ledger(conn, "momentum@1", 1.0)
    assert led["strategy_versions"] == 2 and led["trials"] == 7  # 6 grid runs + 1
    assert led["sharpe_variance"] > 0


def test_evaluate_stores_the_luck_check_and_notes_show_it():
    conn = db.connect(":memory:")
    syms = {s: walk(900, i, drift=0.0005) for i, s in enumerate(["AAPL", "MSFT", "NVDA", "JPM"])}
    p = panel_of(SPY=walk(900, 42), **syms)
    out = validation.evaluate(conn, p, swing.STRATEGIES["breakout"], grid={"min_rvol": [1.0, 1.5]})
    sig = out["splits"]["test"]["significance"]
    assert sig["ledger"]["trials"] == 2
    assert "deflated_sharpe" in sig and "bootstrap" in sig
    stored = conn.execute("SELECT metrics FROM backtests WHERE split='test'").fetchone()[0]
    assert "significance" in json.loads(stored)
    from app.brain import notes

    _, body = notes.strategy_note(swing.STRATEGIES["breakout"].describe(), {}, out, db.utcnow())
    assert "## Luck check" in body


def test_promotion_stress_runs_are_not_new_tries():
    conn = db.connect(":memory:")
    strat = swing.STRATEGIES["breakout"]
    validation.save(
        conn, strat, "test", "2024-01-01", "2024-06-01", {"sharpe": 0.4}, swing.SimConfig()
    )
    validation.save(
        conn,
        strat,
        "test",
        "2024-01-01",
        "2024-06-01",
        {"sharpe": -2.0},
        swing.SimConfig(),
        note="promotion: x3 slip",
    )
    (t,) = significance.trials(conn)
    assert t["sharpe"] == 0.4 and t["grid"] == 1
