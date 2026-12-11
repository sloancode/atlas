"""AI analyst (analyst.py) with a fake Claude client: no network, no cost."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pandas as pd

from app.services.trading import analyst
from app.services.trading.planner import Action, Position, Snapshot, State

NOW = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)


def state():
    daily = pd.DataFrame({"close": [100.0 + i for i in range(25)]})
    return State(
        now=NOW,
        equity=100_000.0,
        last_equity=99_000.0,
        buying_power=200_000.0,
        account_is_paper=True,
        shorting_enabled=True,
        positions=[Position("OLD", 10, 50.0, 55.0)],
        open_orders=[],
        closed_orders=[],
        equity_history=[],
        snapshots={"AAA": Snapshot(110, 105, 106, 108, 1e6)},
        daily={"AAA": daily},
        allocation={"nl": {"status": "learning", "trades": 2, "win_rate": 0.5, "avg_ret_pct": 1}},
    )


def entry(sym, qty=40, action="buy", kind="nl"):
    return Action(
        action,
        sym,
        "news +2 (beats); above VWAP",
        side="buy",
        qty=qty,
        stop_loss_stop_price=100.0,
        take_profit_limit_price=120.0,
        client_order_id=f"atlasn-entry-{kind}-{sym}-20261130-1100",
    )


class FakeClient:
    def __init__(self, answer, stop_reason="end_turn", tokens=(10_000, 1_000)):
        self.calls = []
        self._resp = NS(
            stop_reason=stop_reason,
            content=[NS(type="text", text=json.dumps(answer))],
            usage=NS(input_tokens=tokens[0], output_tokens=tokens[1]),
        )
        self.beta = NS(messages=NS(create=self._create))
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        return self._resp


ANSWER = {
    "decisions": [
        {"symbol": "AAA", "verdict": "approve", "size": 1, "reason": "clean breakout"},
        {"symbol": "BBB", "verdict": "shrink", "size": 0.5, "reason": "news is a day old"},
        {"symbol": "CCC", "verdict": "reject", "size": 0, "reason": "headline is about a rival"},
        {"symbol": "ZZZ", "verdict": "reject", "size": 0, "reason": "not proposed: ignored"},
    ],
    "market_note": "Tech strong, small caps weak.",
}


def test_review_approves_shrinks_and_rejects():
    client = FakeClient(ANSWER)
    actions = [entry("AAA"), entry("BBB"), entry("CCC"), Action("cancel", "OLD", "x", order_id="1")]
    rv = analyst.review(actions, {"articles": []}, state(), NOW, client=client)
    # routine check on the cheap model: 10k tokens in x $0.10/M + 1k out x $0.50/M
    assert rv.status.startswith("reviewed 3 trade(s) with claude-haiku-5-5")
    assert rv.cost_usd == 0.0015
    skipped = []
    kept = analyst.apply(actions, rv, skipped)
    assert [a.symbol for a in kept] == ["AAA", "BBB", "OLD"]  # cancels pass through untouched
    assert kept[1].qty == 20 and "analyst: size x0.5" in kept[1].reason
    assert skipped == [{"symbol": "CCC", "reason": "analyst rejected: headline is about a rival"}]
    sent = json.loads(client.calls[0]["messages"][0]["content"])
    assert [t["symbol"] for t in sent["proposed_trades"]] == ["AAA", "BBB", "CCC"]
    assert sent["proposed_trades"][0]["daily_closes_last_20"][-1] == 124.0
    assert client.calls[0]["model"] == "claude-haiku-5-5"
    assert client.calls[0]["output_config"]["effort"] == "low"


def test_big_trade_goes_to_the_stronger_model():
    client = FakeClient(ANSWER)
    rv = analyst.review([entry("AAA", qty=100)], {}, state(), NOW, client=client)  # 11% of equity
    assert client.calls[0]["model"] == "claude-sonnet-5-5" and rv.cost_usd == 0.03
    assert client.calls[0]["fallbacks"] == "default"  # refusal fallback on


def test_analyst_can_never_enlarge_a_trade():
    answer = {
        "decisions": [{"symbol": "AAA", "verdict": "shrink", "size": 5, "reason": "x"}],
        "market_note": "",
    }
    rv = analyst.review([entry("AAA")], {}, state(), NOW, client=FakeClient(answer))
    kept = analyst.apply([entry("AAA")], rv, [])
    assert kept[0].qty == 40


def test_off_without_key_and_rules_decide(monkeypatch):
    rv = analyst.review([entry("AAA")], {}, state(), NOW)
    assert rv.status.startswith("off") and analyst.apply([entry("AAA")], rv, []) != []


def test_monthly_cap_stops_calls():
    st = analyst.load_state(NOW)
    st["spent_usd"] = 20.0
    analyst.save_state(st)
    client = FakeClient(ANSWER)
    rv = analyst.review([entry("AAA")], {}, state(), NOW, client=client)
    assert "monthly cap" in rv.status and not client.calls


def test_spend_adds_up_and_resets_each_month():
    analyst.review([entry("AAA")], {}, state(), NOW, client=FakeClient(ANSWER))
    analyst.review([entry("AAA")], {}, state(), NOW, client=FakeClient(ANSWER))
    assert analyst.load_state(NOW)["spent_usd"] == 0.003
    assert analyst.load_state(datetime(2026, 12, 1, tzinfo=UTC))["spent_usd"] == 0


def test_rejected_symbol_is_not_asked_again_for_30_minutes():
    analyst.review([entry("CCC")], {}, state(), NOW, client=FakeClient(ANSWER))
    client = FakeClient(ANSWER)
    rv = analyst.review([entry("CCC")], {}, state(), NOW + timedelta(minutes=10), client=client)
    assert not client.calls and rv.decisions["CCC"]["verdict"] == "reject"
    later = FakeClient(ANSWER)
    analyst.review([entry("CCC")], {}, state(), NOW + timedelta(minutes=40), client=later)
    assert later.calls


def test_refusal_or_bad_answer_falls_back_to_rules_but_counts_cost():
    rv = analyst.review([entry("AAA")], {}, state(), NOW, client=FakeClient({}, "refusal"))
    assert rv.status.startswith("error, rules decided alone") and not rv.decisions
    assert analyst.load_state(NOW)["spent_usd"] == 0.0015


def test_crypto_shrink_keeps_six_decimals():
    answer = {
        "decisions": [{"symbol": "BTC/USD", "verdict": "shrink", "size": 0.5, "reason": "x"}],
        "market_note": "",
    }
    a = entry("BTC/USD", qty=0.123457, action="crypto_buy", kind="cb")
    rv = analyst.review([a], {}, state(), NOW, client=FakeClient(answer))
    assert analyst.apply([a], rv, [])[0].qty == 0.061728


def _crypto_run(monkeypatch, verdict):
    import respx

    from app.core.config import ALPACA_DATA_BASE_URL as D
    from app.core.config import ALPACA_PAPER_BASE_URL as T
    from app.services.trading import engine
    from tests.test_trading_engine import ACCOUNT, _hourly_breakout

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-real-key")
    asked = []

    def fake_ask(context, model, client=None):
        asked.append(context)
        sym = context["proposed_trades"][0]["symbol"]
        return {
            "decisions": [{"symbol": sym, "verdict": verdict, "size": 0.5, "reason": "test"}],
            "market_note": "quiet",
        }, 0.01

    monkeypatch.setattr(analyst, "ask_claude", fake_ask)
    now = datetime(2026, 11, 28, 3, 0, tzinfo=UTC)
    with respx.mock:
        respx.get(f"{T}/v2/account").respond(json=ACCOUNT)
        respx.get(f"{T}/v2/clock").respond(json={"is_open": False})
        respx.get(f"{T}/v2/account/portfolio/history").respond(json={"equity": [100000]})
        respx.get(f"{T}/v2/orders").respond(json=[])
        respx.get(f"{T}/v2/positions").respond(json=[])
        respx.get(f"{D}/v1beta1/news").respond(json={"news": []})
        respx.get(f"{T}/v2/assets").respond(500)
        respx.get(f"{D}/v1beta3/crypto/us/bars").respond(
            json={"bars": {"BTC/USD": _hourly_breakout()}, "next_page_token": None}
        )
        posted = respx.post(f"{T}/v2/orders").respond(json={"id": "o1", "status": "accepted"})
        report = engine.run(engine.PaperBroker("PK", "S"), now=now, sleep=lambda s: None)
        bodies = [json.loads(c.request.content) for c in posted.calls]
    return report, bodies, asked


def test_engine_drops_a_trade_the_analyst_rejects(monkeypatch):
    report, bodies, asked = _crypto_run(monkeypatch, "reject")
    assert len(asked) == 1 and bodies == []
    assert report["analyst"]["decisions"]["BTC/USD"]["verdict"] == "reject"
    assert report["analyst"]["market_note"] == "quiet"


def test_engine_shrinks_a_trade_once_per_run(monkeypatch):
    report, bodies, asked = _crypto_run(monkeypatch, "shrink")
    assert len(asked) == 1 and bodies[0]["symbol"] == "BTC/USD"
    assert "analyst: size x0.5" in report["rounds"][0]["actions"][0]["reason"]


def test_clean_reason_strips_trailing_markup():
    from app.services.trading.analyst import clean_reason

    assert clean_reason("No headlines support it.](ignore)") == "No headlines support it."
    assert clean_reason("Market in correction.<br>Shrink.</think>") == "Market in correction."
    assert clean_reason("Unsupported by any headline.}") == "Unsupported by any headline."
    assert clean_reason("Plain reason, 36% win rate (14 trades).") == (
        "Plain reason, 36% win rate (14 trades)."
    )


def test_advise_only_keeps_full_size_and_notes_verdict():
    rv = analyst.Review(
        "reviewed",
        {
            "AAA": {"verdict": "reject", "size": 0.0, "reason": "weak catalyst"},
            "BBB": {"verdict": "shrink", "size": 0.25, "reason": "light volume"},
        },
    )
    skipped = []
    kept = analyst.apply([entry("AAA"), entry("BBB")], rv, skipped, advise_only=True)
    assert [(a.symbol, a.qty) for a in kept] == [("AAA", 40), ("BBB", 40)] and skipped == []
    assert "analyst advice (not applied): reject (weak catalyst)" in kept[0].reason
    assert "shrink x0.25" in kept[1].reason


def test_reject_mult_keeps_rejected_trades_small():
    rv = analyst.Review(
        "reviewed",
        {
            "AAA": {"verdict": "reject", "size": 0.0, "reason": "weak catalyst"},
            "BBB": {"verdict": "shrink", "size": 0.5, "reason": "light volume"},
            "CCC": {"verdict": "approve", "size": 1.0, "reason": "strong"},
        },
    )
    skipped = []
    kept = analyst.apply([entry("AAA"), entry("BBB"), entry("CCC")], rv, skipped, reject_mult=0.25)
    assert [(a.symbol, a.qty) for a in kept] == [("AAA", 10), ("BBB", 20), ("CCC", 40)]
    assert skipped == []
    assert "rejected, kept at x0.25 to keep learning (weak catalyst)" in kept[0].reason
    # without reject_mult a rejection still drops the trade
    assert [a.symbol for a in analyst.apply([entry("AAA")], rv, [])] == []


def test_live_rules_follow_analyst_and_wider_crypto_stops():
    from app.services.trading.config import DEFAULT, LIVE

    assert not LIVE.analyst_advise_only and not DEFAULT.analyst_advise_only
    assert LIVE.analyst_reject_mult == 0.25 and DEFAULT.analyst_reject_mult == 0.0
    assert LIVE.crypto_min_stop_pct == 4.0 and LIVE.crypto_stop_atr_mult == 3.0
