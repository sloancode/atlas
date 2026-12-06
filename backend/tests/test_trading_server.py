"""Always-on server mode: wake-ups, stream parsing, reports (no network)."""

import json
import threading
from datetime import UTC, datetime

from app.services.trading import server


def test_news_symbols_and_trade_fill():
    frames = [
        {"T": "success", "msg": "authenticated"},
        {"T": "n", "headline": "Acme beats", "symbols": ["ACME", "BETA"]},
        {"T": "n", "headline": "More Acme", "symbols": ["ACME"]},
    ]
    assert server.news_symbols(frames) == ["ACME", "BETA"]
    fill = {"stream": "trade_updates", "data": {"event": "fill", "order": {"symbol": "AAPL"}}}
    assert server.trade_fill(fill) == "fill AAPL"
    assert server.trade_fill({"stream": "trade_updates", "data": {"event": "new"}}) is None
    assert server.trade_fill({"stream": "listening"}) is None


def test_frames_handles_binary_and_junk():
    assert server._frames(b'{"stream": "authorization", "data": {"status": "authorized"}}')
    assert server._frames("not json") == []
    assert server._auth_failed([{"T": "error", "code": 402, "msg": "auth failed"}])
    assert server._auth_failed([{"stream": "authorization", "data": {"status": "unauthorized"}}])
    assert (
        server._auth_failed([{"stream": "authorization", "data": {"status": "authorized"}}]) is None
    )


class FakeWS:
    def __init__(self, frames, stop):
        self.frames, self.stop, self.sent = list(frames), stop, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, msg):
        self.sent.append(json.loads(msg))

    def recv(self, timeout=None):
        if self.frames:
            return self.frames.pop(0)
        self.stop.set()
        raise TimeoutError


def test_stream_loop_sends_hello_and_passes_frames():
    stop = threading.Event()
    ws = FakeWS([json.dumps([{"T": "n", "symbols": ["ACME"]}])], stop)
    got = []
    hello = [{"action": "auth", "key": "k", "secret": "s"}]
    server.stream_loop("news", "wss://x", hello, got.extend, stop, connect=lambda *a, **k: ws)
    assert ws.sent == hello
    assert got == [{"T": "n", "symbols": ["ACME"]}]


def test_stream_loop_reconnects_after_rejection():
    stop = threading.Event()
    calls = []

    def connect(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return FakeWS([json.dumps([{"T": "error", "code": 406, "msg": "limit"}])], stop)
        return FakeWS([], stop)

    stop_wait = stop.wait
    stop.wait = lambda t=None: stop_wait(0)  # don't really sleep during the backoff
    server.stream_loop("news", "wss://x", [], lambda f: None, stop, connect=connect)
    assert len(calls) == 2


def test_serve_runs_on_schedule_and_on_news(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ATLAS_SERVER_INTERVAL", "60")
    monkeypatch.setenv("ATLAS_SERVER_MIN_GAP", "30")
    t = [1000.0]
    stop, trigger, seen = threading.Event(), server.Trigger(), []

    def cycle(key, secret, dry_run, why):
        seen.append(why)
        t[0] += 40  # each cycle "takes" 40 s, longer than the min gap
        if len(seen) == 1:
            trigger.fire("news ACME")  # headline arrives during the first cycle
        if len(seen) == 2:
            stop.set()
        return {"ran_at": "x", "market_open": True, "news_scores": {}, "rounds": []}

    n = server.serve(
        "k",
        "s",
        dry_run=True,
        stop=stop,
        trigger=trigger,
        cycle=cycle,
        clock=lambda: t[0],
        buzz=False,
    )
    assert n == 2
    assert seen == ["schedule", "news ACME"]  # second run didn't wait for the 60 s timer
    beat = json.loads((tmp_path / "server_heartbeat.json").read_text())
    assert beat["trigger"] == "news ACME" and beat["dry_run"] is True


def test_summarize_and_save_report(tmp_path):
    report = {
        "market_open": False,
        "news_scores": {"ACME": {}},
        "rounds": [
            {
                "summary": "nothing to do",
                "results": [
                    {"ok": True, "action": "buy", "result": "bought 3 ACME"},
                    {"ok": False, "action": "sell", "result": "rejected"},
                ],
            }
        ],
    }
    line = server.summarize(report)
    assert "placed: bought 3 ACME" in line and "1 FAILED" in line
    assert server.summarize({"error": "bad keys"}) == "ERROR bad keys"
    old = tmp_path / "2026-01-01.jsonl"
    old.write_text("{}\n")
    server.save_report({"a": 1}, datetime(2026, 12, 1, 15, tzinfo=UTC), tmp_path)
    assert not old.exists()
    assert (tmp_path / "2026-12-01.jsonl").read_text().strip() == '{"a": 1}'


def test_buzz_due_weekday_morning_once():
    mon_717 = datetime(2026, 11, 30, 12, 20, tzinfo=UTC)  # Monday 7:20 AM ET
    assert server.buzz_due(mon_717, None)
    assert not server.buzz_due(mon_717, "2026-11-30")
    assert not server.buzz_due(datetime(2026, 11, 30, 11, 0, tzinfo=UTC), None)  # 6 AM ET
    assert not server.buzz_due(datetime(2026, 11, 29, 15, 0, tzinfo=UTC), None)  # Sunday


def test_main_needs_paper_and_keys(monkeypatch, capsys):
    monkeypatch.delenv("ALPACA_API_KEY_ID", raising=False)
    assert server.main([]) == 2
    assert server.main(["--paper"]) == 2
    assert "not set" in capsys.readouterr().out


def test_one_cycle_trades_with_live_rules(monkeypatch, tmp_path):
    from app.services.trading import engine
    from app.services.trading.config import LIVE

    seen = {}

    class FakeBroker:
        def __init__(self, key, secret):
            pass

        def close(self):
            pass

    def fake_run(b, dry_run=False, now=None, cfg=None, predict=False):
        seen["cfg"] = cfg
        seen["predict"] = predict
        return {"ran_at": "x"}

    monkeypatch.setattr(engine, "PaperBroker", FakeBroker)
    monkeypatch.setattr(engine, "run", fake_run)
    monkeypatch.setenv("ATLAS_REPORT_DIR", str(tmp_path))
    server.one_cycle("k", "s", True, "test")
    assert seen["cfg"] is LIVE
    assert seen["predict"] is True


def test_summarize_shows_the_analyst_status():
    report = {
        "market_open": True,
        "rounds": [{"summary": "nothing to do"}],
        "analyst": {"status": "reviewed by claude-haiku", "decisions": [{"symbol": "AAA"}]},
    }
    assert "analyst: reviewed by claude-haiku (1 decisions)" in server.summarize(report)
