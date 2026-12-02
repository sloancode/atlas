"""Market health (regime.py) on synthetic daily bars."""

import json

import pandas as pd

from app.services.trading import analyst, regime
from tests.test_trading_analyst import FakeClient, entry, state


def bars(closes, vols=None):
    vols = vols or [1_000_000.0] * len(closes)
    idx = [f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(len(closes))]
    return pd.DataFrame(
        {
            "open": closes,
            "high": [c * 1.005 for c in closes],
            "low": [c * 0.995 for c in closes],
            "close": closes,
            "volume": vols,
        },
        index=idx,
    )


def test_distribution_days_count_drops_on_higher_volume_and_stalls():
    closes = [100.0, 99.7, 99.75, 99.0, 99.5]  # -0.3% hv, +0.05% hv (stall), -0.75% lv, up
    vols = [100.0, 200.0, 300.0, 100.0, 200.0]
    d = regime.distribution_days(bars(closes, vols))
    assert d == {"distribution": 1, "stalling": 1, "effective": 1.5}


def test_distribution_days_expire_after_25_sessions():
    closes = [100.0, 99.0] + [99.0 + 0.5 * i for i in range(1, 30)]
    vols = [100.0, 200.0] + [100.0] * 29
    assert regime.distribution_days(bars(closes, vols))["distribution"] == 0


def test_labels_uptrend_and_correction():
    up = bars([100.0 + i * 0.3 for i in range(260)])
    r = regime.assess({"SPY": up, "QQQ": up})
    assert r["label"] == "confirmed uptrend"
    assert r["indexes"]["SPY"]["vs_200d_avg_pct"] > 0
    down = bars([200.0 - i * 0.4 for i in range(260)])
    assert regime.assess({"SPY": down, "QQQ": down})["label"] == "correction"


def test_heavy_distribution_flags_pressure():
    closes, vols = [100.0 + i * 0.3 for i in range(240)], [100.0] * 240
    for k in range(6):  # six distribution days in the last 25 sessions
        i = 220 + 3 * k
        closes[i] = closes[i - 1] * 0.995
        vols[i] = vols[i - 1] * 2
        for j in range(i + 1, 240):
            closes[j] = closes[j] * 0.995
    r = regime.assess({"SPY": bars(closes, vols)})
    assert r["distribution_days_effective"] >= 6
    assert "pressure" in r["label"]


def test_defensive_rotation_and_missing_spy():
    up = bars([100.0 + i for i in range(60)])
    flat = bars([100.0] * 60)
    r = regime.assess({"SPY": up, "XLU": up, "XLP": up, "XLK": flat, "XLY": flat})
    assert r["defensive_minus_growth_20d_pct"] > 0
    assert regime.assess({"QQQ": up}) == {}
    assert "market:" in regime.one_line(r)


def test_analyst_gets_market_and_volume_context(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-real-key")
    st = state()
    st.daily["AAA"]["volume"] = 100_000.0
    client = FakeClient(
        {
            "decisions": [{"symbol": "AAA", "verdict": "approve", "size": 1, "reason": "ok"}],
            "market_note": "x",
        }
    )
    market = {"label": "correction", "distribution_days_effective": 6}
    analyst.review([entry("AAA")], {"market_regime": market}, st, st.now, client=client)
    sent = json.loads(client.calls[0]["messages"][0]["content"])
    assert sent["market"]["label"] == "correction"
    t = sent["proposed_trades"][0]
    assert t["today"]["rel_volume"] > 0
    assert t["change_20d_before_today_pct"] > 0
    assert "episodic-pivot" in client.calls[0]["system"]
    # an error from the regime fetch is not passed on
    client2 = FakeClient(client._resp and json.loads(client._resp.content[0].text))
    analyst.review([entry("AAA")], {"market_regime": {"error": "x"}}, st, st.now, client=client2)
    assert "market" not in json.loads(client2.calls[0]["messages"][0]["content"])


def test_buy_size_mult_by_market_label():
    from app.services.trading.regime import buy_size_mult

    assert buy_size_mult({"label": "confirmed uptrend"}) == (1.0, "confirmed uptrend")
    assert buy_size_mult({"label": "pullback below the 50-day"})[0] == 0.5
    assert buy_size_mult({"label": "uptrend under heavy pressure"})[0] == 0.5
    assert buy_size_mult({"label": "correction"})[0] == 0.0
    assert buy_size_mult({}) == (1.0, "unknown")
