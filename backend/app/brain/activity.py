"""Activity log and API usage counts (both append-only), with secrets scrubbed from text."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

from app.brain.db import iso, utcnow
from app.core.logging import redact

log = logging.getLogger("atlas.brain")
_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


def record(
    conn: sqlite3.Connection,
    agent: str,
    action: str,
    detail: str = "",
    level: str = "info",
    now: datetime | None = None,
) -> None:
    detail = redact(detail)[:4000]
    log.log(_LEVELS.get(level, logging.INFO), "%s: %s %s", agent, action, detail)
    with conn:
        conn.execute(
            "INSERT INTO activity_log (at, agent, level, action, detail) VALUES (?, ?, ?, ?, ?)",
            (iso(now or utcnow()), agent, level, action, detail),
        )


def usage(
    conn: sqlite3.Connection,
    provider: str,
    endpoint: str,
    ok: bool,
    calls: int = 1,
    cost_usd: float = 0.0,
    now: datetime | None = None,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO api_usage (at, provider, endpoint, calls, ok, cost_usd)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (iso(now or utcnow()), provider, endpoint, calls, int(ok), cost_usd),
        )


def usage_summary(
    conn: sqlite3.Connection, days: int = 30, now: datetime | None = None
) -> list[dict]:
    since = iso((now or utcnow()) - timedelta(days=days))
    rows = conn.execute(
        "SELECT provider, SUM(calls) AS calls, SUM(CASE WHEN ok = 0 THEN calls ELSE 0 END)"
        " AS failed, SUM(cost_usd) AS cost_usd FROM api_usage WHERE at >= ?"
        " GROUP BY provider ORDER BY provider",
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]
