"""Portfolio-level risk: what could hurt the whole book at once, not one trade.

`assess()` stress-tests a set of positions with stored daily prices only:

- market shock: SPY falls 10%; each position moves by its 1-year beta to SPY
- sector shock: each sector falls 20% on its own; the worst one is reported
- event concentration: how much sits in stocks with an estimated earnings date in the next week
- volatility: 1-day 95% value at risk (from 60 days of returns) and the worst 5-day loss the
  current positions would have had over the last year
- gap scenario: every position gaps by its worst 1-year overnight gap at the same time
  (a warning only: it's deliberately extreme)

`pretrade()` adds a candidate and rejects it when that pushes the book past a limit (or
deeper past one it already breaks). It takes no confidence, score or verdict on purpose: a
strong idea gets no extra room. Like risk.py, it only ever restricts.

It covers the simulated research ledger. `assess()` can also look at the live paper account
(read only, report only): the live bot keeps its own limits in app/services/trading/config.py.
Betas and volatility come from the past and can understate a real crash.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.brain import market_data, notes, risk, universe
from app.brain.db import iso, utcnow

NOTE_PATH = "09-Dashboards/Portfolio risk.md"
MARKET_SHOCK_PCT = -10.0
SECTOR_SHOCK_PCT = -20.0
EVENT_DAYS = 7  # calendar days ahead that count as "earnings this week"
BETA_DAYS = 252
VAR_DAYS = 60
Z_95 = 1.645
# when a position has too little history for a beta: assume the worse case for that side
UNKNOWN_BETA_LONG = 1.5
UNKNOWN_BETA_SHORT = 0.0


@dataclass(frozen=True)
class PortfolioLimits:
    """Losses are % of equity. Documented defaults, changed only in code with owner approval."""

    max_market_shock_loss_pct: float = 12.0  # SPY -10%
    max_sector_shock_loss_pct: float = 7.0  # one sector -20% (35% sector cap x 20%)
    max_event_pct: float = 20.0  # gross exposure with earnings expected within EVENT_DAYS
    max_var_1d_pct: float = 3.0
    max_worst_5d_pct: float = 12.0


def _returns(conn: sqlite3.Connection, symbol: str, day: str, n: int) -> pd.Series:
    b = market_data.bars(conn, symbol, until=day, limit_days=n + 1)
    return b["close"].pct_change().dropna() if len(b) > 1 else pd.Series(dtype=float)


def _beta(r: pd.Series, spy: pd.Series) -> float | None:
    j = pd.concat([r, spy], axis=1, sort=True).dropna()
    if len(j) < 60 or j.iloc[:, 1].var() == 0:
        return None
    return float(j.iloc[:, 0].cov(j.iloc[:, 1]) / j.iloc[:, 1].var())


def _next_earnings(conn: sqlite3.Connection, ticker: str, day: date) -> tuple[date | None, bool]:
    days = [
        r[0][:10]
        for r in conn.execute(
            "SELECT published_at FROM records WHERE category='filing' AND event_type='earnings' "
            "AND ticker=?",
            (ticker.upper(),),
        )
    ]
    return risk.estimate_next_earnings(days, day)


def _worst_gap(conn: sqlite3.Connection, ticker: str, day: str) -> float | None:
    b = market_data.bars(conn, ticker, until=day, limit_days=253)
    if len(b) < 2:
        return None
    g = (b["open"] / b["close"].shift(1) - 1).abs().dropna() * 100
    return float(g.max()) if len(g) else None


def assess(
    conn: sqlite3.Connection,
    positions: dict[str, float],
    equity: float,
    day: str,
    limits: PortfolioLimits = PortfolioLimits(),
) -> dict[str, Any]:
    """positions: {ticker: signed market value} (shorts negative). Uses bars up to `day` only."""
    pos = {t.upper(): float(v) for t, v in positions.items() if v}
    out: dict[str, Any] = {
        "day": day,
        "equity": round(equity, 2),
        "positions": len(pos),
        "limits": asdict(limits),
        "missing_data": [],
        "breaches": [],
        "warnings": [],
    }
    longs = sum(v for v in pos.values() if v > 0)
    shorts = -sum(v for v in pos.values() if v < 0)
    pct = (lambda x: round(x / equity * 100, 2)) if equity > 0 else (lambda x: None)
    out["exposure"] = {
        "long_pct": pct(longs),
        "short_pct": pct(shorts),
        "gross_pct": pct(longs + shorts),
        "net_pct": pct(longs - shorts),
    }
    if not pos or equity <= 0:
        out["scenarios"] = {}
        return out
    d = date.fromisoformat(day)
    spy = _returns(conn, "SPY", day, BETA_DAYS)
    rets = {t: _returns(conn, t, day, BETA_DAYS) for t in pos}
    rows = []
    for t, v in pos.items():
        b = _beta(rets[t], spy) if t != "SPY" else 1.0
        if b is None:
            out["missing_data"].append(t)
        beta = b if b is not None else (UNKNOWN_BETA_LONG if v > 0 else UNKNOWN_BETA_SHORT)
        nxt, known = _next_earnings(conn, t, d)
        rows.append(
            {
                "ticker": t,
                "value": round(v, 2),
                "pct": pct(v),
                "sector": universe.sector_of(t),
                "beta": round(beta, 2),
                "beta_known": b is not None,
                "next_earnings": str(nxt) if nxt else None,
                "earnings_known": known,
                "worst_gap_pct": _worst_gap(conn, t, day),
            }
        )
    out["by_position"] = rows
    sc: dict[str, Any] = {}
    # market shock
    mloss = -sum(r["value"] * r["beta"] * MARKET_SHOCK_PCT / 100 for r in rows)
    sc["market_shock"] = {
        "what": f"SPY {MARKET_SHOCK_PCT:.0f}%",
        "loss_usd": round(mloss, 2),
        "loss_pct": pct(mloss),
        "portfolio_beta": round(sum(r["value"] * r["beta"] for r in rows) / equity, 2),
    }
    # sector shocks (the market move is in the scenario above; this is the sector on its own)
    sectors: dict[str, float] = {}
    for r in rows:
        sectors[r["sector"]] = sectors.get(r["sector"], 0.0) + r["value"]
    by_sector = {s: round(-v * SECTOR_SHOCK_PCT / 100, 2) for s, v in sectors.items()}
    worst = max(by_sector, key=lambda s: by_sector[s])
    sc["sector_shock"] = {
        "what": f"one sector {SECTOR_SHOCK_PCT:.0f}%",
        "worst_sector": worst,
        "loss_usd": by_sector[worst],
        "loss_pct": pct(by_sector[worst]),
        "exposure_pct": {s: pct(v) for s, v in sorted(sectors.items(), key=lambda kv: -kv[1])},
    }
    if "Unknown" in sectors:
        out["warnings"].append("some sectors unknown: sector concentration may be understated")
    # earnings this week
    soon = d + timedelta(days=EVENT_DAYS)
    ev = [r for r in rows if r["next_earnings"] and r["next_earnings"] <= soon.isoformat()]
    unknown = [r["ticker"] for r in rows if not r["earnings_known"] and r["sector"] != "Index"]
    sc["event_concentration"] = {
        "what": f"earnings expected within {EVENT_DAYS} days (estimated from past filings)",
        "tickers": [r["ticker"] for r in ev],
        "gross_pct": pct(sum(abs(r["value"]) for r in ev)),
        "earnings_unknown": unknown,
    }
    # volatility: today's weights applied to past returns
    w = pd.Series({t: v / equity for t, v in pos.items()})
    mat = pd.concat({t: rets[t] for t in pos if len(rets[t])}, axis=1, sort=True).dropna(how="all")
    have = [t for t in w.index if t in mat.columns]
    if len(mat) >= 20 and have:
        port = mat[have].fillna(0.0) @ w[have]
        recent = port.tail(VAR_DAYS)
        var = Z_95 * float(recent.std()) * 100
        worst5 = float(-(port.rolling(5).sum().min())) * 100 if len(port) >= 5 else None
        sc["volatility"] = {
            "var_1d_95_pct": round(var, 2),
            "var_1d_95_usd": round(var / 100 * equity, 2),
            "annual_vol_pct": round(float(recent.std()) * np.sqrt(252) * 100, 2),
            "worst_5d_pct": round(worst5, 2) if worst5 is not None else None,
            "days_used": len(port),
            "covered_pct": pct(sum(abs(pos[t]) for t in have)),
        }
    else:
        sc["volatility"] = {"unavailable": "not enough stored prices"}
    # all gaps at once (warning only)
    gl = sum(abs(r["value"]) * (r["worst_gap_pct"] or 0) / 100 for r in rows)
    sc["gap_all"] = {
        "what": "every position gaps by its worst 1-year gap, against you",
        "loss_usd": round(gl, 2),
        "loss_pct": pct(gl),
    }
    out["scenarios"] = sc
    out["breaches"] = _breaches(sc, limits)
    if out["missing_data"]:
        out["warnings"].append(
            f"under 60 days of prices for {', '.join(out['missing_data'])}: assumed beta "
            f"{UNKNOWN_BETA_LONG} for longs, {UNKNOWN_BETA_SHORT} for shorts"
        )
    return out


def _breaches(sc: dict[str, Any], lim: PortfolioLimits) -> list[str]:
    b = []
    m = sc.get("market_shock", {}).get("loss_pct")
    if m is not None and m > lim.max_market_shock_loss_pct:
        b.append(f"SPY -10% would cost {m}% of equity (limit {lim.max_market_shock_loss_pct}%)")
    s = sc.get("sector_shock", {})
    if s.get("loss_pct") is not None and s["loss_pct"] > lim.max_sector_shock_loss_pct:
        b.append(
            f"{s['worst_sector']} -20% would cost {s['loss_pct']}% of equity "
            f"(limit {lim.max_sector_shock_loss_pct}%)"
        )
    e = sc.get("event_concentration", {}).get("gross_pct")
    if e is not None and e > lim.max_event_pct:
        b.append(
            f"{e}% of equity has earnings within {EVENT_DAYS} days (limit {lim.max_event_pct}%)"
        )
    v = sc.get("volatility", {})
    if v.get("var_1d_95_pct") is not None and v["var_1d_95_pct"] > lim.max_var_1d_pct:
        b.append(f"1-day 95% value at risk {v['var_1d_95_pct']}% (limit {lim.max_var_1d_pct}%)")
    if v.get("worst_5d_pct") is not None and v["worst_5d_pct"] > lim.max_worst_5d_pct:
        b.append(
            f"worst 5-day loss in the last year would be {v['worst_5d_pct']}% "
            f"(limit {lim.max_worst_5d_pct}%)"
        )
    return b


# each limit -> how to read it from assess() output, for "did the candidate make it worse"
_MEASURES = {
    "market": lambda a: a["scenarios"].get("market_shock", {}).get("loss_pct"),
    "sector": lambda a: a["scenarios"].get("sector_shock", {}).get("loss_pct"),
    "event": lambda a: a["scenarios"].get("event_concentration", {}).get("gross_pct"),
    "var": lambda a: a["scenarios"].get("volatility", {}).get("var_1d_95_pct"),
    "worst5": lambda a: a["scenarios"].get("volatility", {}).get("worst_5d_pct"),
}
_KEYWORD = {
    "market": "SPY -10%",
    "sector": "-20%",
    "event": "earnings within",
    "var": "value at risk",
    "worst5": "worst 5-day",
}


def pretrade(
    conn: sqlite3.Connection,
    positions: dict[str, float],
    equity: float,
    day: str,
    ticker: str,
    value: float,
    limits: PortfolioLimits = PortfolioLimits(),
) -> dict[str, Any]:
    """Would adding `value` of `ticker` (signed) break a portfolio limit? Rejects a breach the
    trade creates, or one that already exists and the trade makes worse."""
    before = assess(conn, positions, equity, day, limits)
    after_pos = dict(positions)
    after_pos[ticker.upper()] = after_pos.get(ticker.upper(), 0.0) + value
    after = assess(conn, after_pos, equity, day, limits)
    reasons = []
    for key, read in _MEASURES.items():
        hit = [b for b in after["breaches"] if _KEYWORD[key] in b]
        if not hit:
            continue
        was = [b for b in before["breaches"] if _KEYWORD[key] in b]
        b0, b1 = read(before), read(after)
        if not was or (b0 is not None and b1 is not None and b1 > b0 + 1e-9):
            reasons.append(f"portfolio: {hit[0]}")
    return {
        "passed": not reasons,
        "reasons": reasons,
        "warnings": after["warnings"],
        "before": _brief(before),
        "after": _brief(after),
    }


def _brief(a: dict[str, Any]) -> dict[str, Any]:
    return {k: m(a) for k, m in _MEASURES.items()} | {"gross_pct": a["exposure"]["gross_pct"]}


# ---------- live paper account (read only) ----------


def live_book(broker) -> tuple[dict[str, float], float] | None:
    """Stock positions (signed market value) and equity of the live Alpaca paper account."""
    from app.core.config import ALPACA_PAPER_BASE_URL

    if broker is None:
        return None
    acct = broker.get(ALPACA_PAPER_BASE_URL, "/v2/account")
    rows = broker.get(ALPACA_PAPER_BASE_URL, "/v2/positions") or []
    pos: dict[str, float] = {}
    for p in rows:
        if p.get("asset_class", "us_equity") != "us_equity":
            continue
        try:
            pos[p["symbol"]] = float(p["market_value"])  # negative for shorts
        except (KeyError, TypeError, ValueError):
            continue
    return pos, float((acct or {}).get("equity") or 0)


# ---------- history and dashboard ----------


def record(conn: sqlite3.Connection, scope: str, res: dict[str, Any], now: datetime | None = None):
    now = now or utcnow()
    with conn:
        conn.execute(
            "INSERT INTO portfolio_risk (at, scope, day, equity, breaches, result) "
            "VALUES (?,?,?,?,?,?)",
            (
                iso(now),
                scope,
                res["day"],
                res["equity"],
                json.dumps(res["breaches"]),
                json.dumps(res, default=str),
            ),
        )


def latest(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    out = {}
    for r in conn.execute(
        "SELECT scope, result FROM portfolio_risk WHERE id IN "
        "(SELECT MAX(id) FROM portfolio_risk GROUP BY scope)"
    ):
        out[r["scope"]] = json.loads(r["result"])
    return out


def _section(title: str, a: dict[str, Any]) -> list[str]:
    ex, sc = a["exposure"], a.get("scenarios", {})
    lines = [
        f"## {title}",
        "",
        f"Day {a['day']}, equity ${a['equity']:,.0f}, "
        f"{a['positions']} positions. Long {ex['long_pct']}%, short {ex['short_pct']}%, "
        f"net {ex['net_pct']}%.",
        "",
    ]
    if not sc:
        return lines + ["No open positions.", ""]
    m, s, e, v, g = (
        sc.get(k, {})
        for k in ("market_shock", "sector_shock", "event_concentration", "volatility", "gap_all")
    )
    lines += [
        "| Stress test | Result |",
        "|---|---|",
        f"| SPY -10% | {m['loss_pct']}% of equity (portfolio beta {m['portfolio_beta']}) |",
        f"| Worst sector -20% ({s['worst_sector']}) | {s['loss_pct']}% |",
        f"| Earnings within {EVENT_DAYS} days | {e['gross_pct']}% "
        f"({', '.join(e['tickers']) or 'none'}) |",
    ]
    if "var_1d_95_pct" in v:
        lines += [
            f"| 1-day 95% value at risk | {v['var_1d_95_pct']}% (${v['var_1d_95_usd']:,.0f}) |",
            f"| Worst 5 days in the last year | {v['worst_5d_pct']}% |",
        ]
    else:
        lines.append("| Volatility | not enough stored prices |")
    lines += [f"| Every position gaps against you | {g['loss_pct']}% (warning only) |", ""]
    lines += [f"- Over a limit: {b}" for b in a["breaches"]] or ["- Within all limits."]
    lines += [f"- Note: {w}" for w in a["warnings"]]
    return lines + [""]


def write_dashboard(vault: Path, conn: sqlite3.Connection, now: datetime | None = None) -> str:
    now = now or utcnow()
    lat = latest(conn)
    lines = [
        "# Portfolio risk",
        "",
        "Stress tests on the whole book, from stored daily prices (`portfolio_risk`). Betas and",
        "volatility come from the past and can understate a real crash. Limits only restrict;",
        "research confidence never loosens them.",
        "",
    ]
    if not lat:
        lines.append("Not assessed yet. Run `atlas-bot brain portfolio`.")
    for scope, title in (
        ("research", "Simulated research ledger"),
        ("live", "Live paper account (report only)"),
    ):
        if scope in lat:
            lines += _section(title, lat[scope])
    notes.write(
        vault, NOTE_PATH, {"kind": "dashboard", "updated": iso(now)}, "\n".join(lines) + "\n"
    )
    return NOTE_PATH


def run(conn: sqlite3.Connection, broker, day: str, now: datetime | None = None) -> dict:
    """Assess and record the research ledger, and the live paper account when reachable."""
    from app.brain import journal

    led = journal.ledger(conn)
    res = {"research": assess(conn, led["positions"], led["equity"], day)}
    record(conn, "research", res["research"], now)
    try:
        book = live_book(broker)
    except Exception as exc:  # noqa: BLE001 - live view is optional
        book = None
        res["live_error"] = f"{type(exc).__name__}: {exc}"
    if book and book[1] > 0:
        res["live"] = assess(conn, book[0], book[1], day)
        record(conn, "live", res["live"], now)
    return res
