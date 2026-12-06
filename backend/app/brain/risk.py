"""The independent risk layer for Trading Brain proposals.

It only ever restricts: it can reject a proposal; nothing (no agent, no language model, no
score) can override a rejection or loosen a limit at run time. Limits live in `RiskLimits`
(documented defaults, not universal advice) and are changed only in code, with the owner's
approval. Downside is checked before anything else.

These limits govern research proposals and simulated paper trades. The live paper bot keeps
its own limits in app/services/trading/config.py.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

import pandas as pd

from app.brain import universe

# Alpaca's free IEX feed sees roughly 2-3% of US volume; dollar volume on it is scaled up by
# this factor before comparing with the liquidity floor (an estimate, said so in results).
IEX_SHARE = 0.025


@dataclass(frozen=True)
class RiskLimits:
    max_portfolio_exposure_pct: float = 100.0  # no margin
    max_position_pct: float = 15.0
    max_sector_pct: float = 35.0
    max_correlated_pct: float = 40.0  # positions with 60-day correlation >= corr_threshold
    corr_threshold: float = 0.7
    max_drawdown_pct: float = 15.0  # paper ledger this far below its peak: no new trades
    risk_per_trade_pct: float = 1.0
    min_price: float = 5.0
    min_dollar_volume: float = 20_000_000.0  # estimated full-market average, 20 days
    max_atr_pct: float = 6.0  # daily ATR above this % of price = too volatile
    max_gap_pct: float = 15.0  # largest 1-year overnight gap above this = flagged
    earnings_buffer_days: int = 3  # no entry this close before an estimated earnings date
    max_slippage_bps: float = 25.0
    max_data_age_days: int = 0  # bars must be from the latest closed session


@dataclass
class Proposal:
    ticker: str
    side: str
    price: float
    price_day: str
    stop: float | None
    invalidation: str | None
    hold_days: int | None
    strategy: str | None = None


@dataclass
class Check:
    passed: bool
    reasons: list[str] = field(default_factory=list)  # why it was rejected
    flags: list[str] = field(default_factory=list)  # warnings that don't reject on their own
    downside: dict[str, Any] = field(default_factory=dict)
    size: dict[str, Any] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)


def _corr(a: pd.Series, b: pd.Series, n: int = 60) -> float | None:
    j = pd.concat([a.pct_change(), b.pct_change()], axis=1).dropna().tail(n)
    if len(j) < 30:
        return None
    c = j.iloc[:, 0].corr(j.iloc[:, 1])
    return None if c != c else float(c)


def check(
    p: Proposal,
    bars: pd.DataFrame,
    expected_day: date,
    equity: float,
    positions: dict[str, float],
    position_bars: dict[str, pd.DataFrame],
    next_earnings: date | None,
    earnings_known: bool,
    drawdown_pct: float = 0.0,
    limits: RiskLimits = RiskLimits(),
) -> Check:
    """positions: {ticker: market value} of open simulated positions."""
    c = Check(passed=True, limits=asdict(limits))
    rej, flag = c.reasons, c.flags
    # 1) the proposal must be complete
    if p.side != "long":
        rej.append("only long proposals are allowed (no shorting in research mode)")
    if p.stop is None or not p.invalidation:
        rej.append("incomplete: a stop and an invalidation condition are required")
    if p.stop is not None and p.stop >= p.price:
        rej.append("stop must be below the entry price")
    # 2) the data must be fresh and present
    if bars is None or bars.empty:
        rej.append("no price data: cannot judge risk")
        c.passed = False
        return c
    last_day = bars.index[-1].date()
    age = (expected_day - last_day).days
    if age > limits.max_data_age_days:
        rej.append(f"stale prices: last bar {last_day}, expected {expected_day}")
    if str(last_day) != p.price_day:
        rej.append(f"proposal price is from {p.price_day}, data from {last_day}")
    # 3) downside first
    if p.stop is not None and p.stop < p.price:
        loss_pct = (p.price - p.stop) / p.price * 100
        risk_usd = equity * limits.risk_per_trade_pct / 100
        qty = math.floor(
            min(risk_usd / (p.price - p.stop), equity * limits.max_position_pct / 100 / p.price)
        )
        gaps = (bars["open"] / bars["close"].shift(1) - 1).abs().tail(252) * 100
        worst_gap = float(gaps.max()) if gaps.notna().any() else 0.0
        c.downside = {
            "stop_loss_pct": round(loss_pct, 2),
            "planned_loss_usd": round(qty * (p.price - p.stop), 2),
            "worst_1y_gap_pct": round(worst_gap, 2),
            "gap_scenario_loss_usd": round(qty * p.price * max(worst_gap, loss_pct) / 100, 2),
        }
        c.size = {
            "qty": qty,
            "value": round(qty * p.price, 2),
            "pct_of_equity": round(qty * p.price / equity * 100, 2) if equity else None,
        }
        if qty <= 0:
            rej.append("position size rounds to zero")
        if worst_gap > limits.max_gap_pct:
            flag.append(f"gap risk: a {worst_gap:.1f}% overnight gap in the last year")
    # 4) liquidity and volatility
    if p.price < limits.min_price:
        rej.append(f"price below ${limits.min_price}")
    dv = (bars["close"] * bars["volume"]).tail(20).mean() / IEX_SHARE
    if dv < limits.min_dollar_volume:
        rej.append(
            f"too illiquid: ~${dv / 1e6:.1f}M/day estimated (floor ${limits.min_dollar_volume / 1e6:.0f}M)"
        )
    hl = pd.concat(
        [
            bars["high"] - bars["low"],
            (bars["high"] - bars["close"].shift(1)).abs(),
            (bars["low"] - bars["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_pct = float(hl.tail(14).mean() / bars["close"].iloc[-1] * 100)
    if atr_pct > limits.max_atr_pct:
        rej.append(
            f"too volatile: daily range {atr_pct:.1f}% of price (limit {limits.max_atr_pct}%)"
        )
    # 5) events
    hold = p.hold_days or 20
    if not earnings_known:
        flag.append("earnings date unknown: event risk can't be ruled out")
    elif next_earnings is not None:
        gap_days = (next_earnings - last_day).days
        if gap_days <= limits.earnings_buffer_days:
            rej.append(
                f"earnings expected around {next_earnings} (within {limits.earnings_buffer_days} days)"
            )
        elif gap_days <= hold * 7 / 5:
            flag.append(
                f"earnings expected around {next_earnings}, inside the planned holding period"
            )
    # 6) the portfolio
    if drawdown_pct >= limits.max_drawdown_pct:
        rej.append(f"paper ledger is {drawdown_pct:.1f}% below its peak: no new trades")
    value = c.size.get("value", 0.0)
    total = sum(positions.values())
    if equity and (total + value) / equity * 100 > limits.max_portfolio_exposure_pct:
        rej.append("would exceed the total exposure limit")
    sector = universe.sector_of(p.ticker)
    same = sum(v for t, v in positions.items() if universe.sector_of(t) == sector)
    if equity and sector != "Unknown" and (same + value) / equity * 100 > limits.max_sector_pct:
        rej.append(f"would put more than {limits.max_sector_pct}% in {sector}")
    if sector == "Unknown":
        flag.append("sector unknown: concentration can't be checked")
    corr_val = 0.0
    for t, v in positions.items():
        pb = position_bars.get(t)
        r = _corr(bars["close"], pb["close"]) if pb is not None and not pb.empty else None
        if r is not None and r >= limits.corr_threshold:
            corr_val += v
    if equity and (corr_val + value) / equity * 100 > limits.max_correlated_pct:
        rej.append(f"too much in positions that move together (corr >= {limits.corr_threshold})")
    c.passed = not rej
    return c


def estimate_next_earnings(filing_days: list[str], today: date) -> tuple[date | None, bool]:
    """From past SEC earnings filings (8-K 2.02): last one + ~91 days. Returns (estimate,
    known). With fewer than 2 past filings the date is unknown. It's an estimate, not a
    company-confirmed date."""
    days = sorted(date.fromisoformat(d) for d in filing_days if d <= today.isoformat())
    if len(days) < 2:
        return None, False
    est = days[-1] + timedelta(days=91)
    while est < today - timedelta(days=10):
        est += timedelta(days=91)
    return est, True
