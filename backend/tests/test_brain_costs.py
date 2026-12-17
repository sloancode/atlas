"""Execution costs: real paper fills vs the slippage the models assume."""

from datetime import UTC, datetime

import pytest

from app.brain import costs, db

NOW = datetime(2026, 12, 17, 22, 0, tzinfo=UTC)


def order(i, typ="market", side="buy", fill=100.2, coid="atlas-entry-nl-AAA-1", **kw):
    return {
        "id": f"o{i}",
        "client_order_id": coid,
        "symbol": "AAA",
        "side": side,
        "type": typ,
        "asset_class": "us_equity",
        "submitted_at": "2026-12-15T15:00:00Z",
        "filled_at": "2026-12-15T15:00:01Z",
        "filled_qty": "10",
        "filled_avg_price": str(fill),
        **kw,
    }


def mid_100(symbol, at):
    return 100.0


def test_slippage_sign_is_cost_for_buys_and_sells():
    assert costs.slippage_bps("buy", 100.1, 100) == pytest.approx(10)
    assert costs.slippage_bps("sell", 99.9, 100) == pytest.approx(10)
    assert costs.slippage_bps("sell", 100.1, 100) == pytest.approx(-10)


def test_each_order_type_has_its_reference_and_is_stored_once():
    conn = db.connect(":memory:")
    orders = [
        order(1),  # market buy at 100.2 vs mid 100 -> 20 bps
        order(2, "stop", "sell", 94.0, coid="atlas-exit-AAA", stop_price="95"),  # gapped 105 bps
        order(3, "limit", "sell", 110.5, coid="x", limit_price="110"),  # better than asked
        order(4, asset_class="crypto"),  # skipped
        order(5, filled_qty="0"),  # not filled
    ]
    assert costs.record(conn, orders, mid_100, NOW) == 3
    assert costs.record(conn, orders, mid_100, NOW) == 0
    rows = {r["order_id"]: r for r in conn.execute("SELECT * FROM fill_costs")}
    assert rows["o1"]["slippage_bps"] == pytest.approx(20) and rows["o1"]["role"] == "entry"
    assert rows["o2"]["reference_kind"] == "stop" and rows["o2"]["slippage_bps"] > 100
    assert rows["o3"]["slippage_bps"] < 0 and rows["o3"]["role"] == "exit"
    with pytest.raises(Exception, match="append-only"):
        conn.execute("DELETE FROM fill_costs")


def test_missing_quote_is_retried_then_kept_unpriced_never_invented():
    conn = db.connect(":memory:")

    def boom(symbol, at):
        raise RuntimeError("HTTP 429")

    assert costs.record(conn, [order(1), order(2)], lambda s, a: None, NOW) == 0  # retry later
    assert costs.record(conn, [order(3)], boom, NOW) == 0
    later = datetime(2026, 12, 30, tzinfo=UTC)  # past the retry window: kept, unpriced
    assert costs.record(conn, [order(1), order(3)], boom, later) == 2
    rep = costs.report(conn)
    assert rep["unpriced"] == 2 and rep["market_orders"]["n"] == 0
    assert rep["verdict"] == "too few fills to judge"


def test_v12_unpriced_market_rows_are_cleared_once_and_guard_restored(tmp_path):
    import sqlite3

    path = tmp_path / "b.db"
    c = db.connect(path)
    c.executemany(
        "INSERT INTO fill_costs (order_id, recorded_at, symbol, role, filled_at, qty,"
        " fill_price, reference_price, reference_kind, slippage_bps, notional)"
        " VALUES (?, 'x', 'AAA', 'entry', 'x', 1, 100, ?, ?, ?, 100)",
        [("bad", None, "quote_mid", None), ("stop", 95, "stop", 50.0)],
    )
    c.commit()
    c.execute("PRAGMA user_version = 12")
    c.close()
    c = db.connect(path)
    assert [r[0] for r in c.execute("SELECT order_id FROM fill_costs")] == ["stop"]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        c.execute("DELETE FROM fill_costs")


def test_recommends_only_with_enough_fills_and_clearly_higher_costs(tmp_path):
    conn = db.connect(":memory:")
    costs.record(conn, [order(i, fill=100.25) for i in range(29)], mid_100, NOW)
    assert costs.report(conn)["recommendation"] is None  # 29 fills: too few
    costs.record(conn, [order(99, fill=100.25)], mid_100, NOW)
    rep = costs.report(conn)
    assert rep["verdict"] == "higher than modeled" and "slippage_bps = 25" in rep["recommendation"]
    text = (tmp_path / costs.write_note(tmp_path, conn, NOW)).read_text()
    assert "Recommendation" in text and "quote_mid / entry" in text
    ok = db.connect(":memory:")
    costs.record(ok, [order(i, fill=100.05) for i in range(40)], mid_100, NOW)
    assert costs.report(ok)["verdict"] == "within the model"


class FakeBroker:
    def __init__(self):
        self.calls = []

    def get(self, base, path, params=None):
        self.calls.append(path)
        if path == "/v2/orders":
            assert params["status"] == "closed"
            return [order(1)]
        assert params["start"] < params["end"] and params["sort"] == "desc"
        return {"quotes": [{"bp": 99.9, "ap": 100.1}]}


def test_run_reads_orders_and_quotes_only():
    conn = db.connect(":memory:")
    b = FakeBroker()
    assert costs.run(conn, b, NOW) == {"orders_seen": 1, "added": 1}
    assert b.calls == ["/v2/orders", "/v2/stocks/AAA/quotes"]
    assert costs.run(conn, None, NOW) == {"skipped": "Alpaca keys not set"}
