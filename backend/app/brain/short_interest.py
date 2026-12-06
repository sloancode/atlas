"""FINRA short interest: how many shares of each stock traders have sold short, reported
twice a month (settlement around the 15th and the end of the month, published about 8
business days later). Free, no key: FINRA's public CSV files on cdn.finra.org.

The file layout has changed over the years, so columns are found by name (pipe or comma
separated). If nothing usable is found, the step says so; nothing is ever made up.
"""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from app.brain.db import iso, utcnow
from app.brain.fetch import FetchError

FILE_URL = "https://cdn.finra.org/equity/otcmarket/biweekly/shrt{day}.csv"
LOOKBACK_DAYS = 45
SYMBOL_COLS = ("symbolCode", "issueSymbolIdentifier", "Symbol", "symbol")
SHORT_COLS = ("currentShortPositionQuantity", "currentShortShareNumber", "Current Short")
PREV_COLS = ("previousShortPositionQuantity", "previousShortShareNumber", "Previous Short")
ADV_COLS = ("averageDailyVolumeQuantity", "averageShortShareNumber", "Avg Daily Volume")
DTC_COLS = ("daysToCoverQuantity", "daysToCoverNumber", "Days To Cover")
DATE_COLS = ("settlementDate", "Settlement Date")


def _pick(row: dict[str, str], names: tuple[str, ...]) -> str | None:
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return v.strip()
    return None


def _num(v: str | None) -> float | None:
    try:
        return float(str(v).replace(",", "")) if v not in (None, "") else None
    except ValueError:
        return None


def parse(text: str, wanted: set[str] | None = None) -> list[dict[str, Any]]:
    """Rows for `wanted` symbols (all if None). Raises ValueError if the layout is unknown."""
    first = text.split("\n", 1)[0]
    delim = "|" if first.count("|") > first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    cols = set(reader.fieldnames or [])
    if not cols & set(SYMBOL_COLS) or not cols & set(SHORT_COLS):
        raise ValueError(f"unknown short interest layout: {sorted(cols)[:8]}")
    out = []
    for r in reader:
        sym = (_pick(r, SYMBOL_COLS) or "").upper()
        short = _num(_pick(r, SHORT_COLS))
        if not sym or short is None or (wanted is not None and sym not in wanted):
            continue
        out.append(
            {
                "symbol": sym,
                "settlement_date": (_pick(r, DATE_COLS) or "")[:10],
                "short_shares": short,
                "previous_short_shares": _num(_pick(r, PREV_COLS)),
                "avg_daily_volume": _num(_pick(r, ADV_COLS)),
                "days_to_cover": _num(_pick(r, DTC_COLS)),
            }
        )
    return out


def candidate_days(today: date, after: date | None) -> list[date]:
    """Likely settlement days, newest first: weekdays from the 9th to 16th and from the 24th
    to the month end, within LOOKBACK_DAYS and after the newest one already stored."""
    out = []
    for i in range(1, LOOKBACK_DAYS + 1):
        d = today - timedelta(days=i)
        if after and d <= after:
            break
        if d.weekday() < 5 and (9 <= d.day <= 16 or d.day >= 24):
            out.append(d)
    return out


def latest_stored(conn: sqlite3.Connection) -> date | None:
    row = conn.execute("SELECT MAX(settlement_date) FROM short_interest").fetchone()
    return date.fromisoformat(row[0]) if row and row[0] else None


def update(
    conn: sqlite3.Connection, fetcher, symbols: list[str], now: datetime | None = None
) -> dict[str, Any]:
    """Download the newest file not stored yet and keep the rows for `symbols`."""
    now = now or utcnow()
    newest = latest_stored(conn)
    today = now.date()
    if newest and (today - newest).days < 14:
        return {"fresh": True, "settlement": newest.isoformat()}
    wanted = {s.upper() for s in symbols}
    tried, errors = 0, []
    for d in candidate_days(today, newest):
        url = FILE_URL.format(day=d.strftime("%Y%m%d"))
        tried += 1
        try:
            text = fetcher.text(url, ttl=0)
        except FetchError as exc:
            if "HTTP 404" in str(exc) or "HTTP 403" in str(exc):
                if hasattr(fetcher, "failures"):
                    fetcher.failures = 0  # a missing day isn't the server being down
                continue  # no file for that day
            errors.append(str(exc))
            if "not responding" in str(exc):
                break
            continue
        rows = parse(text, wanted)
        settle = d.isoformat()
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO short_interest (symbol, settlement_date, short_shares,"
                " previous_short_shares, avg_daily_volume, days_to_cover, source_url, fetched_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                [
                    (
                        r["symbol"],
                        r["settlement_date"] or settle,
                        r["short_shares"],
                        r["previous_short_shares"],
                        r["avg_daily_volume"],
                        r["days_to_cover"],
                        url,
                        iso(now),
                    )
                    for r in rows
                ],
            )
        return {"stored": len(rows), "settlement": settle, "files_tried": tried}
    return {
        "stored": 0,
        "files_tried": tried,
        "errors": errors[:5] or ["no new FINRA short interest file found"],
    }


def latest_for(conn: sqlite3.Connection, ticker: str, day: str) -> dict[str, Any] | None:
    """The newest short interest for `ticker` whose settlement is on or before `day`
    (point in time, though FINRA publishes about 8 business days after settlement)."""
    cutoff = (date.fromisoformat(day) - timedelta(days=12)).isoformat()
    row = conn.execute(
        "SELECT * FROM short_interest WHERE symbol = ? AND settlement_date <= ?"
        " ORDER BY settlement_date DESC LIMIT 1",
        (ticker.upper(), cutoff),
    ).fetchone()
    return dict(row) if row else None
