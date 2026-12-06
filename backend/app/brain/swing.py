"""Swing-trading strategies and a daily-bar portfolio simulator.

How the simulator avoids fooling itself:
  * indicators only use past data (rolling windows, prior highs/lows are shifted a day);
  * signals are read at a day's close and filled at the NEXT day's open, plus slippage;
  * a stop that the price gaps through fills at the open, not at the stop (gap risk);
  * if one day touches both the stop and the target, the stop is assumed (worst case);
  * no margin, a cap per position and on the number of positions;
  * shorts (strategies with side "short"/"both") set aside cash equal to the sale, pay a
    yearly borrow fee, and their stop sits above the entry (a gap up fills at the open);
  * every trade pays slippage on both sides.

Prices are split- and dividend-adjusted (Alpaca adjustment=all), so returns roughly include
dividends. The universe is today's large liquid names: survivorship bias, stated in results.
Stocks are only bought (and ranked) from the day they joined the S&P 500, which removes the
worst of that bias; companies later dropped from the index are still missing.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import pandas as pd

from app.brain import metrics, universe

# ---------- indicators ----------


def indicators(df: pd.DataFrame, bench: pd.DataFrame | None = None) -> pd.DataFrame:
    """Add causal indicator columns to one symbol's daily bars (index = day)."""
    d = df.copy()
    c, h, lo = d["close"], d["high"], d["low"]
    d["sma5"] = c.rolling(5).mean()
    d["sma20"] = c.rolling(20).mean()
    d["sma50"] = c.rolling(50).mean()
    d["sma200"] = c.rolling(200).mean()
    prev = c.shift(1)
    tr = pd.concat([h - lo, (h - prev).abs(), (lo - prev).abs()], axis=1).max(axis=1)
    d["atr14"] = tr.rolling(14).mean()
    delta = c.diff()
    up = delta.clip(lower=0).rolling(2).mean()
    down = (-delta.clip(upper=0)).rolling(2).mean()
    d["rsi2"] = 100 - 100 / (1 + up / down.replace(0, math.nan))
    d.loc[down == 0, "rsi2"] = 100.0
    d["hi55_prior"] = h.rolling(55).max().shift(1)
    d["lo20_prior"] = lo.rolling(20).min().shift(1)
    d["lo55_prior"] = lo.rolling(55).min().shift(1)
    d["vol20_prior"] = d["volume"].rolling(20).mean().shift(1)
    d["ret63"] = c / c.shift(63) - 1
    d["ret126"] = c / c.shift(126) - 1
    if bench is not None and not bench.empty:
        b = bench["close"].reindex(d.index)
        d["rs63"] = d["ret63"] - (b / b.shift(63) - 1)
        rs_line = c / b
        d["rs_high"] = rs_line >= rs_line.rolling(63).max()
    return d


# ---------- strategies ----------

Row = pd.Series
Ctx = dict[str, Any]


@dataclass(frozen=True)
class Strategy:
    name: str
    version: str
    family: str  # vault folder under 04-Strategies
    hypothesis: str
    works_when: str
    fails_when: str
    entry: Callable[[Row, Ctx, dict], float | None]  # score (higher = better) or None
    exit: Callable[[Row, Ctx, dict, dict], str | None]  # reason or None
    params: dict = field(default_factory=dict)
    stop_atr: float = 2.0
    target_r: float | None = None  # take profit at this many times the stop distance
    max_hold: int = 20
    needs: tuple[str, ...] = ()  # extra context the strategy needs (e.g. "earnings")
    # "long", "short", or "both" (then entry returns (score, "long"|"short"))
    side: str = "long"

    def with_params(self, **kw) -> Strategy:
        return replace(self, params={**self.params, **kw})

    def describe(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("entry", "exit"):
            d.pop(k)
        return d


def _ok(*vals) -> bool:
    return all(v is not None and not (isinstance(v, float) and math.isnan(v)) for v in vals)


def _momentum_entry(r, ctx, p):
    if not _ok(r.ret126, r.sma50) or r.close <= r.sma50:
        return None
    rank = ctx["rank_ret126"].get(r.name_sym)
    return r.ret126 if rank is not None and rank >= p["top_pct"] else None


def _momentum_exit(r, ctx, p, pos):
    return "below 50-day average" if _ok(r.sma50) and r.close < r.sma50 else None


def _trend_entry(r, ctx, p):
    if not _ok(r.sma50, r.sma200, r.prev_close, r.prev_sma50):
        return None
    crossed = r.close > r.sma50 and r.prev_close <= r.prev_sma50
    return (r.close / r.sma200 - 1) if crossed and r.sma50 > r.sma200 else None


def _trend_exit(r, ctx, p, pos):
    return "below 50-day average" if _ok(r.sma50) and r.close < r.sma50 else None


def _breakout_entry(r, ctx, p):
    if not _ok(r.hi55_prior, r.vol20_prior) or r.vol20_prior <= 0:
        return None
    rvol = r.volume / r.vol20_prior
    return rvol if r.close > r.hi55_prior and rvol >= p["min_rvol"] else None


def _breakout_exit(r, ctx, p, pos):
    return "below 20-day low" if _ok(r.lo20_prior) and r.close < r.lo20_prior else None


def _pullback_entry(r, ctx, p):
    if not _ok(r.sma20, r.sma50, r.sma200, r.atr14) or r.atr14 <= 0:
        return None
    uptrend = r.close > r.sma200 and r.sma50 > r.sma200
    near = r.low <= r.sma20 and r.close >= r.sma20 * (1 - p["max_below_pct"] / 100)
    return -abs(r.close / r.sma20 - 1) if uptrend and near else None


def _pullback_exit(r, ctx, p, pos):
    return "back at the 20-day high" if _ok(r.hi55_prior) and r.close >= r.hi55_prior else None


def _meanrev_entry(r, ctx, p):
    if not _ok(r.rsi2, r.sma200) or r.close <= r.sma200:
        return None
    return (p["rsi_max"] - r.rsi2) if r.rsi2 <= p["rsi_max"] else None


def _meanrev_exit(r, ctx, p, pos):
    return "RSI(2) recovered" if _ok(r.rsi2) and r.rsi2 >= p["rsi_exit"] else None


def _rs_entry(r, ctx, p):
    if "rs63" not in r or not _ok(r.rs63, r.sma50) or r.close <= r.sma50:
        return None
    return r.rs63 if r.rs63 >= p["min_rs"] and bool(r.get("rs_high")) else None


def _rs_exit(r, ctx, p, pos):
    return "lost relative strength" if "rs63" in r and _ok(r.rs63) and r.rs63 < 0 else None


def _sector_entry(r, ctx, p):
    if r.name_sym not in universe.SECTOR_ETFS or not ctx.get("month_start"):
        return None
    top = ctx["top_sectors"]
    return r.ret63 if r.name_sym in top and _ok(r.sma200) and r.close > r.sma200 else None


def _sector_exit(r, ctx, p, pos):
    if ctx.get("month_start") and r.name_sym not in ctx["top_sectors"]:
        return "dropped out of the top sectors"
    return None


def _pead_entry(r, ctx, p):
    """Day after an earnings filing (SEC 8-K 2.02): gap up and heavy volume."""
    if r.name_sym not in ctx.get("earnings_yesterday", set()):
        return None
    if not _ok(r.prev_close, r.vol20_prior) or r.vol20_prior <= 0:
        return None
    gap = (r.open / r.prev_close - 1) * 100
    rvol = r.volume / r.vol20_prior
    return gap if gap >= p["min_gap_pct"] and rvol >= p["min_rvol"] and r.close > r.open else None


def _no_exit(r, ctx, p, pos):
    return None


def _surprise_entry(r, ctx, p):
    """Day after a 10-Q/10-K: a big earnings surprise (SUE) that the price confirms.
    Positive surprise + close above the 50-day -> buy; negative + below -> short."""
    sue = ctx.get("sue_yesterday", {}).get(r.name_sym)
    if sue is None or not _ok(r.sma50):
        return None
    if sue >= p["min_sue"] and r.close > r.sma50:
        return (sue, "long")
    if sue <= -p["min_sue"] and r.close < r.sma50:
        return (-sue, "short")
    return None


# ---------- short side (profits when a stock falls) ----------


def _short_breakdown_entry(r, ctx, p):
    """Close below the prior 55-day low on heavy volume, below the 200-day average."""
    if not _ok(r.lo55_prior, r.vol20_prior, r.sma200) or r.vol20_prior <= 0:
        return None
    rvol = r.volume / r.vol20_prior
    return rvol if r.close < r.lo55_prior and rvol >= p["min_rvol"] and r.close < r.sma200 else None


def _short_trend_entry(r, ctx, p):
    """Close crosses below the 50-day average while the 50-day is below the 200-day."""
    if not _ok(r.sma50, r.sma200, r.prev_close, r.prev_sma50):
        return None
    crossed = r.close < r.sma50 and r.prev_close >= r.prev_sma50
    return (1 - r.close / r.sma200) if crossed and r.sma50 < r.sma200 else None


def _short_weak_entry(r, ctx, p):
    """6-month return in the bottom 10% and below the 50-day average."""
    if not _ok(r.ret126, r.sma50) or r.close >= r.sma50:
        return None
    rank = ctx["rank_ret126"].get(r.name_sym)
    return -r.ret126 if rank is not None and rank <= p["bottom_pct"] else None


def _short_exit(r, ctx, p, pos):
    return "back above 50-day average" if _ok(r.sma50) and r.close > r.sma50 else None


def _short_breakdown_exit(r, ctx, p, pos):
    return "back above 20-day average" if _ok(r.sma20) and r.close > r.sma20 else None


# ---------- combined ----------

CONFLUENCE_PARTS = (
    "momentum",
    "trend_following",
    "breakout",
    "pullback",
    "mean_reversion",
    "relative_strength",
    "pead",
)


def _confluence_entry(r, ctx, p):
    """At least `min_agree` of the long strategies' entry rules fire on the same day."""
    hits = 0
    for name in CONFLUENCE_PARTS:
        st = STRATEGIES[name]
        sc = st.entry(r, ctx, st.params)
        if sc is not None and _ok(sc):
            hits += 1
    if hits < p["min_agree"]:
        return None
    return hits + (r.ret126 if _ok(r.ret126) else 0) / 100  # ties: stronger 6-month trend


def _confluence_exit(r, ctx, p, pos):
    return "below 50-day average" if _ok(r.sma50) and r.close < r.sma50 else None


def _long_short_entry(r, ctx, p):
    """Trend in both directions: trend-following buys and trend-break shorts, so it can
    make money in rising and falling markets."""
    up = _trend_entry(r, ctx, p)
    if up is not None and _ok(up):
        return (up, "long")
    down = _short_trend_entry(r, ctx, p)
    if down is not None and _ok(down):
        return (down, "short")
    return None


def _long_short_exit(r, ctx, p, pos):
    if pos.get("side") == "short":
        return _short_exit(r, ctx, p, pos)
    return _trend_exit(r, ctx, p, pos)


STRATEGIES: dict[str, Strategy] = {
    s.name: s
    for s in (
        Strategy(
            "momentum",
            "1",
            "Momentum",
            "Stocks with the strongest 6-month gains keep outperforming for weeks.",
            "steady uptrends with broad participation",
            "sharp reversals and bear-market rallies (momentum crashes)",
            _momentum_entry,
            _momentum_exit,
            {"top_pct": 0.9},
            stop_atr=3.0,
            max_hold=40,
        ),
        Strategy(
            "trend_following",
            "1",
            "Trend-Following",
            "A cross back above the 50-day average inside a long-term uptrend starts a new leg.",
            "trending markets",
            "choppy, sideways markets (many false crosses)",
            _trend_entry,
            _trend_exit,
            {},
            stop_atr=2.5,
            max_hold=60,
        ),
        Strategy(
            "breakout",
            "1",
            "Breakout-Research",
            "A close above the 55-day high on heavy volume is followed by more gains.",
            "risk-on markets with expanding volume",
            "low-volume, range-bound markets",
            _breakout_entry,
            _breakout_exit,
            {"min_rvol": 1.5},
            stop_atr=2.0,
            max_hold=40,
        ),
        Strategy(
            "pullback",
            "1",
            "Trend-Following",
            "In an uptrend, a dip to the 20-day average is a lower-risk entry.",
            "orderly uptrends",
            "trend breaks (the dip keeps going)",
            _pullback_entry,
            _pullback_exit,
            {"max_below_pct": 1.0},
            stop_atr=2.0,
            target_r=2.0,
            max_hold=15,
        ),
        Strategy(
            "mean_reversion",
            "1",
            "Mean-Reversion",
            "A very oversold stock (RSI(2) low) above its 200-day average bounces within days.",
            "calm bull markets",
            "crashes and high-volatility selloffs",
            _meanrev_entry,
            _meanrev_exit,
            {"rsi_max": 10.0, "rsi_exit": 70.0},
            stop_atr=3.0,
            max_hold=7,
        ),
        Strategy(
            "relative_strength",
            "1",
            "Momentum",
            "Stocks beating SPY over 3 months and making relative-strength highs keep leading.",
            "rotating bull markets",
            "broad selloffs where leaders fall hardest",
            _rs_entry,
            _rs_exit,
            {"min_rs": 0.10},
            stop_atr=2.5,
            max_hold=40,
        ),
        Strategy(
            "sector_rotation",
            "1",
            "Momentum",
            "Holding the 3 strongest sector ETFs (3-month return, above 200-day) beats SPY.",
            "clear sector leadership",
            "fast rotations and market-wide crashes",
            _sector_entry,
            _sector_exit,
            {"top_n": 3},
            stop_atr=4.0,
            max_hold=70,
        ),
        Strategy(
            "pead",
            "1",
            "Event-Driven",
            "Stocks that gap up on heavy volume after earnings keep drifting up (PEAD).",
            "earnings seasons with real surprises",
            "when the gap was the whole move",
            _pead_entry,
            _no_exit,
            {"min_gap_pct": 4.0, "min_rvol": 2.0},
            stop_atr=2.0,
            max_hold=20,
            needs=("earnings",),
        ),
        Strategy(
            "earnings_surprise",
            "1",
            "Event-Driven",
            "Prices keep drifting after an unusually large earnings surprise (SUE), up or down.",
            "earnings seasons with real surprises",
            "when the surprise was already priced in by the press release",
            _surprise_entry,
            _no_exit,
            {"min_sue": 2.0},
            stop_atr=2.5,
            max_hold=40,
            needs=("sue",),
            side="both",
        ),
        Strategy(
            "confluence",
            "1",
            "Strategy-Experiments",
            "A stock that several independent long setups pick on the same day is a better trade.",
            "markets where trends and catalysts line up",
            "when the setups share the same blind spot (they all read prices)",
            _confluence_entry,
            _confluence_exit,
            {"min_agree": 2},
            stop_atr=2.5,
            max_hold=30,
            needs=("earnings",),
        ),
        Strategy(
            "short_breakdown",
            "1",
            "Short-Side",
            "A break below the 55-day low on heavy volume in a downtrend keeps falling.",
            "bear markets and weak sectors",
            "short squeezes and sharp rebounds",
            _short_breakdown_entry,
            _short_breakdown_exit,
            {"min_rvol": 1.5},
            stop_atr=2.0,
            max_hold=30,
            side="short",
        ),
        Strategy(
            "short_trend",
            "1",
            "Short-Side",
            "A cross back below the 50-day average inside a long-term downtrend starts a new leg down.",
            "falling markets",
            "choppy markets and V-shaped recoveries",
            _short_trend_entry,
            _short_exit,
            {},
            stop_atr=2.5,
            max_hold=60,
            side="short",
        ),
        Strategy(
            "short_weak",
            "1",
            "Short-Side",
            "The weakest 6-month performers keep lagging (momentum, short side).",
            "broad selloffs",
            "junk rallies where the weakest bounce hardest",
            _short_weak_entry,
            _short_exit,
            {"bottom_pct": 0.1},
            stop_atr=3.0,
            max_hold=40,
            side="short",
        ),
        Strategy(
            "long_short_trend",
            "1",
            "Trend-Following",
            "Buying new uptrend legs and shorting new downtrend legs works in any market.",
            "trending markets, up or down",
            "choppy, sideways markets",
            _long_short_entry,
            _long_short_exit,
            {},
            stop_atr=2.5,
            max_hold=60,
            side="both",
        ),
    )
}


# ---------- simulator ----------


@dataclass(frozen=True)
class SimConfig:
    capital: float = 100_000.0
    risk_pct: float = 1.0  # equity lost if a stop is hit (before gaps)
    max_position_pct: float = 15.0
    max_positions: int = 8
    slippage_bps: float = 10.0  # per side, covers spread + impact for liquid names
    commission: float = 0.0  # Alpaca has no stock commission
    min_price: float = 5.0
    borrow_pct_year: float = 1.0  # yearly fee on shorted value (easy-to-borrow large caps)


@dataclass
class Result:
    strategy: str
    params: dict
    days: list[str]
    equity: list[float]
    exposure: list[float]
    trades: list[dict]
    turnover: float
    benchmark_equity: list[float]
    notes: list[str]

    def metrics(self) -> dict[str, Any]:
        m = metrics.summary(self.equity, self.trades, self.exposure, self.turnover)
        b = metrics.summary(self.benchmark_equity, [])
        m["benchmark"] = {
            k: b.get(k)
            for k in ("total_return_pct", "annual_return_pct", "max_drawdown_pct", "sharpe")
        }
        return m

    def daily_returns(self) -> pd.Series:
        s = pd.Series(self.equity, index=pd.to_datetime(self.days))
        return s.pct_change().dropna()


def prepare(
    bars: dict[str, pd.DataFrame], bench_symbol: str = universe.BENCHMARK
) -> dict[str, pd.DataFrame]:
    bench = bars.get(bench_symbol)
    out = {}
    for sym, df in bars.items():
        if df is None or len(df) < 30:
            continue
        d = indicators(df, bench)
        d["prev_close"] = d["close"].shift(1)
        d["prev_sma50"] = d["sma50"].shift(1)
        d["name_sym"] = sym
        out[sym] = d
    return out


def load_panel(conn, symbols, until: str | None = None) -> dict[str, pd.DataFrame]:
    """Bars from the brain database (never after `until`), with indicators."""
    from app.brain import market_data

    raw = {s: market_data.bars(conn, s, until=until) for s in symbols}
    return prepare({s: d for s, d in raw.items() if not d.empty})


def earnings_days(conn) -> dict[str, set[str]]:
    """{filing day: {tickers}} from SEC 8-K item 2.02 records (filing day only; the exact time
    isn't known, so a pre-market release is seen one day late: a conservative error)."""
    out: dict[str, set[str]] = {}
    for r in conn.execute(
        "SELECT ticker, published_at FROM records WHERE category = 'filing'"
        " AND event_type = 'earnings' AND ticker IS NOT NULL"
    ):
        out.setdefault(r[1][:10], set()).add(r[0])
    return out


class FastRow:
    """One symbol's values on one day, read straight from numpy arrays. Behaves like the
    pandas row the strategies were written for (r.close, "rs63" in r, r.get(...)), but is
    many times faster to make, which matters with ~600 symbols x 2,500 days."""

    __slots__ = ("_cols", "_i", "name_sym")

    def __init__(self, cols: dict[str, Any], i: int, sym: str):
        self._cols, self._i, self.name_sym = cols, i, sym

    def __getattr__(self, key: str):
        try:
            return self._cols[key][self._i]
        except KeyError:
            raise AttributeError(key) from None

    def __getitem__(self, key: str):
        if key == "name_sym":
            return self.name_sym
        return self._cols[key][self._i]

    def __contains__(self, key: str) -> bool:
        return key in self._cols or key == "name_sym"

    def get(self, key: str, default=None):
        return self[key] if key in self else default


class FastPanel:
    """Day -> row position and column arrays for every symbol of a panel (built once)."""

    def __init__(self, panel: dict[str, pd.DataFrame]):
        self.pos: dict[str, dict[pd.Timestamp, int]] = {}
        self.cols: dict[str, dict[str, Any]] = {}
        for sym, d in panel.items():
            self.pos[sym] = {ts: i for i, ts in enumerate(d.index)}
            self.cols[sym] = {c: d[c].to_numpy() for c in d.columns if c != "name_sym"}
        self.ranks: dict[pd.Timestamp, dict[str, float]] = {}
        # point-in-time index membership: no buying (or ranking) a stock before it joined
        self.joined = {s: pd.Timestamp(d) for s, d in universe.joined().items() if s in panel}

    def member(self, sym: str, day: pd.Timestamp) -> bool:
        j = self.joined.get(sym)
        return j is None or day >= j

    def row(self, sym: str, day: pd.Timestamp) -> FastRow | None:
        i = self.pos[sym].get(day)
        return None if i is None else FastRow(self.cols[sym], i, sym)

    def value(self, sym: str, day: pd.Timestamp, col: str):
        i = self.pos[sym].get(day)
        return None if i is None else self.cols[sym][col][i]


_FAST: dict[str, Any] = {"panel": None, "fast": None}


def fast_panel(panel: dict[str, pd.DataFrame]) -> FastPanel:
    """The FastPanel for this panel, reused while the same panel object is being simulated."""
    if _FAST["panel"] is not panel:
        _FAST.update(panel=panel, fast=FastPanel(panel))
    return _FAST["fast"]


def _context(
    panel: dict[str, pd.DataFrame],
    day: pd.Timestamp,
    prev_day: pd.Timestamp | None,
    strat: Strategy,
    earnings: dict[str, set[str]],
    sue: dict[str, dict[str, float]] | None = None,
) -> Ctx:
    fp = fast_panel(panel)
    if day not in fp.ranks:
        r126 = {}
        for s in panel:
            if universe.is_etf(s) or not fp.member(s, day):
                continue
            v = fp.value(s, day, "ret126")
            if v is not None and _ok(v):
                r126[s] = v
        ranked = sorted(r126, key=r126.get)
        n = len(ranked)
        fp.ranks[day] = {s: (i + 1) / n for i, s in enumerate(ranked)}
    ctx: Ctx = {"rank_ret126": fp.ranks[day]}
    month_start = prev_day is not None and day.month != prev_day.month
    ctx["month_start"] = month_start
    if month_start:
        r63 = {}
        for s in universe.SECTOR_ETFS:
            v = fp.value(s, day, "ret63") if s in panel else None
            if v is not None and _ok(v):
                r63[s] = v
        ctx["top_sectors"] = set(
            sorted(r63, key=r63.get, reverse=True)[: strat.params.get("top_n", 3)]
        )
    else:
        ctx["top_sectors"] = set()
    ctx["earnings_yesterday"] = (
        earnings.get(str(prev_day.date()), set()) if prev_day is not None else set()
    )
    ctx["sue_yesterday"] = (sue or {}).get(str(prev_day.date()), {}) if prev_day is not None else {}
    return ctx


def simulate(
    panel: dict[str, pd.DataFrame],
    strat: Strategy,
    start: str,
    end: str,
    cfg: SimConfig = SimConfig(),
    earnings: dict[str, set[str]] | None = None,
    bench_symbol: str = universe.BENCHMARK,
    sue: dict[str, dict[str, float]] | None = None,
) -> Result:
    """Run one strategy over [start, end] (trading days of the benchmark)."""
    earnings = earnings or {}
    fp = fast_panel(panel)
    bench = panel[bench_symbol]
    days = [d for d in bench.index if pd.Timestamp(start) <= d <= pd.Timestamp(end)]
    if len(days) < 2:
        raise ValueError("Not enough trading days in the period.")
    slip = cfg.slippage_bps / 10_000
    cash = cfg.capital
    positions: dict[str, dict] = {}
    pending_entries: list[tuple[str, float, str]] = []  # (symbol, atr at signal, side)
    pending_exits: dict[str, str] = {}
    trades: list[dict] = []
    equity, exposure, turnover = [], [], 0.0
    notes: list[str] = []
    last_close: dict[str, float] = {}

    def value(p: dict, price: float) -> float:
        """What a position is worth: shares x price for a long; for a short, the cash set
        aside at entry plus its profit (entry - price) per share."""
        if p["side"] == "short":
            return p["qty"] * (2 * p["entry"] - price)
        return p["qty"] * price

    def close_pos(sym: str, px: float, day, reason: str) -> None:
        nonlocal cash, turnover
        pos = positions.pop(sym)
        if pos["side"] == "short":  # buy back above the price (slippage), pay the borrow fee
            fill = px * (1 + slip)
            borrow = pos["qty"] * pos["entry"] * cfg.borrow_pct_year / 100 * pos["held"] / 252
            pnl = pos["qty"] * (pos["entry"] - fill) - borrow - cfg.commission
            cost = pos["qty"] * px * slip + pos["entry_cost"] + borrow + cfg.commission
            cash += pos["qty"] * pos["entry"] + pnl
            mfe = (1 - pos["low"] / pos["entry"]) * 100
            mae = (1 - pos["high"] / pos["entry"]) * 100
        else:
            fill = px * (1 - slip)
            proceeds = pos["qty"] * fill - cfg.commission
            cost = pos["qty"] * px * slip + pos["entry_cost"] + cfg.commission
            pnl = proceeds - pos["qty"] * pos["entry"] - cfg.commission
            cash += proceeds
            mfe = (pos["high"] / pos["entry"] - 1) * 100
            mae = (pos["low"] / pos["entry"] - 1) * 100
        turnover += pos["qty"] * fill
        trades.append(
            {
                "symbol": sym,
                "entry_day": pos["day"],
                "entry_price": round(pos["entry"], 4),
                "exit_day": str(day.date()),
                "exit_price": round(fill, 4),
                "qty": pos["qty"],
                "pnl": round(pnl, 2),
                "side": pos["side"],
                "costs": round(cost, 2),
                "hold_days": pos["held"],
                "reason": reason,
                "mfe_pct": round(mfe, 2),
                "mae_pct": round(mae, 2),
                "stop": round(pos["stop"], 4),
            }
        )

    bench_qty = None
    bench_eq = []
    prev_day = None
    for day in days:
        # 1) the open: fill exits, then entries decided at yesterday's close
        for sym, reason in list(pending_exits.items()):
            o = fp.value(sym, day, "open")
            if sym in positions and o is not None:
                close_pos(sym, float(o), day, reason)
                del pending_exits[sym]
        eq_open = cash + sum(value(p, last_close.get(s, p["entry"])) for s, p in positions.items())
        for sym, atr, side in pending_entries:
            o = fp.value(sym, day, "open")
            if sym in positions or o is None or len(positions) >= cfg.max_positions:
                continue
            if side == "short":  # sell below the price; the stop sits above
                px = float(o) * (1 - slip)
                stop = px + strat.stop_atr * atr
                risk_per_share = stop - px
            else:
                px = float(o) * (1 + slip)
                stop = px - strat.stop_atr * atr
                risk_per_share = px - stop
            if stop <= 0 or px < cfg.min_price or risk_per_share <= 0:
                continue
            qty = math.floor(
                min(
                    eq_open * cfg.risk_pct / 100 / risk_per_share,
                    eq_open * cfg.max_position_pct / 100 / px,
                    (cash - cfg.commission) / px,
                )
            )
            if qty <= 0:
                continue
            cash -= qty * px + cfg.commission
            turnover += qty * px
            positions[sym] = {
                "qty": qty,
                "entry": px,
                "stop": stop,
                "day": str(day.date()),
                "held": 0,
                "high": px,
                "low": px,
                "target": (
                    (px - strat.target_r * risk_per_share)
                    if side == "short"
                    else (px + strat.target_r * risk_per_share)
                )
                if strat.target_r
                else None,
                "entry_cost": qty * px * slip / ((1 - slip) if side == "short" else (1 + slip)),
                "side": side,
            }
        pending_entries = []
        # 2) during the day: stops (gaps fill at the open) and targets; stop wins ties
        for sym in list(positions):
            pos, r = positions[sym], fp.row(sym, day)
            if r is None:
                notes.append(f"{day.date()} {sym}: no bar, position carried")
                continue
            o, h, lo = float(r.open), float(r.high), float(r.low)
            pos["high"], pos["low"] = max(pos["high"], h), min(pos["low"], lo)
            if pos["side"] == "short":
                if o >= pos["stop"]:
                    close_pos(sym, o, day, "stop (gap)")
                elif h >= pos["stop"]:
                    close_pos(sym, pos["stop"], day, "stop")
                elif pos["target"] and lo <= pos["target"]:
                    close_pos(sym, min(o, pos["target"]), day, "target")
            elif o <= pos["stop"]:
                close_pos(sym, o, day, "stop (gap)")
            elif lo <= pos["stop"]:
                close_pos(sym, pos["stop"], day, "stop")
            elif pos["target"] and h >= pos["target"]:
                close_pos(sym, max(o, pos["target"]), day, "target")
        # 3) the close: mark to market, then exit and entry signals for tomorrow's open
        rows = {}
        for sym in panel:
            r = fp.row(sym, day)
            if r is not None:
                rows[sym] = r
                last_close[sym] = float(r.close)
        ctx = _context(panel, day, prev_day, strat, earnings, sue)
        for sym, pos in positions.items():
            pos["held"] += 1
            r = rows.get(sym)
            if r is None:
                continue
            reason = strat.exit(r, ctx, strat.params, pos)
            if reason is None and pos["held"] >= strat.max_hold:
                reason = "time limit"
            if reason:
                pending_exits[sym] = reason
        cands = []
        for sym, r in rows.items():
            if sym in positions or sym == bench_symbol and strat.name != "sector_rotation":
                continue
            if not fp.member(sym, day):
                continue
            if not _ok(r.atr14) or r.close < cfg.min_price:
                continue
            score = strat.entry(r, ctx, strat.params)
            side = "short" if strat.side == "short" else "long"
            if isinstance(score, tuple):  # "both" strategies say which side
                score, side = score
            if score is not None and _ok(score):
                cands.append((score, sym, float(r.atr14), side))
        cands.sort(reverse=True)
        room = cfg.max_positions - len(positions) + len(pending_exits)
        pending_entries = [(s, a, sd) for _, s, a, sd in cands[: max(0, room)]]
        eq = cash + sum(value(p, last_close.get(s, p["entry"])) for s, p in positions.items())
        gross = sum(p["qty"] * last_close.get(s, p["entry"]) for s, p in positions.items())
        equity.append(round(eq, 2))
        exposure.append(gross / eq if eq > 0 else 0.0)
        bc = float(bench.at[day, "close"])
        if bench_qty is None:
            bench_qty = cfg.capital / (float(bench.at[day, "open"]) * (1 + slip))
        bench_eq.append(round(bench_qty * bc, 2))
        prev_day = day
    # positions still open at the end are valued at the last close (not counted as trades)
    if positions:
        notes.append(f"{len(positions)} positions still open at the end (valued, not closed)")
    return Result(
        strat.name,
        dict(strat.params),
        [str(d.date()) for d in days],
        equity,
        exposure,
        trades,
        turnover,
        bench_eq,
        notes[:50],
    )


# Plain-language rules, shown in the strategy notes (keep in step with the functions above).
RULES: dict[str, dict[str, str]] = {
    "momentum": {
        "entry": "6-month return in the top 10% of universe stocks and close above the 50-day average",
        "exit": "close below the 50-day average, stop 3x ATR, or 40 days",
    },
    "trend_following": {
        "entry": "close crosses above the 50-day average while the 50-day is above the 200-day",
        "exit": "close below the 50-day average, stop 2.5x ATR, or 60 days",
    },
    "breakout": {
        "entry": "close above the prior 55-day high on at least 1.5x the 20-day average volume",
        "exit": "close below the prior 20-day low, stop 2x ATR, or 40 days",
    },
    "pullback": {
        "entry": "uptrend (close > 200-day, 50-day > 200-day) and the day's low touches the 20-day average",
        "exit": "close at a new 55-day high, target 2x the stop distance, stop 2x ATR, or 15 days",
    },
    "mean_reversion": {
        "entry": "RSI(2) at or below 10 while the close is above the 200-day average",
        "exit": "RSI(2) back above 70, stop 3x ATR, or 7 days",
    },
    "relative_strength": {
        "entry": "3-month return beats SPY by 10+ points, relative-strength line at a 3-month high, close above 50-day",
        "exit": "3-month return falls behind SPY, stop 2.5x ATR, or 40 days",
    },
    "sector_rotation": {
        "entry": "first day of a month: the 3 sector ETFs with the best 3-month return that are above their 200-day",
        "exit": "out of the top 3 at a month start, stop 4x ATR, or 70 days",
    },
    "pead": {
        "entry": "day after an SEC earnings filing (8-K 2.02): gap up 4%+, 2x volume, closes above its open",
        "exit": "stop 2x ATR or 20 days",
    },
    "earnings_surprise": {
        "entry": "day after a 10-Q/10-K: diluted EPS change vs a year earlier is 2+ standard deviations from usual (SUE); BUY if above the 50-day average, SHORT if SUE is -2 or worse and below it",
        "exit": "stop 2.5x ATR or 40 days",
    },
    "confluence": {
        "entry": "at least 2 of the long strategies (momentum, trend, breakout, pullback, mean reversion, relative strength, PEAD) fire on the same stock the same day",
        "exit": "close below the 50-day average, stop 2.5x ATR, or 30 days",
    },
    "short_breakdown": {
        "entry": "SHORT: close below the prior 55-day low on 1.5x+ volume, below the 200-day average",
        "exit": "close back above the 20-day average, stop 2x ATR above entry, or 30 days",
    },
    "short_trend": {
        "entry": "SHORT: close crosses below the 50-day average while the 50-day is below the 200-day",
        "exit": "close back above the 50-day average, stop 2.5x ATR above entry, or 60 days",
    },
    "short_weak": {
        "entry": "SHORT: 6-month return in the bottom 10% of universe stocks, close below the 50-day average",
        "exit": "close back above the 50-day average, stop 3x ATR above entry, or 40 days",
    },
    "long_short_trend": {
        "entry": "BUY when trend_following fires; SHORT when short_trend fires",
        "exit": "each side's own 50-day exit, stop 2.5x ATR, or 60 days",
    },
}
