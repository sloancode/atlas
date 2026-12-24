"""Several strategies at once: scoring, pausing, budgets, and the two new signal types."""

import dataclasses
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from app.services.trading import cli, strategies
from app.services.trading.config import DEFAULT
from app.services.trading.learning import Trade
from app.services.trading.planner import (
    ClosedOrder,
    NewsScore,
    Position,
    Snapshot,
    State,
    evaluate_more,
    make_plan,
)

NOW = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)  # Monday 11 AM ET


def trades(kind, rets, days_ago=1):
    closed = (NOW - timedelta(days=days_ago)).isoformat()
    return [
        Trade(f"S{i}", kind, "long", 100, 100 + r, r, closed, closed) for i, r in enumerate(rets)
    ]


def test_new_strategy_trades_half_size_while_learning():
    a = strategies.allocate(trades("rl", [1, 2]), DEFAULT, NOW)
    assert a["rl"].status == "learning" and a["rl"].mult == 0.5
    assert a["fs"].status == "learning" and a["fs"].trades == 0


def test_winners_get_full_size_and_a_bigger_budget_than_losers():
    a = strategies.allocate(trades("nl", [3] * 6) + trades("ms", [-1] * 6), DEFAULT, NOW)
    assert a["nl"].status == "active" and a["nl"].mult == 1.0
    assert a["ms"].mult == 0.5  # 1 + (-1)/2
    assert a["nl"].cap_pct > a["ms"].cap_pct
    assert all(a[k].cap_pct <= DEFAULT.max_gross_pct * 0.6 for k in strategies.STOCK_KINDS)
    assert all(a[k].cap_pct >= DEFAULT.max_gross_pct * 0.15 for k in strategies.STOCK_KINDS)
    assert a["cb"].cap_pct is None  # crypto keeps its own limits


def test_a_losing_strategy_is_paused_then_put_on_probation():
    bad = [-2, -2, -2, 1, -2, -2, -2, 1, -2, -2]  # avg -1.2%, profit factor 0.13
    paused = strategies.allocate(trades("ms", bad, days_ago=1), DEFAULT, NOW)["ms"]
    assert paused.status == "paused" and paused.mult == 0 and paused.cap_pct == 0
    later = strategies.allocate(trades("ms", bad, days_ago=10), DEFAULT, NOW)["ms"]
    assert later.status == "probation" and later.mult == DEFAULT.alloc_min_mult


def test_live_rules_trade_a_losing_strategy_small_instead_of_pausing():
    # Owner's choice 2026-12-07: with only news-buys switched on, a full pause idles the bot.
    from app.services.trading.config import LIVE

    bad = [-2, -2, -2, 1, -2, -2, -2, 1, -2, -2]
    a = strategies.allocate(trades("nl", bad, days_ago=1), LIVE, NOW)["nl"]
    assert a.status == "reduced" and a.mult == 0.25 and a.cap_pct > 0


def daily(close=100.0, n=25):
    return pd.DataFrame(
        {"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1e6},
        index=range(n),
    )


def uptrend():
    d = daily()
    d["close"] = [90 + i for i in range(25)]  # last close 114, 20-day average ~104.5
    return d


def test_dip_buy_signal_needs_uptrend_and_bounce():
    snap = Snapshot(last=110.0, prev_close=114.0, open=112.0, vwap=109.0, volume=8e5)
    sig, _ = evaluate_more("AAA", snap, uptrend(), None, 0.5, DEFAULT)
    assert sig.kind == "rl" and sig.direction == "long" and sig.target_r == 1.5
    no_bounce = Snapshot(last=110.0, prev_close=114.0, open=112.0, vwap=111.0, volume=8e5)
    assert evaluate_more("AAA", no_bounce, uptrend(), None, 0.5, DEFAULT)[0] is None
    assert evaluate_more("AAA", snap, daily(120), None, 0.5, DEFAULT)[0] is None  # no uptrend
    bad_news = NewsScore(-1, "probe")
    assert evaluate_more("AAA", snap, uptrend(), bad_news, 0.5, DEFAULT)[0] is None


def test_fade_short_needs_no_news_and_a_fade():
    snap = Snapshot(last=103.0, prev_close=100.0, open=106.0, vwap=104.0, volume=1e6)
    sig, _ = evaluate_more("BBB", snap, daily(), None, 0.5, DEFAULT)
    assert sig.kind == "fs" and sig.direction == "short"
    assert evaluate_more("BBB", snap, daily(), NewsScore(1, "deal"), 0.5, DEFAULT)[0] is None
    holding = Snapshot(last=107.0, prev_close=100.0, open=106.0, vwap=104.0, volume=1e6)
    assert evaluate_more("BBB", holding, daily(), None, 0.5, DEFAULT)[0] is None


def base_state(**kw):
    d = dict(
        now=NOW,
        equity=100_000.0,
        last_equity=100_000.0,
        buying_power=200_000.0,
        account_is_paper=True,
        shorting_enabled=True,
        positions=[],
        open_orders=[],
        closed_orders=[],
        equity_history=[],
    )
    d.update(kw)
    return State(**d)


def test_planner_places_a_dip_buy_tagged_rl_with_closer_target():
    snap = Snapshot(last=110.0, prev_close=114.0, open=112.0, vwap=109.0, volume=8e5)
    plan = make_plan(base_state(snapshots={"AAA": snap}, daily={"AAA": uptrend()}))
    a = plan.actions[0]
    assert a.client_order_id.startswith("atlasn-entry-rl-AAA-")
    dist = a.limit_price or (110.0 - a.stop_loss_stop_price)
    assert abs((a.take_profit_limit_price - 110.0) - 1.5 * dist) < 0.02


def momentum_snap():
    return Snapshot(last=106.0, prev_close=100.0, open=102.0, vwap=104.0, volume=1e6)


def test_paused_strategy_places_nothing():
    st = base_state(
        snapshots={"AAA": momentum_snap()},
        daily={"AAA": daily()},
        size_mult={"ml": 0.0},
        allocation={"ml": {"mult": 0.0, "cap_pct": 0.0, "note": "losing"}},
    )
    plan = make_plan(st)
    assert not plan.actions
    assert any("strategy paused" in s["reason"] for s in plan.skipped)


def test_strategy_budget_limits_size():
    held = Position("HELD", 300, 100.0, 100.0)  # $30k already in momentum-long
    opened = ClosedOrder("HELD", "buy", NOW - timedelta(hours=1), "atlasn-entry-ml-HELD-x")
    st = base_state(
        positions=[held],
        closed_orders=[opened],
        snapshots={"AAA": momentum_snap()},
        daily={"AAA": daily()},
        allocation={"ml": {"mult": 1.0, "cap_pct": 40.0}},
    )
    a = make_plan(st).actions[-1]
    assert a.symbol == "AAA" and a.qty == 94  # ($40k cap - $30k) / $106
    full = make_plan(base_state(snapshots={"AAA": momentum_snap()}, daily={"AAA": daily()}))
    assert full.actions[0].qty > 94


def test_cli_fills_allocation_and_halves_unproven_strategies():
    st, _ = cli.state_from_responses(
        account={"account_number": "PA1", "equity": "100000", "cash": "1"},
        positions=[],
        open_orders=[],
        closed_orders=[],
        history=None,
        now=NOW,
        paper=True,
    )
    assert st.allocation["rl"]["status"] == "learning" and st.size_mult["nl"] == 0.5


def test_only_switched_on_strategies_share_the_budget():
    from dataclasses import replace

    from app.services.trading.config import LIVE

    a = strategies.allocate(trades("nl", [-1] * 6), LIVE, NOW)
    assert a["nl"].cap_pct == LIVE.max_gross_pct * LIVE.alloc_max_cap_share  # 90% of equity
    assert all(a[k].cap_pct == 0.0 for k in strategies.STOCK_KINDS if k != "nl")
    old = strategies.allocate(trades("nl", [-1] * 6), replace(LIVE, budget_live_only=False), NOW)
    assert old["nl"].cap_pct < a["nl"].cap_pct  # the 2026-12-03 bug: 1-share buys


def test_cli_uses_the_given_rules_for_budgets():
    st, _ = cli.state_from_responses(
        account={"account_number": "PA1", "equity": "100000", "cash": "1"},
        positions=[],
        open_orders=[],
        closed_orders=[],
        history=None,
        now=NOW,
        paper=True,
    )
    assert st.allocation["ms"]["cap_pct"] == 0.0 and st.allocation["nl"]["cap_pct"] > 0
    st, _ = cli.state_from_responses(
        account={"account_number": "PA1", "equity": "100000", "cash": "1"},
        positions=[],
        open_orders=[],
        closed_orders=[],
        history=None,
        now=NOW,
        paper=True,
        cfg=DEFAULT,
    )
    assert st.allocation["ms"]["cap_pct"] > 0


def test_leftover_from_a_switched_off_strategy_is_closed():
    from app.services.trading.config import LIVE

    short = Position("OLD", 100, 50.0, 50.0, side="short")
    opened = ClosedOrder("OLD", "sell", NOW - timedelta(hours=20), "atlasn-entry-ns-OLD-x")
    keep = Position("NEW", 10, 50.0, 50.0)
    opened2 = ClosedOrder("NEW", "buy", NOW - timedelta(hours=20), "atlasn-entry-nl-NEW-x")
    st = base_state(positions=[short, keep], closed_orders=[opened, opened2])
    acts = make_plan(st, LIVE).actions
    assert any(a.action == "cover" and a.symbol == "OLD" for a in acts)
    assert not any(a.action in ("sell", "cover") and a.symbol == "NEW" for a in acts)
    # older rules (every strategy on) leave it alone
    assert not any(a.action == "cover" for a in make_plan(st, DEFAULT).actions)


def test_soft_brakes_shrink_new_trades_after_a_bad_day_instead_of_stopping():
    import dataclasses

    snaps, bars = {"AAA": momentum_snap()}, {"AAA": daily()}
    hard = make_plan(base_state(snapshots=snaps, daily=bars, last_equity=105_000.0))  # -4.8%
    assert not hard.actions
    soft_cfg = dataclasses.replace(DEFAULT, soft_risk_brakes=True, alloc_pause_mult=0.25)
    normal = make_plan(base_state(snapshots=snaps, daily=bars), soft_cfg).actions[-1]
    braked = make_plan(
        base_state(snapshots=snaps, daily=bars, last_equity=105_000.0), soft_cfg
    ).actions[-1]
    assert braked.symbol == "AAA" and 0 < braked.qty < normal.qty


def test_size_grows_back_slowly_after_a_losing_streak():
    # Dec 17 2026: news buys went from 1/4 to full size within a day, then lost about $1,000.
    from app.services.trading.config import LIVE

    losing = [-2] * 10
    a = strategies.allocate(trades("nl", losing), LIVE, NOW)["nl"]
    assert a.mult == LIVE.alloc_min_mult
    # Ten good trades push the last-20 average well above zero: size steps up, not straight to 1x.
    wins = losing + [4] * 10
    after = strategies.allocate(trades("nl", wins), LIVE, NOW)["nl"]
    assert LIVE.alloc_min_mult < after.mult <= LIVE.alloc_min_mult + 10 * LIVE.alloc_step_up
    assert "stepping up" in after.note
    assert strategies.allocate(trades("nl", wins), DEFAULT, NOW)["nl"].mult == 1.0
    # A strategy that keeps winning does get back to full size.
    longer = strategies.allocate(trades("nl", wins + [4] * 20), LIVE, NOW)["nl"]
    assert longer.mult == 1.0


def test_size_still_drops_at_once_when_a_strategy_starts_losing():
    from app.services.trading.config import LIVE

    good = strategies.allocate(trades("nl", [2] * 30), LIVE, NOW)["nl"]
    bad = strategies.allocate(trades("nl", [2] * 30 + [-6] * 10), LIVE, NOW)["nl"]
    assert good.mult == 1.0 and bad.mult == LIVE.alloc_min_mult


def test_two_lucky_wins_raise_the_live_size_only_a_little():
    from app.services.trading.config import LIVE

    lucky = [-1] * 18 + [18, 16]  # average +0.8%, but -1% without the two big winners
    assert strategies.allocate(trades("nl", lucky), DEFAULT, NOW)["nl"].mult == 1.0
    a = strategies.allocate(trades("nl", lucky), LIVE, NOW)["nl"]
    assert a.mult == pytest.approx(LIVE.alloc_min_mult + 2 * LIVE.alloc_step_up)
    # The stricter rule (live only on 2026-12-23) still works when it is switched on.
    strict = dataclasses.replace(LIVE, alloc_ignore_best=2)
    a = strategies.allocate(trades("nl", lucky), strict, NOW)["nl"]
    assert a.mult == LIVE.alloc_min_mult and a.status == "reduced"
    assert a.avg_ret_pct == 0.8  # the reported record stays the real one
    assert "without its best 2" in a.note


def test_live_rules_do_not_open_crypto_breakouts():
    from app.services.trading.config import LIVE

    # Owner, 2026-12-23: 5 of 28 breakout buys rose. Good-news crypto buys stay on.
    assert LIVE.entry_kinds == frozenset({"nl", "cn"})
