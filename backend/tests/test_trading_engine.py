"""Automatic runner against a mocked Alpaca API (no network)."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.core.config import ALPACA_DATA_BASE_URL as D
from app.core.config import ALPACA_PAPER_BASE_URL as T
from app.services.trading import engine, regime
from app.services.trading.news import score_articles, score_text
from app.services.trading.planner import Action

NOW = datetime(2026, 11, 28, 3, 0, tzinfo=UTC)  # Friday 10 PM ET: stocks closed
ACCOUNT = {
    "account_number": "PA1TEST",
    "equity": "100000",
    "last_equity": "100000",
    "cash": "100000",
    "non_marginable_buying_power": "100000",
    "buying_power": "200000",
    "shorting_enabled": True,
}


def test_keyword_news_scores():
    assert score_text("Acme beats estimates and raises guidance") == 2
    assert score_text("Acme beats on revenue") == 1
    assert score_text("Acme downgraded at Big Bank; faces lawsuit") == -2
    assert score_text("Acme announces date of annual meeting") == 0
    arts = [
        {"headline": "Acme beats estimates", "symbols": ["ACME"]},
        {"headline": "Acme downgraded", "symbols": ["ACME"]},
        {"headline": "Stocks that beat estimates today", "symbols": ["A", "B", "C", "D"]},
        {"headline": "Bitcoin ETF approval lifts crypto", "symbols": ["BTCUSD"]},
    ]
    scores = score_articles(arts)
    assert scores["ACME"]["score"] == 1 and "beats" in scores["ACME"]["why"]
    assert "A" not in scores  # round-up skipped
    assert scores["BTCUSD"]["score"] == 1


def test_candidates_skip_warrants_and_cheap_movers():
    actives = {"most_actives": [{"symbol": "NVDA"}, {"symbol": "ABCDW"}, {"symbol": "BRK.B"}]}
    movers = {
        "gainers": [{"symbol": "PENY", "price": 1.2}, {"symbol": "AMD", "price": 150}],
        "losers": [{"symbol": "NVDA", "price": 100}],
    }
    assert engine.pick_candidates(actives, movers, ["TSLA"], ["XOM"]) == [
        "TSLA",
        "NVDA",
        "AMD",
        "XOM",
    ]


def test_news_symbols_never_crowded_out():
    actives = {
        "most_actives": [{"symbol": f"A{chr(65 + i // 26)}{chr(65 + i % 26)}"} for i in range(100)]
    }
    cands = engine.pick_candidates(actives, {}, ["NVDA"], [])
    assert cands[0] == "NVDA" and len(cands) == engine.MAX_CANDIDATES


@respx.mock
def test_news_follows_pages():
    route = respx.get(f"{D}/v1beta1/news").mock(
        side_effect=[
            httpx.Response(200, json={"news": [{"id": 1}], "next_page_token": "p2"}),
            httpx.Response(200, json={"news": [{"id": 2}], "next_page_token": None}),
        ]
    )
    got = engine.PaperBroker("PK", "S").news(NOW)
    assert [a["id"] for a in got] == [1, 2]
    assert route.calls[1].request.url.params["page_token"] == "p2"


def test_data_feed_env(monkeypatch):
    monkeypatch.delenv("ALPACA_DATA_FEED", raising=False)
    assert engine.data_feed() == "iex"
    monkeypatch.setenv("ALPACA_DATA_FEED", "SIP")
    assert engine.data_feed() == "sip"
    monkeypatch.setenv("ALPACA_DATA_FEED", "live")
    with pytest.raises(engine.EngineError):
        engine.data_feed()


def test_order_payloads():
    entry = Action(
        "short",
        "BAD",
        "r",
        side="sell",
        qty=10,
        order_class="bracket",
        stop_loss_stop_price=105.5,
        take_profit_limit_price=89.0,
        client_order_id="atlasn-entry-BAD-x",
    )
    assert engine.payload_for(entry) == {
        "symbol": "BAD",
        "side": "sell",
        "client_order_id": "atlasn-entry-BAD-x",
        "qty": "10",
        "type": "market",
        "time_in_force": "gtc",
        "order_class": "bracket",
        "take_profit": {"limit_price": "89"},
        "stop_loss": {"stop_price": "105.5"},
    }
    oco = engine.payload_for(
        Action(
            "stop",
            "X",
            "r",
            side="sell",
            qty=5,
            stop_loss_stop_price=95.0,
            take_profit_limit_price=110.0,
        )
    )
    assert oco["order_class"] == "oco" and oco["type"] == "limit"
    cs = engine.payload_for(
        Action(
            "crypto_stop",
            "BTC/USD",
            "r",
            side="sell",
            qty=0.162644999,
            stop_price=60123.8,
            limit_price=59522.5,
        )
    )
    assert cs["qty"] == "0.162644999" and cs["type"] == "stop_limit"
    assert engine.payload_for(Action("cancel", "X", "r", order_id="1")) is None


def test_broker_refuses_live_accounts_and_other_hosts():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"account_number": "123456"})

    b = engine.PaperBroker("PK", "S", transport=httpx.MockTransport(handler))
    with pytest.raises(engine.EngineError, match="not for a paper account"):
        b.account()
    with pytest.raises(engine.EngineError, match="non-paper"):
        b.get("https://api.alpaca.markets", "/v2/account")
    with pytest.raises(engine.EngineError):
        engine.PaperBroker("", "")


def _hourly_breakout(n: int = 80) -> list[dict]:
    rows = []
    for i in range(n):
        c = 100 + 0.1 * i if i < n - 1 else 110.0
        t = (NOW - timedelta(hours=n - i)).isoformat().replace("+00:00", "Z")
        rows.append({"t": t, "o": c, "h": c + 0.2, "l": c - 0.2, "c": c, "v": 1})
    return rows


@respx.mock
def test_run_buys_crypto_then_places_its_stop():
    respx.get(f"{T}/v2/account").respond(json=ACCOUNT)
    respx.get(f"{T}/v2/clock").respond(json={"is_open": False})
    respx.get(f"{T}/v2/account/portfolio/history").respond(json={"equity": [100000]})
    respx.get(f"{T}/v2/orders").respond(json=[])
    btc = {
        "symbol": "BTCUSD",
        "qty": "90.68",
        "avg_entry_price": "110",
        "current_price": "110",
        "side": "long",
        "asset_class": "crypto",
    }
    respx.get(f"{T}/v2/positions").mock(
        side_effect=[httpx.Response(200, json=[]), httpx.Response(200, json=[btc])]
    )
    respx.get(f"{D}/v1beta1/news").respond(json={"news": []})
    respx.get(f"{T}/v2/assets").respond(500)  # discovery fails -> fixed 12-pair list
    respx.get(f"{D}/v1beta3/crypto/us/bars").respond(
        json={"bars": {"BTC/USD": _hourly_breakout()}, "next_page_token": None}
    )
    posted = respx.post(f"{T}/v2/orders").mock(
        side_effect=[
            httpx.Response(200, json={"id": "o1", "status": "accepted"}),
            httpx.Response(422, json={"message": "client_order_id must be unique"}),
        ]
    )
    report = engine.run(engine.PaperBroker("PK", "S"), now=NOW, sleep=lambda s: None)
    bodies = [json.loads(c.request.content) for c in posted.calls]
    assert bodies[0]["symbol"] == "BTC/USD" and bodies[0]["side"] == "buy"
    assert bodies[1]["type"] == "stop_limit" and bodies[1]["qty"] == "90.68"
    r1, r2 = report["rounds"][0]["results"], report["rounds"][1]["results"]
    assert r1[0]["ok"] and r2[0]["ok"] and "already placed" in r2[0]["result"]
    assert report["market_open"] is False


@respx.mock
def test_dry_run_places_nothing(monkeypatch, capsys):
    respx.get(f"{T}/v2/account").respond(json=ACCOUNT)
    respx.get(f"{T}/v2/clock").respond(json={"is_open": False})
    respx.get(f"{T}/v2/account/portfolio/history").respond(json={"equity": [100000]})
    respx.get(f"{T}/v2/orders").respond(json=[])
    respx.get(f"{T}/v2/positions").respond(json=[])
    respx.get(f"{D}/v1beta1/news").respond(json={"news": []})
    respx.get(f"{T}/v2/assets").respond(500)  # discovery fails -> fixed 12-pair list
    respx.get(f"{D}/v1beta3/crypto/us/bars").respond(json={"bars": {"BTC/USD": _hourly_breakout()}})
    posted = respx.post(f"{T}/v2/orders")
    monkeypatch.setenv("ALPACA_API_KEY_ID", "PK")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "SECRETVALUE")
    # LIVE no longer opens breakouts; switch them on here so there is an order to not place.
    crypto_on = dataclasses.replace(engine.LIVE, entry_kinds=frozenset({"nl", "cb"}))
    monkeypatch.setattr(engine, "LIVE", crypto_on)
    assert engine.main(["--paper", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert not posted.called and "SECRETVALUE" not in out
    # The automatic runner uses config.LIVE: crypto buys back on (2026-12-07), planned only.
    rnd = json.loads(out)["rounds"][0]
    assert [a["action"] for a in rnd["actions"]] == ["crypto_buy"]
    assert engine.main(["--dry-run"]) == 2  # --paper is required


# ---------- wider crypto universe, screener floors, merged news ----------


def _bars(price: float, vol: float, n: int = 30) -> list[dict]:
    return [
        {
            "t": (NOW - timedelta(hours=n - i)).isoformat().replace("+00:00", "Z"),
            "o": price,
            "h": price,
            "l": price,
            "c": price,
            "v": vol,
        }
        for i in range(n)
    ]


@respx.mock
def test_crypto_universe_discovers_liquid_pairs_and_keeps_holdings():
    respx.get(f"{T}/v2/assets").respond(
        json=[
            {"symbol": "BTC/USD", "tradable": True},
            {"symbol": "PEPE/USD", "tradable": True},
            {"symbol": "ETH/USD", "tradable": True},
            {"symbol": "ETH/BTC", "tradable": True},  # not a USD pair
            {"symbol": "OLD/USD", "tradable": False},
            {"symbol": "DOGE/USD", "tradable": True},
        ]
    )
    bars = {
        "BTC/USD": _bars(100.0, 1_000),  # $100k/hour -> $2.4M/day
        "ETH/USD": _bars(10.0, 5_000),  # $50k/hour
        "PEPE/USD": _bars(0.001, 1_000),  # thin
        "DOGE/USD": _bars(0.1, 1_000),  # thin, but held
    }
    route = respx.get(f"{D}/v1beta3/crypto/us/bars").respond(json={"bars": bars})
    cfg = engine.DEFAULT.__class__(crypto_max_pairs=5, crypto_pairs=())
    pairs, got, note = engine.crypto_universe(engine.PaperBroker("PK", "S"), NOW, cfg, ["DOGEUSD"])
    assert pairs == ("BTC/USD", "ETH/USD", "DOGE/USD")  # most liquid first, holding kept
    assert set(got) == set(pairs) and "2 of 4" in note
    assert "ETH/BTC" not in route.calls[0].request.url.params["symbols"]
    cfg1 = engine.DEFAULT.__class__(crypto_max_pairs=1, crypto_pairs=())
    pairs, _, _ = engine.crypto_universe(engine.PaperBroker("PK", "S"), NOW, cfg1, [])
    assert pairs == ("BTC/USD",)
    core = engine.DEFAULT.__class__(crypto_max_pairs=1, crypto_pairs=("ETH/USD", "SOL/USD"))
    pairs, _, _ = engine.crypto_universe(engine.PaperBroker("PK", "S"), NOW, core, [])
    assert pairs == ("BTC/USD", "ETH/USD")  # thin core coins stay in; unlisted SOL is dropped


@respx.mock
def test_crypto_universe_falls_back_to_fixed_list():
    respx.get(f"{T}/v2/assets").respond(503)
    respx.get(f"{D}/v1beta3/crypto/us/bars").respond(json={"bars": {}})
    pairs, _, note = engine.crypto_universe(engine.PaperBroker("PK", "S"), NOW, engine.DEFAULT, [])
    assert pairs == engine.DEFAULT.crypto_pairs and "discovery failed" in note


def test_dollar_volume_ignores_the_forming_hour():
    rows = _bars(10.0, 100, n=24) + [
        {"t": NOW.isoformat().replace("+00:00", "Z"), "c": 10.0, "v": 1e9}
    ]
    assert engine.dollar_volume_24h(rows, NOW) == 24 * 1_000


def test_screen_drops_cheap_and_thin_screener_picks_only():
    def snap(p, v):
        return {"latestTrade": {"p": p}, "prevDailyBar": {"c": p, "v": v}}

    snaps = {
        "OK": snap(20, 100_000),
        "PENNY": snap(2, 10_000_000),
        "THIN": snap(20, 1_000),
        "NEWSY": snap(2, 10),  # news symbol: left for the planner's own filters
    }
    kept, dropped = engine.screen(snaps, {"NEWSY"}, engine.DEFAULT)
    assert set(kept) == {"OK", "NEWSY"}
    assert {d["symbol"] for d in dropped} == {"PENNY", "THIN"}


def test_merge_scores_adds_and_clamps():
    a = {"X": {"score": 2, "why": "beat"}, "Y": {"score": 1, "why": "upgrade"}}
    b = {"X": {"score": 1, "why": "8-K"}, "Y": {"score": -1, "why": "8-K item 3.02"}}
    assert engine.merge_scores(a, b) == {"X": {"score": 2, "why": "beat"}}


@respx.mock
def test_collect_news_skips_edgar_without_user_agent(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    respx.get(f"{D}/v1beta1/news").respond(json={"news": []})
    _, scores, status = engine.collect_news(engine.PaperBroker("PK", "S"), NOW)
    assert scores == {} and status["sec_edgar"].startswith("skipped")


@respx.mock
def test_collect_news_survives_an_edgar_outage(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "ATLAS test test@example.com")
    article = {"headline": "ACME beats estimates", "symbols": ["ACME"]}
    respx.get(f"{D}/v1beta1/news").respond(json={"news": [article]})
    respx.get("https://www.sec.gov/cgi-bin/browse-edgar").respond(503)
    logs = []
    _, scores, status = engine.collect_news(engine.PaperBroker("PK", "S"), NOW, log=logs.append)
    assert scores["ACME"]["score"] == 2 and status["sec_edgar"].startswith("error")
    assert logs and "EDGAR" in logs[0]


def test_drawdown_reset_date_env(monkeypatch):
    monkeypatch.delenv("ATLAS_DRAWDOWN_RESET_DATE", raising=False)
    assert engine.drawdown_reset_date() is None
    monkeypatch.setenv("ATLAS_DRAWDOWN_RESET_DATE", "2026-12-01")
    assert str(engine.drawdown_reset_date()) == "2026-12-01"
    monkeypatch.setenv("ATLAS_DRAWDOWN_RESET_DATE", "soon")
    with pytest.raises(engine.EngineError):
        engine.drawdown_reset_date()


@respx.mock
def test_market_open_run_scans_news_first_and_screens_movers(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    now = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)  # Monday 11 AM ET
    respx.get(f"{T}/v2/account").respond(json=ACCOUNT)
    respx.get(f"{T}/v2/clock").respond(json={"is_open": True})
    respx.get(f"{T}/v2/account/portfolio/history").respond(json={"equity": [100000]})
    respx.get(f"{T}/v2/orders").respond(json=[])
    respx.get(f"{T}/v2/positions").respond(json=[])
    respx.get(f"{T}/v2/assets").respond(500)
    respx.get(f"{D}/v1beta3/crypto/us/bars").respond(json={"bars": {}})
    respx.get(f"{D}/v1beta1/news").respond(
        json={"news": [{"headline": "ACME raises guidance", "symbols": ["ACME"]}]}
    )
    respx.get(f"{D}/v1beta1/screener/stocks/most-actives").respond(
        json={"most_actives": [{"symbol": "THIN"}, {"symbol": "BIG"}]}
    )
    respx.get(f"{D}/v1beta1/screener/stocks/movers").respond(
        json={"gainers": [{"symbol": "PENY", "price": 3}], "losers": []}
    )

    def snap(p, v):
        return {
            "latestTrade": {"p": p},
            "dailyBar": {"t": now.isoformat(), "o": p, "h": p, "l": p, "c": p, "v": v, "vw": p},
            "prevDailyBar": {"t": "2026-11-27T05:00:00Z", "c": p, "v": v},
        }

    snaps = respx.get(f"{D}/v2/stocks/snapshots").respond(
        json={"ACME": snap(50, 10), "THIN": snap(50, 100), "BIG": snap(50, 10_000_000)}
    )
    daily = respx.get(f"{D}/v2/stocks/bars").respond(json={"bars": {}})
    report = engine.run(engine.PaperBroker("PK", "S"), dry_run=True, now=now)
    asked = snaps.calls[0].request.url.params["symbols"].split(",")
    assert asked == ["ACME", "THIN", "BIG"]  # news first; PENY under $5 never asked for
    assert daily.calls[0].request.url.params["symbols"] == ",".join(regime.REGIME_SYMBOLS)
    assert daily.calls[1].request.url.params["symbols"] == "ACME,BIG,SPY"  # THIN screened out
    assert [d["symbol"] for d in report["screened_out"]] == ["THIN"]
    assert report["news_scores"]["ACME"]["score"] == 2
    assert report["crypto_pairs"] == list(engine.DEFAULT.crypto_pairs)


@respx.mock
def test_no_crypto_entries_skips_discovery_but_keeps_held_and_prediction_coins():
    assets = respx.get(f"{T}/v2/assets").respond(json=[])
    route = respx.get(f"{D}/v1beta3/crypto/us/bars").respond(json={"bars": {}})
    pairs, _, note = engine.crypto_universe(
        engine.PaperBroker("PK", "S"),
        NOW,
        dataclasses.replace(engine.LIVE, entry_kinds=frozenset({"nl"})),
        ["AVAXUSD", "PEPEUSD"],
    )
    assert not assets.called  # no asset list download
    assert pairs[:2] == ("AVAX/USD", "PEPE/USD")  # held coins kept, so stops still work
    assert set(engine.prediction_pairs()) <= set(pairs)
    assert "SOL/USD" in route.calls[0].request.url.params["symbols"]
    assert "held and prediction" in note


@respx.mock
def test_rate_limit_is_retried_then_reported():
    waits = []
    route = respx.get(f"{T}/v2/clock").mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json={"is_open": False})]
    )
    b = engine.PaperBroker("PK", "S", waits=(2.0, 5.0), sleep=waits.append)
    assert b.get(T, "/v2/clock") == {"is_open": False}
    assert route.call_count == 2 and waits == [2.0]
    respx.get(f"{T}/v2/account").respond(429, headers={"retry-after": "60"})
    with pytest.raises(engine.EngineError, match="429"):
        b.get(T, "/v2/account")
    assert waits == [2.0, 10.0, 10.0]  # capped at 10 s, then gives up


def test_refused_request_names_the_endpoint_and_reason():
    def handler(req):
        if req.url.path == "/v2/account":
            return httpx.Response(401, json={"message": "unauthorized."})
        return httpx.Response(403, json={"message": "subscription does not permit"})

    b = engine.PaperBroker("PK", "S", transport=httpx.MockTransport(handler))
    with pytest.raises(engine.EngineError, match=r"PAPER keys\): GET /v2/account said"):
        b.get(engine.ALPACA_PAPER_BASE_URL, "/v2/account")
    with pytest.raises(engine.EngineError, match=r"HTTP 403\): GET /v2/positions said 'sub"):
        b.get(engine.ALPACA_PAPER_BASE_URL, "/v2/positions")
    # a refused ORDER fails only that order; the cycle goes on
    ok, msg = b.submit({"symbol": "AAA", "qty": 1, "side": "sell"})
    assert not ok and msg.startswith("HTTP 403")
