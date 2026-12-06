"""Performance numbers from an equity curve and a trade list. Pure functions, no I/O.

Conventions: daily equity values; 252 trading days a year; risk-free rate 0 unless given
(as an annual %). A strategy is never judged on win rate alone: expectancy, profit factor,
drawdown and risk-adjusted return come with it.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

DAYS = 252


def returns(equity: Sequence[float]) -> list[float]:
    return [equity[i] / equity[i - 1] - 1 for i in range(1, len(equity)) if equity[i - 1] > 0]


def max_drawdown(equity: Sequence[float]) -> float:
    """Largest peak-to-trough drop, as a positive % (12.5 = fell 12.5% from a high)."""
    peak, worst = -math.inf, 0.0
    for v in equity:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return round(worst * 100, 4)


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _sd(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def sharpe(rets: Sequence[float], rf_annual_pct: float = 0.0) -> float | None:
    if len(rets) < 20:
        return None
    ex = [r - rf_annual_pct / 100 / DAYS for r in rets]
    sd = _sd(ex)
    return None if sd == 0 else round(_mean(ex) / sd * math.sqrt(DAYS), 4)


def sortino(rets: Sequence[float], rf_annual_pct: float = 0.0) -> float | None:
    if len(rets) < 20:
        return None
    ex = [r - rf_annual_pct / 100 / DAYS for r in rets]
    downside = math.sqrt(sum(min(0.0, r) ** 2 for r in ex) / len(ex))
    return None if downside == 0 else round(_mean(ex) / downside * math.sqrt(DAYS), 4)


def summary(
    equity: Sequence[float],
    trades: Sequence[dict[str, Any]],
    exposure: Sequence[float] | None = None,
    turnover_usd: float = 0.0,
    rf_annual_pct: float = 0.0,
) -> dict[str, Any]:
    """trades: dicts with pnl (after costs), hold_days, costs."""
    eq = list(equity)
    out: dict[str, Any] = {"days": len(eq)}
    if len(eq) < 2 or eq[0] <= 0:
        return {**out, "error": "not enough data"}
    total = eq[-1] / eq[0] - 1
    years = (len(eq) - 1) / DAYS
    rets = returns(eq)
    pnls = [float(t["pnl"]) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    avg_equity = _mean(eq)
    out.update(
        total_return_pct=round(total * 100, 4),
        annual_return_pct=round(((1 + total) ** (1 / years) - 1) * 100, 4)
        if years > 0 and total > -1
        else None,
        max_drawdown_pct=max_drawdown(eq),
        sharpe=sharpe(rets, rf_annual_pct),
        sortino=sortino(rets, rf_annual_pct),
        trades=len(pnls),
        win_rate_pct=round(len(wins) / len(pnls) * 100, 2) if pnls else None,
        avg_win=round(_mean(wins), 2) if wins else None,
        avg_loss=round(_mean(losses), 2) if losses else None,
        expectancy=round(_mean(pnls), 2) if pnls else None,
        profit_factor=round(gross_win / gross_loss, 4)
        if gross_loss > 0
        else (None if not wins else math.inf),
        avg_hold_days=round(_mean([float(t["hold_days"]) for t in trades]), 2) if trades else None,
        costs=round(sum(float(t.get("costs", 0)) for t in trades), 2),
        turnover_x=round(turnover_usd / avg_equity / years, 2)
        if years > 0 and avg_equity
        else None,
        exposure_pct=round(_mean(list(exposure)) * 100, 2) if exposure else None,
    )
    return out
