"""Recall: what the bot already knows about a stock, gathered before the Claude analyst decides.

Two memories, both read-only from here:

  * the brain's own memory (brain.db, written by the daily research run): the latest research
    verdict on the stock, lessons from scored results for this strategy, how the bot's earlier
    trades and the brain's forecasts on this stock turned out, and stored news from the past
    week;
  * the owner's Obsidian vault: notes the owner wrote about this stock (`$NVDA`, a note named
    after it, ...) and their general notes, read straight from the vault folder so a new note
    counts on the next sync instead of the next day.

The analyst sees this as data. It can only use it to approve, shrink or reject a trade the
rules already found; nothing here can create a trade, enlarge one, move a stop or skip a risk
limit. Any problem (no database yet, locked file, odd note) leaves the memory out and the bot
carries on exactly as before. ATLAS_RECALL=off turns it off.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import vault_index
from app.brain.config import BrainConfig
from app.services.trading import vault

NOTE_CHARS = 500
MAX_NOTES = 2
MAX_GENERAL_NOTES = 3
MAX_LESSONS = 4
MIN_SCHEMA = 10


def enabled() -> bool:
    return os.environ.get("ATLAS_RECALL", "").strip().lower() not in ("off", "0", "false")


def _open(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    if conn.execute("PRAGMA user_version").fetchone()[0] < MIN_SCHEMA:
        conn.close()
        return None
    return conn


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _flagged(conn: sqlite3.Connection, rid: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM record_flags WHERE record_id = ? AND flag IN ('outdated', 'disputed')",
            (rid,),
        ).fetchone()
        is not None
    )


def _research(conn: sqlite3.Connection, sym: str, now: datetime) -> dict | None:
    row = conn.execute(
        "SELECT id, title, created_at, meta FROM current_records WHERE category = 'research'"
        " AND ticker = ? AND created_at >= ? ORDER BY created_at DESC LIMIT 1",
        (sym, _iso(now - timedelta(days=30))),
    ).fetchone()
    if not row:
        return None
    meta = json.loads(row["meta"] or "{}")
    return {
        "date": row["created_at"][:10],
        "conclusion": meta.get("conclusion"),
        "summary": row["title"][:160],
    }


def _lessons(conn: sqlite3.Connection, sym: str, strategy: str | None) -> list[str]:
    rows = conn.execute(
        "SELECT id, title, strategy, ticker FROM current_records WHERE category = 'lesson'"
        " AND (ticker IS NULL OR ticker = ?) AND (strategy IS NULL OR strategy = ?)"
        " ORDER BY (ticker = ?) DESC, (strategy = ?) DESC, created_at DESC LIMIT 12",
        (sym, strategy or "", sym, strategy or ""),
    ).fetchall()
    return [r["title"][:240] for r in rows if not _flagged(conn, r["id"])][:MAX_LESSONS]


def _track_record(conn: sqlite3.Connection, sym: str, now: datetime) -> dict:
    out: dict[str, Any] = {}
    for label, source, h in (
        ("bot_trades_5d", "live_bot", 5),
        ("research_forecasts_20d", "research", 20),
    ):
        rows = conn.execute(
            "SELECT f.reference_day, f.direction, f.strategy, o.direction_hit,"
            " o.trade_return_pct FROM forecasts f JOIN forecast_outcomes o"
            " ON o.forecast_id = f.id WHERE f.ticker = ? AND f.source = ?"
            " AND f.horizon_days = ? AND o.direction_hit IS NOT NULL AND o.scored_at <= ?"
            " ORDER BY f.reference_day DESC LIMIT 20",
            (sym, source, h, _iso(now)),
        ).fetchall()
        if rows:
            out[label] = {
                "n": len(rows),
                "right": sum(r["direction_hit"] for r in rows),
                "avg_trade_pct": round(
                    sum(r["trade_return_pct"] or 0 for r in rows) / len(rows), 2
                ),
                "latest": [
                    f"{r['reference_day']} {'long' if r['direction'] == 'up' else 'short'} "
                    f"{r['strategy']}: {(r['trade_return_pct'] or 0):+.2f}%"
                    for r in rows[:3]
                ],
            }
    return out


def _news(conn: sqlite3.Connection, sym: str, now: datetime) -> list[str]:
    rows = conn.execute(
        "SELECT title, COALESCE(published_at, retrieved_at) AS at FROM current_records"
        " WHERE category IN ('news', 'filing') AND ticker = ?"
        " AND COALESCE(published_at, retrieved_at) BETWEEN ? AND ?"
        " ORDER BY at DESC LIMIT 4",
        (sym, _iso(now - timedelta(days=7)), _iso(now)),
    ).fetchall()
    return [f"{r['at'][:10]} {r['title'][:140]}" for r in rows]


def _db_notes(conn: sqlite3.Connection, sym: str) -> list[dict]:
    """Owner notes from memory, when the vault folder isn't on this machine."""
    rows = conn.execute(
        "SELECT id, title, body, published_at FROM current_records"
        " WHERE category = 'owner_note' AND ticker = ? ORDER BY published_at DESC LIMIT 5",
        (sym,),
    ).fetchall()
    return [
        {
            "title": r["title"].removeprefix("Owner note: ")[:120],
            "text": (r["body"] or "")[:NOTE_CHARS],
        }
        for r in rows
        if not _flagged(conn, r["id"])
    ][:MAX_NOTES]


def _kind(action: Any) -> str | None:
    parts = (getattr(action, "client_order_id", "") or "").split("-")
    return parts[2] if len(parts) > 2 else None


def gather(actions: list, now: datetime) -> tuple[dict[str, Any], str]:
    """({"per_symbol": {SYM: {...}}, "owner_general_notes": [...]}, status). Never raises."""
    if not enabled():
        return {}, "memory off (ATLAS_RECALL=off)"
    root = vault.vault_dir()
    per: dict[str, dict] = {}
    used = {"brain": 0, "obsidian": 0}
    problems = []
    try:
        all_notes = vault_index.owner_notes(root)
    except Exception as exc:  # noqa: BLE001 - a bad note must never stop trading
        all_notes = []
        problems.append(f"vault: {type(exc).__name__}")
    conn = None
    try:
        conn = _open(BrainConfig.from_env().db_path)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"brain: {type(exc).__name__}")
    try:
        for a in actions:
            sym = a.symbol.upper().replace("/", "")
            m: dict[str, Any] = {}
            mine = [n for n in all_notes if sym in n.tickers][:MAX_NOTES]
            if mine:
                m["owner_notes"] = [
                    {"title": n.title[:120], "text": n.body[:NOTE_CHARS]} for n in mine
                ]
            if conn is not None:
                try:
                    if not mine and root is None and (db_notes := _db_notes(conn, sym)):
                        m["owner_notes"] = db_notes
                    kind = _kind(a)
                    if r := _research(conn, sym, now):
                        m["latest_research"] = r
                    if lessons := _lessons(conn, sym, f"live:{kind}" if kind else None):
                        m["lessons"] = lessons
                    if tr := _track_record(conn, sym, now):
                        m["track_record"] = tr
                    if news := _news(conn, sym, now):
                        m["stored_news_past_week"] = news
                except sqlite3.Error as exc:
                    problems.append(f"brain: {exc}"[:80])
            if m:
                per[a.symbol] = m
                used["obsidian"] += "owner_notes" in m
                used["brain"] += any(k != "owner_notes" for k in m)
    finally:
        if conn is not None:
            conn.close()
    general = [
        {"title": n.title[:120], "text": n.body[:300]}
        for n in all_notes
        if not n.tickers and n.path != vault.RULES_FILE
    ][:MAX_GENERAL_NOTES]
    out: dict[str, Any] = {"per_symbol": per}
    if general:
        out["owner_general_notes"] = general
    status = (
        f"memory: brain for {used['brain']}, Obsidian notes for {used['obsidian']} "
        f"of {len(actions)}" + (f" ({'; '.join(problems)})" if problems else "")
    )
    return out, status
