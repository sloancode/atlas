"""Performance attribution: how much of a result was the market, the sector, or real edge.

Two views, both computed locally from stored data:

  strategies    each backtest's test period: daily returns regressed on SPY's (OLS with a
                Newey-West / HAC standard error, so streaks and volatility clusters don't
                inflate confidence). Beta = how much of the result just rode the market;
                alpha = what is left, per year, with its t-stat. |t| < 2 means the leftover
                edge can't be told apart from zero.
  predictions   every scored 20-day forecast (research ideas, scan matches and the live paper
                bot's own fills) split into three parts, all signed for its direction:
                  market = the same bet on SPY, sector = its sector ETF minus SPY,
                  stock-specific = the stock minus its sector ETF.
                Each winner and loser is labelled by its largest part, so "we lost because the
                market fell" is told apart from "we picked the wrong stock".

Reports only. Nothing here changes a strategy, a size or a limit.
"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from app.brain import metrics, notes
from app.brain.db import utcnow

NOTE_PATH = "06-Performance/Attribution.md"
HORIZON = 20
MIN_DAYS = 60
MIN_GROUP = 30  # same bar as the truth engine's "too few to judge"
T_EDGE = 2.0


def alpha_beta(rets: Sequence[float], bench: Sequence[float], lags: int = 5) -> dict[str, Any]:
    """OLS r = a + b*spy + e with a Newey-West (Bartlett, `lags`) standard error for a."""
    r, b = np.asarray(rets, dtype=float), np.asarray(bench, dtype=float)
    n = min(len(r), len(b))
    if n < MIN_DAYS:
        return {"error": f"too few days ({n}; need {MIN_DAYS})"}
    r, b = r[-n:], b[-n:]
    if b.std() == 0 or r.std() == 0:
        return {"error": "no variation to explain"}
    x = np.column_stack([np.ones(n), b])
    xtx_inv = np.linalg.inv(x.T @ x)
    coef = xtx_inv @ x.T @ r
    e = r - x @ coef
    xe = x * e[:, None]
    s = xe.T @ xe
    for lag in range(1, min(lags, n - 1) + 1):
        w = 1 - lag / (lags + 1)
        g = xe[lag:].T @ xe[:-lag]
        s += w * (g + g.T)
    cov = xtx_inv @ s @ xtx_inv
    se_a = math.sqrt(max(cov[0, 0], 0.0))
    a, beta = float(coef[0]), float(coef[1])
    t = a / se_a if se_a > 0 else None
    r2 = 1 - float((e**2).sum()) / float(((r - r.mean()) ** 2).sum())
    total = float(r.sum())
    return {
        "days": n,
        "alpha_annual_pct": round(a * metrics.DAYS * 100, 3),
        "alpha_t": round(t, 3) if t is not None else None,
        "beta": round(beta, 3),
        "r2": round(r2, 3),
        "market_share_pct": round(beta * float(b.sum()) / total * 100, 1) if total else None,
        "edge": "likely" if t is not None and t >= T_EDGE else "not shown",
    }


# ---------- predictions ----------


def _parts(r: sqlite3.Row) -> dict[str, float] | None:
    if r["spy_return_pct"] is None:
        return None
    sign = 1 if r["direction"] == "up" else -1
    market = sign * r["spy_return_pct"]
    if r["sector_return_pct"] is not None:
        sector = sign * (r["sector_return_pct"] - r["spy_return_pct"])
        stock = sign * (r["actual_return_pct"] - r["sector_return_pct"])
    else:
        sector, stock = 0.0, sign * (r["actual_return_pct"] - r["spy_return_pct"])
    return {"market": market, "sector": sector, "stock": stock}


def _cause(p: dict[str, float]) -> str:
    return max(p, key=lambda k: abs(p[k]))


def predictions(conn: sqlite3.Connection, horizon: int = HORIZON) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT f.source, f.strategy, f.ticker, f.direction, f.reference_day,"
        " o.actual_return_pct, o.trade_return_pct, x.spy_return_pct, x.sector_return_pct"
        " FROM forecasts f JOIN forecast_outcomes o ON o.forecast_id = f.id"
        " JOIN forecast_excursions x ON x.forecast_id = f.id"
        " WHERE o.direction_hit IS NOT NULL AND f.horizon_days = ?"
        " ORDER BY f.reference_day, f.id",
        (horizon,),
    ).fetchall()
    groups: dict[str, list] = defaultdict(list)
    recent: list[dict[str, Any]] = []
    for r in rows:
        p = _parts(r)
        if p is None:
            continue
        item = {**p, "won": (r["trade_return_pct"] or 0) > 0, "cause": _cause(p)}
        groups[f"{r['source']} / {r['strategy'] or 'none'}"].append(item)
        if r["source"] == "live_bot":
            recent.append(
                {
                    "day": r["reference_day"],
                    "ticker": r["ticker"],
                    "direction": r["direction"],
                    "trade_pct": r["trade_return_pct"],
                    **{k: round(v, 2) for k, v in p.items()},
                    "cause": item["cause"],
                }
            )
    out = {}
    for k, items in sorted(groups.items()):
        n = len(items)
        wins, losses = [i for i in items if i["won"]], [i for i in items if not i["won"]]

        def avg(key, xs=items):
            return round(sum(i[key] for i in xs) / len(xs), 3) if xs else None

        def causes(xs):
            c = defaultdict(int)
            for i in xs:
                c[i["cause"]] += 1
            return dict(c)

        out[k] = {
            "n": n,
            "enough": n >= MIN_GROUP,
            "avg_market_pct": avg("market"),
            "avg_sector_pct": avg("sector"),
            "avg_stock_pct": avg("stock"),
            "wins_by_cause": causes(wins),
            "losses_by_cause": causes(losses),
        }
    return {"horizon_days": horizon, "groups": out, "live_recent": recent[-20:]}


# ---------- strategies ----------


def strategies(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Latest stored test-period attribution per strategy version (written by backtests)."""
    import json

    rows = conn.execute(
        "SELECT strategy_version_id AS sv, metrics FROM backtests WHERE split = 'test'"
        " AND COALESCE(note, '') NOT LIKE 'promotion:%' ORDER BY created_at"
    ).fetchall()
    latest: dict[str, dict] = {}
    for r in rows:
        m = json.loads(r["metrics"] or "{}")
        latest[r["sv"]] = {
            "strategy_version": r["sv"],
            "sharpe": m.get("sharpe"),
            "total_return_pct": m.get("total_return_pct"),
            **(m.get("attribution") or {"error": "not measured (re-run 'brain backtest')"}),
        }
    return list(latest.values())


def run(conn: sqlite3.Connection) -> dict[str, Any]:
    return {"strategies": strategies(conn), "predictions": predictions(conn)}


# ---------- note ----------


def _f(v: Any) -> str:
    return "n/a" if v is None else str(v)


def note_body(rep: dict[str, Any], now: datetime) -> tuple[dict[str, Any], str]:
    lines = [
        "# Attribution",
        "",
        f"*Generated {now:%Y-%m-%d %H:%M} UTC from the backtest and forecast tables; edits here"
        " are lost.*",
        "",
        "How much of each result came from the market, the sector, or real edge. Reports only.",
        "",
        "## Strategies (backtest test period vs SPY)",
        "",
        f"Alpha is the leftover yearly return after the market's share (beta x SPY). Edge is"
        f' "likely" only when its HAC t-stat is {T_EDGE}+.',
        "",
    ]
    st = rep["strategies"]
    if not st:
        lines.append("_No backtests stored yet. Run `atlas-bot brain backtest`._")
    else:
        lines += [
            "| Strategy | Test return % | Sharpe | Beta | Market share of return % | Alpha %/yr "
            "| t-stat | R² | Edge |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for s in sorted(st, key=lambda s: -(s.get("alpha_t") or -99)):
            if "error" in s:
                lines.append(
                    f"| {s['strategy_version']} | {_f(s['total_return_pct'])} | {_f(s['sharpe'])}"
                    f" | {s['error']} |||||| |"
                )
                continue
            lines.append(
                f"| {s['strategy_version']} | {_f(s['total_return_pct'])} | {_f(s['sharpe'])} "
                f"| {s['beta']} | {_f(s['market_share_pct'])} | {s['alpha_annual_pct']} "
                f"| {_f(s['alpha_t'])} | {s['r2']} | {s['edge']} |"
            )
    pr = rep["predictions"]
    lines += [
        "",
        f"## Predictions ({pr['horizon_days']}-day horizon)",
        "",
        "Each move split into market (same bet on SPY), sector (its ETF minus SPY) and"
        " stock-specific (stock minus its ETF), signed for the forecast's direction. Wins and"
        " losses are counted by their biggest part.",
        "",
    ]
    if not pr["groups"]:
        lines.append("_No scored 20-day forecasts with prices yet._")
    else:
        lines += [
            "| Source / strategy | Scored | Market % | Sector % | Stock-specific % "
            "| Wins by cause | Losses by cause | Judge? |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for k, g in sorted(pr["groups"].items(), key=lambda kv: -kv[1]["n"]):
            judge = "yes" if g["enough"] else f"too few (<{MIN_GROUP})"
            lines.append(
                f"| {k} | {g['n']} | {g['avg_market_pct']} | {g['avg_sector_pct']} "
                f"| {g['avg_stock_pct']} | {_causes(g['wins_by_cause'])} "
                f"| {_causes(g['losses_by_cause'])} | {judge} |"
            )
    if pr["live_recent"]:
        lines += [
            "",
            "### Live paper bot: latest scored entries",
            "",
            "| Day | Ticker | Side | Trade % | Market | Sector | Stock | Mostly |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for r in reversed(pr["live_recent"]):
            side = "long" if r["direction"] == "up" else "short"
            lines.append(
                f"| {r['day']} | {r['ticker']} | {side} | {_f(r['trade_pct'])} | {r['market']} "
                f"| {r['sector']} | {r['stock']} | {r['cause']} |"
            )
    props = {"kind": "dashboard", "dashboard": "attribution", "strategies": len(st)}
    return props, "\n".join(lines)


def _causes(c: dict[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "-"


def write_note(vault: Path, rep: dict[str, Any], now: datetime | None = None) -> str:
    now = now or utcnow()
    props, body = note_body(rep, now)
    notes.write(vault, NOTE_PATH, props, body)
    return NOTE_PATH
