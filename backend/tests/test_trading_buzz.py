"""Daily buzz check (buzz.py): last30days is faked, so no network and no subprocess."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from app.services.trading import analyst, buzz
from tests.test_trading_analyst import FakeClient, entry, state

NOW = datetime(2026, 12, 1, 12, 20, tzinfo=UTC)


def test_topics():
    assert buzz.topic_for("NVDA") == "$NVDA stock"
    assert buzz.topic_for("BTC/USD") == "$BTC.X crypto"
    assert buzz.topic_for("ETHUSD") == "$ETH.X crypto"
    assert buzz.topic_for("ABCDW") is None  # warrant
    assert buzz.topic_for("BRK.B") is None


def test_pick_symbols_order_and_limit():
    positions = [{"symbol": "HELD"}]
    orders = [
        {"symbol": "OLD", "filled_at": "2026-11-01T15:00:00Z", "filled_qty": "5"},
        {"symbol": "RCNT", "filled_at": "2026-11-30T15:00:00Z", "filled_qty": "5"},
        {"symbol": "NOFL", "submitted_at": "2026-11-30T15:00:00Z", "filled_qty": "0"},
    ]
    actives = {"most_actives": [{"symbol": "ACT"}, {"symbol": "HELD"}]}
    movers = {
        "gainers": [{"symbol": "SMALL", "percent_change": 9, "price": 6}],
        "losers": [
            {"symbol": "BIG", "percent_change": -30, "price": 20},
            {"symbol": "PENNY", "percent_change": -50, "price": 1},
        ],
    }
    got = buzz.pick_symbols(positions, orders, actives, movers, NOW, 10)
    assert got == ["HELD", "RCNT", "ACT", "BIG", "SMALL"]
    assert buzz.pick_symbols(positions, orders, actives, movers, NOW, 2) == ["HELD", "RCNT"]


def test_child_env_carries_no_keys(monkeypatch, tmp_path):
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    env = buzz.child_env(str(tmp_path))
    assert "secret" not in env.values()
    assert env["HOME"] == str(tmp_path)
    assert env["LAST30DAYS_KEYCHAIN_DISABLE"] == "1"


def test_check_symbol_runs_engine_with_free_sources_only(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return NS(
            returncode=0, stdout="\x1b[1mNVDA buzz\x1b[0m\n\nStockTwits 70% bullish\n", stderr=""
        )

    monkeypatch.setenv("ALPACA_API_KEY_ID", "secret")
    r = buzz.check_symbol("NVDA", 7, buzz.DEFAULT_SOURCES, runner=fake_run)
    assert r == {"ok": True, "brief": "NVDA buzz\nStockTwits 70% bullish"}
    assert "$NVDA stock" in seen["cmd"] and "--quick" in seen["cmd"]
    assert seen["cmd"][seen["cmd"].index("--search") + 1] == buzz.DEFAULT_SOURCES
    assert "secret" not in seen["env"].values()


def test_check_symbol_reports_failures():
    def boom(cmd, **kw):
        raise buzz.subprocess.TimeoutExpired(cmd, 1)

    assert buzz.check_symbol("NVDA", 7, "reddit", runner=boom)["ok"] is False
    failed = buzz.check_symbol(
        "NVDA", 7, "reddit", runner=lambda c, **k: NS(returncode=2, stdout="", stderr="bad")
    )
    assert failed == {"ok": False, "error": "bad"}


def test_load_ignores_stale_and_failed(tmp_path):
    buzz.save(
        {
            "made_at": NOW.isoformat(),
            "symbols": {"AAA": {"ok": True, "brief": "hyped"}, "BBB": {"ok": False, "error": "x"}},
        }
    )
    assert buzz.load(NOW + timedelta(hours=5)) == {"AAA": "hyped"}
    assert buzz.load(NOW + timedelta(hours=40)) == {}
    buzz.buzz_file().write_text("not json")
    assert buzz.load(NOW) == {}


def test_analyst_sees_buzz_only_for_matching_symbol(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-real-key")
    st = state()
    buzz.save(
        {"made_at": st.now.isoformat(), "symbols": {"AAA": {"ok": True, "brief": "euphoric"}}}
    )
    client = FakeClient(
        {
            "decisions": [
                {"symbol": "AAA", "verdict": "shrink", "size": 0.5, "reason": "crowded"},
                {"symbol": "ZZZ", "verdict": "approve", "size": 1, "reason": "ok"},
            ],
            "market_note": "calm",
        }
    )
    rv = analyst.review([entry("AAA"), entry("ZZZ")], {}, st, st.now, client=client)
    sent = json.loads(client.calls[0]["messages"][0]["content"])
    by_sym = {t["symbol"]: t for t in sent["proposed_trades"]}
    assert by_sym["AAA"]["social_buzz"] == "euphoric"
    assert "social_buzz" not in by_sym["ZZZ"]
    assert "social buzz for 1 of 2" in rv.status
    assert rv.decisions["AAA"]["size"] == 0.5
