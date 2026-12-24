"""Self-adjusting (adapt.py): practice trades, patterns, strategies switched on and off."""

import dataclasses
import random
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx

from app.services.trading import adapt, engine, vault
from app.services.trading.backtest import VARIANTS, run_backtest
from app.services.trading.config import LIVE
from app.services.trading.planner import NewsScore, make_plan
from tests.test_trading_planner import CFG, NOW, daily, state, up_snap

AT = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)  # Monday 10:00 ET


def sig(symbol="ACME", kind="ml", side="long", entry=100.0, stop=95.0, target=110.0, traits=()):
    return {
        "symbol": symbol,
        "kind": kind,
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "traits": list(traits),
    }


def bar(t, o, h, lo, c):
    return {"t": t.isoformat(), "o": o, "h": h, "l": lo, "c": c}


def finished(rs, kind="ml", traits=(), per_day=2, start=date(2026, 10, 1)):
    """Finished practice trades with these results, `per_day` a day."""
    out = []
    for i, r in enumerate(rs):
        day = start + timedelta(days=i // per_day)
        at = datetime(day.year, day.month, day.day, 15, tzinfo=UTC)
        out.append(
            {
                "symbol": f"S{i}",
                "kind": kind,
                "side": "long",
                "at": at.isoformat(),
                "day": day.isoformat(),
                "traits": list(traits),
                "closed": (at + timedelta(days=1)).isoformat(),
                "how": "stop",
                "r": r,
            }
        )
    return out


def one(ad, *bars, upto=None):
    ad.advance({"ACME": list(bars)}, upto or AT + timedelta(days=30), LIVE)
    return ad.done[-1] if ad.done else None


# ---------- practice trades ----------


def test_practice_trade_hits_target_and_pays_costs():
    ad = adapt.Adapt()
    ad.observe([sig()], AT, LIVE)
    one(ad, bar(AT, 100, 104, 99, 103), upto=AT + timedelta(minutes=5))
    assert ad.open and not ad.done
    d = one(ad, bar(AT + timedelta(minutes=5), 103, 111, 103, 110))
    assert d["how"] == "target" and d["r"] == pytest.approx((10 - 0.2) / 5)


def test_stop_counts_when_a_bar_touches_both_and_gaps_fill_at_the_open():
    ad = adapt.Adapt()
    ad.observe([sig()], AT, LIVE)
    assert one(ad, bar(AT, 100, 111, 94, 100))["r"] == pytest.approx((-5 - 0.2) / 5, abs=1e-3)
    ad = adapt.Adapt()
    ad.observe([sig(side="short", stop=105, target=90)], AT, LIVE)
    d = one(ad, bar(AT, 107, 108, 106, 107))  # opened above the short's stop
    assert d["how"] == "stop" and d["r"] == pytest.approx((-7 - 0.2) / 5, abs=1e-3)


def test_flat_trade_closes_after_the_max_hold_and_splits_are_thrown_away():
    ad = adapt.Adapt()
    ad.observe([sig()], AT, LIVE)
    assert one(ad, bar(AT + timedelta(days=3), 100, 101, 100, 100.5))["how"] == "time"
    ad = adapt.Adapt()
    ad.observe([sig()], AT, LIVE)
    assert one(ad, bar(AT, 50, 50, 50, 50)) is None and not ad.open


def test_only_new_finished_regular_hours_bars_count():
    ad = adapt.Adapt()
    ad.observe([sig()], AT, LIVE)
    crash = (100, 100, 90, 90)
    ad.advance(
        {
            "ACME": [
                bar(AT - timedelta(minutes=5), *crash),  # before the signal
                bar(AT.replace(hour=22), *crash),  # after the close
                bar(AT + timedelta(days=1), *crash),  # not finished yet
            ]
        },
        AT + timedelta(days=1, minutes=4),
        LIVE,
    )
    assert ad.open and not ad.done


def test_a_stock_is_practised_once_until_the_wait_is_over():
    ad = adapt.Adapt()
    assert ad.observe([sig(), sig()], AT, LIVE) == 1
    one(ad, bar(AT, 100, 111, 100, 110))
    assert ad.observe([sig()], AT + timedelta(days=1), LIVE) == 0
    assert ad.observe([sig()], AT + timedelta(days=4), LIVE) == 1


# ---------- patterns ----------


def mixed(bad_r, good_r, n=30, trait="move=big"):
    return finished([bad_r + 0.1 * (i % 3) for i in range(n)], "nl", [trait]) + finished(
        [good_r + 0.1 * (i % 3) for i in range(n)], "nl", ["move=small"]
    )


def test_clear_patterns_change_sizes_and_are_logged():
    ad = adapt.Adapt(done=mixed(-0.6, 0.5))
    changes = ad.decide(AT, LIVE)
    assert ad.active == {"nl|move=big": 0.5, "nl|move=small": 1.5}
    assert ad.factor("nl", ["move=big"])[0] == 0.5
    assert ad.factor("ml", ["move=big"])[0] == 1.0  # another strategy: its own record
    assert "over 10% today" in changes[0]["what"] and "30 trades" in changes[0]["why"]
    assert ad.decide(AT, LIVE) == []  # nothing new, nothing logged
    ad.done = []
    assert {c["to"] for c in ad.decide(AT, LIVE)} == {1.0} and not ad.active


def test_good_and_bad_patterns_together_keep_the_normal_size():
    ad = adapt.Adapt(active={"nl|move=big": 0.5, "nl|news=strong": 1.5})
    assert ad.factor("nl", ["move=big", "news=strong"]) == (1.0, "")


def test_few_trades_or_few_days_are_not_a_pattern():
    ad = adapt.Adapt(done=mixed(-0.6, 0.5, n=10))
    assert ad.decide(AT, LIVE) == []
    ad = adapt.Adapt(done=finished([-0.8] * 40, "nl", ["move=big"], per_day=40) + mixed(0, 0.5))
    ad.done = [r for r in ad.done if r["r"] != 0]
    rows = [r for r in ad.done if "move=big" in r["traits"] and r["r"] == -0.8]
    assert adapt.score(rows).days == 1 and adapt.score(rows).t == 0.0


def test_pure_luck_rarely_moves_anything():
    """200 bots whose signals have no real pattern and no edge: few changes, few switch-ons."""
    rng = random.Random(7)  # noqa: S311 - a repeatable simulation
    acted = switched = 0
    for _ in range(200):
        rows = []
        for kind in ("nl", "ml"):
            rs = [rng.choice((-1.04, -1.04, 1.96)) for _ in range(60)]
            rows += finished(rs, kind)
        for r in rows:
            r["traits"] = [rng.choice(("move=small", "move=medium", "move=big"))]
        ad = adapt.Adapt(done=rows)
        ad.decide(AT, LIVE)
        acted += len(ad.active)
        switched += bool(ad.on)
    assert acted <= 200 * 6 * 0.03
    assert switched <= 200 * 0.03


# ---------- strategies on and off ----------

WINNER = [1.0, -0.4, 0.8, 0.5] * 12


def test_a_proven_strategy_is_switched_on_small_and_off_again_when_it_loses():
    ad = adapt.Adapt(done=finished(WINNER, "ml"))
    (c,) = ad.decide(AT, LIVE)
    assert c["to"] == "on" and "48 practice trades" in c["why"]
    assert ad.config(LIVE).entry_kinds == LIVE.entry_kinds | {"ml"}
    assert ad.max_mult("ml", LIVE) == 0.25 and ad.max_mult("nl", LIVE) == 1.0

    later = AT + timedelta(days=12)
    ad.done += finished([-1.0] * 20, "ml", start=date(2026, 12, 1))
    (c,) = ad.decide(later, LIVE)
    assert c["to"] == "off" and ad.config(LIVE).entry_kinds == LIVE.entry_kinds
    # Its old good record doesn't bring it straight back: only new practice counts.
    assert ad.decide(later + timedelta(days=1), LIVE) == []


@pytest.mark.parametrize(
    "rs,per_day",
    [
        (WINNER[:36], 2),  # too few trades
        (WINNER, 6),  # too few days
        ([-0.1] * 46 + [3.0, 3.0], 2),  # two lucky trades carry it
        ([1.0, 0.8] * 14 + [-0.2, -0.1] * 12, 2),  # good once, not lately
    ],
)
def test_weak_evidence_switches_nothing_on(rs, per_day):
    ad = adapt.Adapt(done=finished(rs, "ml", per_day=per_day))
    assert ad.decide(AT, LIVE) == []


def test_one_switch_a_day_and_crypto_breakouts_stay_off():
    ad = adapt.Adapt(done=finished(WINNER, "ml") + finished(WINNER, "rl") + finished(WINNER, "cb"))
    ad.decide(AT, LIVE)
    ad.decide(AT + timedelta(minutes=15), LIVE)
    assert len(ad.on) == 1
    ad.decide(AT + timedelta(days=1), LIVE)
    ad.decide(AT + timedelta(days=2), LIVE)
    assert set(ad.on) == {"ml", "rl"}


# ---------- in the planner ----------


def good_news(ad, cfg=LIVE, **kw):
    return make_plan(
        state(
            {"ACME": up_snap()}, news={"ACME": NewsScore(2, "ACME raises guidance")}, adapt=ad, **kw
        ),
        cfg,
    )


def test_switched_off_signal_is_practised_not_bought_until_switched_on():
    ad = adapt.Adapt()
    st = state({"ACME": up_snap()}, adapt=ad)  # momentum, no news
    plan = make_plan(st, LIVE)
    assert not plan.actions
    (s,) = plan.signals
    assert (s["kind"], s["entry"], s["side"]) == ("ml", 106.0, "long")
    assert s["stop"] < 106 < s["target"] and "news=none" in s["traits"]
    ad.on["ml"] = NOW.isoformat()
    (a,) = make_plan(st, ad.config(LIVE)).actions
    assert a.qty == 125  # full size would risk $1,000 at a $2 stop = 500 shares


def test_patterns_size_the_trade_but_never_above_full_size():
    cfg = dataclasses.replace(LIVE, max_position_pct=100.0)  # so only the multiplier matters
    bad, good = (
        adapt.Adapt(active={"nl|news=strong": 0.5}),
        adapt.Adapt(active={"nl|news=strong": 1.5}),
    )

    def buy(ad, mult):
        return good_news(ad, cfg, size_mult={"nl": mult}).actions[0]

    assert buy(None, 1.0).qty == 500
    assert buy(bad, 1.0).qty == 250 and "did worse so far" in buy(bad, 1.0).reason
    assert buy(good, 0.25).qty == 187
    assert buy(good, 1.0).qty == 500  # already at full size


def test_without_adapt_nothing_is_practised():
    assert good_news(None).signals == []
    assert not CFG.adapt and LIVE.adapt


def test_features_cover_only_known_traits():
    f = adapt.features(
        last=112,
        prev_close=100,
        volume=3_000_000,
        daily=daily(),
        news_score=-1,
        session_frac=0.5,
        now=AT,
        market=daily(),
    )
    assert f == [
        "news=mild",
        "move=big",
        "volume=extreme",
        "time=morning",
        "before=steady",
        "market=up",
    ]
    assert set(f) <= set(adapt.TRAITS)


# ---------- files, engine, vault ----------


def test_state_round_trip_log_and_damaged_file(tmp_path):
    ad = adapt.Adapt(done=finished(WINNER, "ml"))
    ad.observe([sig()], AT, LIVE)
    ad.decide(AT, LIVE)
    adapt.save(ad, tmp_path)
    again = adapt.load(tmp_path)
    assert again.to_dict() == ad.to_dict() and list(again.on) == ["ml"]
    assert adapt.read_log(tmp_path)[0]["to"] == "on"
    (tmp_path / adapt.STATE_FILE).write_text("{broken")
    assert adapt.load(tmp_path).done == [] and (tmp_path / "adapt.bad").exists()


def test_refresh_asks_for_prices_every_15_minutes_only():
    ad = adapt.Adapt()
    ad.observe([sig()], AT, LIVE)
    calls = []

    def fetch(symbols, start, end):
        calls.append((symbols, start, end))
        return {"ACME": [bar(AT, 100, 111, 100, 110)]}

    now = AT + timedelta(minutes=20)
    adapt.refresh(ad, fetch, now, LIVE)
    adapt.refresh(ad, fetch, now + timedelta(minutes=5), LIVE)
    assert calls == [(["ACME"], AT, AT + timedelta(minutes=15))]
    assert len(ad.done) == 1


def test_off_switch(monkeypatch):
    assert adapt.enabled(LIVE) and not adapt.enabled(CFG)
    monkeypatch.setenv("ATLAS_ADAPT", "off")
    assert not adapt.enabled(LIVE)


@respx.mock
def test_engine_keeps_what_it_knows_when_prices_fail_and_never_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path))
    ad = adapt.Adapt(on={"ml": AT.isoformat()})
    ad.observe([sig()], AT, LIVE)
    adapt.save(ad, tmp_path)
    b = engine.PaperBroker("PK", "S")
    url = "https://data.alpaca.markets/v2/stocks/bars"
    respx.get(url).mock(return_value=httpx.Response(500))
    report = {}
    got = engine.start_adapting(b, LIVE, AT + timedelta(hours=1), True, report)
    assert got.on and got.open and "500" in report["adapt_error"]

    respx.get(url).respond(json={"bars": {"ACME": [bar(AT, 100, 111, 100, 110)]}})
    report = {}
    got = engine.start_adapting(b, LIVE, AT + timedelta(hours=1), True, report)
    assert len(got.done) == 1
    engine.finish_adapting(got, [sig("NEW")], LIVE, AT, report, keep=False)
    assert len(adapt.load(tmp_path).open) == 1 and not adapt.load(tmp_path).done  # dry run
    engine.finish_adapting(got, [], LIVE, AT, report, keep=True)
    assert adapt.load(tmp_path).open[0]["symbol"] == "NEW"

    monkeypatch.setattr(adapt, "load", lambda folder: 1 / 0)
    report = {}
    assert engine.start_adapting(b, LIVE, AT, True, report) is None
    assert "ZeroDivisionError" in report["adapt_error"]


def test_vault_note_and_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path / "state"))
    ad = adapt.Adapt(done=finished(WINNER, "ml") + mixed(-0.6, 0.5))
    changes = ad.decide(AT, LIVE)
    report = {
        "adapt": {**ad.summary(AT, LIVE), "always_on": ["cn", "nl"]},
        "adapt_changes": changes,
        "rounds": [],
    }
    adapt.save(ad, tmp_path / "state")
    folder = tmp_path / "vault"
    folder.mkdir()
    vault.record_cycle(report, AT, "ok", folder)
    text = (folder / vault.ADAPT_FILE).read_text()
    assert text.startswith("---\ngenerated: true\n---")  # so it isn't read back as an owner note
    assert "momentum long: switched on, at most x0.25 size" in text
    assert "| momentum long | yes, the bot switched it on | 48 |" in text
    assert "🔧 the bot adjusted itself" in (folder / "Journal" / "2026-11-30.md").read_text()
    assert "[[Self-adjustments]]" in (folder / vault.STATUS_FILE).read_text()


# ---------- in the backtest ----------


def test_backtest_practises_switched_off_signals():
    from tests.test_trading_backtest import _data

    card = run_backtest(_data(), cfg=LIVE, log=lambda m: None)
    assert card["trades"] == 0  # momentum is off in the live rules ...
    assert card["backtest"]["adapt"]["practice"]["ml"]["practice_trades"] == 1  # ... but practised
    off = run_backtest(_data(), cfg=LIVE, variant=VARIANTS["no_adapt"], log=lambda m: None)
    assert "adapt" not in off["backtest"]
