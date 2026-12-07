"""Research agents: separate, rule-based analysts, each with its own inputs and a written report.

There is no AI model behind them (no ANTHROPIC_API_KEY): every statement comes from a stored
number or record, with the data it used listed in `data_used`. That list matters: two agents
that read the same data are NOT two independent confirmations, and the final reviewer counts
evidence by data source, not by agent.

    regime        market trend, breadth, volatility, rates, credit, sector leadership
    technical     trend, support/resistance, momentum, volume, relative strength, invalidation
    stock         business numbers from SEC filings known on the day (growth, margins, cash,
                  debt, rough P/E), with a thesis and an opposing thesis
    catalyst      recent news and filings: what happened, what's confirmed, has price reacted
    history       similar past situations in price history (counts, forward returns) and memory
    risk          the independent risk layer (risk.py); can reject anything
    validation    what the backtests say about the strategy behind an idea
    reviewer      combines the above without averaging; names disagreements; one conclusion
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from app.brain import (
    macro,
    market_data,
    memory,
    portfolio,
    quality,
    retrieval,
    risk,
    sec,
    short_interest,
    universe,
)
from app.brain.db import iso, utcnow
from app.services.market.indicators import rsi, swing_levels
from app.services.trading import regime as bot_regime
from app.services.trading.news import score_text

CONCLUSIONS = ("strong_candidate", "watchlist", "insufficient_evidence", "rejected")


@dataclass
class Report:
    agent: str
    subject: str
    as_of: str
    stance: str  # supportive | neutral | against | unavailable | rejected
    findings: list[str] = field(default_factory=list)  # facts with numbers
    interpretation: list[str] = field(default_factory=list)  # what the agent makes of them
    metrics: dict[str, Any] = field(default_factory=dict)
    data_used: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _r(x: Any, nd: int = 2) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v or v in (float("inf"), float("-inf")) else round(v, nd)


# ---------- 1. market regime ----------


def regime_analyst(conn: sqlite3.Connection, day: str) -> Report:
    rep = Report("regime", "US market", day, "neutral", data_used=["prices:index_etfs"])
    frames = {s: market_data.bars(conn, s, until=day) for s in bot_regime.REGIME_SYMBOLS}
    if frames["SPY"].empty or len(frames["SPY"]) < 200:
        rep.stance = "unavailable"
        rep.warnings.append("fewer than 200 days of SPY prices stored")
        return rep
    base = bot_regime.assess({s: f for s, f in frames.items() if not f.empty})
    spy = frames["SPY"]["close"]
    trend = base.get("label", "unknown")
    ret63 = spy.iloc[-1] / spy.iloc[-64] - 1
    above200 = spy.iloc[-1] > spy.tail(200).mean()
    if above200 and ret63 > 0.05:
        shape = "strong uptrend"
    elif above200 and ret63 > -0.02:
        shape = "weak uptrend" if ret63 > 0.01 else "sideways"
    elif not above200 and ret63 < -0.02:
        shape = "downtrend"
    else:
        shape = "sideways"
    vol20 = spy.pct_change().tail(20).std() * np.sqrt(252) * 100
    vol_hist = spy.pct_change().rolling(20).std().tail(252) * np.sqrt(252) * 100
    vol_state = (
        "high volatility"
        if vol20 > vol_hist.median() * 1.25
        else ("low volatility" if vol20 < vol_hist.median() * 0.8 else "normal volatility")
    )
    rep.metrics.update(
        label=shape,
        bot_regime_label=trend,
        spy_return_63d_pct=_r(ret63 * 100),
        spy_realized_vol_20d=_r(vol20),
        volatility=vol_state,
        distribution_days=base.get("distribution_days_effective"),
    )
    rep.findings.append(
        f"SPY {'above' if above200 else 'below'} its 200-day average; 3-month return {ret63 * 100:.1f}%"
    )
    rep.findings.append(f"20-day realized volatility {vol20:.1f}% a year ({vol_state})")
    rep.findings.append(
        f"Distribution days (SPY/QQQ, last 25 sessions): {base.get('distribution_days_effective')}"
    )
    # breadth, computed from our own universe
    above50 = above200s = n = 0
    for s in universe.STOCKS:
        df = market_data.bars(conn, s, until=day, limit_days=210)
        if len(df) < 200 or str(df.index[-1].date()) != str(spy.index[-1].date()):
            continue
        n += 1
        above50 += int(df["close"].iloc[-1] > df["close"].tail(50).mean())
        above200s += int(df["close"].iloc[-1] > df["close"].tail(200).mean())
    if n >= 20:
        rep.data_used.append("prices:universe")
        rep.metrics.update(
            breadth_above_50d_pct=_r(above50 / n * 100),
            breadth_above_200d_pct=_r(above200s / n * 100),
        )
        rep.findings.append(
            f"Breadth: {above50 / n * 100:.0f}% of {n} large stocks above their 50-day, {above200s / n * 100:.0f}% above their 200-day"
        )
    else:
        rep.warnings.append("breadth unavailable (not enough stock prices stored)")
    # sectors
    r63 = {}
    for s in universe.SECTOR_ETFS:
        df = market_data.bars(conn, s, until=day, limit_days=70)
        if len(df) >= 64:
            r63[s] = df["close"].iloc[-1] / df["close"].iloc[-64] - 1
    if r63:
        ranked = sorted(r63, key=r63.get, reverse=True)
        rep.metrics.update(leaders=ranked[:3], laggards=ranked[-3:])
        rep.findings.append(
            "Sector leaders (3 months): "
            + ", ".join(f"{s} {r63[s] * 100:.1f}%" for s in ranked[:3])
        )
        rep.findings.append(
            "Sector laggards: " + ", ".join(f"{s} {r63[s] * 100:.1f}%" for s in ranked[-3:])
        )

    # risk-on / risk-off from relative moves
    def rel(a: str, b: str) -> float | None:
        fa, fb = (
            market_data.bars(conn, a, until=day, limit_days=25),
            market_data.bars(conn, b, until=day, limit_days=25),
        )
        if len(fa) < 21 or len(fb) < 21:
            return None
        return (fa["close"].iloc[-1] / fa["close"].iloc[-21]) - (
            fb["close"].iloc[-1] / fb["close"].iloc[-21]
        )

    xly_xlp, hyg_ief = rel("XLY", "XLP"), rel("HYG", "IEF")
    votes = [v for v in (xly_xlp, hyg_ief) if v is not None]
    if votes:
        tone = "risk-on" if sum(votes) > 0.01 else ("risk-off" if sum(votes) < -0.01 else "mixed")
        rep.metrics.update(
            risk_tone=tone, xly_minus_xlp_20d=_r(xly_xlp, 4), hyg_minus_ief_20d=_r(hyg_ief, 4)
        )
        rep.findings.append(
            f"Risk appetite (consumer discretionary vs staples, junk vs Treasury bonds, 20 days): {tone}"
        )
    # macro (FRED), only values published by `day`
    for series, label in (
        ("DGS10", "10-year yield"),
        ("T10Y2Y", "10y-2y curve"),
        ("BAMLH0A0HYM2", "high-yield spread"),
        ("VIXCLS", "VIX"),
    ):
        vals = macro.latest(conn, series, until=day, n=22)
        if len(vals) >= 2:
            rep.data_used.append(f"macro:{series}")
            now_v, then_v = vals[0][1], vals[-1][1]
            rep.metrics[series] = now_v
            rep.findings.append(
                f"{label}: {now_v:.2f} on {vals[0][0]} ({now_v - then_v:+.2f} over ~1 month)"
            )
    if not any(d.startswith("macro:") for d in rep.data_used):
        rep.warnings.append("macro data unavailable (FRED not downloaded yet)")
    rep.stance = {
        "strong uptrend": "supportive",
        "weak uptrend": "neutral",
        "sideways": "neutral",
        "downtrend": "against",
    }[shape]
    rep.interpretation.append(
        f"Market regime: {shape}, {vol_state}"
        + (f", {rep.metrics['risk_tone']}" if "risk_tone" in rep.metrics else "")
    )
    return rep


# ---------- 2. technical ----------


def technical_analyst(conn: sqlite3.Connection, ticker: str, day: str) -> Report:
    rep = Report("technical", ticker, day, "neutral", data_used=[f"prices:{ticker}"])
    df = market_data.bars(conn, ticker, until=day)
    spy = market_data.bars(conn, "SPY", until=day)
    if len(df) < 60:
        rep.stance = "unavailable"
        rep.warnings.append(f"only {len(df)} days of prices stored")
        return rep
    c = df["close"]
    last = float(c.iloc[-1])
    sma = {n: float(c.tail(n).mean()) for n in (20, 50, 200) if len(c) >= n}
    hl = pd.concat(
        [df["high"] - df["low"], (df["high"] - c.shift(1)).abs(), (df["low"] - c.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr = float(hl.tail(14).mean())
    rsi14 = _r(rsi(c, 14).iloc[-1])
    rvol = _r(df["volume"].iloc[-1] / df["volume"].iloc[-21:-1].mean()) if len(df) > 21 else None
    hi55 = float(df["high"].iloc[-56:-1].max()) if len(df) > 56 else None
    levels = swing_levels(df)
    rs63 = None
    if len(spy) > 64 and len(c) > 64:
        rs63 = (last / c.iloc[-64] - 1) - (spy["close"].iloc[-1] / spy["close"].iloc[-64] - 1)
    up = sma.get(200) is not None and last > sma[200] and sma.get(50, 0) > sma[200]
    down = sma.get(200) is not None and last < sma[200] and sma.get(50, 1e18) < sma[200]
    trend = "uptrend" if up else ("downtrend" if down else "no clear trend")
    support = [lv["level"] for lv in levels.get("support", [])]
    invalidation = max([s for s in support if s < last] + [last - 2 * atr])
    rep.metrics.update(
        close=_r(last),
        sma20=_r(sma.get(20)),
        sma50=_r(sma.get(50)),
        sma200=_r(sma.get(200)),
        atr14=_r(atr),
        atr_pct=_r(atr / last * 100),
        rsi14=rsi14,
        rel_volume=rvol,
        rs_vs_spy_63d_pct=_r(rs63 * 100) if rs63 is not None else None,
        prior_55d_high=_r(hi55),
        trend=trend,
        support=support,
        resistance=[lv["level"] for lv in levels.get("resistance", [])],
        invalidation=_r(invalidation),
        breakout=bool(hi55 and last > hi55),
        pullback_to_20d=bool(sma.get(20) and df["low"].iloc[-1] <= sma[20] <= last),
    )
    rep.findings.append(
        f"Close {last:.2f} on {df.index[-1].date()}; 20/50/200-day averages "
        + ", ".join(f"{sma[n]:.2f}" for n in sorted(sma))
    )
    rep.findings.append(
        f"Trend: {trend}; RSI(14) {rsi14}; daily range (ATR) {atr / last * 100:.1f}% of price"
    )
    if rvol is not None:
        rep.findings.append(f"Volume today vs 20-day average: {rvol}x (IEX feed, ratio only)")
    if rs63 is not None:
        rep.findings.append(f"3-month return vs SPY: {rs63 * 100:+.1f} points")
    rep.findings.append(
        f"Support {support or 'none found'}, resistance {rep.metrics['resistance'] or 'none found'} ({levels.get('method')})"
    )
    rep.interpretation.append(
        f"Invalidation: a close below {invalidation:.2f} (nearest support or 2x ATR)"
    )
    if rep.metrics["breakout"]:
        rep.interpretation.append("Closed above its prior 55-day high (breakout condition)")
    if rep.metrics["pullback_to_20d"]:
        rep.interpretation.append("Dipped to its 20-day average and held (pullback condition)")
    rep.metrics["features"] = {
        "rsi14": rsi14,
        "atr_pct": rep.metrics["atr_pct"],
        "dist_sma50_pct": _r((last / sma[50] - 1) * 100) if 50 in sma else None,
        "ret20_pct": _r((last / c.iloc[-21] - 1) * 100) if len(c) > 21 else None,
        "rel_volume": rvol,
    }
    rep.stance = "supportive" if up and (rs63 or 0) > 0 else ("against" if down else "neutral")
    return rep


# ---------- 3. stock (fundamentals) ----------

REVENUE = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax")


def stock_analyst(conn: sqlite3.Connection, ticker: str, day: str, price: float | None) -> Report:
    rep = Report("stock", ticker, day, "neutral", data_used=[f"sec_facts:{ticker}"])
    if universe.is_etf(ticker):
        rep.stance = "unavailable"
        rep.warnings.append("ETF: company fundamentals don't apply")
        return rep

    def q(*concepts: str) -> list[dict]:
        for cpt in concepts:
            rows = sec.quarters(conn, ticker, cpt, day)
            if rows:
                return rows
        return []

    def inst(*concepts: str) -> dict | None:
        for cpt in concepts:
            r = sec.latest_instant(conn, ticker, cpt, day)
            if r:
                return r
        return None

    rev = q(*REVENUE)
    if not rev:
        rep.stance = "unavailable"
        rep.warnings.append(
            "no SEC company numbers stored (needs ATLAS_BRAIN_SEC_USER_AGENT and the 'facts' step)"
        )
        return rep
    pros: list[str] = []
    cons: list[str] = []
    latest = rev[0]
    end0 = date.fromisoformat(latest["period_end"])
    year_ago = next(
        (r for r in rev[1:] if abs((end0 - date.fromisoformat(r["period_end"])).days - 364) < 20),
        None,
    )
    if year_ago and year_ago["value"]:
        g = latest["value"] / year_ago["value"] - 1
        rep.metrics["revenue_growth_yoy_pct"] = _r(g * 100)
        rep.findings.append(
            f"Revenue {latest['value'] / 1e9:.2f}B for the quarter ending {latest['period_end']} "
            f"(filed {latest['filed']}), {g * 100:+.1f}% vs a year earlier"
            + (" (derived from year-to-date figures)" if latest["derived"] else "")
        )
        if g > 0.1:
            pros.append(f"revenue growth {g * 100:+.1f}% a year")
        elif g < 0:
            cons.append(f"revenue shrinking {g * 100:+.1f}% a year")
    rev_ttm, ni_ttm = sec.ttm(rev), sec.ttm(q("NetIncomeLoss"))
    if ni_ttm is not None and rev_ttm:
        m = ni_ttm / rev_ttm
        rep.metrics["net_margin_ttm_pct"] = _r(m * 100)
        rep.findings.append(f"Net margin, last 4 quarters: {m * 100:.1f}%")
        if m > 0.1:
            pros.append(f"net margin {m * 100:.1f}%")
        elif m < 0:
            cons.append(f"net loss (margin {m * 100:.1f}%)")
    ocf = sec.ttm(q("NetCashProvidedByUsedInOperatingActivities"))
    capex = sec.ttm(q("PaymentsToAcquirePropertyPlantAndEquipment"))
    if ocf is not None and capex is not None:
        fcf = ocf - capex
        rep.metrics["free_cash_flow_ttm"] = _r(fcf, 0)
        rep.findings.append(f"Free cash flow, last 4 quarters: {fcf / 1e9:.2f}B")
        (pros if fcf > 0 else cons).append("positive free cash flow" if fcf > 0 else "burning cash")
    cash = inst("CashAndCashEquivalentsAtCarryingValue")
    debt = inst("LongTermDebtNoncurrent", "LongTermDebt")
    equity = inst("StockholdersEquity")
    if debt and equity and equity["value"] > 0:
        de = debt["value"] / equity["value"]
        rep.metrics["debt_to_equity"] = _r(de)
        rep.findings.append(f"Long-term debt / equity: {de:.2f} (as of {debt['period_end']})")
        if de > 2:
            cons.append(f"high debt (debt/equity {de:.1f})")
    if cash:
        rep.metrics["cash"] = _r(cash["value"], 0)
    eps_rows = q("EarningsPerShareDiluted")
    eps_ttm = sec.ttm(eps_rows)
    sue = sec.surprise(eps_rows) if eps_rows else None
    if sue is not None:
        rep.metrics["eps_surprise_sue"] = _r(sue)
        rep.findings.append(
            f"Earnings surprise (SUE) for the quarter ending {eps_rows[0]['period_end']}: "
            f"{sue:+.1f} (EPS change vs a year earlier, in units of its usual variation)"
        )
        if sue >= 2:
            pros.append(f"big positive earnings surprise (SUE {sue:+.1f})")
        elif sue <= -2:
            cons.append(f"big negative earnings surprise (SUE {sue:+.1f})")
    if price and eps_ttm and eps_ttm > 0:
        pe = price / eps_ttm
        rep.metrics["pe_ttm"] = _r(pe, 1)
        rep.findings.append(f"Price / last-4-quarter diluted EPS: {pe:.1f}")
        if pe > 50:
            cons.append(f"expensive (P/E {pe:.0f})")
    elif price and eps_ttm is not None and eps_ttm <= 0:
        cons.append("losing money (negative EPS)")
    si = short_interest.latest_for(conn, ticker, day)
    if si:
        rep.data_used.append(f"finra_short_interest:{ticker}")
        rep.metrics["short_shares"] = _r(si["short_shares"], 0)
        rep.metrics["days_to_cover"] = _r(si["days_to_cover"])
        chg = (
            si["short_shares"] / si["previous_short_shares"] - 1
            if si.get("previous_short_shares")
            else None
        )
        rep.findings.append(
            f"Short interest {si['short_shares'] / 1e6:.1f}M shares as of {si['settlement_date']}"
            + (f", {si['days_to_cover']:.1f} days to cover" if si.get("days_to_cover") else "")
            + (f", {chg * 100:+.0f}% vs the previous report" if chg is not None else "")
        )
        if (si.get("days_to_cover") or 0) >= 8:
            rep.warnings.append(
                "Heavily shorted (8+ days to cover): many traders bet against it, and a squeeze"
                " can make it jump"
            )
    rep.metrics["thesis"] = pros or ["no clear fundamental strength in the stored numbers"]
    rep.metrics["opposing_thesis"] = cons or ["no clear fundamental weakness in the stored numbers"]
    rep.interpretation.append("For: " + "; ".join(rep.metrics["thesis"]))
    rep.interpretation.append("Against: " + "; ".join(rep.metrics["opposing_thesis"]))
    rep.warnings.append(
        "No analyst estimates or guidance available (no paid data source): expectations are unknown"
    )
    rep.stance = (
        "supportive"
        if len(pros) >= 2 and len(cons) <= 1
        else ("against" if len(cons) >= 2 and len(pros) <= 1 else "neutral")
    )
    return rep


# ---------- 4. news and catalysts ----------


def catalyst_analyst(
    conn: sqlite3.Connection,
    ticker: str,
    day: str,
    days: int = 10,
    until: datetime | None = None,
) -> Report:
    """News and filings from `days` before `day` up to `until` (default: the end of `day`).
    A live run passes the current time, so weekend and after-hours news counts; a replay of a
    past day leaves it out, so nothing published later can leak in."""
    rep = Report(
        "catalyst", ticker, day, "neutral", data_used=[f"news:{ticker}", f"filings:{ticker}"]
    )
    end_of_day = datetime.fromisoformat(day + "T23:59:59+00:00")
    end = max(until, end_of_day) if until else end_of_day
    start = end_of_day - pd.Timedelta(days=days)
    recs = retrieval.recent(
        conn, retrieval.Filters(ticker=ticker, since=start, until=end), limit=100
    )
    recs = [r for r in recs if r["category"] in ("news", "filing")]
    if not recs:
        rep.findings.append(f"No news or filings stored for {ticker} in the last {days} days")
        rep.stance = "neutral"
        return rep
    stories = memory.independent_evidence(conn, [r["id"] for r in recs])
    verified = [r for r in recs if r["evidence"] == "verified"]
    q = quality.summarize(conn, recs)
    labels = q["labels"]
    # opinions and rumors don't move the tone: only reported events (or unlabelled news) count
    tone = sum(
        score_text(r["title"])
        for r in recs
        if r["category"] == "news"
        and labels.get(r["id"], {}).get("claim_type") not in ("opinion", "rumor")
    )
    types = sorted({r["event_type"] for r in recs if r["event_type"]})
    rep.metrics.update(
        stories=stories, verified_filings=len(verified), headline_tone=tone, event_types=types
    )
    rep.findings.append(
        f"{stories} distinct stories in {days} days ({len(verified)} company filings, the rest news reports)"
    )
    for r in recs[:5]:
        cov = memory.coverage(conn, r["id"])
        lab = labels.get(r["id"])
        tag = r["evidence"]
        if lab:
            tag += f", {lab['claim_type']}"
            if lab["confirmed_by"]:
                tag += ", confirmed by a filing"
            elif not lab["verifiable"]:
                tag += ", unverifiable"
            if lab["freshness"] != "fresh":
                tag += f", {lab['freshness']}"
        rep.findings.append(
            f"{(r['published_at'] or r['retrieved_at'])[:10]} [{tag}] {r['title'][:140]}"
            + (f" ({cov} outlets)" if cov > 1 else "")
        )
    if q["labelled"]:
        types = ", ".join(f"{v} {k}" for k, v in sorted(q["by_type"].items()))
        rep.findings.append(
            f"News quality ({'/'.join(q['labelled_by'])} labels): {types}; "
            f"{q['confirmed_by_filing']} confirmed by a company filing, "
            f"{q['unverifiable']} can't be verified"
        )
        rep.metrics["quality"] = {k: v for k, v in q.items() if k != "labels"}
        if q["unverifiable"] * 2 > q["labelled"]:
            rep.warnings.append("Most of this news can't be verified (opinions, rumors)")
        if q["stale"] or q["old_events"]:
            rep.warnings.append(
                f"{q['stale']} stories were stale and {q['old_events']} re-reported old events"
            )
    for a, b in q["conflicts"][:3]:
        rep.warnings.append(f"Conflicting reports: '{a[:80]}' vs '{b[:80]}'")
    df = market_data.bars(conn, ticker, until=day)
    first = min((r["published_at"] or r["retrieved_at"])[:10] for r in recs)
    before = df[df.index < pd.Timestamp(first)] if not df.empty else df
    if not before.empty and not df.empty:
        moved = df["close"].iloc[-1] / before["close"].iloc[-1] - 1
        rep.metrics["move_since_first_story_pct"] = _r(moved * 100)
        rep.findings.append(
            f"Price moved {moved * 100:+.1f}% since the day before the first story ({first})"
        )
        if abs(moved) > 0.08:
            rep.interpretation.append(
                "The market has already reacted strongly; much of the news may be priced in"
            )
    if "earnings" in types:
        rep.interpretation.append(
            "Earnings-related: check the filing itself; headlines often misstate results"
        )
    rep.interpretation.append(
        "Headline tone is a keyword count, not a judgment; good news doesn't mean the price will rise"
    )
    rep.stance = (
        "supportive" if tone >= 2 and verified else ("against" if tone <= -2 else "neutral")
    )
    return rep


# ---------- 5. historical patterns ----------

FEATURES = ("rsi14", "dist_sma50_pct", "ret20_pct", "atr_pct")


def _feature_frame(df: pd.DataFrame) -> pd.DataFrame:
    c = df["close"]
    hl = pd.concat(
        [df["high"] - df["low"], (df["high"] - c.shift(1)).abs(), (df["low"] - c.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    out = pd.DataFrame(index=df.index)
    out["rsi14"] = rsi(c, 14)
    out["dist_sma50_pct"] = (c / c.rolling(50).mean() - 1) * 100
    out["ret20_pct"] = (c / c.shift(20) - 1) * 100
    out["atr_pct"] = hl.rolling(14).mean() / c * 100
    out["fwd20_pct"] = (c.shift(-20) / c - 1) * 100
    return out


def feature_frames(conn: sqlite3.Connection, symbols=None) -> dict[str, pd.DataFrame]:
    out = {}
    for s in symbols or universe.symbols():
        df = market_data.bars(conn, s)
        if len(df) >= 80:
            out[s] = _feature_frame(df).dropna()
    return out


def history_analyst(
    conn: sqlite3.Connection,
    ticker: str,
    day: str,
    features: dict[str, float | None],
    k: int = 60,
    symbols: tuple[str, ...] | None = None,
    frames: dict[str, pd.DataFrame] | None = None,
    regime: str | None = None,
    strategy: str | None = None,
) -> Report:
    """`frames`: precomputed `_feature_frame`s from the full stored history (a replay over
    many days passes them once). Rows are still cut at `day` minus 35 days, so every forward
    return used was known by `day`."""
    rep = Report("history", ticker, day, "neutral", data_used=["prices:universe_history", "memory"])
    feats = {f: features.get(f) for f in FEATURES}
    if any(v is None for v in feats.values()):
        rep.stance = "unavailable"
        rep.warnings.append("current setup incomplete; can't search for similar ones")
        return rep
    cutoff = pd.Timestamp(day) - pd.Timedelta(
        days=35
    )  # forward 20 trading days must be known by `day`
    rows, syms = [], []
    for s in symbols or universe.symbols():
        if frames is not None:
            if s not in frames:
                continue
            ff = frames[s]
        else:
            df = market_data.bars(conn, s, until=day)
            if len(df) < 80:
                continue
            ff = _feature_frame(df).dropna()
        cut = ff[ff.index <= cutoff]
        if len(cut):
            rows.append(cut)
            syms.append(np.full(len(cut), s, dtype=object))
    if not rows:
        rep.stance = "unavailable"
        rep.warnings.append("no price history stored")
        return rep
    hist = pd.concat(rows)
    x = hist[list(FEATURES)].to_numpy(dtype=float)
    sd = x.std(axis=0)
    sd[sd == 0] = 1
    target = np.array([feats[f] for f in FEATURES], dtype=float)
    d = np.sqrt((((x - target) / sd) ** 2).mean(axis=1))
    idx = np.argsort(d)[:k]
    fwd = hist["fwd20_pct"].to_numpy()[idx]
    base = hist["fwd20_pct"].to_numpy()
    n = len(idx)
    sym_all = np.concatenate(syms)
    worst = idx[np.argsort(fwd)[:5]]
    rep.metrics["worst_similar"] = [
        {
            "symbol": str(sym_all[i]),
            "day": str(hist.index[i].date()),
            "fwd20_pct": _r(float(hist["fwd20_pct"].iloc[i])),
        }
        for i in worst
    ]
    rep.metrics.update(
        observations=n,
        avg_fwd20_pct=_r(fwd.mean()),
        hit_rate_pct=_r((fwd > 0).mean() * 100),
        baseline_avg_fwd20_pct=_r(base.mean()),
        baseline_hit_rate_pct=_r((base > 0).mean() * 100),
        typical_distance=_r(float(np.median(d[idx]))),
    )
    rep.findings.append(
        f"{n} most similar past setups (RSI, distance from 50-day, 20-day return, ATR%) across {len(rows)} symbols before {cutoff.date()}"
    )
    rep.findings.append(
        f"20 trading days later: average {fwd.mean():+.2f}%, up {(fwd > 0).mean() * 100:.0f}% of the time; all days: {base.mean():+.2f}%, up {(base > 0).mean() * 100:.0f}%"
    )
    rep.warnings.append(
        "Similar setups overlap in time (same market moves), so they are not fully independent observations"
    )
    edge = fwd.mean() - base.mean()
    se = fwd.std(ddof=1) / np.sqrt(n) if n > 1 else float("inf")
    rep.metrics["edge_vs_baseline_pct"] = _r(edge)
    rep.metrics["edge_t_stat"] = _r(edge / se) if se > 0 else None
    if n < 30:
        rep.warnings.append(f"Only {n} observations: not a statistical pattern")
    if se > 0 and abs(edge / se) < 2:
        rep.interpretation.append("Difference from the average day is within noise (t < 2)")
        rep.stance = "neutral"
    else:
        rep.stance = "supportive" if edge > 0 else "against"
        rep.interpretation.append(
            f"Similar setups did {'better' if edge > 0 else 'worse'} than the average day by {edge:+.2f} points"
        )
    mem = retrieval.context_for(
        conn,
        ticker=ticker,
        features={k2: v for k2, v in feats.items() if v is not None},
        now=datetime.fromisoformat(day + "T23:00:00+00:00"),
        regime=regime,
        strategy=strategy,
    )
    rep.metrics["memory"] = {
        "found": mem["found"],
        "observations": mem.get("observations", 0),
        "current": mem.get("current", 0),
        "historical": mem.get("historical", 0),
        "sections": {k: len(v) for k, v in mem["sections"].items()},
        "semantic": mem["semantic"].get("available", False),
        "retrieved": [h for v in mem["sections"].values() for h in v][:10],
    }
    if mem["found"]:
        rep.findings.append(
            f"Memory: {mem['found']} related records ({mem.get('current', 0)} current, "
            f"{mem.get('historical', 0)} historical)"
        )
        top = sorted((h for v in mem["sections"].values() for h in v), key=lambda h: -h["score"])[
            :3
        ]
        for h in top:
            rep.findings.append(f"Memory: {h['title'][:90]} ({'; '.join(h['why'][:3])})")
    for h in mem["sections"].get("owner_notes", [])[:2]:
        rep.findings.append(f"Owner's note: {h['title'][:120]}")
    for h in mem["sections"].get("lessons", [])[:3]:
        rep.findings.append(f"Lesson: {h['title'][:200]}")
    p = mem["past_predictions"]
    if p.get("n"):
        rep.findings.append(
            f"Past 20-day forecasts on {ticker}: {p['direction_right']} of {p['n']} right"
        )
    for m in mem["past_mistakes"][:3]:
        rep.findings.append(
            f"Past mistake: {m['ticker']} {m['reference_day']} ({m['strategy']}) "
            f"{m['trade_return_pct']:+.2f}% as a trade ({'; '.join(m['why'])})"
        )
    if not mem["semantic"].get("available"):
        rep.warnings.append(
            f"Memory search without meaning-based matching ({mem['semantic'].get('reason')})"
        )
    return rep


# ---------- 6. risk ----------


def risk_analyst(
    conn: sqlite3.Connection,
    proposal: risk.Proposal,
    expected_day: date,
    equity: float,
    positions: dict[str, float],
    drawdown_pct: float = 0.0,
    limits: risk.RiskLimits = risk.RiskLimits(),
) -> tuple[Report, risk.Check]:
    rep = Report(
        "risk",
        proposal.ticker,
        proposal.price_day,
        "neutral",
        data_used=[f"prices:{proposal.ticker}", f"filings:{proposal.ticker}"],
    )
    bars = market_data.bars(conn, proposal.ticker, until=str(expected_day))
    filing_days = [
        r[0][:10]
        for r in conn.execute(
            "SELECT published_at FROM records WHERE category='filing' AND event_type='earnings' AND ticker=?",
            (proposal.ticker.upper(),),
        )
    ]
    nxt, known = risk.estimate_next_earnings(filing_days, expected_day)
    pos_bars = {
        t: market_data.bars(conn, t, until=str(expected_day), limit_days=80) for t in positions
    }
    chk = risk.check(
        proposal, bars, expected_day, equity, positions, pos_bars, nxt, known, drawdown_pct, limits
    )
    # whole-book stress tests: independent of confidence, and only ever add rejections
    port = None
    if chk.size.get("value"):
        port = portfolio.pretrade(
            conn, positions, equity, str(expected_day), proposal.ticker, chk.size["value"]
        )
        chk.reasons += port["reasons"]
        chk.flags += [f"portfolio: {w}" for w in port["warnings"]]
        chk.passed = not chk.reasons
        rep.data_used.append("portfolio stress tests")
    rep.metrics.update(
        downside=chk.downside,
        size=chk.size,
        next_earnings_estimate=str(nxt) if nxt else None,
        portfolio={"before": port["before"], "after": port["after"]} if port else None,
    )
    rep.findings += [f"Rejected: {r}" for r in chk.reasons]
    rep.warnings += chk.flags
    if chk.downside:
        rep.findings.insert(
            0,
            f"Downside: {chk.downside['stop_loss_pct']}% to the stop (${chk.downside['planned_loss_usd']}); "
            f"worst 1-year gap {chk.downside['worst_1y_gap_pct']}% (${chk.downside['gap_scenario_loss_usd']} in that case)",
        )
    rep.stance = "supportive" if chk.passed else "rejected"
    return rep, chk


# ---------- 7. strategy validation ----------


def validation_analyst(conn: sqlite3.Connection, strategy: str | None) -> Report:
    rep = Report(
        "validation", strategy or "none", iso(utcnow())[:10], "neutral", data_used=["backtests"]
    )
    if not strategy:
        rep.stance = "unavailable"
        rep.warnings.append("no strategy behind this idea: nothing to validate")
        return rep
    rows = conn.execute(
        "SELECT b.split, b.metrics, b.created_at, b.data_start, b.data_end FROM backtests b "
        "JOIN strategy_versions v ON v.id = b.strategy_version_id WHERE v.name = ? ORDER BY b.created_at DESC",
        (strategy,),
    ).fetchall()
    latest: dict[str, dict] = {}
    for r in rows:
        latest.setdefault(
            r["split"],
            {
                **json.loads(r["metrics"]),
                "period": [r["data_start"], r["data_end"]],
                "at": r["created_at"],
            },
        )
    if "test" not in latest:
        rep.stance = "unavailable"
        rep.warnings.append(f"strategy '{strategy}' has not been backtested")
        return rep
    from app.brain.validation import verdict

    v, why = verdict(latest["test"])
    t = latest["test"]
    rep.metrics.update(verdict=v, reasons=why, test=t, walk_forward=latest.get("walk_forward"))
    rep.findings.append(
        f"Test period {t['period'][0]} to {t['period'][1]}: return {t.get('total_return_pct')}%, "
        f"Sharpe {t.get('sharpe')} (SPY {(t.get('benchmark') or {}).get('sharpe')}), {t.get('trades')} trades, PF {t.get('profit_factor')}"
    )
    rep.interpretation.append(f"Backtest verdict: {v}" + (f" ({'; '.join(why)})" if why else ""))
    rep.stance = "supportive" if v == "validated" else "against"
    return rep


# ---------- 8. final reviewer ----------


def reviewer(reports: list[Report]) -> dict[str, Any]:
    """One conclusion from several reports, without averaging and without counting the same
    data twice: supportive reports are grouped by the data they used."""
    by = {r.agent: r for r in reports}
    support_sources: set[frozenset[str]] = set()
    against, unavailable, disagreements = [], [], []
    for r in reports:
        key = frozenset(d.split(":")[0] for d in r.data_used)
        if r.stance == "supportive":
            support_sources.add(key)
        elif r.stance in ("against", "rejected"):
            against.append(r.agent)
        elif r.stance == "unavailable":
            unavailable.append(r.agent)
    # independent supportive groups: merge groups that share any data family
    groups: list[set[str]] = []
    for s in support_sources:
        merged = set(s)
        for g in [g for g in groups if g & merged]:
            merged |= g
            groups.remove(g)
        groups.append(merged)
    supportive = [r.agent for r in reports if r.stance == "supportive"]
    if supportive and against:
        disagreements.append(
            f"{', '.join(supportive)} support it; {', '.join(against)} argue against"
        )
    reasons = []
    if by.get("risk") and by["risk"].stance == "rejected":
        conclusion = "rejected"
        why = [f[len("Rejected: ") :] for f in by["risk"].findings if f.startswith("Rejected: ")]
        reasons.append("the risk check rejected it" + (f" ({'; '.join(why)})" if why else ""))
    elif by.get("technical") is None or by["technical"].stance == "unavailable":
        conclusion = "insufficient_evidence"
        reasons.append("no usable price data")
    elif (
        len(groups) >= 2
        and not against
        and by.get("validation")
        and by["validation"].stance == "supportive"
    ):
        conclusion = "strong_candidate"
        reasons.append(
            f"{len(groups)} independent kinds of evidence agree, the strategy passed its backtest and risk check"
        )
    elif len(groups) >= 1 and len(against) <= 1:
        conclusion = "watchlist"
        reasons.append(
            "some support, but not enough independent, validated evidence"
            + (f" ({against[0]} argues against)" if against else "")
        )
    else:
        conclusion = "insufficient_evidence" if not against else "rejected"
        reasons.append(
            f"{', '.join(against)} argue against it" if against else "no supporting evidence"
        )
    if (
        by.get("validation")
        and by["validation"].stance != "supportive"
        and conclusion == "strong_candidate"
    ):
        conclusion = "watchlist"
    return {
        "conclusion": conclusion,
        "reasons": reasons,
        "independent_support_groups": len(groups),
        "supportive": supportive,
        "against": against,
        "unavailable": unavailable,
        "disagreements": disagreements,
        "note": "Agents share price data; support from agents reading the same data counts once.",
    }
