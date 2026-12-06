"""Macro data from FRED's public CSV downloads (no key needed).

Each series is one CSV: https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10
Missing days are "." in the file and are skipped, never filled in.

Some servers can't reach FRED (it times out from many cloud hosts). For the daily series the
research agents use most, the same numbers come straight from their original publishers:
Treasury yields (DGS10, DGS2, T10Y2Y) from the US Treasury's daily yield-curve CSV, and VIX
(VIXCLS) from Cboe's VIX history CSV. FRED republishes exactly these, so they're stored under
the same series names; `macro_series` rows are replaceable market data either way.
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
TREASURY_CSV = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/{year}/all"
)
CBOE_VIX_CSV = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
FALLBACK_SERIES = ("DGS10", "DGS2", "T10Y2Y", "VIXCLS")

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


def _day(text: str) -> str | None:
    t = text.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _num(text: str) -> float | None:
    try:
        v = float(text.strip())
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def parse_treasury(text: str) -> dict[str, list[tuple[str, float]]]:
    """DGS10, DGS2 and T10Y2Y from the Treasury's daily par yield curve CSV
    (columns "Date", ..., "2 Yr", ..., "10 Yr"; dates MM/DD/YYYY)."""
    rows = list(csv.reader(io.StringIO(text)))
    head = [h.strip().lower() for h in rows[0]] if rows else []
    try:
        di, i2, i10 = head.index("date"), head.index("2 yr"), head.index("10 yr")
    except ValueError as exc:
        raise FetchError(f"Treasury: unexpected columns {head[:4]}") from exc
    out: dict[str, list[tuple[str, float]]] = {"DGS10": [], "DGS2": [], "T10Y2Y": []}
    for r in rows[1:]:
        if len(r) <= max(di, i2, i10):
            continue
        d, y2, y10 = _day(r[di]), _num(r[i2]), _num(r[i10])
        if d is None:
            continue
        if y10 is not None:
            out["DGS10"].append((d, y10))
        if y2 is not None:
            out["DGS2"].append((d, y2))
        if y2 is not None and y10 is not None:
            out["T10Y2Y"].append((d, round(y10 - y2, 4)))
    return out


def parse_vix(text: str) -> list[tuple[str, float]]:
    """Daily VIX closes from Cboe's VIX_History.csv (DATE, OPEN, HIGH, LOW, CLOSE)."""
    rows = list(csv.reader(io.StringIO(text)))
    head = [h.strip().lower() for h in rows[0]] if rows else []
    di = next((i for i, h in enumerate(head) if "date" in h), None)
    ci = next((i for i, h in enumerate(head) if "close" in h), None)
    if di is None or ci is None:
        raise FetchError(f"Cboe VIX: unexpected columns {head[:5]}")
    out = []
    for r in rows[1:]:
        if len(r) <= max(di, ci):
            continue
        d, v = _day(r[di]), _num(r[ci])
        if d is not None and v is not None and v > 0:
            out.append((d, v))
    return out


def _store(conn: sqlite3.Connection, series: str, values, now: datetime) -> int:
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO macro_series (series, day, value, fetched_at)"
            " VALUES (?, ?, ?, ?)",
            [(series, d, v, iso(now)) for d, v in values],
        )
    return len(values)


def update_fallback(
    conn: sqlite3.Connection,
    treasury: Fetcher | None,
    cboe: Fetcher | None,
    series: set[str],
    now: datetime | None = None,
    years: int = 2,
) -> dict[str, Any]:
    """Treasury yields and VIX from their publishers, for the series FRED didn't deliver."""
    now = now or utcnow()
    stored, errors, got = 0, [], []
    wanted_t = series & {"DGS10", "DGS2", "T10Y2Y"}
    if treasury and wanted_t:
        merged: dict[str, list[tuple[str, float]]] = {s: [] for s in wanted_t}
        for year in range(now.year - years + 1, now.year + 1):
            params = {
                "type": "daily_treasury_yield_curve",
                "field_tdr_date_value": year,
                "_format": "csv",
            }
            try:
                parsed = parse_treasury(
                    treasury.text(TREASURY_CSV.format(year=year), params, ttl=6 * 3600)
                )
            except FetchError as exc:
                errors.append(str(exc))
                if "not responding" in str(exc):
                    break
                continue
            for s in wanted_t:
                merged[s] += parsed[s]
        for s, vals in merged.items():
            if vals:
                stored += _store(conn, s, vals, now)
                got.append(s)
    if cboe and "VIXCLS" in series:
        try:
            vals = parse_vix(cboe.text(CBOE_VIX_CSV, ttl=6 * 3600))
            stored += _store(conn, "VIXCLS", vals, now)
            got.append("VIXCLS")
        except FetchError as exc:
            errors.append(str(exc))
    return {"stored": stored, "series": sorted(got), "errors": errors}


def update(
    conn: sqlite3.Connection,
    fetcher: Fetcher,
    series: tuple[str, ...] = tuple(SERIES),
    now: datetime | None = None,
    treasury: Fetcher | None = None,
    cboe: Fetcher | None = None,
) -> dict[str, Any]:
    """FRED first; daily yields and VIX from Treasury/Cboe when FRED didn't deliver them."""
    now = now or utcnow()
    stored, errors, done = 0, [], set()
    for s in series:
        try:
            values = parse_csv(fetcher.text(FRED_CSV, {"id": s}, ttl=6 * 3600), s)
        except FetchError as exc:
            errors.append(str(exc))
            if "not responding" in str(exc):
                break
            continue
        stored += _store(conn, s, values, now)
        done.add(s)
    out: dict[str, Any] = {"stored": stored, "errors": errors}
    missing = set(FALLBACK_SERIES) & set(series) - done
    if missing and (treasury or cboe):
        out["fallback"] = update_fallback(conn, treasury, cboe, missing, now)
        out["stored"] += out["fallback"]["stored"]
    return out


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
