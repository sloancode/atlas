"""engine.closed_orders must collect every closed order, even when Alpaca returns short pages."""

from datetime import UTC, datetime, timedelta

from app.services.trading.engine import closed_orders

NOW = datetime(2026, 12, 11, 23, 0, tzinfo=UTC)


def _orders(n: int) -> list[dict]:
    start = NOW - timedelta(days=10)
    return [
        {"id": f"o{i}", "submitted_at": (start + timedelta(minutes=17 * i)).isoformat()}
        for i in range(n)
    ]


class ShortPageBroker:
    """Like Alpaca: pages newest-first under `until`, but returns at most `cap` rows
    (fewer than `limit`) even when more remain."""

    def __init__(self, orders: list[dict], cap: int):
        self.orders, self.cap, self.calls = orders, cap, 0

    def get(self, base, path, params):
        self.calls += 1
        assert params["direction"] == "desc"
        rows = [o for o in self.orders if o["submitted_at"] > params["after"]]
        if params.get("until"):
            rows = [o for o in rows if o["submitted_at"] < params["until"]]
        rows.sort(key=lambda o: o["submitted_at"], reverse=True)
        return rows[: min(self.cap, params["limit"])]


def test_short_pages_do_not_end_the_history():
    orders = _orders(800)
    got = closed_orders(ShortPageBroker(orders, cap=435), NOW)
    assert [o["id"] for o in got] == [o["id"] for o in orders]  # all of them, oldest first


def test_stops_on_empty_page():
    b = ShortPageBroker([], cap=435)
    assert closed_orders(b, NOW) == []
    assert b.calls == 1


def test_window_respected():
    orders = _orders(10)
    got = closed_orders(ShortPageBroker(orders, cap=3), NOW, days=1)
    cutoff = (NOW - timedelta(days=1)).isoformat()
    assert all(o["submitted_at"] > cutoff for o in got)
