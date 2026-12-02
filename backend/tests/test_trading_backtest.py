"""Backtester: simulated fills, and a tiny end-to-end replay on made-up data."""

from datetime import UTC, date, datetime, timedelta

from app.services.trading.backtest import Sim, run_backtest
from app.services.trading.planner import ET, Action
from app.services.trading.scorecard import Costs

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


def _sim():
    return Sim(100_000.0, 0.0005, 0.001, Costs())


def test_bracket_entry_then_stop_fills_at_gap_open():
    s = _sim()
    s.place(
        Action(
            "buy",
            "XYZ",
            "t",
            side="buy",
            qty=100,
            take_profit_limit_price=110,
            stop_loss_stop_price=95,
            client_order_id="atlasn-entry-ml-XYZ-1",
        ),
        T0,
    )
    s.on_bar("XYZ", T0, 100, 101, 99, 100, crypto=False)  # entry fills at the open + slippage
    assert s.pos["XYZ"].qty == 100
    assert abs(s.pos["XYZ"].avg - 100.05) < 1e-9
    assert {o.type for o in s.orders.values()} == {"limit", "stop"}
    s.on_bar("XYZ", T0 + timedelta(days=1), 90, 92, 89, 91, crypto=False)  # gaps below the stop
    assert "XYZ" not in s.pos
    assert not s.orders  # the take-profit leg was canceled with it
    exit_fill = s.fills[-1]
    assert exit_fill["type"] == "stop"
    assert abs(float(exit_fill["filled_avg_price"]) - 90 * (1 - 0.0005)) < 1e-9


def test_stop_wins_when_one_bar_touches_both():
    s = _sim()
    s.place(
        Action(
            "short",
            "XYZ",
            "t",
            side="sell",
            qty=10,
            take_profit_limit_price=90,
            stop_loss_stop_price=105,
            client_order_id="atlasn-entry-ms-XYZ-1",
        ),
        T0,
    )
    s.on_bar("XYZ", T0, 100, 100, 100, 100, crypto=False)
    s.on_bar("XYZ", T0 + timedelta(minutes=5), 100, 106, 89, 100, crypto=False)
    assert s.fills[-1]["type"] == "stop" and s.fills[-1]["side"] == "buy"
    assert "XYZ" not in s.pos


def test_crypto_fees_charged_both_sides():
    s = _sim()
    s.place(
        Action(
            "crypto_buy",
            "BTC/USD",
            "t",
            side="buy",
            qty=1.0,
            client_order_id="atlasn-entry-cb-BTCUSD-1",
        ),
        T0,
    )
    s.on_bar("BTC/USD", T0, 50_000, 50_000, 50_000, 50_000, crypto=True)
    s.place(
        Action(
            "crypto_sell",
            "BTC/USD",
            "t",
            side="sell",
            qty=1.0,
            client_order_id="atlasn-exit-BTCUSD-2",
        ),
        T0 + timedelta(hours=1),
    )
    s.on_bar("BTC/USD", T0 + timedelta(hours=1), 50_000, 50_000, 50_000, 50_000, crypto=True)
    buy, sell = 50_000 * 1.001, 50_000 * 0.999
    fees = (buy + sell) * 0.0025
    assert abs(s.fees - fees) < 1e-6
    assert abs(s.cash - (100_000 - buy + sell - fees)) < 1e-6


def test_closing_order_without_position_is_dropped():
    s = _sim()
    s.place(Action("sell", "XYZ", "t", side="sell", qty=5, client_order_id="x"), T0)
    s.on_bar("XYZ", T0, 10, 10, 10, 10, crypto=False)
    assert not s.fills and not s.orders and not s.pos


def _bar(t, o, h, l_, c, v):
    return {
        "t": t.isoformat().replace("+00:00", "Z"),
        "o": o,
        "h": h,
        "l": l_,
        "c": c,
        "v": v,
        "vw": (h + l_ + c) / 3,
    }


def _data():
    """One stock that breaks out with huge volume on the last day, then hits its target."""
    days = []
    d = date(2026, 9, 1)
    while len(days) < 40:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    daily = [
        _bar(datetime(x.year, x.month, x.day, 4, tzinfo=UTC), 50, 50.5, 49.5, 50, 1_000_000)
        for x in days[:-1]
    ]
    test_day = days[-1]
    open_et = datetime(test_day.year, test_day.month, test_day.day, 9, 30, tzinfo=ET)
    bars = []
    px = 51.0
    for i in range(78):
        t = (open_et + timedelta(minutes=5 * i)).astimezone(UTC)
        nxt = px * 1.004
        bars.append(_bar(t, px, nxt + 0.01, px - 0.01, nxt, 400_000))
        px = nxt
    start = open_et.astimezone(UTC) - timedelta(hours=1)
    return {
        "start": start.isoformat(),
        "end": (open_et + timedelta(hours=7)).astimezone(UTC).isoformat(),
        "intraday": {"ZZZ": bars},
        "daily": {"ZZZ": daily},
        "crypto": {},
        "news": [],
        "assets": {"ZZZ": {"tradable": True, "shortable": True, "easy_to_borrow": True}},
    }


def test_end_to_end_momentum_trade_hits_target():
    card = run_backtest(_data(), log=lambda m: None)
    assert card["trades"] >= 1  # re-enters after the 30-minute cooldown while it keeps rising
    first = card["trade_log"][0]
    assert first["symbol"] == "ZZZ" and first["side"] == "long"
    assert first["reason"] == "momentum long"
    assert first["opened_at"][11:16] == "13:45"  # 9:45 ET (EDT), the first allowed entry
    assert {t["exit_how"] for t in card["trade_log"]} == {"take-profit"}
    assert card["pnl"] > 0 and card["return_pct"] > 0
    assert card["backtest"]["trading_days"] == 1
    assert not card["backtest"]["open_positions_at_end"]


def test_variant_only_kinds_blocks_momentum():
    from app.services.trading.backtest import VARIANTS

    card = run_backtest(_data(), variant=VARIANTS["news_long_only"], log=lambda m: None)
    assert card["trades"] == 0  # the only signal here is momentum
    assert card["backtest"]["variant"] == "news_long_only"


def test_variant_flat_overnight_closes_before_the_bell():
    from app.services.trading.backtest import VARIANTS

    data = _data()
    # Make the stock stall late in the day so a position is still open near the close.
    bars = data["intraday"]["ZZZ"]
    last = bars[60]["c"]
    for b in bars[61:]:
        b.update(o=last, h=last + 0.01, l=last - 0.01, c=last, vw=last)
    base = run_backtest(data, log=lambda m: None)
    flat = run_backtest(data, variant=VARIANTS["flat_overnight"], log=lambda m: None)
    assert base["backtest"]["open_positions_at_end"]
    assert not flat["backtest"]["open_positions_at_end"]
    assert flat["trade_log"][-1]["exit_how"] == "bot exit"


def test_cli_compares_variants_on_saved_data(tmp_path):
    import json

    from app.services.trading.backtest import main

    f = tmp_path / "data.json"
    f.write_text(json.dumps(_data()))
    out = tmp_path / "out"
    assert main(["--data", str(f), "--out", str(out), "--variants", "baseline,no_leveraged"]) == 0
    summary = (out / "summary.md").read_text()
    assert "Backtest comparison" in summary and "No 3x leveraged funds" in summary
    assert (out / "no_leveraged" / "trades.csv").exists()


# ---------- longer backtest: new what-ifs and tune/check periods ----------


def test_clean_news_ignores_price_move_words():
    from app.services.trading.news import PRICE_WORDS, score_text

    assert score_text("XYZ soars after upgrade") == 2
    assert score_text("XYZ soars after upgrade", PRICE_WORDS) == 1
    assert score_text("XYZ plunges", PRICE_WORDS) == 0
    assert score_text("XYZ beats estimates", PRICE_WORDS) == 2


def test_variant_no_chase_blocks_momentum():
    from app.services.trading.backtest import VARIANTS

    card = run_backtest(_data(), variant=VARIANTS["no_chase"], log=lambda m: None)
    assert card["trades"] == 0


def _with_spy(data, up: bool):
    data["daily"]["SPY"] = [
        {**b, "c": 400 + (i if up else -i), "o": 400, "h": 450, "l": 350}
        for i, b in enumerate(data["daily"]["ZZZ"])
    ]
    return data


def test_variant_trend_filter_blocks_longs_in_a_falling_market():
    from app.services.trading.backtest import VARIANTS

    down = run_backtest(
        _with_spy(_data(), up=False), variant=VARIANTS["trend_filter"], log=lambda m: None
    )
    up = run_backtest(
        _with_spy(_data(), up=True), variant=VARIANTS["trend_filter"], log=lambda m: None
    )
    assert down["trades"] == 0
    assert up["trades"] >= 1


def test_variant_trend_filter_without_spy_data_does_not_filter():
    from app.services.trading.backtest import VARIANTS

    card = run_backtest(_data(), variant=VARIANTS["trend_filter"], log=lambda m: None)
    assert card["trades"] >= 1


def test_variant_wide_stops_trades_smaller():
    from app.services.trading.backtest import VARIANTS

    def data():  # daily range ~6: a 0.5x ATR stop is ~3, small enough not to hit the 25% cap
        d = _data()
        for b in d["daily"]["ZZZ"]:
            b.update(h=53, l=47)
        return d

    base = run_backtest(data(), log=lambda m: None)
    wide = run_backtest(data(), variant=VARIANTS["wide_stops"], log=lambda m: None)
    assert base["trades"] and wide["trades"]
    assert wide["trade_log"][0]["qty"] < base["trade_log"][0]["qty"]


def test_variants_never_drop_exits():
    from app.services.trading.backtest import VARIANTS, Market, _apply_variant

    m = Market(_with_spy(_data(), up=False))
    acts = [
        Action("sell", "ZZZ", "x", side="sell", qty=1, client_order_id="atlasn-exit-ZZZ"),
        Action("cover", "ZZZ", "x", side="buy", qty=1, client_order_id="atlasn-exit-ZZZ"),
    ]
    et = datetime(2026, 10, 26, 11, 0, tzinfo=ET)
    for v in VARIANTS.values():
        assert len(_apply_variant(v, acts, _sim(), et, "atlasn", m)) == 2


def test_period_stats_split_tune_and_check():
    from app.services.trading.backtest import period_stats

    card = {
        "trade_log": [
            {"closed_at": "2026-01-10T15:00:00+00:00", "pnl": 100.0},
            {"closed_at": "2026-03-10T15:00:00+00:00", "pnl": -50.0},
        ],
        "equity_curve": [
            ("2026-01-01T15:00:00+00:00", 100_000.0),
            ("2026-02-01T15:00:00+00:00", 100_100.0),
            ("2026-03-15T15:00:00+00:00", 100_050.0),
        ],
    }
    p = period_stats(card, datetime(2026, 2, 1, tzinfo=UTC))
    assert p["tune"]["trades"] == 1 and p["tune"]["pnl"] == 100.0
    assert p["check"]["trades"] == 1 and p["check"]["win_rate_pct"] == 0
    assert round(p["check"]["return_pct"], 3) == round((100_050 / 100_100 - 1) * 100, 3)
    empty = period_stats(
        {"trade_log": [], "equity_curve": card["equity_curve"]}, datetime(2026, 2, 1, tzinfo=UTC)
    )
    assert empty["check"]["trades"] == 0 and empty["check"]["profit_factor"] is None


def test_cli_compare_folder_prints_tune_and_check(tmp_path):
    import json

    from app.services.trading.backtest import main

    f = tmp_path / "data.json"
    f.write_text(json.dumps(_data()))
    out = tmp_path / "out"
    assert main(["--data", str(f), "--out", str(out / "baseline"), "--variants", "baseline"]) == 0
    assert main(["--compare", str(out)]) == 0
    md = (out / "comparison.md").read_text()
    assert "Tune period" in md and "Check period" in md and "Current rules" in md


def test_download_retries_after_rate_limit():
    import pytest

    from app.services.trading.backtest import _get_with_retry
    from app.services.trading.engine import EngineError

    class B:
        calls = 0

        def get(self, base, path, params):
            B.calls += 1
            if B.calls < 3:
                raise EngineError("Alpaca GET /v1beta1/news failed (HTTP 429).")
            return {"ok": True}

    assert _get_with_retry(B(), "x", "/p", {}, lambda m: None, waits=(0, 0, 0)) == {"ok": True}
    assert B.calls == 3

    class Bad:
        def get(self, base, path, params):
            raise EngineError("Alpaca GET /v2/stocks/bars failed (HTTP 403).")

    with pytest.raises(EngineError):
        _get_with_retry(Bad(), "x", "/p", {}, lambda m: None, waits=(0,))


def test_data_download_retries_after_rate_limit():
    from app.services.trading.backtest import _get_retry
    from app.services.trading.engine import EngineError

    calls, waits = [], []

    class B:
        def get(self, base, path, params):
            calls.append(path)
            if len(calls) < 3:
                raise EngineError(f"Alpaca GET {path} failed (HTTP 429).")
            return {"ok": True}

    assert _get_retry(B(), "x", "/news", {}, sleep=waits.append) == {"ok": True}
    assert len(calls) == 3 and waits == [5, 10]


def test_crypto_bars_slices_do_not_copy_the_whole_timeline():
    # pandas deep-copies DataFrame.attrs into every slice; a year of hourly timestamps there made
    # each decision copy ~8,760 datetimes per coin (the 12-month replay ran for hours).
    from app.services.trading.backtest import Market

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [_bar(t0 + timedelta(hours=i), 1, 1, 1, 1, 1) for i in range(300)]
    m = Market({"crypto": {"BTC/USD": rows}})
    out = m.crypto_bars(t0 + timedelta(hours=250))["BTC/USD"]
    assert len(out) == 120
    assert not out.attrs


def test_news_cache_keeps_scores_per_ignore_setting():
    from app.services.trading.news import PRICE_WORDS, score_articles

    art = [{"id": 1, "symbols": ["XYZ"], "headline": "XYZ soars after upgrade"}]
    cache: dict = {}
    assert score_articles(art, cache, PRICE_WORDS)["XYZ"]["score"] == 1
    assert score_articles(art, cache)["XYZ"]["score"] == 2


def _spy_60d(data, up: bool):  # enough history for a 50-day average
    days = [date(2026, 10, 23) - timedelta(days=i) for i in range(90)]
    days = sorted(d for d in days if d.weekday() < 5)[-60:]
    data["daily"]["SPY"] = [
        {
            "t": datetime(d.year, d.month, d.day, 4, tzinfo=UTC).isoformat(),
            "o": 400,
            "h": 450,
            "l": 300,
            "c": 400 + (i if up else -i),
            "v": 1_000_000,
        }
        for i, d in enumerate(days)
    ]
    return data


def test_variant_regime_sizing_stops_buys_in_a_correction():
    from app.services.trading.backtest import VARIANTS

    down = run_backtest(
        _spy_60d(_data(), up=False), variant=VARIANTS["regime_sizing"], log=lambda m: None
    )
    up = run_backtest(
        _spy_60d(_data(), up=True), variant=VARIANTS["regime_sizing"], log=lambda m: None
    )
    assert down["trades"] == 0
    assert up["trades"] >= 1


def test_variant_chase_cap_skips_big_movers():
    from app.services.trading.backtest import VARIANTS, Market, _apply_variant

    m = Market(_data())
    buy = Action("buy", "ZZZ", "x", side="buy", qty=10, client_order_id="atlasn-entry-nl-ZZZ-1")
    et = datetime(2026, 10, 26, 11, 0, tzinfo=ET)
    snap = m.snapshot("ZZZ", et)
    assert snap is not None
    up = (snap.last / snap.prev_close - 1) * 100
    tight = VARIANTS["no_chase_10"].__class__(max_chase_pct=up - 0.01)
    loose = VARIANTS["no_chase_10"].__class__(max_chase_pct=up + 0.01)
    assert _apply_variant(tight, [buy], _sim(), et, "atlasn", m) == []
    assert len(_apply_variant(loose, [buy], _sim(), et, "atlasn", m)) == 1
