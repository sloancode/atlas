"""Market health check for the AI analyst (read-only; never places or sizes trades itself).

Built from the reviewed skills in .claude/skills:
- market-top-detector / ibd-distribution-day-monitor: O'Neil distribution days (index down
  >= 0.2% on higher volume than the day before; stalling days, up < 0.1% on higher volume, count
  half) over the last 25 sessions, on both SPY and QQQ, worst of the two. 4-5 = "under pressure",
  6+ = "heavy distribution".
- regime-detection / uptrend-analyzer: index trend against its 20, 50 and 200-day averages and
  how far it sits below its 52-week high.
- market-top-detector (defensive rotation): utilities + staples vs tech + consumer discretionary
  over 20 days; defensives leading is an early warning.

The engine fetches daily bars for REGIME_SYMBOLS once per run (one Alpaca call) and the analyst
sees the summary, so it can be stricter with longs in a weak market and with shorts in a strong
one. Volume comes from the bot's data feed (IEX by default, a slice of all trading), so the
distribution count is an approximation of the official one.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

INDEXES = ("SPY", "QQQ")
DEFENSIVE = ("XLU", "XLP")
GROWTH = ("XLK", "XLY")
REGIME_SYMBOLS = INDEXES + ("IWM",) + DEFENSIVE + GROWTH
LOOKBACK_CALENDAR_DAYS = 400  # enough sessions for a 200-day average
DIST_WINDOW = 25
DIST_DROP_PCT = -0.2
STALL_GAIN_PCT = 0.1


def _r(x: Any, nd: int = 2) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else round(v, nd)  # NaN -> None


def distribution_days(df: pd.DataFrame, window: int = DIST_WINDOW) -> dict:
    """O'Neil count over the last `window` completed sessions."""
    if df is None or len(df) < 2:
        return {"distribution": 0, "stalling": 0, "effective": 0.0}
    close = df["close"].astype(float)
    vol = df["volume"].astype(float)
    chg = close.pct_change() * 100
    higher_vol = vol > vol.shift(1)
    recent = slice(max(1, len(df) - window), len(df))
    dist = int(((chg <= DIST_DROP_PCT) & higher_vol).iloc[recent].sum())
    stall = int(((chg >= 0) & (chg < STALL_GAIN_PCT) & higher_vol).iloc[recent].sum())
    return {"distribution": dist, "stalling": stall, "effective": dist + 0.5 * stall}


def index_state(df: pd.DataFrame) -> dict:
    close = df["close"].astype(float)
    last = float(close.iloc[-1])
    out: dict[str, Any] = {"close": _r(last)}
    for n in (20, 50, 200):
        if len(close) >= n:
            out[f"vs_{n}d_avg_pct"] = _r((last / close.tail(n).mean() - 1) * 100)
    if len(close) >= 51:
        out["50d_avg_rising"] = bool(close.tail(50).mean() > close.iloc[-51:-1].mean())
    for n in (5, 20):
        if len(close) > n:
            out[f"return_{n}d_pct"] = _r((last / close.iloc[-1 - n] - 1) * 100)
    hi = float(df["high"].astype(float).tail(252).max())
    out["below_52w_high_pct"] = _r((last / hi - 1) * 100)
    out["distribution_days"] = distribution_days(df)
    return out


def label(ix: dict, effective_dd: float) -> str:
    v50 = ix.get("vs_50d_avg_pct")
    v200 = ix.get("vs_200d_avg_pct")
    off_high = ix.get("below_52w_high_pct") or 0.0
    if v50 is None:
        return "unknown"
    if v50 < 0 and ((v200 is not None and v200 < 0) or off_high <= -10):
        return "correction"
    if v50 < 0 or effective_dd >= 6:
        return "uptrend under heavy pressure" if v50 >= 0 else "pullback below the 50-day"
    if effective_dd >= 4:
        return "uptrend under pressure"
    if v200 is not None and v200 > 0 and ix.get("50d_avg_rising", True):
        return "confirmed uptrend"
    return "choppy uptrend"


def _ret20(daily: dict[str, pd.DataFrame], syms: tuple[str, ...]) -> float | None:
    vals = []
    for s in syms:
        df = daily.get(s)
        if df is not None and len(df) > 20:
            c = df["close"].astype(float)
            vals.append((c.iloc[-1] / c.iloc[-21] - 1) * 100)
    return sum(vals) / len(vals) if vals else None


def assess(daily: dict[str, pd.DataFrame]) -> dict:
    """Summary for the analyst and the run report. {} if SPY is missing."""
    if daily.get("SPY") is None or len(daily["SPY"]) < 30:
        return {}
    indexes = {s: index_state(daily[s]) for s in INDEXES + ("IWM",) if s in daily}
    worst = max(
        (indexes[s]["distribution_days"]["effective"] for s in INDEXES if s in indexes),
        default=0.0,
    )
    out: dict[str, Any] = {
        "label": label(indexes["SPY"], worst),
        "distribution_days_effective": worst,
        "indexes": indexes,
    }
    d, g = _ret20(daily, DEFENSIVE), _ret20(daily, GROWTH)
    if d is not None and g is not None:
        out["defensive_minus_growth_20d_pct"] = _r(d - g)
    out["as_of"] = str(daily["SPY"].index[-1])
    return out


# Rule-based "risk manager" (2026-12-02, no AI key needed): how much of a normal-size BUY the
# market allows. Shorts are never changed. Labels come from label() above.
BUY_SIZE_BY_LABEL = {
    "correction": 0.0,  # SPY below its 50-day and its 200-day (or 10%+ off its high): no new buys
    "pullback below the 50-day": 0.5,
    "uptrend under heavy pressure": 0.5,  # 6+ distribution days in 25 sessions
}


def buy_size_mult(r: dict) -> tuple[float, str]:
    """(size multiplier for new stock buys, market label). 1.0 when there is no data."""
    lab = (r or {}).get("label") or "unknown"
    return BUY_SIZE_BY_LABEL.get(lab, 1.0), lab


def one_line(r: dict) -> str:
    if not r:
        return "market health: no data"
    spy = r["indexes"].get("SPY", {})
    parts = [
        f"market: {r['label']}",
        f"distribution days {r['distribution_days_effective']:g}/25",
        f"SPY {spy.get('vs_50d_avg_pct')}% vs 50-day",
    ]
    if r.get("defensive_minus_growth_20d_pct") is not None:
        parts.append(f"defensives vs growth {r['defensive_minus_growth_20d_pct']:+}% (20d)")
    return "; ".join(parts)
