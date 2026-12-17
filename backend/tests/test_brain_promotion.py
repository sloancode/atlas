"""Strategy promotion: stage order, stored history, robustness runs, paper record, approval."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from app.brain import db, notes, promotion, swing, validation
from tests.test_brain_journal import frame, put

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)
MOM = swing.STRATEGIES["momentum"]
SPY_BENCH = {"total_return_pct": 8.0, "max_drawdown_pct": 10.0, "sharpe": 0.6}


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


LUCK_CHECK_PASSED = {
    "ledger": {"trials": 15, "strategy_versions": 15},
    "deflated_sharpe": {"probability": 0.98, "luck_hurdle_sharpe": 0.9},
    "bootstrap": {"sharpe_minus_spy": {"low": 0.05, "high": 0.9, "share_above_zero": 0.98}},
}


def store(conn, strat=MOM, split="test", **m):
    base = {
        "total_return_pct": 15.0,
        "sharpe": 1.0,
        "trades": 80,
        "profit_factor": 1.4,
        "max_drawdown_pct": 9.0,
        "benchmark": SPY_BENCH,
        "by_regime": {
            "up/calm": {"days": 100, "annualized_pct": 20.0},
            "down/volatile": {"days": 40, "annualized_pct": -5.0},
        },
        "significance": LUCK_CHECK_PASSED,
    }
    base.update(m)
    extra = None
    if split == "walk_forward":
        extra = {"windows": [{"test_return_pct": r} for r in (3, 2, -1, 4, 1)]}
        base["benchmark"] = {"total_return_pct": 5.0, "sharpe": 0.6}
    validation.save(
        conn, strat, split, "2025-01-01", "2026-01-01", base, swing.SimConfig(), extra, NOW
    )


def good_backtests(conn, strat=MOM):
    store(conn, strat, "train")
    store(conn, strat, "test")
    store(conn, strat, "walk_forward")


class FakeSim:
    """Stands in for swing.simulate: returns chosen metrics per slippage or setting."""

    def __init__(self, bad=None):
        self.bad = bad or set()
        self.calls = []

    def __call__(self, panel, strat, a, b, cfg, earnings, sue=None):
        key = f"slip{int(cfg.slippage_bps)}"
        for k, v in strat.params.items():
            if v != MOM.params.get(k):
                key = f"{k}={v}"
        if strat.stop_atr != MOM.stop_atr:
            key = f"stop_atr={strat.stop_atr}"
        self.calls.append(key)
        ret = -2.0 if key in self.bad else 6.0
        return SimpleNamespace(
            metrics=lambda: {
                "total_return_pct": ret,
                "sharpe": 0.8,
                "profit_factor": 1.2,
                "trades": 70,
            }
        )


def load():
    return {}, {}, None


def stages(res):
    return [(s["stage"], s["outcome"]) for s in res["stages"]]


def test_without_backtests_it_waits_at_stage_2(conn):
    res = promotion.assess(conn, MOM, None, NOW)
    assert stages(res) == [("idea", "passed"), ("backtest", "waiting")]
    assert res["stage"] == "backtest" and "brain backtest" in res["reasons"][0]


def test_losing_in_sample_fails_stage_2(conn):
    store(conn, MOM, "train", total_return_pct=-3.0)
    res = promotion.assess(conn, MOM, None, NOW)
    assert stages(res)[-1] == ("backtest", "failed")
    assert "lost money in sample" in res["reasons"][0]


def test_out_of_sample_failure_skips_the_extra_runs(conn, monkeypatch):
    store(conn, MOM, "train")
    store(conn, MOM, "test", sharpe=0.3, trades=12)
    store(conn, MOM, "walk_forward")
    sim = FakeSim()
    monkeypatch.setattr(swing, "simulate", sim)
    calls = []
    res = promotion.assess(conn, MOM, lambda: calls.append(1) or load(), NOW)
    assert stages(res)[-1] == ("robustness", "failed")
    assert any("out-of-sample trades" in r for r in res["reasons"])
    assert any("below buy-and-hold" in r for r in res["reasons"])
    assert calls == [] and sim.calls == []


def test_robustness_waits_for_its_runs_then_passes(conn, monkeypatch):
    good_backtests(conn)
    res = promotion.assess(conn, MOM, None, NOW)
    assert stages(res)[-1] == ("robustness", "waiting")
    sim = FakeSim()
    monkeypatch.setattr(swing, "simulate", sim)
    res = promotion.assess(conn, MOM, load, NOW)
    assert ("robustness", "passed") in stages(res)
    assert stages(res)[-1] == ("paper", "waiting")  # no scanner matches recorded yet
    assert set(sim.calls) == {
        "slip20",
        "slip30",
        "top_pct=0.675",
        "top_pct=1.125",
        "stop_atr=2.25",
        "stop_atr=3.75",
    }
    # the extra runs are saved but never mistaken for the strategy's own backtests
    assert promotion._latest_backtests(conn, MOM)["test"]["metrics"]["sharpe"] == 1.0  # noqa: SLF001
    n = conn.execute("SELECT COUNT(*) FROM backtests WHERE note LIKE 'promotion:%'").fetchone()[0]
    assert n == 6


def test_double_slippage_and_fragile_settings_fail(conn, monkeypatch):
    good_backtests(conn)
    monkeypatch.setattr(swing, "simulate", FakeSim({"slip20", "stop_atr=2.25"}))
    res = promotion.assess(conn, MOM, load, NOW)
    assert stages(res)[-1] == ("robustness", "failed")
    assert "does not survive double slippage" in res["reasons"]
    assert any("stop_atr=2.25" in r for r in res["reasons"])


def test_unstable_walk_forward_fails(conn):
    store(conn, MOM, "train")
    store(conn, MOM, "test")
    validation.save(
        conn,
        MOM,
        "walk_forward",
        "2025-01-01",
        "2026-01-01",
        {"total_return_pct": 4.0, "sharpe": 0.9, "benchmark": {"sharpe": 0.6}},
        swing.SimConfig(),
        {"windows": [{"test_return_pct": r} for r in (9, -1, -1, -2, 1)]},
        NOW,
    )
    res = promotion.assess(conn, MOM, load, NOW)
    assert any("2 of 5 walk-forward windows" in r for r in res["reasons"])


def add_paper(conn, n=35, ret=1.5, start="2026-02-02"):
    days = pd.bdate_range(start=start, periods=n)
    with conn:
        for i, d in enumerate(days):
            fid = f"f:scan:{d.date()}:T{i}:momentum:h20"
            exit_day = (d + pd.tseries.offsets.BDay(20)).date()
            conn.execute(
                "INSERT INTO forecasts (id, created_at, source, ticker, strategy, direction,"
                " horizon_days, due_at, reference_price, reference_day, actionable,"
                " model_version, data_timestamp) VALUES (?, ?, 'scan', ?, 'momentum', 'up',"
                " 20, ?, 100, ?, 0, 'scanner-rules-v1', ?)",
                (
                    fid,
                    f"{d.date()}T22:00:00Z",
                    f"T{i}",
                    str(exit_day),
                    str(d.date()),
                    str(d.date()),
                ),
            )
            conn.execute(
                "INSERT INTO forecast_outcomes (forecast_id, scored_at, exit_day,"
                " actual_return_pct, direction_hit, trade_return_pct) VALUES (?, ?, ?, ?, 1, ?)",
                (fid, "2026-06-01T22:00:00Z", str(exit_day), ret + 0.2, ret),
            )


def test_paper_stage_needs_30_trades_and_60_days(conn, monkeypatch):
    good_backtests(conn)
    monkeypatch.setattr(swing, "simulate", FakeSim())
    put(conn, "SPY", frame([100.0] * 200))  # flat SPY: every paper trade beats it
    add_paper(conn, n=10)
    res = promotion.assess(conn, MOM, load, NOW)
    assert stages(res)[-1] == ("paper", "waiting")
    assert "10 of 30 paper trades" in res["reasons"][0]


def test_full_path_to_owner_approval_and_lapse(conn, monkeypatch):
    good_backtests(conn)
    store(conn, swing.STRATEGIES["breakout"], "test", sharpe=0.4)  # a competitor
    monkeypatch.setattr(swing, "simulate", FakeSim())
    put(conn, "SPY", frame([100.0] * 200))
    add_paper(conn)
    # approval before the review passes is refused
    assert not promotion.approve(conn, MOM, "Sloan")["ok"]
    res = promotion.assess(conn, MOM, load, NOW)
    assert stages(res)[-2:] == [("paper", "passed"), ("promotion_review", "passed")]
    assert res["stage"] == "promotion_review" and res["approved_by"] is None
    rec = promotion.paper_record(conn, "momentum")
    assert rec["scored"] == 35 and rec["avg_trade_pct"] == 1.5 and rec["avg_vs_spy_pct"] == 1.5
    assert not promotion.approve(conn, MOM, "")["ok"]  # must say who
    out = promotion.approve(conn, MOM, "Sloan", NOW)
    assert out["ok"] and out["stage"] == "approved" and out["approved_by"] == "owner:Sloan"
    # a later assessment that no longer passes keeps the record but reports the lapse
    store(conn, MOM, "test", sharpe=0.2)
    res = promotion.assess(conn, MOM, load, NOW)
    assert res["stage"] == "robustness" and "approved by owner:Sloan" in res["approval_lapsed"]


def test_review_fails_below_competitors(conn, monkeypatch):
    good_backtests(conn)
    for name in ("breakout", "pullback", "trend_following"):
        store(conn, swing.STRATEGIES[name], "test", sharpe=1.5)
    monkeypatch.setattr(swing, "simulate", FakeSim())
    put(conn, "SPY", frame([100.0] * 200))
    add_paper(conn)
    res = promotion.assess(conn, MOM, load, NOW)
    assert stages(res)[-1] == ("promotion_review", "failed")
    assert "median" in res["reasons"][0]


def test_history_is_append_only_and_only_owners_approve(conn):
    promotion.assess(conn, MOM, None, NOW)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE strategy_stages SET outcome = 'passed'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO strategy_stages (at, run_id, strategy, version, stage, outcome,"
            " decided_by) VALUES ('x', 'r', 'momentum', '1', 'approved', 'passed', 'system')"
        )
    assert promotion.history(conn, "momentum")[0]["stage"] == "backtest"


def test_board_note(conn, tmp_path):
    root = tmp_path / "Trading-Brain"
    _, body = promotion.board(conn, NOW)
    assert "No assessments yet" in body and "| momentum | not assessed |" in body
    promotion.assess(conn, MOM, None, NOW)
    rel = promotion.write_board(root, conn, NOW)
    props, body = notes.read(root, rel)
    assert "| momentum | 2 Initial backtest | waiting |" in body
    assert props["kind"] == "dashboard" and props["not_assessed"] == len(swing.STRATEGIES) - 1
