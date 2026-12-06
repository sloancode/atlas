"""Macro data from FRED's public CSV downloads (no key needed).

Each series is one CSV: https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10
Missing days are "." in the file and are skipped, never filled in.
"""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime
from typing import Any

from app.brain.db import iso, utcnow
from app.brain.fetch import Fetcher, FetchError

FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"

SERIES = {
    "DGS10": "10-year Treasury yield (%)",
    "DGS2": "2-year Treasury yield (%)",
    "T10Y2Y": "10-year minus 2-year yield spread (%)",
    "DFF": "Effective federal funds rate (%)",
    "CPIAUCSL": "Consumer price index (all items, monthly)",
    "UNRATE": "Unemployment rate (%, monthly)",
    "PAYEMS": "Nonfarm payrolls (thousands, monthly)",
    "DTWEXBGS": "Trade-weighted US dollar index",
    "BAMLH0A0HYM2": "High-yield credit spread (%)",
    "VIXCLS": "VIX volatility index",
    "DCOILWTICO": "WTI crude oil ($/barrel)",
}


def parse_csv(text: str, series: str) -> list[tuple[str, float]]:
    """[(YYYY-MM-DD, value)] from a FRED CSV (header DATE or observation_date)."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or len(rows[0]) < 2:
        raise FetchError(f"FRED {series}: not a CSV file")
    head = [h.strip().lower() for h in rows[0]]
    if head[0] not in ("date", "observation_date") or rows[0][1].strip().upper() != series:
        raise FetchError(f"FRED {series}: unexpected columns {rows[0][:2]}")
    out = []
    for r in rows[1:]:
        if len(r) < 2 or r[1].strip() in ("", "."):
            continue
        try:
            datetime.strptime(r[0].strip(), "%Y-%m-%d")
            out.append((r[0].strip(), float(r[1])))
        except ValueError:
            continue
    return out


def update(
    conn: sqlite3.Connection,
    fetcher: Fetcher,
    series: tuple[str, ...] = tuple(SERIES),
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or utcnow()
    stored, errors = 0, []
    for s in series:
        try:
            values = parse_csv(fetcher.text(FRED_CSV, {"id": s}, ttl=6 * 3600), s)
        except FetchError as exc:
            errors.append(str(exc))
            if "not responding" in str(exc):
                break
            continue
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO macro_series (series, day, value, fetched_at)"
                " VALUES (?, ?, ?, ?)",
                [(s, d, v, iso(now)) for d, v in values],
            )
        stored += len(values)
    return {"stored": stored, "errors": errors}


def latest(
    conn: sqlite3.Connection, series: str, until: str | None = None, n: int = 1
) -> list[tuple[str, float]]:
    """Most recent n values (newest first), never after `until`."""
    sql = "SELECT day, value FROM macro_series WHERE series = ?"
    args: list[Any] = [series]
    if until:
        sql += " AND day <= ?"
        args.append(until)
    sql += " ORDER BY day DESC LIMIT ?"
    return [(r[0], r[1]) for r in conn.execute(sql, [*args, n])]
