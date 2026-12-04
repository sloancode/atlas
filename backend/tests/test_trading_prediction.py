"""Prediction-market strategy (prediction.py) with a fake broker: no network, no Claude."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import respx

from app.core.config import ALPACA_PAPER_BASE_URL as T
from app.services.trading import engine
from app.services.trading import prediction as pm
from app.services.trading.cli import state_from_responses

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)
CFG = replace(pm.DEFAULT, mode="trade")
CLOSE = (NOW + timedelta(days=3)).isoformat()


def contract(sym, title="Will it happen?", event=None, close=CLOSE, subtitle=""):
    return {
        "symbol": sym,
        "event": event or "-".join(sym.split("-")[:2]),
        "title": title,
        "subtitle": subtitle,
        "rules": "",
        "close": close,
        "status": "active",
        "result": "",
        "categories": ["economics"],
    }


def fc(p, conf="high"):
    return {"p_yes": p, "confidence": conf, "reason": "r", "source": "test", "at": NOW.isoformat()}


# ---------- reading answers ----------


def test_parse_quote_variants():
    assert pm.parse_quote({"bp": 0.4, "ap": 0.45}) == (0.4, 0.45)
    assert pm.parse_quote({"yes_bid": 40, "yes_ask": 45}) == (0.4, 0.45)  # cents
    assert pm.parse_quote({"no_bid": 0.55, "no_ask": 0.6}) == (0.4, 0.45)  # from the No side
    assert pm.parse_quote({"bp": 0.4}) is None  # one-sided: no trade
    assert pm.parse_quote({"bp": 0, "ap": 0.5}) is None
    assert pm.parse_quote({"bp": 0.6, "ap": 0.5}) is None  # crossed


def test_parse_quotes_shapes():
    assert pm.parse_quotes({"quotes": {"A-B-C": {"bp": 0.1, "ap": 0.2}}}) == {"A-B-C": (0.1, 0.2)}
    assert pm.parse_quotes({"quotes": [{"symbol": "X", "bp": 0.1, "ap": 0.2}]}) == {"X": (0.1, 0.2)}
    assert pm.parse_quotes([{"S": "Y", "quote": {"bp": 0.3, "ap": 0.35}}]) == {"Y": (0.3, 0.35)}


def test_is_event_and_rows():
    assert pm.is_event({"asset_class": "event_contract"})
    assert pm.is_event({"symbol": "X", "event_outcome": "no"})
    assert not pm.is_event({"asset_class": "us_equity"})
    assert pm.rows({"contracts": [{"symbol": "a"}], "next_page_token": None}, "contracts") == [
        {"symbol": "a"}
    ]
    assert pm.rows([{"symbol": "b"}]) == [{"symbol": "b"}]


def test_config_typo_never_means_trade(monkeypatch):
    monkeypatch.setenv("ATLAS_PREDICT_MODE", "trdae")
    assert pm.config_from_env().mode == "watch"
    monkeypatch.setenv("ATLAS_PREDICT_MODE", "trade")
    monkeypatch.setenv("ATLAS_PREDICT_BUDGET_USD", "500")
    c = pm.config_from_env()
    assert c.mode == "trade" and c.budget_usd == 500


# ---------- crypto model ----------


def _bars(price, n=72, wiggle=0.004):
    return [{"c": price * (1 + (wiggle if i % 2 else -wiggle))} for i in range(n)] + [{"c": price}]


def test_crypto_model_direction():
    close = (NOW + timedelta(hours=6)).isoformat()
    bars = {"BTC/USD": _bars(100_000)}
    above = contract("KXBTCD-26DEC0217-T90000", "Bitcoin price above $90,000?", close=close)
    far = pm.crypto_estimate(above, bars, NOW)
    assert far and far["p_yes"] > 0.95 and far["confidence"] == "model"
    below = contract("KXBTCD-26DEC0217-T110000", "Bitcoin price below $110,000?", close=close)
    assert pm.crypto_estimate(below, bars, NOW)["p_yes"] > 0.95
    unclear = contract("KXBTCD-26DEC0217-T95000", "Bitcoin price at 5pm?", close=close)
    assert pm.crypto_estimate(unclear, bars, NOW) is None
    assert pm.crypto_estimate(contract("KXFED-26DEC-T4.00", "above"), bars, NOW) is None


# ---------- decisions ----------


def run_plan(**kw):
    args = dict(
        contracts={"KXA-1-X": contract("KXA-1-X")},
        prices={"KXA-1-X": (0.40, 0.42)},
        forecasts={"KXA-1-X": fc(0.70)},
        positions=[],
        open_orders=[],
        cash=100_000.0,
        realized_usd=0.0,
        entries_today=0,
        now=NOW,
        cfg=CFG,
    )
    args.update(kw)
    return pm.plan(**args)


def test_buys_yes_when_fair_value_is_well_above_the_ask():
    orders, _, summary = run_plan()
    (o,) = orders
    # fair = 0.41 + 0.7 * (0.70 - 0.41) = 0.613; edge = 0.613 - 0.42 - 0.02 = 0.17
    assert (o.action, o.outcome, o.limit) == ("buy", "yes", 0.42)
    assert o.qty * (0.42 + CFG.fee) <= CFG.max_per_market_usd
    assert summary["status"] == "ok"
    p = o.payload("atlasp-entry-x")
    assert p["type"] == "limit" and p["event_outcome"] == "yes" and p["limit_price"] == "0.42"


def test_buys_no_when_market_is_too_high():
    orders, _, _ = run_plan(prices={"KXA-1-X": (0.80, 0.82)}, forecasts={"KXA-1-X": fc(0.40)})
    (o,) = orders
    assert o.outcome == "no" and o.limit == 0.20  # a No costs 1 - yes bid


def test_no_bet_on_small_edge_or_low_confidence():
    assert run_plan(forecasts={"KXA-1-X": fc(0.48)})[0] == []
    # low confidence: fair = 0.41 + 0.25 * 0.29 = 0.48 -> edge 0.04, too small
    assert run_plan(forecasts={"KXA-1-X": fc(0.70, "low")})[0] == []


def test_wide_spread_and_extreme_prices_skipped():
    assert run_plan(prices={"KXA-1-X": (0.30, 0.45)})[0] == []
    assert run_plan(prices={"KXA-1-X": (0.01, 0.02)}, forecasts={"KXA-1-X": fc(0.5)})[0] == []


def test_loss_limit_pauses_new_bets():
    orders, _, summary = run_plan(realized_usd=-600.0)
    assert orders == [] and summary["status"].startswith("paused")


def test_budget_and_event_caps():
    cons = {s: contract(s, event="KXA-1") for s in ("KXA-1-X", "KXA-1-Y", "KXA-1-Z")}
    prices = {s: (0.40, 0.42) for s in cons}
    fcs = {s: fc(0.70) for s in cons}
    orders, _, _ = run_plan(contracts=cons, prices=prices, forecasts=fcs)
    spent = sum(o.qty * (o.limit + CFG.fee) for o in orders)
    assert spent <= CFG.max_per_event_usd + 0.01  # one event's sibling markets share a cap
    orders, _, _ = run_plan(cash=50.0)
    assert sum(o.qty * (o.limit + CFG.fee) for o in orders) <= 50.0


def test_sells_when_market_pays_more_than_fair_value():
    pos = [
        {
            "symbol": "KXA-1-X",
            "qty": "100",
            "avg_entry_price": "0.40",
            "event_outcome": "yes",
            "cost_basis": "40",
            "unrealized_pl": "40",
        }
    ]
    orders, _, _ = run_plan(
        positions=pos, prices={"KXA-1-X": (0.80, 0.82)}, forecasts={"KXA-1-X": fc(0.60)}
    )
    (o,) = orders
    assert (o.action, o.outcome, o.qty, o.limit) == ("sell", "yes", 100, 0.80)
    held, _, _ = run_plan(
        positions=pos, prices={"KXA-1-X": (0.60, 0.62)}, forecasts={"KXA-1-X": fc(0.70)}
    )
    assert held == []  # still worth holding; no re-buy of a held market either


def test_stale_own_orders_canceled():
    old = (NOW - timedelta(minutes=30)).isoformat()
    oo = [
        {"id": "o1", "symbol": "KXB-1-X", "client_order_id": "atlasp-entry-1", "submitted_at": old},
        {"id": "o2", "symbol": "KXC-1-X", "client_order_id": "manual", "submitted_at": old},
    ]
    orders, _, _ = run_plan(open_orders=oo)
    assert [o.order_id for o in orders if o.action == "cancel"] == ["o1"]


# ---------- bookkeeping ----------


def test_settle_sold_and_resolved():
    st = pm.load_state(NOW)
    st["held"] = {
        "S-1-A": {"qty": 10, "avg": 0.4, "outcome": "yes"},
        "R-1-B": {"qty": 20, "avg": 0.3, "outcome": "no"},
    }
    st["contracts"] = {"R-1-B": {"result": "no"}}
    closed = [{"symbol": "S-1-A", "side": "sell", "filled_avg_price": "0.7"}]
    done = pm.settle(st, [], closed, NOW)
    pl = {d["symbol"]: d["pl_usd"] for d in done}
    assert pl == {"S-1-A": 2.8, "R-1-B": 14.0}  # 10x0.30-0.20 fees; 20x(1-0.30)
    assert st["realized_usd"] == 16.8 and st["held"] == {}


# ---------- one full cycle against a fake broker ----------


class FakeBroker:
    def __init__(self):
        self.sent, self.calls = [], []

    def get(self, base, path, params=None):
        self.calls.append(path)
        if path.endswith("/series"):
            return {
                "series": [
                    {"symbol": "KXCPI", "category": "Economics"},
                    {"symbol": "KXNFL", "category": "Sports"},
                ]
            }
        if path.endswith("/events"):
            asked = params["series_symbols"].split(",")
            assert asked[0] == "KXBTCD" and "KXCPI" in asked and "KXNFL" not in asked
            return {"events": [{"symbol": "KXCPI-26DEC", "status": "active"}]}
        if path.endswith("/contracts"):
            return {
                "contracts": [
                    {
                        "symbol": "KXCPI-26DEC-T0.3",
                        "event_symbol": "KXCPI-26DEC",
                        "title": "CPI above 0.3%?",
                        "status": "active",
                        "close_ts": CLOSE,
                        "result": "",
                    }
                ],
                "next_page_token": None,
            }
        if path.endswith("/latest/quotes"):
            return {"quotes": {"KXCPI-26DEC-T0.3": {"bp": 0.30, "ap": 0.32}}}
        raise AssertionError(path)

    def submit(self, payload):
        self.sent.append(payload)
        return True, "accepted"

    def cancel(self, oid):
        return True, "canceled"


class FakeClaude:
    def __init__(self, p):
        self.p, self.n = p, 0
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kw):
        self.n += 1
        ctx = json.loads(kw["messages"][0]["content"])
        sym = ctx["markets"][0]["symbol"]
        ans = {"forecasts": [{"symbol": sym, "p_yes": self.p, "confidence": "high", "reason": "x"}]}
        return SimpleNamespace(
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=json.dumps(ans))],
        )


def test_cycle_end_to_end():
    b, claude = FakeBroker(), FakeClaude(0.65)
    data = {"account": {"cash": "100000"}, "event_positions": [], "event_open_orders": []}
    rep = pm.cycle(b, data, NOW, cfg=CFG, client=claude, news=lambda t, n: ["CPI hot"])
    assert claude.n == 1 and "forecast 1 of 1" in rep["forecaster"]
    (sent,) = b.sent
    assert sent["symbol"] == "KXCPI-26DEC-T0.3" and sent["event_outcome"] == "yes"
    assert sent["client_order_id"].startswith("atlasp-entry-")
    # runs again within 5 minutes: does nothing
    assert "next check" in pm.cycle(b, data, NOW + timedelta(minutes=2), cfg=CFG)["status"]
    # 10 minutes later: forecast cached (no new Claude call), market already ordered/held
    b2 = FakeBroker()
    data["event_open_orders"] = [{"symbol": "KXCPI-26DEC-T0.3", "submitted_at": NOW.isoformat()}]
    pm.cycle(b2, data, NOW + timedelta(minutes=10), cfg=CFG, client=claude)
    assert claude.n == 1 and b2.sent == [] and "/series" not in b2.calls


def test_watch_mode_places_nothing():
    b = FakeBroker()
    data = {"account": {"cash": "100000"}}
    rep = pm.cycle(
        b, data, NOW, cfg=replace(CFG, mode="watch"), client=FakeClaude(0.65), news=lambda t, n: []
    )
    assert b.sent == [] and rep["orders"] and rep["orders"][0]["result"].startswith("watch")


def test_safe_cycle_never_raises(monkeypatch):
    monkeypatch.setenv("ATLAS_PREDICT_MODE", "trade")

    class Broken:
        def get(self, *a, **k):
            raise RuntimeError("boom")

    assert pm.safe_cycle(Broken(), {}, NOW)["status"] == "error"


# ---------- the stock bot never sees event contracts ----------

ACCOUNT = {
    "account_number": "PA1",
    "equity": "100000",
    "last_equity": "100000",
    "cash": "100000",
    "buying_power": "200000",
}
EVENT_POS = {
    "symbol": "KXCPI-26DEC-T0.3",
    "qty": "50",
    "avg_entry_price": "0.3",
    "current_price": "0.4",
    "side": "long",
    "asset_class": "event_contract",
    "event_outcome": "yes",
}
STOCK_POS = {
    "symbol": "AAPL",
    "qty": "10",
    "avg_entry_price": "200",
    "current_price": "210",
    "side": "long",
    "asset_class": "us_equity",
}


@respx.mock
def test_broker_state_splits_event_contracts():
    respx.get(f"{T}/v2/account").mock(return_value=httpx.Response(200, json=ACCOUNT))
    respx.get(f"{T}/v2/positions").mock(
        return_value=httpx.Response(200, json=[EVENT_POS, STOCK_POS])
    )
    respx.get(f"{T}/v2/orders").mock(
        return_value=httpx.Response(
            200,
            json=[{"symbol": "KXCPI-26DEC-T0.3", "side": "buy", "asset_class": "event_contract"}],
        )
    )
    respx.get(f"{T}/v2/account/portfolio/history").mock(
        return_value=httpx.Response(200, json={"equity": [], "timestamp": []})
    )
    st = engine.broker_state(engine.PaperBroker("PK", "S"), NOW)
    assert [p["symbol"] for p in st["positions"]] == ["AAPL"]
    assert [p["symbol"] for p in st["event_positions"]] == ["KXCPI-26DEC-T0.3"]
    assert st["open_orders"] == [] and len(st["event_open_orders"]) == 1


def test_stock_state_ignores_event_contracts():
    state, _ = state_from_responses(
        account=ACCOUNT,
        positions=[EVENT_POS, STOCK_POS],
        open_orders=[],
        closed_orders=[],
        history={},
        now=NOW,
        paper=True,
    )
    assert [p.symbol for p in state.positions] == ["AAPL"]


def test_claude_spend_is_paced_over_the_month(monkeypatch):
    monkeypatch.setenv("ATLAS_PREDICT_MONTHLY_USD", "10")
    st = pm.load_state(NOW)  # Dec 2: at most 3/30 of $10 so far
    st["spent_usd"] = 1.5
    c = contract("KXA-1-X")
    note = pm.claude_forecasts([c], {"KXA-1-X": (0.4, 0.42)}, st, NOW, CFG, FakeClaude(0.6))
    assert note.startswith("Claude resting") and st["forecasts"] == {}


def test_crypto_series_are_always_looked_up_first():
    class Many(FakeBroker):
        def get(self, base, path, params=None):
            if path.endswith("/series"):  # lots of wanted series, none of them crypto
                return {
                    "series": [{"symbol": f"KXE{i}", "category": "Economics"} for i in range(99)]
                }
            if path.endswith("/events"):
                self.calls.append(params["series_symbols"])
                return {"events": []}
            raise AssertionError(path)

    b = Many()
    pm.discover(b, NOW, CFG)
    asked = ",".join(b.calls).split(",")
    assert set(pm.CRYPTO_SERIES) <= set(asked) and len(asked) == CFG.max_series


def test_server_line_says_how_close_predictions_came():
    from app.services.trading import server

    line = server.summarize(
        {
            "plan": [],
            "predictions": {
                "priced": "40 of 50 markets have a two-sided Yes quote",
                "status": "ok",
                "best_ideas": [{"symbol": "KXBTCD-X-T1", "edge": 0.031}],
                "orders": [],
            },
        }
    )
    assert "40 of 50" in line and "+0.03" in line


def test_predict_check_shows_the_last_server_cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_REPORT_DIR", str(tmp_path))
    assert "no saved" in pm.last_cycle()
    (tmp_path / "2026-12-03.jsonl").write_text(
        json.dumps({"predictions": {"priced": "3 of 9", "skipped": list(range(9))}})
        + "\n"
        + json.dumps({"plan": []})
        + "\n"
    )
    last = pm.last_cycle()
    assert last["priced"] == "3 of 9" and len(last["skipped"]) == 5
