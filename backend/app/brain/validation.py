"""Strategy validation: train / validation / test splits, walk-forward, market regimes, and a
verdict that is hard to pass by luck. Every run is saved (strategy version + backtest rows).

Verdict rules (all must hold on data the strategy was NOT tuned on):
  * at least MIN_TRADES trades out of sample;
  * positive return after costs and profit factor >= MIN_PROFIT_FACTOR;
  * Sharpe at least the benchmark's (buy and hold SPY) over the same days;
  * max drawdown no worse than MAX_DD_MULT x the benchmark's;
  * not explainable as luck (significance.py): deflated Sharpe probability >= 95% given every
    strategy and parameter set ever tried, and the bootstrap 95% range of (Sharpe - SPY's)
    above zero.
Passing means "worth paper-testing", never "proven". Nothing here changes live trading.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from app.brain import attribution, metrics, significance, swing
from app.brain.db import iso, utcnow
from app.brain.memory import new_id

MIN_TRADES = 30
MIN_PROFIT_FACTOR = 1.1
MAX_DD_MULT = 1.5
MAX_GRID = 9  # parameter combinations tried per walk-forward window, at most
CAVEATS = (
    "Universe is today's large liquid names (survivorship bias: winners are over-represented)."
    " Stocks are only bought from the day they joined the S&P 500, but companies later dropped"
    " from the index are missing.",
    "IEX-feed volume is a slice of the market; volume rules use ratios only.",
    "Adjusted prices approximate dividends; no borrow, tax or corporate-action detail.",
)


def code_version() -> str | None:
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            cwd=Path(__file__).parent,
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def split_days(days: list[str], fractions=(0.6, 0.2, 0.2)) -> dict[str, tuple[str, str]]:
    n = len(days)
    a = int(n * fractions[0])
    b = a + int(n * fractions[1])
    return {
        "train": (days[0], days[a - 1]),
        "validation": (days[a], days[b - 1]),
        "test": (days[b], days[-1]),
    }


def verdict(oos: dict[str, Any]) -> tuple[str, list[str]]:
    reasons = []
    bench = oos.get("benchmark") or {}
    if (oos.get("trades") or 0) < MIN_TRADES:
        reasons.append(f"only {oos.get('trades') or 0} out-of-sample trades (need {MIN_TRADES})")
    if (oos.get("total_return_pct") or 0) <= 0:
        reasons.append("lost money after costs out of sample")
    pf = oos.get("profit_factor")
    if pf is None or pf < MIN_PROFIT_FACTOR:
        reasons.append(f"profit factor {pf} below {MIN_PROFIT_FACTOR}")
    s, bs = oos.get("sharpe"), bench.get("sharpe")
    if s is None or (bs is not None and s < bs):
        reasons.append(f"Sharpe {s} below buy-and-hold {bs}")
    dd, bdd = oos.get("max_drawdown_pct") or 0, bench.get("max_drawdown_pct") or 0
    if bdd and dd > MAX_DD_MULT * bdd:
        reasons.append(f"drawdown {dd}% worse than {MAX_DD_MULT}x buy-and-hold ({bdd}%)")
    reasons += significance.reasons(oos.get("significance"))
    return ("validated" if not reasons else "not validated"), reasons


def regime_labels(bench: pd.DataFrame) -> pd.Series:
    """Per day: 'up/calm', 'up/volatile', 'down/calm', 'down/volatile' from SPY alone."""
    c = bench["close"]
    trend = (c > c.rolling(200).mean()).map({True: "up", False: "down"})
    vol = c.pct_change().rolling(20).std()
    high = vol > vol.rolling(252, min_periods=60).median()
    lab = trend + "/" + high.map({True: "volatile", False: "calm"})
    return lab[c.rolling(200).mean().notna()]


def by_regime(result: swing.Result, labels: pd.Series) -> dict[str, dict[str, float]]:
    rets = result.daily_returns()
    joined = pd.DataFrame({"r": rets, "regime": labels.reindex(rets.index)}).dropna()
    out = {}
    for reg, g in joined.groupby("regime"):
        out[str(reg)] = {
            "days": int(len(g)),
            "avg_daily_pct": round(float(g.r.mean()) * 100, 4),
            "annualized_pct": round(float(g.r.mean()) * metrics.DAYS * 100, 2),
        }
    return out


def _bench_returns(res: swing.Result) -> list[float]:
    s = pd.Series(res.benchmark_equity, index=pd.to_datetime(res.days))
    return s.pct_change().dropna().tolist()


def _grid(strat: swing.Strategy, grid: dict[str, list] | None) -> list[swing.Strategy]:
    if not grid:
        return [strat]
    keys = list(grid)
    combos = list(itertools.product(*(grid[k] for k in keys)))
    if len(combos) > MAX_GRID:
        raise ValueError(f"{len(combos)} parameter combinations; at most {MAX_GRID} allowed")
    return [strat.with_params(**dict(zip(keys, c, strict=True))) for c in combos]


def _score(m: dict[str, Any]) -> float:
    if (m.get("trades") or 0) < 10 or m.get("sharpe") is None:
        return -1e9
    return m["sharpe"]


@dataclass
class WalkForward:
    windows: list[dict[str, Any]]
    equity: list[float]
    days: list[str]
    trades: list[dict]
    benchmark: list[float]
    combos_tried: int

    def metrics(self) -> dict[str, Any]:
        m = metrics.summary(self.equity, self.trades)
        b = metrics.summary(self.benchmark, [])
        m["benchmark"] = {
            k: b.get(k)
            for k in ("total_return_pct", "annual_return_pct", "max_drawdown_pct", "sharpe")
        }
        return m


def walk_forward(
    panel,
    strat: swing.Strategy,
    days: list[str],
    train: int = 252,
    test: int = 63,
    grid: dict[str, list] | None = None,
    cfg: swing.SimConfig = swing.SimConfig(),
    earnings=None,
    sue=None,
) -> WalkForward:
    """Tune on `train` days, trade the next `test` days, step forward by `test`. The
    out-of-sample pieces are chained into one equity curve."""
    variants = _grid(strat, grid)
    windows, eq, eq_days, trades, bench = [], [cfg.capital], [], [], [cfg.capital]
    i = 0
    while i + train + test <= len(days):
        tr = (days[i], days[i + train - 1])
        te = (days[i + train], days[i + train + test - 1])
        scored = []
        for v in variants:
            m = swing.simulate(panel, v, *tr, cfg, earnings, sue=sue).metrics()
            scored.append((_score(m), v))
        best = max(scored, key=lambda t: t[0])[1]
        res = swing.simulate(panel, best, *te, cfg, earnings, sue=sue)
        scale = eq[-1] / cfg.capital
        eq += [v * scale for v in res.equity[1:]]
        bscale = bench[-1] / cfg.capital
        bench += [v * bscale for v in res.benchmark_equity[1:]]
        eq_days += res.days[1:]
        trades += [{**t, "pnl": t["pnl"] * scale} for t in res.trades]
        windows.append(
            {
                "train": tr,
                "test": te,
                "params": best.params,
                "test_return_pct": res.metrics().get("total_return_pct"),
            }
        )
        i += test
    return WalkForward(windows, eq, eq_days, trades, bench, len(variants) * len(windows))


def save(
    conn: sqlite3.Connection,
    strat: swing.Strategy,
    split: str,
    start: str,
    end: str,
    m: dict[str, Any],
    cfg: swing.SimConfig,
    extra: dict | None = None,
    now: datetime | None = None,
    note: str = "",
) -> str:
    """Store the strategy version (once) and this backtest (always a new row)."""
    now = now or utcnow()
    sv_id = f"{strat.name}@{strat.version}"
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO strategy_versions (id, name, version, created_at, hypothesis,"
            " params, status) VALUES (?, ?, ?, ?, ?, ?, 'research')",
            (
                sv_id,
                strat.name,
                strat.version,
                iso(now),
                strat.hypothesis,
                json.dumps(strat.params, sort_keys=True),
            ),
        )
        bt_id = new_id("bt")
        config = {"strategy": strat.describe(), "sim": cfg.__dict__, **(extra or {})}
        conn.execute(
            "INSERT INTO backtests (id, created_at, strategy_version_id, config, data_start,"
            " data_end, split, metrics, code_version, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                bt_id,
                iso(now),
                sv_id,
                json.dumps(config, default=str, sort_keys=True),
                start,
                end,
                split,
                json.dumps(m, default=str),
                code_version(),
                note or " ".join(CAVEATS),
            ),
        )
    return bt_id


def evaluate(
    conn: sqlite3.Connection,
    panel,
    strat: swing.Strategy,
    cfg: swing.SimConfig = swing.SimConfig(),
    earnings=None,
    grid: dict[str, list] | None = None,
    now: datetime | None = None,
    sue=None,
) -> dict[str, Any]:
    """Full check of one strategy: splits, walk-forward, regimes, verdict; all saved."""
    bench = panel["SPY"]
    labels = regime_labels(bench)
    days = [str(d.date()) for d in labels.index]  # start once the 200-day average exists
    if len(days) < 400:
        return {"strategy": strat.name, "error": f"only {len(days)} usable days; need 400+"}
    out: dict[str, Any] = {"strategy": strat.name, "version": strat.version, "splits": {}}
    for name, (a, b) in split_days(days).items():
        res = swing.simulate(panel, strat, a, b, cfg, earnings, sue=sue)
        m = res.metrics()
        if name == "test":
            m["by_regime"] = by_regime(res, labels)
            m["attribution"] = attribution.alpha_beta(
                res.daily_returns().tolist(), _bench_returns(res)
            )
            m["significance"] = significance.check(
                conn,
                res.daily_returns().tolist(),
                _bench_returns(res),
                f"{strat.name}@{strat.version}",
                m.get("sharpe"),
                grid,
            )
        out["splits"][name] = {"period": [a, b], **m}
        save(conn, strat, name, a, b, m, cfg, now=now)
    wf = walk_forward(panel, strat, days, grid=grid, cfg=cfg, earnings=earnings, sue=sue)
    wfm = wf.metrics() if wf.windows else {"error": "not enough days for walk-forward"}
    wfm["combos_tried"] = wf.combos_tried
    out["walk_forward"] = {**wfm, "windows": len(wf.windows)}
    if wf.windows:
        save(
            conn,
            strat,
            "walk_forward",
            wf.windows[0]["test"][0],
            wf.windows[-1]["test"][1],
            wfm,
            cfg,
            {"grid": grid, "windows": wf.windows},
            now=now,
        )
    oos = out["splits"]["test"]
    out["verdict"], out["reasons"] = verdict(oos)
    out["caveats"] = list(CAVEATS)
    return out
