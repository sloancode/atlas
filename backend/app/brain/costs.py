"""Execution costs: what the paper bot really paid on each fill vs what the models assume.

Backtests charge 10 bps of slippage a side (swing.SimConfig) and the truth engine 0.2% a round
trip. Those are guesses until checked against real fills. For every filled stock order of the
paper account (entries and exits) this module stores, once, the price it was compared with and
the slippage in basis points, positive = cost:

  market orders       the IEX quote midpoint at the moment the order was submitted
  stop / stop-limit   the stop price (how far past the stop the exit filled, gaps included)
  limit / targets     the limit price (usually negative: filled at or better than asked)

The report compares the median market-order slippage with the model and, when there are 30+
fills and real costs run clearly higher, recommends a setting for the owner to approve. It
never changes a setting itself, places no orders and calls only Alpaca read endpoints.
Paper fills are simulated by Alpaca, so they can be kinder than a real market: treat these
numbers as a floor.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.brain import notes
from app.brain.db import iso, utcnow

NOTE_PATH = "06-Performance/Execution costs.md"
MODEL_BPS = 10.0  # swing.SimConfig.slippage_bps and truth.COST_PCT / 2
MIN_FILLS = 30
HIGHER_BY = 1.25  # recommend a change only when real costs beat the model by 25%+
RETRY_DAYS = 5  # a market fill with no quote is retried this long, then kept as unpriced
QUOTE_LOOKBACK_H = 18  # newest quote within this many hours before submission


def _f(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def reference(o: dict[str, Any], quote_mid) -> tuple[float | None, str]:
    t = (o.get("type") or o.get("order_type") or "").lower()
    if t in ("stop", "stop_limit", "trailing_stop"):
        return _f(o.get("stop_price")), "stop"
    if t == "limit":
        return _f(o.get("limit_price")), "limit"
    if t == "market":
        return quote_mid(o["symbol"], o.get("submitted_at")), "quote_mid"
    return None, t or "unknown"


def slippage_bps(side: str, fill: float, ref: float) -> float:
    sign = 1 if side == "buy" else -1
    return sign * (fill - ref) / ref * 10_000


def _quote_mid_fn(broker):
    from app.core.config import ALPACA_DATA_BASE_URL
    from app.services.trading.engine import data_feed

    def mid(symbol: str, at: str | None) -> float | None:
        if not at:
            return None
        end = pd.Timestamp(at)
        # Alpaca's default start is the beginning of *today*, so an older order would find
        # nothing: look back from the submission time instead (covers pre-market gaps).
        data = broker.get(
            ALPACA_DATA_BASE_URL,
            f"/v2/stocks/{symbol}/quotes",
            {
                "start": (end - pd.Timedelta(hours=QUOTE_LOOKBACK_H)).isoformat(),
                "end": end.isoformat(),
                "limit": 1,
                "sort": "desc",
                "feed": data_feed(),
            },
        )
        qs = (data or {}).get("quotes") or []
        if not qs:
            return None
        bid, ask = _f(qs[0].get("bp")), _f(qs[0].get("ap"))
        if not bid or not ask or ask < bid:
            return None
        return (bid + ask) / 2

    return mid


def _old(o: dict[str, Any], now: datetime) -> bool:
    try:
        return now - pd.Timestamp(o["filled_at"]).to_pydatetime() > timedelta(days=RETRY_DAYS)
    except (TypeError, ValueError):
        return True


def record(
    conn: sqlite3.Connection,
    orders: list[dict[str, Any]],
    quote_mid,
    now: datetime | None = None,
) -> int:
    """Store one row per new filled stock order. Returns how many were added."""
    now = now or utcnow()
    seen = {r[0] for r in conn.execute("SELECT order_id FROM fill_costs")}
    rows = []
    for o in orders:
        oid = o.get("id")
        if not oid or oid in seen or o.get("asset_class", "us_equity") != "us_equity":
            continue
        fill, qty = _f(o.get("filled_avg_price")), _f(o.get("filled_qty"))
        if not fill or not qty or not o.get("filled_at"):
            continue
        try:
            ref, kind = reference(o, quote_mid)
        except Exception:  # noqa: BLE001 - a missing quote must not stop the others
            ref, kind = None, "quote_mid"
        if ref is None and kind == "quote_mid" and not _old(o, now):
            continue  # no quote yet (rate limit, outage): try again on the next run
        coid = o.get("client_order_id") or ""
        role = "entry" if "-entry-" in f"-{coid}-" else "exit"
        bps = slippage_bps(o.get("side", ""), fill, ref) if ref else None
        rows.append(
            (
                oid,
                iso(now),
                o["symbol"],
                o.get("side"),
                role,
                (o.get("type") or o.get("order_type") or "").lower(),
                o.get("submitted_at"),
                o["filled_at"],
                qty,
                fill,
                ref,
                kind,
                None if bps is None else round(bps, 3),
                round(qty * fill, 2),
            )
        )
        seen.add(oid)
    with conn:
        conn.executemany(
            "INSERT INTO fill_costs (order_id, recorded_at, symbol, side, role, order_type,"
            " submitted_at, filled_at, qty, fill_price, reference_price, reference_kind,"
            " slippage_bps, notional) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


def run(conn: sqlite3.Connection, broker, now: datetime | None = None, days: int = 7) -> dict:
    """Read the paper account's closed orders of the last `days` days and record new fills."""
    from app.core.config import ALPACA_PAPER_BASE_URL

    now = now or utcnow()
    if broker is None:
        return {"skipped": "Alpaca keys not set"}
    orders = broker.get(
        ALPACA_PAPER_BASE_URL,
        "/v2/orders",
        {
            "status": "closed",
            "after": (now - timedelta(days=days)).isoformat(),
            "limit": 500,
            "direction": "asc",
            "nested": "false",
        },
    )
    return {
        "orders_seen": len(orders or []),
        "added": record(conn, orders or [], _quote_mid_fn(broker), now),
    }


# ---------- report ----------


def _summary(xs: list[tuple[float, float]]) -> dict[str, Any]:
    if not xs:
        return {"n": 0}
    b = np.array([x[0] for x in xs])
    notional = np.array([x[1] for x in xs])
    return {
        "n": len(xs),
        "median_bps": round(float(np.median(b)), 2),
        "mean_bps": round(float(b.mean()), 2),
        "p90_bps": round(float(np.percentile(b, 90)), 2),
        "cost_usd": round(float((b / 10_000 * notional).sum()), 2),
    }


def report(conn: sqlite3.Connection, since_days: int | None = None, now=None) -> dict[str, Any]:
    q = "SELECT * FROM fill_costs WHERE slippage_bps IS NOT NULL"
    args: tuple = ()
    if since_days:
        q += " AND filled_at >= ?"
        args = (((now or utcnow()) - timedelta(days=since_days)).isoformat(),)
    rows = conn.execute(q, args).fetchall()
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(f"{r['reference_kind']} / {r['role']}", []).append(
            (r["slippage_bps"], r["notional"])
        )
    market = [
        (r["slippage_bps"], r["notional"]) for r in rows if r["reference_kind"] == "quote_mid"
    ]
    m = _summary(market)
    rec = None
    if m["n"] >= MIN_FILLS and m["median_bps"] > MODEL_BPS * HIGHER_BY:
        rec = (
            f"Market orders cost a median {m['median_bps']} bps vs the {MODEL_BPS:g} bps the"
            f" backtests assume. Suggest slippage_bps = {math.ceil(m['median_bps'] / 5) * 5}"
            " for backtests (owner approval needed; nothing changed)."
        )
    unpriced = conn.execute(
        "SELECT COUNT(*) FROM fill_costs WHERE slippage_bps IS NULL"
    ).fetchone()[0]
    return {
        "model_bps": MODEL_BPS,
        "market_orders": m,
        "groups": {k: _summary(v) for k, v in sorted(groups.items())},
        "unpriced": unpriced,
        "verdict": (
            "too few fills to judge"
            if m["n"] < MIN_FILLS
            else ("higher than modeled" if rec else "within the model")
        ),
        "recommendation": rec,
    }


def note_body(rep: dict[str, Any], rep30: dict[str, Any], now: datetime) -> tuple[dict, str]:
    m = rep["market_orders"]
    lines = [
        "# Execution costs",
        "",
        f"*Generated {now:%Y-%m-%d %H:%M} UTC from the paper account's fills; edits here are"
        " lost.*",
        "",
        f"Slippage in basis points (1 bp = 0.01%), positive = cost. Backtests assume"
        f" {rep['model_bps']:g} bps a side. Paper fills are simulated by Alpaca and can be kinder"
        " than a real market, so treat these as a floor.",
        "",
        f"**Verdict:** {rep['verdict']}"
        + (f" (median {m['median_bps']} bps over {m['n']} market orders)" if m["n"] else ""),
        "",
    ]
    if rep["recommendation"]:
        lines += [f"**Recommendation:** {rep['recommendation']}", ""]
    m30 = rep30["market_orders"]
    if m30["n"] and m["n"]:
        lines += [
            f"Last 30 days: median {m30['median_bps']} bps over {m30['n']} market orders"
            f" (all time {m['median_bps']}). A rising number means costs are drifting up.",
            "",
        ]
    lines += [
        "| Compared with / order role | Fills | Median bps | Mean bps | 90th pct bps | Cost $ |",
        "|---|---|---|---|---|---|",
    ]
    if not rep["groups"]:
        lines.append("| _no priced fills yet_ | 0 | | | | |")
    for k, g in rep["groups"].items():
        lines.append(
            f"| {k} | {g['n']} | {g['median_bps']} | {g['mean_bps']} | {g['p90_bps']} "
            f"| {g['cost_usd']} |"
        )
    if rep["unpriced"]:
        lines += ["", f"{rep['unpriced']} fills had no quote or stop to compare with."]
    props = {"kind": "dashboard", "dashboard": "execution_costs", "verdict": rep["verdict"]}
    return props, "\n".join(lines)


def write_note(vault: Path, conn: sqlite3.Connection, now: datetime | None = None) -> str:
    now = now or utcnow()
    props, body = note_body(report(conn), report(conn, 30, now), now)
    notes.write(vault, NOTE_PATH, props, body)
    return NOTE_PATH
