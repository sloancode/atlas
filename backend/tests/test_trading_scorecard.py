"""Scorecard math: P&L after fees, win rate, drawdown, SPY comparison, exit kinds."""

from datetime import UTC, datetime, timedelta

from app.services.trading.learning import trades_from_orders
from app.services.trading.scorecard import (
    Costs,
    build,
    max_drawdown_pct,
    to_markdown,
    trade_fees,
    trade_pnl,
)

D = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


def _o(sym, side, qty, px, at, cid, typ="market"):
    return {
        "symbol": sym,
        "side": side,
        "filled_qty": str(qty),
        "filled_avg_price": str(px),
        "filled_at": at.isoformat(),
        "client_order_id": cid,
        "type": typ,
    }


def _orders():
    return [
        _o("AAA", "buy", 100, 10.0, D, "atlasn-entry-nl-AAA-1"),
        _o("AAA", "sell", 100, 12.0, D + timedelta(hours=1), "leg1", "limit"),
        _o("BBB", "sell", 50, 20.0, D + timedelta(days=1), "atlasn-entry-ms-BBB-1"),
        _o("BBB", "buy", 50, 21.0, D + timedelta(days=1, hours=1), "leg2", "stop"),
        _o("BTC/USD", "buy", 0.1, 50_000, D + timedelta(days=8), "atlasn-entry-cb-BTCUSD-1"),
        _o("BTCUSD", "sell", 0.1, 49_000, D + timedelta(days=8, hours=2), "atlasn-exit-BTCUSD-2"),
    ]


def test_trades_carry_qty_and_how_they_ended():
    tr = trades_from_orders(_orders())
    assert [(t.symbol, t.kind, t.exit_how, t.qty) for t in tr] == [
        ("AAA", "nl", "take-profit", 100),
        ("BBB", "ms", "stop-loss", 50),
        ("BTCUSD", "cb", "bot exit", 0.1),
    ]


def test_pnl_and_fees():
    a, b, c = trades_from_orders(_orders())
    assert abs(trade_fees(a) - 100 * Costs().stock_taf_per_share) < 1e-9
    assert abs(trade_pnl(b) - (-50 - 50 * Costs().stock_taf_per_share)) < 1e-9
    crypto_fee = (5000 + 4900) * 0.0025
    assert abs(trade_fees(c) - crypto_fee) < 1e-9
    assert abs(trade_pnl(c) - (-100 - crypto_fee)) < 1e-9


def test_drawdown():
    assert max_drawdown_pct([100, 120, 90, 130, 117]) == 25.0
    assert max_drawdown_pct([]) == 0.0


def test_build_card_and_markdown():
    tr = trades_from_orders(_orders())
    equity = [(D, 100_000.0), (D + timedelta(days=5), 101_000.0), (D + timedelta(days=9), 99_000.0)]
    spy = [(D, 600.0), (D + timedelta(days=9), 606.0)]
    card = build(tr, equity, spy)
    assert card["trades"] == 3 and card["wins"] == 1
    assert card["return_pct"] == -1.0 and card["spy_return_pct"] == 1.0
    assert card["beat_spy"] is False
    assert set(card["by_kind"]) == {"news long", "momentum short", "crypto breakout"}
    assert card["by_exit"] == {"take-profit": 1, "stop-loss": 1, "bot exit": 1}
    assert [w["trades"] for w in card["weekly"]] == [2, 1]
    md = to_markdown(card)
    assert "holding SPY did better" in md and "| AAA | long | news long |" in md


def test_empty_card():
    card = build([], [(D, 100_000.0)], None)
    assert card["trades"] == 0 and card["spy_return_pct"] is None
    assert "nothing to judge" in to_markdown(card)
