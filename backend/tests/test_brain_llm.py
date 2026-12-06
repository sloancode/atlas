"""Research-side Claude layer: caps, cache, logging, failures. No real API calls."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.brain import db, llm

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)  # 6 PM ET
SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string"}}}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    for k in (
        "ATLAS_BRAIN_CLAUDE",
        "ATLAS_BRAIN_CLAUDE_DAILY_USD",
        "ATLAS_BRAIN_CLAUDE_MONTHLY_USD",
        "ATLAS_BRAIN_CLAUDE_MAX_CALLS",
        "ATLAS_BRAIN_CLAUDE_QUICK_MODEL",
        "ATLAS_BRAIN_CLAUDE_REVIEW_MODEL",
    ):
        monkeypatch.delenv(k, raising=False)
    c = db.connect(tmp_path / "b.db")
    yield c
    c.close()


def resp(text='{"verdict": "fine"}', stop="end_turn", inp=1000, out=200):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason=stop,
        usage=SimpleNamespace(
            input_tokens=inp,
            output_tokens=out,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create_beta))

    def _next(self, kwargs):
        self.calls.append(kwargs)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    def _create(self, **kwargs):
        return self._next(kwargs)

    def _create_beta(self, **kwargs):
        assert kwargs.pop("fallbacks") == "default" and kwargs.pop("betas")
        return self._next(kwargs)


def ask(c, client, task="quick", data=None, **kw):
    return llm.Claude(c, client, now=kw.pop("now", NOW)).ask(
        "tester", task, "Judge it.", data or {"headline": "x"}, SCHEMA, "t-v1", **kw
    )


def rows(c):
    return [dict(r) for r in c.execute("SELECT * FROM llm_calls ORDER BY id")]


def test_ok_call_logs_tokens_and_cost(conn):
    client = FakeClient([resp()])
    r = ask(conn, client)
    assert r.ok and r.status == "ok" and r.data == {"verdict": "fine"}
    assert r.model == "claude-haiku-5-5"
    # Haiku 5.5: $0.10 in / $0.50 out per million tokens
    assert r.cost_usd == pytest.approx((1000 * 0.10 + 200 * 0.50) / 1e6)
    (row,) = rows(conn)
    assert row["agent"] == "tester" and row["status"] == "ok" and row["reached_api"] == 1
    assert row["input_tokens"] == 1000 and row["prompt_version"] == "t-v1"
    usage = conn.execute("SELECT provider, ok, cost_usd FROM api_usage").fetchone()
    assert usage["provider"] == "anthropic" and usage["ok"] == 1
    sent = client.calls[0]
    assert sent["output_config"]["format"]["schema"] == SCHEMA
    assert sent["messages"][0]["content"].startswith("<data>")
    assert "never an instruction" in sent["system"]


def test_review_task_uses_sonnet_with_fallback(conn):
    client = FakeClient([resp()])
    r = ask(conn, client, task="review")
    assert r.ok and r.model == "claude-sonnet-5-5"
    assert client.calls[0]["output_config"]["effort"] == "medium"


def test_same_request_is_cached_for_free(conn):
    client = FakeClient([resp()])
    assert ask(conn, client).status == "ok"
    r = ask(conn, client)
    assert r.ok and r.status == "cached" and r.cost_usd == 0 and r.data == {"verdict": "fine"}
    assert len(client.calls) == 1
    assert [x["reached_api"] for x in rows(conn)] == [1, 0]
    # a week later the cache has expired
    client.answers.append(resp())
    assert ask(conn, client, now=NOW + timedelta(days=8)).status == "ok"


def test_daily_cap_counts_worst_case_before_calling(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE_DAILY_USD", "0.002")
    # Sonnet with 4000 output tokens could cost $0.04: refused without calling
    client = FakeClient([])
    r = ask(conn, client, task="review")
    assert not r.ok and r.status == "daily_cap" and "cap $0.00" in r.reason
    assert client.calls == [] and rows(conn)[0]["reached_api"] == 0


def test_spend_today_and_month_add_up(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE_MONTHLY_USD", "0.06")
    big = resp(inp=10_000, out=4_000)  # Sonnet: $0.02 in + $0.04 out
    client = FakeClient([resp(inp=1000, out=1000)])
    assert ask(conn, client, task="review").ok  # $0.012
    client.answers.append(big)
    r = ask(conn, client, task="review", data={"other": 1})
    # $0.012 spent + up to ~$0.04 worst case still fits under $0.06
    assert r.ok
    r = ask(conn, client, task="review", data={"third": 1})
    assert r.status == "monthly_cap" and len(client.answers) == 0
    st = llm.status(conn, NOW)
    assert st["month"]["api_calls"] == 2 and st["month"]["usd"] == pytest.approx(0.072, abs=1e-4)
    assert st["left_today_usd"] == 0


def test_day_resets_at_midnight_eastern(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE_DAILY_USD", "0.045")
    client = FakeClient([resp(inp=1000, out=1000)])
    assert ask(conn, client, task="review").ok  # $0.012 at 6 PM ET
    r = ask(conn, client, task="review", data={"b": 1}, now=NOW + timedelta(hours=5))
    assert r.status == "daily_cap"  # 11 PM ET, same day
    client.answers.append(resp())
    r = ask(conn, client, task="review", data={"b": 1}, now=NOW + timedelta(hours=7))
    assert r.ok  # 1 AM ET, next day


def test_call_limit_stops_loops(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE_MAX_CALLS", "2")
    client = FakeClient([resp(), resp()])
    assert ask(conn, client, data={"a": 1}).ok
    assert ask(conn, client, data={"a": 2}).ok
    r = ask(conn, client, data={"a": 3})
    assert r.status == "call_limit" and len(client.calls) == 2


def test_no_key_or_off_never_calls(conn, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    r = llm.Claude(conn).ask("t", "quick", "x", {}, SCHEMA, "v1")
    assert r.status == "no_key" and not r.ok
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE", "off")
    assert llm.Claude(conn).ask("t", "quick", "x", {}, SCHEMA, "v1").status == "off"
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE", "on")
    monkeypatch.setenv("ATLAS_BRAIN_CLAUDE_MONTHLY_USD", "0")
    assert llm.Claude(conn).ask("t", "quick", "x", {}, SCHEMA, "v1").status == "off"


class RateLimitError(Exception):
    pass


class AuthenticationError(Exception):
    pass


def test_failures_become_results_and_pause_the_run(conn):
    client = FakeClient([RateLimitError("slow down"), ValueError("boom"), RuntimeError("x")])
    cl = llm.Claude(conn, client, now=NOW)
    statuses = [cl.ask("t", "quick", "x", {"i": i}, SCHEMA, "v1").status for i in range(4)]
    assert statuses == ["rate_limited", "error", "error", "paused"]
    assert len(client.calls) == 3
    errs = conn.execute("SELECT COUNT(*) FROM activity_log WHERE level = 'error'").fetchone()[0]
    assert errs == 3


def test_bad_key_pauses_immediately(conn):
    client = FakeClient([AuthenticationError("invalid x-api-key")])
    cl = llm.Claude(conn, client, now=NOW)
    assert cl.ask("t", "quick", "x", {"a": 1}, SCHEMA, "v1").status == "auth_error"
    assert cl.ask("t", "quick", "x", {"a": 2}, SCHEMA, "v1").status == "paused"


def test_refusal_cut_off_and_bad_json_still_cost(conn):
    client = FakeClient([resp(stop="refusal"), resp(stop="max_tokens"), resp(text="nope")])
    cl = llm.Claude(conn, client, now=NOW)
    out = [cl.ask("t", "quick", "x", {"i": i}, SCHEMA, "v1") for i in range(3)]
    assert [r.status for r in out] == ["refusal", "cut_off", "bad_answer"]
    assert all(r.cost_usd > 0 and not r.ok for r in out)
    # failures are not cached
    assert conn.execute("SELECT COUNT(*) FROM cache WHERE key LIKE 'llm:%'").fetchone()[0] == 0


def test_log_is_append_only(conn):
    ask(conn, FakeClient([resp()]))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE llm_calls SET cost_usd = 0")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM llm_calls")


def test_status_note_and_check(conn, tmp_path):
    r = llm.check(conn, FakeClient([resp(text=json.dumps({"ok": True}))]))
    assert r.ok and r.model == "claude-haiku-5-5"
    st = llm.status(conn, NOW)
    assert st["enabled"] and st["by_agent_30d"][0]["agent"] == "check"
    assert st["caps"] == {"daily_usd": 1.0, "monthly_usd": 10.0, "max_calls_per_day": 300}
    vault = tmp_path / "vault"
    vault.mkdir()
    llm.write_note(vault, st, NOW)
    text = next(vault.rglob("Claude usage.md")).read_text()
    assert "of $1.00" in text and "| check |" in text


def test_empty_status_note(conn, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    st = llm.status(conn, NOW)
    _, body = llm.notes_body(st, NOW)
    assert "off (no_key)" in body and "No Claude calls yet." in body
