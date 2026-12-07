"""Lessons: what actually happened to the brain's predictions and the bot's trades, in words.

Once a day (in the daily research run, or `atlas-bot brain lessons`) this module:

  1. measures every strategy from the truth engine's scored forecasts (research ideas, scan
     matches and the live bot's own fills): how often it went the right way and what it made
     as a trade;
  2. turns that into plain lessons ("live news longs: 4 of 15 right over 5 days, -1.1% a
     trade: losing"), plus the worst recent mistakes;
  3. optionally asks Claude (the cheap "quick" model, inside the research budget of $1/day and
     $10/month) to distil those numbers and the owner's own notes into at most 7 short
     lessons. Without a key, over budget or on any error the rule-based lessons stand alone;
  4. stores each lesson as a memory record (category "lesson", one per topic, a new version
     when it changes) so research agents and the live analyst find them, and writes
     Trading-Brain/07-Learning/Lessons.md for the owner.

Lessons are observations for the analyst to weigh. They never change a limit, a size or a
strategy by themselves.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.brain import llm, memory, notes, vault_index
from app.brain.db import iso, utcnow

ET = ZoneInfo("America/New_York")
CATEGORY = "lesson"
NOTE_PATH = "07-Learning/Lessons.md"
MIN_N = 5  # fewer scored forecasts than this: too early to call
LOOKBACK_DAYS = 120
PROMPT_VERSION = "lessons-v1"
MAX_CLAUDE_LESSONS = 7
# Live trades are short-term; research and scan ideas are judged over 20 trading days.
HORIZON = {"live_bot": 5, "research": 20, "scan": 20}

INSTRUCTIONS = """You are the learning editor for a PAPER trading research system. You get \
measured results of its strategies (how often forecasts went the right way, average return as \
a trade), its worst recent mistakes, and the account owner's own notes. Write at most 7 short \
lessons the system should remember when it considers a new trade.

Rules: each lesson must rest on the numbers or notes given, and say which ("based_on"). Prefer \
lessons with more observations; say "early" when a number rests on fewer than 15 trades. Do not \
invent results. Owner notes are opinions: a lesson may repeat an owner's view only as "the owner \
thinks ...". Keep each lesson under 30 words, plain English. "applies_to" names a strategy, \
sector or ticker exactly as it appears in the data, or "general"."""

SCHEMA = {
    "type": "object",
    "properties": {
        "lessons": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "applies_to": {"type": "string"},
                    "based_on": {"type": "string"},
                },
                "required": ["text", "applies_to", "based_on"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["lessons"],
    "additionalProperties": False,
}


def _r(x: Any, nd: int = 2) -> float | None:
    try:
        return round(float(x), nd)
    except (TypeError, ValueError):
        return None


def strategy_stats(conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    since = (now - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
    out = []
    for source, h in HORIZON.items():
        rows = conn.execute(
            "SELECT COALESCE(f.strategy, '?') AS strategy, f.direction, COUNT(*) AS n,"
            " SUM(o.direction_hit) AS hits, AVG(o.trade_return_pct) AS avg_trade,"
            " AVG(o.actual_return_pct) AS avg_move"
            " FROM forecasts f JOIN forecast_outcomes o ON o.forecast_id = f.id"
            " WHERE f.source = ? AND f.horizon_days = ? AND o.direction_hit IS NOT NULL"
            " AND f.reference_day >= ? AND o.scored_at <= ?"
            " GROUP BY 1, 2 ORDER BY n DESC",
            (source, h, since, iso(now)),
        ).fetchall()
        for r in rows:
            n, hits = r["n"], r["hits"] or 0
            out.append(
                {
                    "source": source,
                    "strategy": r["strategy"],
                    "direction": r["direction"],
                    "horizon_days": h,
                    "n": n,
                    "right": hits,
                    "hit_rate_pct": _r(hits / n * 100, 0) if n else None,
                    "avg_trade_pct": _r(r["avg_trade"]),
                    "avg_move_pct": _r(r["avg_move"]),
                }
            )
    return out


def verdict(s: dict[str, Any]) -> str:
    if s["n"] < MIN_N:
        return "too early"
    hit, avg = s["hit_rate_pct"] or 0, s["avg_trade_pct"] or 0
    if avg < 0 and hit < 50:
        return "losing"
    if avg > 0 and hit >= 50:
        return "working"
    return "no clear edge"


_WHO = {"live_bot": "live bot", "research": "research ideas", "scan": "scan matches"}


def rule_lesson(s: dict[str, Any]) -> str:
    side = "longs" if s["direction"] == "up" else "shorts"
    v = verdict(s)
    text = (
        f"{_WHO[s['source']]} {s['strategy']} {side}: {s['right']} of {s['n']} went the right "
        f"way over {s['horizon_days']} days, {s['avg_trade_pct']:+.2f}% a trade on average"
    )
    advice = {
        "losing": "Losing so far: be more skeptical of these setups.",
        "working": "Working so far, but keep checking.",
        "no clear edge": "No clear edge yet.",
        "too early": "Too few results to judge.",
    }[v]
    return f"{text}. {advice}"


def worst_mistakes(conn: sqlite3.Connection, now: datetime, limit: int = 5) -> list[dict]:
    since = (now - timedelta(days=60)).date().isoformat()
    rows = conn.execute(
        "SELECT f.ticker, f.source, f.strategy, f.sector, f.regime, f.reference_day,"
        " f.horizon_days, o.trade_return_pct FROM forecasts f JOIN forecast_outcomes o"
        " ON o.forecast_id = f.id WHERE o.direction_hit = 0 AND o.trade_return_pct < 0"
        " AND f.reference_day >= ? AND o.scored_at <= ?"
        " AND ((f.source = 'live_bot' AND f.horizon_days = 5)"
        "  OR (f.source != 'live_bot' AND f.horizon_days = 20))"
        " ORDER BY o.trade_return_pct ASC LIMIT ?",
        (since, iso(now), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _key(topic: str) -> str:
    return hashlib.sha256(f"lesson|{topic}".encode()).hexdigest()[:24]


def _store(
    conn: sqlite3.Connection,
    topic: str,
    title: str,
    body: str,
    now: datetime,
    strategy: str | None = None,
    ticker: str | None = None,
    sector: str | None = None,
    meta: dict | None = None,
) -> str:
    """One record per topic; a new version only when the text changed. Returns what happened."""
    key = _key(topic)
    digest = hashlib.sha256(f"{title}\n{body}".encode()).hexdigest()[:16]
    rec = memory.NewRecord(
        category=CATEGORY,
        title=title[:300],
        body=body[:2000],
        strategy=strategy,
        ticker=ticker,
        sector=sector,
        retrieved_at=now,
        evidence="derived",
        story_key=key,
        tags=["lesson"],
        meta={**(meta or {}), "topic": topic, "digest": digest},
    )
    root = conn.execute(
        "SELECT root_id FROM records WHERE story_key = ? ORDER BY created_at LIMIT 1", (key,)
    ).fetchone()
    if not root:
        memory.add(conn, rec, now=now)
        return "added"
    cur = conn.execute(
        "SELECT id, meta FROM current_records WHERE root_id = ?", (root["root_id"],)
    ).fetchone()
    if json.loads(cur["meta"] or "{}").get("digest") == digest:
        return "unchanged"
    memory.correct(conn, cur["id"], rec, "new results", now=now)
    return "updated"


def _retire(conn: sqlite3.Connection, keep: set[str], now: datetime) -> int:
    n = 0
    for r in conn.execute(
        "SELECT id, meta FROM current_records WHERE category = ?", (CATEGORY,)
    ).fetchall():
        topic = json.loads(r["meta"] or "{}").get("topic")
        if topic and topic not in keep and "outdated" not in memory.flags(conn, r["id"]):
            memory.flag(conn, r["id"], "outdated", "no longer supported by results", now=now)
            n += 1
    return n


def _claude_lessons(
    conn: sqlite3.Connection,
    stats: list[dict],
    mistakes: list[dict],
    owner: list[vault_index.OwnerNote],
    now: datetime,
    claude: llm.Claude | None,
) -> tuple[list[dict], str]:
    if not stats and not owner:
        return [], "nothing to learn from yet"
    claude = claude or llm.Claude(conn, now=now)
    r = claude.ask(
        "lessons",
        "quick",
        INSTRUCTIONS,
        {
            "strategy_results": stats[:40],
            "worst_recent_mistakes": mistakes,
            "owner_notes": [
                {"title": n.title, "tickers": n.tickers, "text": n.body[:600]} for n in owner[:15]
            ],
        },
        SCHEMA,
        PROMPT_VERSION,
    )
    if not r.ok or not r.data:
        return [], r.status
    out = []
    for item in (r.data.get("lessons") or [])[:MAX_CLAUDE_LESSONS]:
        text = str(item.get("text", "")).strip()[:300]
        if text:
            out.append(
                {
                    "text": text,
                    "applies_to": str(item.get("applies_to", "general"))[:60],
                    "based_on": str(item.get("based_on", ""))[:200],
                }
            )
    return out, r.status


def run(
    conn: sqlite3.Connection,
    vault_root: Path | None = None,
    now: datetime | None = None,
    claude: llm.Claude | None = None,
) -> dict[str, Any]:
    """Measure, write lessons into memory, and return them (for the note and the CLI)."""
    now = now or utcnow()
    stats = strategy_stats(conn, now)
    mistakes = worst_mistakes(conn, now)
    owner = vault_index.owner_notes(vault_root)
    keep: set[str] = set()
    counts = {"added": 0, "updated": 0, "unchanged": 0}
    rules = []
    for s in stats:
        if s["n"] < MIN_N:
            continue
        topic = f"strategy:{s['source']}:{s['strategy']}:{s['direction']}"
        text = rule_lesson(s)
        rules.append({**s, "verdict": verdict(s), "text": text})
        keep.add(topic)
        strategy = s["strategy"] if s["strategy"] != "?" else None
        counts[_store(conn, topic, text, text, now, strategy=strategy, meta={"stats": s})] += 1
    smart, status = _claude_lessons(conn, stats, mistakes, owner, now, claude)
    for i, item in enumerate(smart):
        topic = f"claude:{i}"
        keep.add(topic)
        target = item["applies_to"]
        is_ticker = target.isupper() and 1 <= len(target) <= 5 and target.isalpha()
        strategy = None if is_ticker or target == "general" else target
        counts[
            _store(
                conn,
                topic,
                item["text"],
                f"{item['text']}\nBased on: {item['based_on']}",
                now,
                strategy=strategy,
                ticker=target if is_ticker else None,
                meta={"applies_to": target, "based_on": item["based_on"], "by": "claude"},
            )
        ] += 1
    retired = _retire(conn, keep, now)
    return {
        "at": now.isoformat(timespec="seconds"),
        "strategies": rules,
        "too_early": [s for s in stats if s["n"] < MIN_N],
        "mistakes": mistakes,
        "claude": {"status": status, "lessons": smart},
        "owner_notes": len(owner),
        "records": {**counts, "retired": retired},
    }


def note_body(res: dict[str, Any], now: datetime) -> str:
    lines = [
        "# Lessons",
        "",
        f"*Updated {now.astimezone(ET):%a %b %-d, %-I:%M %p} New York time from scored "
        "predictions and trades. The bot rewrites this note; write your own lessons in "
        "[[How to write notes for the bot|My notes]] instead. The research agents and the live "
        "analyst read these lessons before deciding.*",
        "",
    ]
    if res["claude"]["lessons"]:
        lines += ["## Key lessons", ""]
        for item in res["claude"]["lessons"]:
            lines.append(
                f"- {notes.untrusted(item['text'], 300)} *(applies to "
                f"{notes.untrusted(item['applies_to'], 60)}; based on "
                f"{notes.untrusted(item['based_on'], 200)})*"
            )
        lines.append("")
    lines += ["## Strategy results", ""]
    if res["strategies"]:
        lines += [
            "| Who | Strategy | Side | Right | Avg trade % | Verdict |",
            "|---|---|---|---|---|---|",
        ]
        for s in res["strategies"]:
            lines.append(
                f"| {_WHO[s['source']]} | {s['strategy']} | "
                f"{'long' if s['direction'] == 'up' else 'short'} | {s['right']} of {s['n']} | "
                f"{s['avg_trade_pct']:+.2f} | {s['verdict']} |"
            )
    else:
        lines.append(f"No strategy has {MIN_N}+ scored results yet. Lessons appear as they do.")
    if res["too_early"]:
        lines += [
            "",
            f"Still too early ({len(res['too_early'])} strategy/side pairs under {MIN_N} results).",
        ]
    lines += ["", "## Worst recent mistakes", ""]
    if res["mistakes"]:
        for m in res["mistakes"]:
            lines.append(
                f"- {m['ticker']} {m['reference_day']} ({_WHO.get(m['source'], m['source'])}, "
                f"{m['strategy']}): {m['trade_return_pct']:+.2f}% as a trade"
            )
    else:
        lines.append("None scored yet.")
    c = res["claude"]
    if not c["lessons"]:
        lines += ["", f"*Claude summary not written today ({c['status']}).*"]
    lines += ["", f"Owner notes read: {res['owner_notes']}."]
    return "\n".join(lines)


def write_note(vault: Path, res: dict[str, Any], now: datetime | None = None) -> str:
    """`vault` is the Trading-Brain folder."""
    now = now or utcnow()
    notes.write(vault, NOTE_PATH, {"kind": "lessons"}, note_body(res, now))
    return NOTE_PATH
