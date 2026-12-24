import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.services.trading import cli
from app.services.trading.config import LIVE, BotConfig
from app.services.trading.planner import (
    Asset,
    ClosedOrder,
    NewsScore,
    OpenOrder,
    PlannerError,
    Position,
    Snapshot,
    State,
    make_plan,
)

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 11, 0, tzinfo=ET)
CFG = BotConfig()


def daily(n: int = 25, close: float = 100.0, vol: float = 1_000_000) -> pd.DataFrame:
    # high-low range 2 every day -> ATR(14) = 2
    return pd.DataFrame(
        {"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": vol},
        index=range(n),
    )


def up_snap(**kw) -> Snapshot:  # 5/5 long checks
    base = dict(last=106.0, prev_close=100.0, open=102.0, vwap=104.0, volume=1_000_000)
    base.update(kw)
    return Snapshot(**base)


def down_snap(**kw) -> Snapshot:  # 5/5 short checks
    base = dict(last=94.0, prev_close=100.0, open=98.0, vwap=96.0, volume=1_000_000)
    base.update(kw)
    return Snapshot(**base)


def state(snaps=None, **kw) -> State:
    snaps = snaps or {}
    base = dict(
        now=NOW,
        equity=100_000.0,
        last_equity=100_000.0,
        buying_power=200_000.0,
        account_is_paper=True,
        shorting_enabled=True,
        positions=[],
        open_orders=[],
        closed_orders=[],
        equity_history=[100_000.0],
        snapshots=snaps,
        daily={s: daily() for s in snaps},
        news={},
        assets={},
    )
    base.update(kw)
    return State(**base)


def acts(plan, kind=None):
    return [a for a in plan.actions if kind is None or a.action == kind]


def reason(plan, sym):
    return next(s["reason"] for s in plan.skipped if s["symbol"] == sym)


def test_momentum_long_bracket_sized_by_risk_and_position_cap():
    plan = make_plan(state({"AAA": up_snap()}))
    [a] = acts(plan, "buy")
    # stop distance = max(0.5 x ATR 2, 1.5% of 106) = 1.59; 1% risk -> 628 sh, 25% cap -> 235 sh
    assert a.qty == 235 and a.side == "buy" and a.order_class == "bracket"
    assert a.type == "market" and a.time_in_force == "gtc"
    assert a.stop_loss_stop_price == 104.41 and a.take_profit_limit_price == 109.18
    assert a.client_order_id == "atlasn-entry-ml-AAA-20261130-1100"
    assert "momentum" in a.reason


def test_bad_news_short_needs_easy_to_borrow():
    snaps = {"BAD": down_snap(last=95.0), "HTB": down_snap(last=95.0)}
    news = {"BAD": NewsScore(-2, "guidance cut"), "HTB": NewsScore(-2, "probe")}
    assets = {"BAD": Asset(True, True, True), "HTB": Asset(True, True, False)}
    plan = make_plan(state(snaps, news=news, assets=assets))
    [a] = acts(plan, "short")
    assert a.symbol == "BAD" and a.side == "sell"
    assert a.stop_loss_stop_price > 95 > a.take_profit_limit_price
    assert "guidance cut" in a.reason
    assert "easy to borrow" in reason(plan, "HTB")


def test_shorting_off_at_broker_blocks_shorts():
    plan = make_plan(
        state({"BAD": down_snap()}, shorting_enabled=False, assets={"BAD": Asset(True, True, True)})
    )
    assert acts(plan, "short") == [] and "shorting is off" in reason(plan, "BAD")


def test_news_needs_price_confirmation_and_no_news_needs_full_momentum():
    snaps = {"GOOD": down_snap(), "MEH": up_snap(prev_close=105.0)}  # MEH: 4/5, up <2%
    plan = make_plan(state(snaps, news={"GOOD": NewsScore(2, "beat")}))
    assert acts(plan) == []
    assert "not confirming" in reason(plan, "GOOD")
    assert "momentum 4/5" in reason(plan, "MEH")


def test_good_news_with_three_checks_buys_and_ranks_first():
    # 3/5: above VWAP, above open, volume; not up 2%, no breakout
    weak = up_snap(last=100.5, prev_close=100.0, open=100.2, vwap=100.3)
    plan = make_plan(state({"NEWS": weak, "MOMO": up_snap()}, news={"NEWS": NewsScore(2, "")}))
    assert [a.symbol for a in acts(plan, "buy")] == ["NEWS", "MOMO"]  # 2*2+3 > 5


def test_filters_price_and_liquidity():
    snaps = {"PENNY": up_snap(last=4.0), "THIN": up_snap()}
    st = state(snaps)
    st.daily["THIN"] = daily(vol=5_000)
    plan = make_plan(st)
    assert "under $5" in reason(plan, "PENNY") and "thinly" in reason(plan, "THIN")


@pytest.mark.parametrize(
    "kw,text",
    [
        (dict(last_equity=104_000.0), "today (cap 3%)"),
        (dict(equity_history=[120_000.0]), "below peak"),
        (dict(now=NOW.replace(hour=15, minute=40)), "outside entry hours"),
        (dict(now=NOW.replace(hour=9, minute=35)), "outside entry hours"),
        (dict(equity=20_000.0, last_equity=20_000.0, equity_history=[]), "day-trading rule"),
    ],
)
def test_guardrails_block_new_trades(kw, text):
    plan = make_plan(state({"AAA": up_snap(volume=3_000_000)}, **kw))
    assert acts(plan, "buy") == []
    assert text in reason(plan, "AAA") and text in plan.summary["new_trades_blocked"]


def test_gross_exposure_cap_limits_size():
    held = [Position("ZZZ", 1400, 100.0, 100.0, "long")]  # 140% gross already
    stop = OpenOrder("s1", "ZZZ", "sell", "stop", 1400, 95.0)
    plan = make_plan(state({"AAA": up_snap()}, positions=held, open_orders=[stop]))
    [a] = acts(plan, "buy")
    assert a.qty == 94  # 10k room / 106


def test_max_positions_and_daily_trade_count():
    snaps = {f"S{i}": up_snap() for i in range(3)}
    cfg = BotConfig(max_new_trades_per_day=2)
    filled = [ClosedOrder("OLD", "buy", NOW - timedelta(hours=1), "atlasn-entry-OLD-20261130-1000")]
    plan = make_plan(state(snaps, closed_orders=filled), cfg)
    assert len(acts(plan, "buy")) == 1
    assert sum("max 2 new trades" in s["reason"] for s in plan.skipped) == 2


def test_cooldown_after_recent_trade():
    recent = [ClosedOrder("AAA", "sell", NOW - timedelta(minutes=10), "atlasn-exit-AAA-x")]
    plan = make_plan(state({"AAA": up_snap()}, closed_orders=recent))
    assert acts(plan, "buy") == [] and "last 30 min" in reason(plan, "AAA")


def test_one_entry_per_day_blocks_rebuy_after_stop_out():
    # bought this morning, stopped out over 30 min ago: the cooldown alone lets it back in
    done = [
        ClosedOrder("AAA", "buy", NOW - timedelta(hours=2), "atlasn-entry-nl-AAA-20261201-1000"),
        ClosedOrder("AAA", "sell", NOW - timedelta(hours=1), "stop-leg-uuid"),
    ]
    st = state({"AAA": up_snap()}, closed_orders=done)
    assert acts(make_plan(st, BotConfig()), "buy")
    plan = make_plan(st, BotConfig(one_entry_per_day=True))
    assert acts(plan, "buy") == [] and "already entered today" in reason(plan, "AAA")
    assert LIVE.one_entry_per_day


def test_wait_before_rebuying_counts_from_the_last_exit():
    # USAR, Dec 22-23 2026: bought one day, sold at its target the next, bought back an hour
    # later. The one-entry-a-day rule only sees entries made today.
    def done(sold_ago):
        return [
            ClosedOrder("AAA", "buy", NOW - sold_ago - timedelta(days=1), "atlasn-entry-nl-AAA-x"),
            ClosedOrder("AAA", "sell", NOW - sold_ago, "target-leg-uuid"),
        ]

    st = state({"AAA": up_snap()}, closed_orders=done(timedelta(hours=1)))
    assert acts(make_plan(st, BotConfig(one_entry_per_day=True)), "buy")
    cfg = BotConfig(reentry_wait_days=3)
    plan = make_plan(st, cfg)
    assert acts(plan, "buy") == [] and "wait 3 days" in reason(plan, "AAA")
    later = state({"AAA": up_snap()}, closed_orders=done(timedelta(days=3, minutes=1)))
    assert acts(make_plan(later, cfg), "buy")
    assert LIVE.reentry_wait_days == 3


def _bars(rets) -> pd.DataFrame:
    close = 100 * (1 + pd.Series(rets)).cumprod()
    return pd.DataFrame(
        {"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1_000_000}
    )


def _theme_bars() -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(1)
    market, theme, own = (rng.normal(0, s, (3, 30)) for s in (0.02, 0.02, 0.004))
    return {
        "SPY": _bars(market[0]),
        "MP": _bars(market[0] + theme[0] + own[0]),
        "USAR": _bars(market[0] + theme[0] + own[1]),
        "BANK": _bars(market[0] + own[2]),  # moves with the market, not with the theme
    }


def _breakout(df: pd.DataFrame) -> Snapshot:
    top = float(df["high"].max())
    return up_snap(last=top * 1.03, prev_close=top, open=top * 1.01, vwap=top * 1.02)


THEME = BotConfig(max_per_theme=1)


def test_theme_limit_blocks_a_stock_that_moves_with_one_already_held():
    bars = _theme_bars()
    st = state(
        {s: _breakout(bars[s]) for s in ("USAR", "BANK")},
        positions=[Position("MP", 10, 100.0, 101.0)],
        daily=bars,
    )
    assert {a.symbol for a in acts(make_plan(st, CFG), "buy")} == {"USAR", "BANK"}
    plan = make_plan(st, THEME)
    assert [a.symbol for a in acts(plan, "buy")] == ["BANK"]
    assert "moves with MP" in reason(plan, "USAR")
    assert LIVE.max_per_theme == 1


def test_theme_limit_counts_buys_made_in_the_same_run():
    bars = _theme_bars()
    st = state({s: _breakout(bars[s]) for s in ("MP", "USAR")}, daily=bars)
    assert len(acts(make_plan(st, THEME), "buy")) == 1


def test_theme_limit_ignores_positions_being_closed_and_missing_market_bars():
    bars = _theme_bars()
    st = state(
        {"USAR": _breakout(bars["USAR"])},
        positions=[Position("MP", 10, 100.0, 101.0)],
        daily=bars,
        news={"MP": NewsScore(-2, "fraud")},
    )
    assert [a.symbol for a in acts(make_plan(st, THEME), "buy")] == ["USAR"]
    st.news = {}
    st.daily = {k: v for k, v in bars.items() if k != "SPY"}
    plan = make_plan(st, THEME)  # can't tell a theme from the whole market: allow, but say so
    assert [a.symbol for a in acts(plan, "buy")] == ["USAR"]
    assert "theme limit not checked" in reason(plan, "*")


def test_news_flip_closes_position_and_cancels_its_bracket_legs():
    pos = [Position("AAA", 50, 100.0, 101.0, "long")]
    legs = [
        OpenOrder("tp", "AAA", "sell", "limit", 50),
        OpenOrder("sl", "AAA", "sell", "stop", 50, 98.0),
    ]
    plan = make_plan(state(positions=pos, open_orders=legs, news={"AAA": NewsScore(-2, "fraud")}))
    assert [(a.action, a.order_id) for a in acts(plan, "cancel")] == [
        ("cancel", "tp"),
        ("cancel", "sl"),
    ]
    [s] = acts(plan, "sell")
    assert s.qty == 50 and s.side == "sell" and "fraud" in s.reason
    assert s.client_order_id == "atlasn-exit-AAA-20261130-1100"


def test_stale_short_is_covered_and_unprotected_short_gets_buy_stop():
    pos = [
        Position("OLD", 20, 50.0, 50.2, "short"),
        Position("NEW", 10, 200.0, 198.0, "short"),
    ]
    stop_old = OpenOrder("s", "OLD", "buy", "stop", 20, 52.0)
    entries = [
        ClosedOrder("OLD", "sell", NOW - timedelta(days=4), "atlasn-entry-OLD-20261126-1000")
    ]
    plan = make_plan(state(positions=pos, open_orders=[stop_old], closed_orders=entries))
    [c] = acts(plan, "cover")
    assert c.symbol == "OLD" and c.side == "buy" and c.qty == 20
    [st] = acts(plan, "stop")
    assert (st.symbol, st.side, st.order_class, st.time_in_force) == ("NEW", "buy", "oco", "gtc")
    assert (st.stop_loss_stop_price, st.take_profit_limit_price) == (210.0, 180.0)


def test_protected_position_left_alone_and_breached_unprotected_closed():
    pos = [Position("OK", 10, 100.0, 103.0, "long"), Position("BAD", 10, 100.0, 90.0, "long")]
    plan = make_plan(
        state(positions=pos, open_orders=[OpenOrder("s", "OK", "sell", "stop", 10, 98)])
    )
    assert [a.symbol for a in plan.actions] == ["BAD"]
    assert plan.actions[0].action == "sell"


def test_refuses_non_paper():
    with pytest.raises(PlannerError):
        make_plan(state(account_is_paper=False))


# ---------- CLI: real response shapes ----------


def _bar(day: str, c=100.0, v=1_000_000):
    return {"t": f"{day}T05:00:00Z", "o": c, "h": c + 1, "l": c - 1, "c": c, "v": v}


def test_cli_end_to_end(tmp_path, capsys):
    days = [f"2026-10-{d:02d}" for d in range(1, 29)]
    files = {
        "account": {
            "data": {
                "account_number": "PA123",
                "equity": "100000",
                "last_equity": "100000",
                "cash": "100000",
                "buying_power": "200000",
                "shorting_enabled": True,
            },
            "_alpaca_mcp_security": {},
        },
        "positions": [],
        "open": [],
        "closed": [],
        "history": {"equity": [100000]},
        "snapshots": {
            "AAA": {
                "dailyBar": {"t": "2026-11-30T05:00:00Z", "o": 102, "c": 105, "vw": 104, "v": 1e6},
                "prevDailyBar": {"t": "2026-11-27T05:00:00Z", "c": 100},
                "latestTrade": {"p": 106},
            },
            "OLD": {
                "dailyBar": {"t": "2026-11-27T05:00:00Z", "o": 1, "c": 1, "vw": 1, "v": 1},
                "prevDailyBar": {"t": "2026-11-26T05:00:00Z", "c": 1},
            },
        },
        # today's in-progress bar (2026-11-30) must be dropped from history
        "daily": {"bars": {"AAA": [*(_bar(d) for d in days), _bar("2026-11-30", 500)]}},
        "news": {"AAA": {"score": 0, "why": ""}},
        "assets": [{"symbol": "AAA", "tradable": True, "shortable": True, "easy_to_borrow": True}],
    }
    paths = {}
    for k, v in files.items():
        paths[k] = tmp_path / f"{k}.json"
        paths[k].write_text(json.dumps(v))
    argv = [
        "--paper",
        "--no-journal",
        "--now",
        "2026-11-30T16:00:00Z",
        "--account",
        str(paths["account"]),
        "--positions",
        str(paths["positions"]),
        "--open-orders",
        str(paths["open"]),
        "--closed-orders",
        str(paths["closed"]),
        "--history",
        str(paths["history"]),
        "--snapshots",
        str(paths["snapshots"]),
        "--daily",
        str(paths["daily"]),
        "--news",
        str(paths["news"]),
        "--assets",
        str(paths["assets"]),
    ]
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    # cli uses config.LIVE (owner's switch 2026-12-01): only good-news buys open positions.
    assert not out["actions"]
    assert any(s["symbol"] == "AAA" and "switched off" in s["reason"] for s in out["skipped"])
    paths["news"].write_text(json.dumps({"AAA": {"score": 2, "why": "beats estimates"}}))
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    [a] = out["actions"]
    assert a["action"] == "buy" and a["symbol"] == "AAA" and a["qty"] == 235
    assert any(s["symbol"] == "OLD" and "stale" in s["reason"] for s in out["skipped"])

    paths["news"].write_text(json.dumps({"AAA": {"score": 5}}))
    assert cli.main(argv) == 2
    assert "-2 to 2" in json.loads(capsys.readouterr().out)["error"]


def test_cli_requires_paper_flag_and_rejects_live_account(tmp_path, capsys):
    acct = tmp_path / "a.json"
    acct.write_text(json.dumps({"account_number": "123", "equity": "1", "cash": "1"}))
    assert cli.main(["--account", str(acct), "--no-journal"]) == 2
    assert cli.main(["--account", str(acct), "--paper", "--no-journal"]) == 2
    assert "paper" in capsys.readouterr().out


def test_cli_parses_short_positions_and_nested_legs():
    st, _ = cli.state_from_responses(
        account={"account_number": "PA1", "equity": "100000", "cash": "1"},
        positions=[{"symbol": "X", "qty": "-5", "avg_entry_price": "10", "current_price": "9"}],
        open_orders=[
            {
                "id": "p",
                "symbol": "X",
                "side": "sell",
                "type": "market",
                "qty": "5",
                "status": "filled",
                "legs": [
                    {
                        "id": "l",
                        "symbol": "X",
                        "side": "buy",
                        "type": "stop",
                        "qty": "5",
                        "stop_price": "11",
                        "status": "held",
                    }
                ],
            }
        ],
        closed_orders=[],
        history=None,
        now=NOW,
        paper=True,
    )
    assert st.positions[0].side == "short" and st.positions[0].qty == 5
    assert [o.id for o in st.open_orders] == ["l"]


# ---------- Crypto: around the clock, long only, cash only ----------

SAT_NIGHT = datetime(2026, 11, 28, 22, 0, tzinfo=ET)


def hourly(n: int = 80, last: float | None = 110.0, step: float = 0.1) -> pd.DataFrame:
    closes = [100 + step * i for i in range(n - 1)] + [last if last else 100 + step * (n - 1)]
    return pd.DataFrame(
        {
            "open": closes,
            "high": [c + 0.2 for c in closes],
            "low": [c - 0.2 for c in closes],
            "close": closes,
        }
    )


def crypto_state(bars, **kw) -> State:
    return state(now=SAT_NIGHT, cash=100_000.0, crypto_bars=bars, **kw)


def test_crypto_breakout_buys_on_a_weekend_night_sized_by_caps():
    plan = make_plan(crypto_state({"BTC/USD": hourly()}))
    [a] = acts(plan, "crypto_buy")
    assert a.symbol == "BTC/USD" and a.side == "buy" and a.time_in_force == "gtc"
    assert a.qty == pytest.approx(90.90909, abs=1e-5)  # 10% of equity per coin
    assert a.client_order_id == "atlasn-entry-cb-BTCUSD-20261128-2200"
    assert "new 24h high" in a.reason
    assert plan.summary["new_trades_blocked"].startswith("outside entry hours")  # stocks only


def test_crypto_needs_breakout_or_good_news_and_skips_bad_news():
    bars = {"ETH/USD": hourly(last=None), "SOL/USD": hourly(last=None), "BTC/USD": hourly()}
    news = {"SOLUSD": NewsScore(2, "ETF approved"), "BTC/USD": NewsScore(-1, "hack")}
    plan = make_plan(crypto_state(bars, news=news))
    assert [a.symbol for a in acts(plan, "crypto_buy")] == ["SOL/USD"]
    assert "no 24h breakout" in reason(plan, "ETH/USD")
    assert "bad news" in reason(plan, "BTC/USD")


def test_crypto_respects_total_cap_and_daily_loss_cap():
    bars = {p: hourly() for p in ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD")}
    plan = make_plan(crypto_state(bars))
    total = sum(a.qty * 110 for a in acts(plan, "crypto_buy"))
    assert total <= 30_000 + 1 and len(acts(plan, "crypto_buy")) == 3
    plan = make_plan(crypto_state(bars, last_equity=105_000.0))
    assert acts(plan, "crypto_buy") == []
    assert "today (cap 3%)" in reason(plan, "BTC/USD")


def test_crypto_holdings_managed_and_ignored_by_stock_rules():
    pos = [
        Position("BTCUSD", 0.5, 100.0, 101.0, "long", "crypto"),  # no stop -> stop-limit
        Position("ETHUSD", 2.0, 100.0, 95.0, "long", "crypto"),  # below EMA20 -> sell
        Position("SOLUSD", 3.0, 100.0, 110.0, "long", "crypto"),  # bad news -> sell
    ]
    bars = {"BTC/USD": hourly(), "ETH/USD": hourly(last=95.0), "SOL/USD": hourly()}
    sol_stop = OpenOrder("x", "SOL/USD", "sell", "stop_limit", 3.0, 97.0)
    plan = make_plan(
        crypto_state(
            bars, positions=pos, open_orders=[sol_stop], news={"SOL/USD": NewsScore(-2, "exploit")}
        )
    )
    kinds = [(a.action, a.symbol) for a in plan.actions]
    assert ("stop", "BTCUSD") not in kinds  # stock rules leave crypto alone
    [st] = acts(plan, "crypto_stop")
    assert st.symbol == "BTC/USD" and st.type == "stop_limit" and st.qty == 0.5
    assert st.limit_price < st.stop_price < 100
    sells = {a.symbol: a for a in acts(plan, "crypto_sell")}
    assert set(sells) == {"ETH/USD", "SOL/USD"} and "trend exit" in sells["ETH/USD"].reason
    assert ("cancel", "SOL/USD") in kinds


def test_crypto_take_profit_and_stop_level_use_live_price():
    pos = [
        Position("BTCUSD", 0.5, 100.0, 106.0, "long", "crypto"),  # >= 100 + 2 x 2.0 -> sell
        Position("ETHUSD", 2.0, 100.0, 97.0, "long", "crypto"),  # live price under stop 98
    ]
    plan = make_plan(crypto_state({"BTC/USD": hourly(), "ETH/USD": hourly()}, positions=pos))
    sells = {a.symbol: a.reason for a in acts(plan, "crypto_sell")}
    assert "take profit" in sells["BTC/USD"]
    assert "below its stop level" in sells["ETH/USD"]  # no stop placed above the market
    assert acts(plan, "crypto_stop") == []


def test_cli_parses_crypto_positions_and_bars():
    rows = [
        {"t": f"2026-11-28T{h:02d}:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5} for h in range(3)
    ]
    st, _ = cli.state_from_responses(
        account={
            "account_number": "PA1",
            "equity": "100000",
            "cash": "50000",
            "non_marginable_buying_power": "40000",
        },
        positions=[
            {
                "symbol": "BTCUSD",
                "qty": "0.25",
                "avg_entry_price": "60000",
                "current_price": "61000",
                "asset_class": "crypto",
            }
        ],
        open_orders=[],
        closed_orders=[],
        history=None,
        now=SAT_NIGHT,
        paper=True,
        crypto_bars={"bars": {"BTC/USD": rows}},
    )
    assert st.positions[0].asset_class == "crypto" and st.cash == 40_000.0
    assert list(st.crypto_bars["BTC/USD"]["close"]) == [1.5, 1.5, 1.5]


# ---------- Closed crypto bars, story cap, drawdown latch ----------


def test_cli_drops_the_still_forming_crypto_hour():
    now = datetime(2026, 11, 28, 3, 30, tzinfo=ET).astimezone(ZoneInfo("UTC"))
    rows = [
        {"t": (now - timedelta(minutes=30 + 60 * k)).isoformat(), "o": 1, "h": 1, "l": 1, "c": k}
        for k in range(3)
    ]  # bars that started 30, 90 and 150 minutes ago: the newest is still forming
    bars = cli.parse_crypto_bars({"bars": {"BTC/USD": rows}}, now)
    assert list(bars["BTC/USD"]["close"]) == [2, 1]
    assert len(cli.parse_crypto_bars({"bars": {"BTC/USD": rows}})["BTC/USD"]) == 3


def test_one_story_opens_at_most_two_stock_positions():
    snaps = {s: up_snap() for s in ("AAA", "BBB", "CCC", "DDD")}
    story = NewsScore(2, "Big Deal: AAA to buy BBB and CCC")
    news = {"AAA": story, "BBB": story, "CCC": story, "DDD": NewsScore(1, "other news")}
    plan = make_plan(state(snaps, news=news, buying_power=1_000_000.0))
    bought = [a.symbol for a in acts(plan, "buy")]
    assert len([s for s in bought if s != "DDD"]) == 2 and "DDD" in bought
    capped = [s for s in ("AAA", "BBB", "CCC") if s not in bought]
    assert "per story" in reason(plan, capped[0])


def test_story_cap_is_shared_with_crypto():
    story = NewsScore(2, "ETF approved")
    bars = {p: hourly(last=None) for p in ("SOL/USD", "ETH/USD", "AVAX/USD")}
    news = {p: story for p in bars}
    plan = make_plan(crypto_state(bars, news=news))
    assert len(acts(plan, "crypto_buy")) == 2
    assert any("per story" in s["reason"] for s in plan.skipped)


@pytest.mark.parametrize(
    "history,equity,paused",
    [
        ([100_000.0, 84_000.0], 90_000.0, True),  # fell 16%, recovered to -10%: still paused
        ([100_000.0, 84_000.0, 101_000.0], 100_500.0, False),  # new high since: resumes
        ([100_000.0, 90_000.0], 92_000.0, False),  # never hit the 15% line
    ],
)
def test_drawdown_pause_latches_until_new_high(history, equity, paused):
    st = state({"AAA": up_snap()}, equity=equity, last_equity=equity, equity_history=history)
    plan = make_plan(st)
    assert bool(acts(plan, "buy")) is not paused
    if paused:
        assert "ATLAS_DRAWDOWN_RESET_DATE" in reason(plan, "AAA")
    off = make_plan(st, BotConfig(drawdown_latch=False))
    assert acts(off, "buy")


def test_drawdown_reset_date_drops_older_history():
    day = 86_400
    base = int(datetime(2026, 11, 2, 17, tzinfo=ZoneInfo("UTC")).timestamp())
    hist = {"equity": [100_000, 84_000, 88_000], "timestamp": [base, base + day, base + 2 * day]}
    kw = dict(
        account={"account_number": "PA1", "equity": "88000", "last_equity": "88000"},
        positions=[],
        open_orders=[],
        closed_orders=[],
        history=hist,
        now=NOW,
        paper=True,
    )
    st, _ = cli.state_from_responses(**kw)
    assert st.equity_history == [100_000.0, 84_000.0, 88_000.0]
    st, _ = cli.state_from_responses(**kw, drawdown_reset=datetime(2026, 11, 4).date())
    assert st.equity_history == [88_000.0]


# ---------- config.LIVE: owner's switch 2026-12-01 ----------


def test_live_rules_only_open_good_news_buys():
    from app.services.trading.config import LIVE

    plan = make_plan(state({"AAA": up_snap(), "BBB": down_snap()}), LIVE)
    assert not acts(plan, "buy") and not acts(plan, "short")
    assert "switched off" in reason(plan, "AAA")
    plan = make_plan(state({"AAA": up_snap()}, news={"AAA": NewsScore(2, "beats")}), LIVE)
    [a] = acts(plan, "buy")
    assert a.client_order_id.split("-")[2] == "nl"


def test_live_rules_skip_leveraged_funds_and_use_wider_stops():
    from app.services.trading.config import LIVE

    news = {"SOXL": NewsScore(2, "x"), "AAA": NewsScore(2, "y")}
    plan = make_plan(state({"SOXL": up_snap(), "AAA": up_snap()}, news=news), LIVE)
    assert "leveraged" in reason(plan, "SOXL")
    [live] = acts(plan, "buy")
    [old] = acts(make_plan(state({"AAA": up_snap()}, news={"AAA": NewsScore(2, "y")})), "buy")
    live_dist = abs(live.take_profit_limit_price - live.stop_loss_stop_price)
    old_dist = abs(old.take_profit_limit_price - old.stop_loss_stop_price)
    assert live_dist > old_dist


def test_close_waits_while_an_earlier_cancel_is_still_pending():
    # Weekend: the bot asked Alpaca to cancel the old bracket; Alpaca holds the cancel until
    # the open and keeps the shares reserved, so selling now would be refused every minute.
    pos = [Position("AAA", 1, 100.0, 101.0, "long")]
    legs = [
        OpenOrder("tp", "AAA", "sell", "limit", 1, status="pending_cancel"),
        OpenOrder("sl", "AAA", "sell", "stop", 1, 98.0, status="held"),
    ]
    plan = make_plan(state(positions=pos, open_orders=legs, news={"AAA": NewsScore(-2, "fraud")}))
    assert [a for a in plan.actions if a.symbol == "AAA"] == []
    assert {"symbol": "AAA", "reason": "waiting for Alpaca to finish canceling its old orders"} in (
        plan.skipped
    )


def test_close_leaves_its_own_working_exit_order_alone():
    # Pre-market: the bot's market sell is queued until the open. Re-planning must not cancel
    # it and send a duplicate (Alpaca refuses the same client_order_id), or no exit is ever live.
    pos = [Position("AAA", 1, 100.0, 101.0, "long")]
    queued = [
        OpenOrder("x1", "AAA", "sell", "market", 1, client_order_id="atlasn-exit-AAA-20261207-0602")
    ]
    plan = make_plan(state(positions=pos, open_orders=queued, news={"AAA": NewsScore(-2, "fraud")}))
    assert [a for a in plan.actions if a.symbol == "AAA"] == []
    assert {"symbol": "AAA", "reason": "exit order already waiting to fill"} in plan.skipped


def test_filled_bracket_keeps_its_own_stop():
    # After a bracket entry fills, Alpaca lists only the take-profit leg as open (the stop leg
    # is "held" and hidden). The bot used to cancel it and put on the flat 5% fallback stop.
    pos = [Position("AAA", 79, 27.08, 27.30, "long")]
    tp = OpenOrder("tp", "AAA", "sell", "limit", 79, order_class="bracket")
    plan = make_plan(state(positions=pos, open_orders=[tp]))
    assert acts(plan, "cancel") == [] and acts(plan, "stop") == []


def test_plain_limit_sell_is_not_a_stop():
    pos = [Position("AAA", 10, 100.0, 101.0, "long")]
    lim = OpenOrder("l", "AAA", "sell", "limit", 10, order_class="simple")
    plan = make_plan(state(positions=pos, open_orders=[lim]))
    assert acts(plan, "stop") or acts(plan, "cancel")
