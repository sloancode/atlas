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
