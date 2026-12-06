"""Phase 2-B performance truth engine: forecasts recorded before outcomes, never changed;
direction scored apart from trade results; honest handling of missing data."""

import sqlite3
from datetime import UTC, datetime

import pytest

from app.brain import db, journal, truth
from tests.test_brain_journal import fake_result, frame, put

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)


@pytest.fixture
def conn():
    return db.connect(":memory:")


def scan(day="2026-05-01", ticker="AAA", close=100.0):
    return {
        "day": day,
        "candidates": [
            {
                "ticker": ticker,
                "close": close,
                "strategies": [{"name": "pullback", "score": 0.5, "verdict": "not validated"}],
            }
        ],
    }


def test_scan_matches_become_forecasts_at_every_horizon_once(conn):
    assert truth.record_scan(conn, scan(), NOW) == len(truth.HORIZONS)
    assert truth.record_scan(conn, scan(), NOW) == 0  # same day again: nothing new
    rows = conn.execute("SELECT horizon_days, due_at, direction FROM forecasts").fetchall()
    assert sorted(r[0] for r in rows) == list(truth.HORIZONS)
    assert {r[2] for r in rows} == {"up"}


def test_forecasts_and_outcomes_can_never_change(conn):
    truth.record_scan(conn, scan(), NOW)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE forecasts SET direction = 'down'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM forecasts")


def test_direction_right_but_trade_stopped_out(conn):
    # dips to 94 on day 2 (below the 95 stop), then ends at 110 after 5 days
    closes = [100.0] * 30 + [99.0, 96.0, 104.0, 108.0, 110.0] + [110.0] * 70
    df = frame(closes, end="2026-09-30")
    lows = df["low"].copy()
    ref_day = df.index[29]
    lows.iloc[31] = 94.0
    df["low"] = lows
    put(conn, "AAA", df)
    res = fake_result(ticker="AAA", day=str(ref_day.date()), price=100.0, stop=95.0)
    journal.record(conn, res, NOW)
    truth.score(conn, datetime(2026, 12, 1, tzinfo=UTC))
    o = conn.execute(
        "SELECT o.* FROM forecast_outcomes o JOIN forecasts f ON f.id = o.forecast_id"
        " WHERE f.source = 'research' AND f.horizon_days = 5"
    ).fetchone()
    assert o["direction_hit"] == 1 and o["actual_return_pct"] == pytest.approx(10.0)
    assert o["note"] == "stopped out" and o["trade_return_pct"] < 0  # right, but lost


def test_short_forecast_scores_the_other_way(conn):
    closes = [100.0] * 30 + [97.0, 95.0, 93.0, 92.0, 90.0] + [90.0] * 70
    df = frame(closes, end="2026-09-30")
    put(conn, "BBB", df)
    ref = str(df.index[29].date())
    truth._insert(  # noqa: SLF001
        conn,
        truth._expand(  # noqa: SLF001
            {
                "id": "f:live:x",
                "created_at": NOW.isoformat(),
                "source": "live_bot",
                "ticker": "BBB",
                "direction": "down",
                "reference_price": 100.0,
                "reference_day": ref,
                "actionable": True,
                "model_version": "live-bot",
                "data_timestamp": ref,
            },
            None,
        ),
    )
    truth.score(conn, datetime(2026, 12, 1, tzinfo=UTC))
    o = conn.execute("SELECT * FROM forecast_outcomes WHERE forecast_id = 'f:live:x:h5'").fetchone()
    assert o["direction_hit"] == 1 and o["trade_return_pct"] == pytest.approx(10.0 - truth.COST_PCT)


def test_expected_move_error_is_measured(conn):
    closes = [100.0] * 30 + [101.0] * 100
    df = frame(closes, end="2026-09-30")
    put(conn, "CCC", df)
    hist = {"observations": 50, "hit_rate_pct": 60.0, "avg_fwd20_pct": 4.0}
    res = fake_result(ticker="CCC", day=str(df.index[29].date()), hist=hist, stop=None)
    res["proposal"]["stop"] = 90.0
    journal.record(conn, res, NOW)
    f = conn.execute(
        "SELECT * FROM forecasts WHERE source = 'research' AND horizon_days = 20"
    ).fetchone()
    assert f["expected_move_pct"] == 4.0 and f["confidence"] == 0.6
    truth.score(conn, datetime(2026, 12, 1, tzinfo=UTC))
    o = conn.execute("SELECT * FROM forecast_outcomes WHERE forecast_id = ?", (f["id"],)).fetchone()
    assert o["error_pct"] == pytest.approx(1.0 - 4.0)


def test_missing_prices_are_unscorable_never_invented(conn):
    truth.record_scan(conn, scan(day="2026-01-05", ticker="NODATA"), NOW)
    early = truth.score(conn, datetime(2026, 1, 8, tzinfo=UTC))
    assert early["waiting_for_prices"] >= 1 and early["unscorable"] == 0
    late = truth.score(conn, datetime(2026, 6, 1, tzinfo=UTC))
    assert late["unscorable"] == len(truth.HORIZONS)
    rows = conn.execute("SELECT actual_return_pct, direction_hit FROM forecast_outcomes").fetchall()
    assert all(r[0] is None and r[1] is None for r in rows)


def test_report_groups_and_flags_small_samples(conn, tmp_path):
    closes = [100.0] * 30 + [101.0] * 100
    df = frame(closes, end="2026-09-30")
    put(conn, "AAA", df)
    truth.record_scan(conn, scan(day=str(df.index[29].date())), NOW)
    truth.score(conn, datetime(2026, 12, 1, tzinfo=UTC))
    rep = truth.report(conn)
    assert rep["counts"]["scored"] == len(truth.HORIZONS)
    assert rep["by_source"]["scan"]["direction_accuracy_pct"] == 100.0
    assert rep["by_source"]["scan"]["enough"] is False
    assert "pullback" in rep["by_strategy"] and "no confidence given" in rep["by_confidence"]
    path = truth.write_dashboard(tmp_path, rep, NOW)
    text = (tmp_path / path).read_text()
    assert "too few" in text and "Intelligence Dashboard" in text


def test_empty_dashboard_says_so_without_numbers(conn, tmp_path):
    rep = truth.report(conn)
    text = (tmp_path / truth.write_dashboard(tmp_path, rep, NOW)).read_text()
    assert "No forecast has reached its horizon yet" in text


class FakeBroker:
    def __init__(self, orders):
        self.orders = orders

    def get(self, base, path, params=None):
        assert path == "/v2/orders" and params["status"] == "closed"
        return self.orders


def test_live_bot_fills_are_imported_once(conn):
    orders = [
        {
            "id": "o1",
            "client_order_id": "atlas-entry-nl-AAPL-20260601-1015",
            "symbol": "AAPL",
            "side": "buy",
            "filled_qty": "10",
            "filled_avg_price": "190.5",
            "filled_at": "2026-06-01T14:15:00Z",
            "asset_class": "us_equity",
        },
        {  # an exit, not an entry
            "id": "o2",
            "client_order_id": "atlas-exit-AAPL-20260602-1500",
            "symbol": "AAPL",
            "side": "sell",
            "filled_qty": "10",
            "filled_avg_price": "195",
            "filled_at": "2026-06-02T19:00:00Z",
        },
        {  # crypto is skipped
            "id": "o3",
            "client_order_id": "atlas-entry-cb-BTCUSD-20260601-1015",
            "symbol": "BTC/USD",
            "side": "buy",
            "filled_qty": "0.1",
            "filled_avg_price": "60000",
            "filled_at": "2026-06-01T14:15:00Z",
            "asset_class": "crypto",
        },
        {  # never filled
            "id": "o4",
            "client_order_id": "atlas-entry-nl-MSFT-20260601-1015",
            "symbol": "MSFT",
            "side": "buy",
            "filled_qty": "0",
            "filled_avg_price": None,
            "filled_at": None,
        },
    ]
    out = truth.import_live_fills(conn, FakeBroker(orders), NOW)
    assert out["forecasts_added"] == len(truth.HORIZONS)
    assert truth.import_live_fills(conn, FakeBroker(orders), NOW)["forecasts_added"] == 0
    f = conn.execute("SELECT * FROM forecasts WHERE horizon_days = 1").fetchone()
    assert f["strategy"] == "live:nl" and f["reference_price"] == 190.5
    assert f["reference_day"] == "2026-06-01" and f["actionable"] == 1
    assert truth.import_live_fills(conn, None, NOW) == {"skipped": "Alpaca keys not set"}


def test_kind_parsing():
    assert truth._kind_of("atlas-entry-nl-AAPL-20260528-1015") == "nl"  # noqa: SLF001
    assert truth._kind_of("atlas-stop-AAPL-20260528-1015") is None  # noqa: SLF001


def test_old_fills_skip_horizons_that_already_ended(conn):
    orders = [
        {
            "id": "old",
            "client_order_id": "atlas-entry-nl-AAPL-20260519-1015",
            "symbol": "AAPL",
            "side": "buy",
            "filled_qty": "1",
            "filled_avg_price": "100",
            "filled_at": "2026-05-20T14:15:00Z",
        }
    ]
    # NOW is 2026-06-01: the 1- and 5-day horizons from May 20 are already over
    truth.import_live_fills(conn, FakeBroker(orders), NOW)
    hs = sorted(r[0] for r in conn.execute("SELECT horizon_days FROM forecasts"))
    assert hs == [20, 60]
