"""Is a backtest result real, or luck from trying many strategies? (multiple-testing guard)

Atlas has tested many strategies and parameter sets. The best of many random strategies will
always look good on paper, so a raw Sharpe ratio overstates how likely an edge is real. This
module adds three checks to every out-of-sample test:

  deflated Sharpe   Bailey & Lopez de Prado (2014): the probability that the true Sharpe beats
                    the best Sharpe expected from N tries of luck, given the track length,
                    skew and fat tails. N and the spread of Sharpes come from the trial
                    ledger: every strategy version ever backtested here, times its
                    walk-forward parameter grid. Nothing is ever removed from the ledger.
  bootstrap vs SPY  stationary block bootstrap (Politis & Romano) of paired daily returns:
                    the 95% range of (strategy Sharpe - buy-and-hold SPY Sharpe).
  Monte Carlo       the same resampling gives a range of drawdowns and returns, so one lucky
                    historical ordering of days is not mistaken for the worst case.

Everything is computed locally from stored data; nothing here trades or calls an API.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Sequence
from statistics import NormalDist
from typing import Any

import numpy as np

from app.brain import metrics

MIN_DSR = 0.95  # deflated Sharpe probability needed to count as "probably not luck"
N_BOOT = 2000
BLOCK = 20  # mean block length in trading days (keeps volatility clusters together)
SEED = 7  # fixed so the same data always gives the same answer
EULER = 0.5772156649015329
_N = NormalDist()


# ---------- trial ledger ----------


def _grid_size(grid: dict | None) -> int:
    if not grid:
        return 1
    return max(1, math.prod(len(v) for v in grid.values() if isinstance(v, list | tuple)))


def trials(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """One row per strategy version ever backtested: its latest test Sharpe and grid size.
    Promotion's cost/setting stress runs are checks of a chosen strategy, not new tries."""
    rows = conn.execute(
        "SELECT strategy_version_id AS sv, split, metrics, config FROM backtests"
        " WHERE strategy_version_id IS NOT NULL AND COALESCE(note, '') NOT LIKE 'promotion:%'"
        " ORDER BY created_at"
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        t = out.setdefault(r["sv"], {"strategy_version": r["sv"], "sharpe": None, "grid": 1})
        if r["split"] == "test":
            t["sharpe"] = json.loads(r["metrics"] or "{}").get("sharpe")
        elif r["split"] == "walk_forward":
            t["grid"] = _grid_size(json.loads(r["config"] or "{}").get("grid"))
    return list(out.values())


def ledger(
    conn: sqlite3.Connection, current: str | None = None, sharpe=None, grid: dict | None = None
) -> dict[str, Any]:
    """Number of tries N and the variance of annual Sharpes across them, including `current`."""
    ts = {t["strategy_version"]: t for t in trials(conn)}
    if current:
        prev = ts.get(current, {})
        ts[current] = {
            "strategy_version": current,
            "sharpe": sharpe if sharpe is not None else prev.get("sharpe"),
            "grid": _grid_size(grid) if grid else prev.get("grid", 1),
        }
    n = sum(t["grid"] for t in ts.values())
    sh = [t["sharpe"] for t in ts.values() if t["sharpe"] is not None]
    var = float(np.var(sh, ddof=1)) if len(sh) >= 2 else None
    return {"strategy_versions": len(ts), "trials": max(n, 1), "sharpe_variance": var}


# ---------- deflated Sharpe ----------


def expected_max_sharpe(n_trials: int, var_annual: float | None) -> float:
    """Annual Sharpe the best of `n_trials` skill-less strategies is expected to reach."""
    if n_trials <= 1 or not var_annual:
        return 0.0
    z1 = _N.inv_cdf(1 - 1 / n_trials)
    z2 = _N.inv_cdf(1 - 1 / (n_trials * math.e))
    return math.sqrt(var_annual) * ((1 - EULER) * z1 + EULER * z2)


def deflated_sharpe(
    rets: Sequence[float], n_trials: int, var_annual: float | None
) -> dict[str, Any]:
    r = np.asarray(rets, dtype=float)
    t = len(r)
    sd = float(r.std(ddof=1)) if t > 2 else 0.0
    if t < 30 or sd == 0:
        return {"probability": None, "why": f"too little to judge ({t} days, no variation)"}
    sr = float(r.mean()) / sd  # per day
    z = (r - r.mean()) / r.std(ddof=0)
    skew, kurt = float((z**3).mean()), float((z**4).mean())
    sr0 = expected_max_sharpe(n_trials, var_annual) / math.sqrt(metrics.DAYS)
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr**2
    prob = _N.cdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(max(denom, 1e-9)))
    return {
        "probability": round(prob, 4),
        "sharpe": round(sr * math.sqrt(metrics.DAYS), 4),
        "luck_hurdle_sharpe": round(sr0 * math.sqrt(metrics.DAYS), 4),
        "days": t,
        "skew": round(skew, 3),
        "kurtosis": round(kurt, 3),
    }


# ---------- bootstrap ----------


def _stationary_indices(n: int, reps: int, block: int, rng: np.random.Generator) -> np.ndarray:
    idx = np.empty((reps, n), dtype=np.int64)
    idx[:, 0] = rng.integers(0, n, reps)
    jump = rng.random((reps, n)) < 1 / block
    fresh = rng.integers(0, n, (reps, n))
    for j in range(1, n):
        idx[:, j] = np.where(jump[:, j], fresh[:, j], (idx[:, j - 1] + 1) % n)
    return idx


def _sharpe_rows(x: np.ndarray) -> np.ndarray:
    sd = x.std(axis=1, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        s = np.where(sd > 0, x.mean(axis=1) / sd, 0.0)
    return s * math.sqrt(metrics.DAYS)


def _max_dd_rows(x: np.ndarray) -> np.ndarray:
    eq = np.cumprod(1 + x, axis=1)
    peak = np.maximum.accumulate(eq, axis=1)
    return ((1 - eq / peak).max(axis=1)) * 100


def bootstrap(
    rets: Sequence[float],
    bench: Sequence[float],
    reps: int = N_BOOT,
    block: int = BLOCK,
    seed: int = SEED,
) -> dict[str, Any]:
    """Paired resampling of strategy and SPY daily returns (same days drawn for both)."""
    r, b = np.asarray(rets, dtype=float), np.asarray(bench, dtype=float)
    n = min(len(r), len(b))
    if n < 60 or r[:n].std() == 0:
        return {"error": f"too little to resample ({n} days)"}
    r, b = r[-n:], b[-n:]
    idx = _stationary_indices(n, reps, block, np.random.default_rng(seed))
    rs, bs = r[idx], b[idx]
    diff = _sharpe_rows(rs) - _sharpe_rows(bs)
    total = (np.prod(1 + rs, axis=1) - 1) * 100
    dd = _max_dd_rows(rs)

    def pct(a, q):
        return round(float(np.percentile(a, q)), 3)

    return {
        "reps": reps,
        "block_days": block,
        "sharpe_minus_spy": {
            "low": pct(diff, 2.5),
            "mid": pct(diff, 50),
            "high": pct(diff, 97.5),
            "share_above_zero": round(float((diff > 0).mean()), 3),
        },
        "monte_carlo": {
            "return_pct": {"p5": pct(total, 5), "p50": pct(total, 50), "p95": pct(total, 95)},
            "max_drawdown_pct": {"p50": pct(dd, 50), "p95": pct(dd, 95)},
        },
    }


# ---------- the check ----------


def check(
    conn: sqlite3.Connection,
    rets: Sequence[float],
    bench: Sequence[float],
    strategy_version: str,
    sharpe_annual: float | None,
    grid: dict | None = None,
) -> dict[str, Any]:
    led = ledger(conn, strategy_version, sharpe_annual, grid)
    dsr = deflated_sharpe(rets, led["trials"], led["sharpe_variance"])
    return {"ledger": led, "deflated_sharpe": dsr, "bootstrap": bootstrap(rets, bench)}


def reasons(sig: dict[str, Any] | None) -> list[str]:
    """Why a result could still be luck (empty = passes both gates)."""
    if not sig:
        return ["no multiple-testing check stored (re-run 'brain backtest')"]
    out = []
    d = sig.get("deflated_sharpe") or {}
    p, n = d.get("probability"), (sig.get("ledger") or {}).get("trials")
    if p is None:
        out.append(f"deflated Sharpe not computable: {d.get('why', 'no data')}")
    elif p < MIN_DSR:
        out.append(
            f"deflated Sharpe {p:.0%} < {MIN_DSR:.0%}: could be luck after {n} tries"
            f" (luck alone reaches Sharpe {d.get('luck_hurdle_sharpe')})"
        )
    b = (sig.get("bootstrap") or {}).get("sharpe_minus_spy")
    if not b:
        out.append("bootstrap vs SPY not computable")
    elif b["low"] <= 0:
        out.append(
            f"edge over SPY not reliable: Sharpe minus SPY 95% range {b['low']} to {b['high']}"
        )
    return out
