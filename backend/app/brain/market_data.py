"""Daily price bars from Alpaca (the bot's paper keys, read-only data calls), stored in SQLite.

    update()          download new daily bars for the universe (incremental, ~1 call per 50
                      symbols), validate them and store them
    bars()            one symbol's bars as a DataFrame, never including days after `until`
                      (so research and backtests can't peek at the future)
    expected_day()    the last trading day whose close has happened (Alpaca's calendar)
    freshness()       which symbols are up to date, stale or missing

Prices are split- and dividend-adjusted (adjustment=all) and come from the free IEX feed, so
volume is a small slice of the whole market: use it as a ratio (relative volume), not as an
absolute number.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.brain import activity
from app.brain.db import iso, utcnow
from app.core.config import ALPACA_PAPER_BASE_URL

ET = ZoneInfo("America/New_York")
CHUNK = 50
DEFAULT_HISTORY_DAYS = 3650  # ~10 years: enough for 200-day warm-up, splits and walk-forward


def _day(t: str) -> str:
    """Alpaca bar time (e.g. 2026-12-04T05:00:00Z = midnight New York) -> trading day."""
    return datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(ET).date().isoformat()


def valid_bar(b: dict[str, Any]) -> bool:
    try:
        o, h, lo, c, v = (float(b[k]) for k in ("o", "h", "l", "c", "v"))
    except (KeyError, TypeError, ValueError):
        return False
    return (
        min(o, h, lo, c) > 0
        and h >= lo
        and h >= max(o, c) - 1e-9
        and lo <= min(o, c) + 1e-9
        and v >= 0
    )


def store(
    conn: sqlite3.Connection, bars: dict[str, list[dict]], feed: str, now: datetime
) -> tuple[int, list[str]]:
    """Insert or replace bars. Returns (rows stored, problems)."""
    rows, problems = [], []
    for sym, items in bars.items():
        for b in items:
            if not valid_bar(b):
                problems.append(f"{sym} {b.get('t')}: impossible bar skipped")
                continue
            rows.append(
                (
                    sym.upper(),
                    _day(b["t"]),
                    float(b["o"]),
                    float(b["h"]),
                    float(b["l"]),
                    float(b["c"]),
                    float(b["v"]),
                    b.get("vw"),
                    b.get("n"),
                    feed,
                    "all",
                    iso(now),
                )
            )
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO daily_bars (symbol, day, open, high, low, close, volume,"
            " vwap, trades, feed, adjustment, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows), problems


def last_days(conn: sqlite3.Connection, symbols: Iterable[str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for s in symbols:
        row = conn.execute(
            "SELECT MAX(day) FROM daily_bars WHERE symbol = ?", (s.upper(),)
        ).fetchone()
        out[s.upper()] = row[0]
    return out


def first_days(conn: sqlite3.Connection, symbols: Iterable[str]) -> dict[str, str | None]:
    return {
        s.upper(): conn.execute(
            "SELECT MIN(day) FROM daily_bars WHERE symbol = ?", (s.upper(),)
        ).fetchone()[0]
        for s in symbols
    }


def update(
    conn: sqlite3.Connection,
    broker,
    symbols: Iterable[str],
    now: datetime | None = None,
    feed: str = "iex",
    history_days: int = DEFAULT_HISTORY_DAYS,
) -> dict[str, Any]:
    """Download what's missing since each symbol's last stored day (re-fetching the last 5 days,
    which Alpaca may still correct). Symbols are grouped by start date and sent 50 at a time."""
    now = now or utcnow()
    syms = [s.upper() for s in symbols]
    last = last_days(conn, syms)
    first = first_days(conn, syms)
    want = now.astimezone(ET).date() - timedelta(days=history_days)
    groups: dict[str, list[str]] = {}
    for s in syms:
        tried = conn.execute(
            "SELECT value FROM cache WHERE key = ?", (f"bars_from:{s}",)
        ).fetchone()
        covered = first[s] and date.fromisoformat(first[s]) <= want + timedelta(days=7)
        asked = tried and date.fromisoformat(tried[0]) <= want + timedelta(days=7)
        if last[s] and (covered or asked):  # asked before: the provider has nothing older
            start = date.fromisoformat(last[s]) - timedelta(days=5)
        else:  # nothing stored, or history shorter than wanted: (re)load the whole span
            start = want
        groups.setdefault(start.isoformat(), []).append(s)
    stored, problems, calls, errors = 0, [], 0, []
    for start, group in sorted(groups.items()):
        for i in range(0, len(group), CHUNK):
            chunk = group[i : i + CHUNK]
            params = {
                "symbols": ",".join(chunk),
                "timeframe": "1Day",
                "feed": feed,
                "adjustment": "all",
                "start": start,
                "limit": 10000,
            }
            try:
                bars = broker.paged("/v2/stocks/bars", params)
                calls += 1
                activity.usage(conn, "alpaca", "/v2/stocks/bars", ok=True, now=now)
            except Exception as exc:  # noqa: BLE001 - one failed chunk must not stop the rest
                activity.usage(conn, "alpaca", "/v2/stocks/bars", ok=False, now=now)
                errors.append(f"{chunk[0]}..{chunk[-1]}: {exc}")
                continue
            n, p = store(conn, bars, feed, now)
            if start == want.isoformat():
                with conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO cache (key, fetched_at, value) VALUES (?, ?, ?)",
                        [(f"bars_from:{s}", iso(now), start) for s in chunk],
                    )
            stored += n
            problems += p
    return {"stored": stored, "calls": calls, "problems": problems, "errors": errors}


def bars(
    conn: sqlite3.Connection,
    symbol: str,
    until: date | str | None = None,
    limit_days: int | None = None,
) -> pd.DataFrame:
    """Daily bars up to and including `until` (never later), oldest first, indexed by day."""
    sql = "SELECT day, open, high, low, close, volume, vwap FROM daily_bars WHERE symbol = ?"
    args: list[Any] = [symbol.upper()]
    if until is not None:
        sql += " AND day <= ?"
        args.append(str(until))
    sql += " ORDER BY day"
    df = pd.DataFrame([dict(r) for r in conn.execute(sql, args)])
    if df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume", "vwap"])
    df["day"] = pd.to_datetime(df["day"])
    df = df.set_index("day")
    return df.tail(limit_days) if limit_days else df


def expected_day(broker, now: datetime | None = None) -> date:
    """Last trading day whose 4 PM close has passed, from Alpaca's market calendar.
    Falls back to "last weekday" if the calendar can't be read."""
    now = (now or utcnow()).astimezone(ET)
    try:
        cal = broker.get(
            ALPACA_PAPER_BASE_URL,
            "/v2/calendar",
            {"start": (now.date() - timedelta(days=10)).isoformat(), "end": now.date().isoformat()},
        )
        done = []
        for d in cal or []:
            day = date.fromisoformat(d["date"])
            hh, mm = (int(x) for x in str(d.get("close", "16:00"))[:5].split(":"))
            if datetime.combine(day, time(hh, mm), ET) <= now:
                done.append(day)
        if done:
            return max(done)
    except Exception:  # noqa: BLE001, S110 - fall back below
        pass
    d = now.date() if now.time() >= time(16, 0) else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def freshness(conn: sqlite3.Connection, symbols: Iterable[str], expected: date) -> dict[str, Any]:
    last = last_days(conn, symbols)
    fresh = [s for s, d in last.items() if d and d >= expected.isoformat()]
    stale = {s: d for s, d in last.items() if d and d < expected.isoformat()}
    missing = [s for s, d in last.items() if not d]
    return {"expected": expected.isoformat(), "fresh": fresh, "stale": stale, "missing": missing}
