"""Backtester: replay past prices and news through the CURRENT strategy, with costs.

It calls the real planner (planner.make_plan, crypto.plan_crypto, learning.py) on a simulated
paper account, so whatever the live bot would have decided is what gets tested. Nothing here
places an order; it only reads Alpaca market data (and checks the keys are PAPER keys).

    cd backend && ALPACA_API_KEY_ID=... ALPACA_API_SECRET_KEY=... \\
        uv run python -m app.services.trading.backtest --days 60 --out backtest-out

GitHub: Actions -> "Backtest" -> Run workflow (also runs on pull requests that change the
strategy). The report shows on the run's Summary page; the trade log and equity curve are
attached as an artifact.

How the replay works
  Clock       a decision every --step minutes (default 5, like the live runner) while the stock
              market is open, and at the top of every hour around the clock for crypto.
  Data        5-minute stock bars (regular session) build each decision's "snapshot" (last price,
              open, VWAP, volume so far); prior daily bars feed the 20-day high/low and ATR;
              hourly crypto bars; Alpaca news from the last 60 minutes, scored by news.py.
  Universe    live, the bot scans most-actives, movers and news tickers. Past most-active lists
              aren't available, so the replay uses a fixed list of liquid, often-active stocks
              (DEFAULT_UNIVERSE) plus every stock that had scored news in the period.
              Crypto uses the fixed config list (live discovery picks up to 20 pairs).
  Fills       market orders fill at the OPEN of the next bar after the decision (not the price
              the bot saw), plus slippage. Stops fill at the stop price, or at the open if the
              price gapped through it, minus slippage; take-profits fill at their limit (or a
              better open). If one bar touches both the stop and the target, the stop wins.
  Costs       slippage per fill (default 5 bps stocks, 10 bps crypto) and fees from
              scorecard.Costs (crypto 0.25% per side; stock FINRA TAF on sells).
  Strategies  all planner strategies, sized by strategies.allocate like the live run. NOT
              replayed: the Claude analyst review (analyst.py), the free RSS feeds (rss.py)
              and EDGAR, since their past answers can't be reproduced.
  Account     $100k start, margin like Alpaca paper; shorts assume easy to borrow when Alpaca
              says so today (no borrow fees modeled). EDGAR filings are not replayed.

Limits: a backtest is optimistic by nature (no missed GitHub runs, no partial fills, today's
borrow list, a hand-picked universe). Treat a good result as "worth paper trading", never as
proof; treat a bad result as a strong warning.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import sys
import time as _time
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from app.services.trading import adapt, strategies
from app.services.trading.config import DEFAULT, LEVERAGED_ETFS, LIVE, BotConfig
from app.services.trading.learning import learn, trades_from_orders
from app.services.trading.news import PRICE_WORDS, score_articles
from app.services.trading.planner import (
    ET,
    MARKET,
    Action,
    Asset,
    ClosedOrder,
    NewsScore,
    OpenOrder,
    Position,
    Snapshot,
    State,
    make_plan,
)
from app.services.trading.scorecard import Costs, build, max_drawdown_pct, to_markdown

# Liquid stocks and ETFs that regularly show up in Alpaca's most-active / movers lists.
DEFAULT_UNIVERSE = (
    "SPY QQQ IWM TQQQ SQQQ SOXL SOXS TSLA NVDA AAPL AMD AMZN MSFT META GOOGL NFLX AVGO MU INTC "
    "SMCI ARM TSM ORCL CRM PLTR SOFI HOOD COIN MSTR MARA RIOT UBER SHOP SNAP RIVN LCID NIO BABA "
    "F GM AAL CCL BAC JPM WFC C T PFE XOM CVX WMT DIS BA GME AMC RKLB IONQ OPEN"
).split()
SESSION_OPEN, SESSION_CLOSE = (9, 30), (16, 0)
BAR = timedelta(minutes=5)
HOUR = timedelta(hours=1)
NEWS_LOOKBACK = timedelta(minutes=60)
HISTORY_DAYS = 60  # closed orders the planner sees (like engine.closed_orders)


def _dt(v) -> datetime:
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


# ---------- data ----------

RETRY_WAITS = (5, 10, 20, 40, 60, 60, 60, 60)  # seconds; the live bot shares the rate limit


def _get_with_retry(b, base: str, path: str, params: dict, log, waits=RETRY_WAITS) -> Any:
    """b.get, retried after a pause when Alpaca says "too many requests" (HTTP 429) or the
    network drops. A long download shares the account's 200 requests/minute with the live bot."""
    from app.services.trading.engine import EngineError

    for wait in (*waits, None):
        try:
            return b.get(base, path, params)
        except EngineError as exc:
            msg = str(exc)
            if wait is None or not ("HTTP 429" in msg or "network error" in msg or "HTTP 5" in msg):
                raise
            log(f"  {msg} Waiting {wait}s and trying again.")
            _time.sleep(wait)


def fetch_data(
    b,
    start: datetime,
    end: datetime,
    *,
    cfg: BotConfig = DEFAULT,
    universe: list[str] | None = None,
    news_symbols: int = 150,
    stocks: bool = True,
    crypto: bool = True,
    feed: str = "iex",
    log=lambda m: print(m, file=sys.stderr),
) -> dict:
    """Download everything a replay needs from Alpaca (market data host only)."""
    from app.core.config import ALPACA_DATA_BASE_URL, ALPACA_PAPER_BASE_URL
    from app.services.trading.engine import _stock_like

    b.account()  # refuses non-paper keys

    def pages(path: str, params: dict, key: str, max_pages: int = 2000) -> Any:
        params, out_d, out_l = dict(params), {}, []
        for _ in range(max_pages):
            data = _get_with_retry(b, ALPACA_DATA_BASE_URL, path, params, log)
            rows = data.get(key) or ({} if key == "bars" else [])
            if isinstance(rows, dict):
                for s, r in rows.items():
                    out_d.setdefault(s, []).extend(r)
            else:
                out_l.extend(rows)
            if not data.get("next_page_token"):
                break
            params["page_token"] = data["next_page_token"]
            _time.sleep(0.3)  # stay under the free plan's 200 requests/minute
        return out_d if key == "bars" else out_l

    data: dict[str, Any] = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "feed": feed,
        "intraday": {},
        "daily": {},
        "crypto": {},
        "news": [],
        "assets": {},
    }
    log("news ...")
    news = pages(
        "/v1beta1/news",
        {
            "start": (start - NEWS_LOOKBACK).isoformat(),
            "end": end.isoformat(),
            "limit": 50,
            "sort": "asc",
        },
        "news",
        max_pages=50_000,  # ~80k articles per 2 months: a year is ~10,000 pages of 50
    )
    data["news"] = [
        {k: a.get(k) for k in ("id", "created_at", "symbols", "headline", "summary")} for a in news
    ]
    log(f"  {len(news)} articles")
    if stocks:
        counts: dict[str, int] = {}
        cache: dict = {}
        for a in data["news"]:
            for sym in score_articles([a], cache):
                if _stock_like(sym):
                    counts[sym] = counts.get(sym, 0) + 1
        top_news = sorted(counts, key=lambda s: -counts[s])[:news_symbols]
        syms = list(dict.fromkeys([*(universe or DEFAULT_UNIVERSE), *top_news]))
        log(f"stocks: {len(syms)} symbols ({len(top_news)} from news)")
        for i in range(0, len(syms), 20):
            chunk = ",".join(syms[i : i + 20])
            data["daily"].update(
                pages(
                    "/v2/stocks/bars",
                    {
                        "symbols": chunk,
                        "timeframe": "1Day",
                        "feed": feed,
                        "adjustment": "all",
                        "limit": 10000,
                        "start": (start - timedelta(days=70)).strftime("%Y-%m-%d"),
                        "end": end.isoformat(),
                    },
                    "bars",
                )
            )
            raw = pages(
                "/v2/stocks/bars",
                {
                    "symbols": chunk,
                    "timeframe": "5Min",
                    "feed": feed,
                    "adjustment": "all",
                    "limit": 10000,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                },
                "bars",
            )
            for s, rows in raw.items():
                data["intraday"][s] = [r for r in rows if _in_session(_dt(r["t"]))]
            log(f"  bars {min(i + 20, len(syms))}/{len(syms)}")
        try:
            assets = b.get(
                ALPACA_PAPER_BASE_URL,
                "/v2/assets",
                {"status": "active", "asset_class": "us_equity"},
            )
            want = set(syms)
            data["assets"] = {
                a["symbol"]: {
                    "tradable": a.get("tradable", True),
                    "shortable": a.get("shortable", False),
                    "easy_to_borrow": a.get("easy_to_borrow", False),
                }
                for a in assets
                if a.get("symbol") in want
            }
        except Exception as exc:  # noqa: BLE001 - borrow info is optional
            log(f"  assets skipped: {exc}")
    if crypto:
        log("crypto ...")
        for pair in cfg.crypto_pairs:
            data["crypto"].update(
                pages(
                    "/v1beta3/crypto/us/bars",
                    {
                        "symbols": pair,
                        "timeframe": "1Hour",
                        "start": (start - timedelta(days=5)).isoformat(),
                        "end": end.isoformat(),
                        "limit": 10000,
                    },
                    "bars",
                )
            )
    return data


def _get_retry(b, base: str, path: str, params: dict, tries: int = 8, sleep=_time.sleep):
    """GET that waits and retries when Alpaca says 'too many requests' (HTTP 429), e.g. when
    the live bot or another backtest shares the same keys' 200 requests/minute."""
    from app.services.trading.engine import EngineError

    for i in range(tries):
        try:
            return b.get(base, path, params)
        except EngineError as exc:
            if "HTTP 429" not in str(exc) or i == tries - 1:
                raise
            sleep(min(60, 5 * 2**i))
    raise AssertionError("unreachable")


def _in_session(t: datetime) -> bool:
    et = t.astimezone(ET)
    hm = (et.hour, et.minute)
    return et.weekday() < 5 and SESSION_OPEN <= hm < SESSION_CLOSE


# ---------- simulated account ----------


@dataclass
class SimOrder:
    id: str
    symbol: str
    side: str  # buy | sell
    type: str  # market | stop | limit | stop_limit
    qty: float
    placed_at: datetime
    crypto: bool
    client_order_id: str
    stop_price: float | None = None
    limit_price: float | None = None
    bracket: tuple[float, float] | None = None  # (take_profit, stop_loss) for entries
    oco: str | None = None  # siblings cancel each other
    closing: bool = False  # may only reduce a position


@dataclass
class SimPos:
    qty: float  # signed
    avg: float
    crypto: bool


@dataclass
class Sim:
    cash: float
    stock_slip: float  # fraction
    crypto_slip: float
    costs: Costs
    pos: dict[str, SimPos] = field(default_factory=dict)
    orders: dict[str, SimOrder] = field(default_factory=dict)
    fills: list[dict] = field(default_factory=list)  # Alpaca-shaped closed orders
    marks: dict[str, float] = field(default_factory=dict)
    fees: float = 0.0
    _n: int = 0
    version: int = 0  # bumps on every fill (to cache the learning step)

    def new_id(self) -> str:
        self._n += 1
        return f"sim{self._n}"

    def equity(self) -> float:
        return self.cash + sum(p.qty * self.marks.get(s, p.avg) for s, p in self.pos.items())

    def place(self, a: Action, now: datetime) -> None:
        crypto = a.action.startswith("crypto")
        if a.action == "cancel":
            self.cancel(a.order_id)
            return
        if a.action in ("buy", "short"):
            o = SimOrder(
                self.new_id(),
                a.symbol,
                a.side,
                "market",
                float(a.qty),
                now,
                False,
                a.client_order_id,
                bracket=(a.take_profit_limit_price, a.stop_loss_stop_price),
            )
            self.orders[o.id] = o
        elif a.action in ("sell", "cover", "crypto_sell"):
            o = SimOrder(
                self.new_id(),
                a.symbol,
                a.side,
                "market",
                float(a.qty),
                now,
                crypto,
                a.client_order_id,
                closing=True,
            )
            self.orders[o.id] = o
        elif a.action == "crypto_buy":
            o = SimOrder(
                self.new_id(),
                a.symbol,
                "buy",
                "market",
                float(a.qty),
                now,
                True,
                a.client_order_id,
            )
            self.orders[o.id] = o
        elif a.action == "stop":
            self._oco(
                a.symbol,
                a.side,
                float(a.qty),
                a.take_profit_limit_price,
                a.stop_loss_stop_price,
                now,
                False,
            )
        elif a.action == "crypto_stop":
            o = SimOrder(
                self.new_id(),
                a.symbol,
                "sell",
                "stop_limit",
                float(a.qty),
                now,
                True,
                a.client_order_id,
                stop_price=a.stop_price,
                limit_price=a.limit_price,
                closing=True,
            )
            self.orders[o.id] = o

    def _oco(self, sym, side, qty, tp, sl, now, crypto) -> None:
        group = self.new_id()
        for typ, kw in (("limit", {"limit_price": tp}), ("stop", {"stop_price": sl})):
            o = SimOrder(
                self.new_id(),
                sym,
                side,
                typ,
                qty,
                now,
                crypto,
                f"leg-{group}-{typ}",
                oco=group,
                closing=True,
                **kw,
            )
            self.orders[o.id] = o

    def cancel(self, order_id: str | None) -> None:
        o = self.orders.pop(order_id or "", None)
        if o and o.oco:
            for k in [k for k, x in self.orders.items() if x.oco == o.oco]:
                del self.orders[k]

    def _fill(self, o: SimOrder, price: float, at: datetime) -> None:
        p = self.pos.get(o.symbol)
        qty = o.qty
        if o.closing:
            held = abs(p.qty) if p else 0.0
            if held <= 0 or (p.qty > 0) != (o.side == "sell"):
                self.cancel(o.id)  # nothing to close (Alpaca would reject it)
                return
            qty = min(qty, held)
        signed = qty if o.side == "buy" else -qty
        notional = qty * price
        fee = 0.0
        if o.crypto:
            fee = notional * self.costs.crypto_fee_pct / 100
        elif o.side == "sell":
            fee = min(qty * self.costs.stock_taf_per_share, self.costs.stock_taf_cap)
            fee += notional * self.costs.stock_sec_fee_pct / 100
        self.cash -= signed * price + fee
        self.fees += fee
        if p is None or p.qty == 0:
            self.pos[o.symbol] = SimPos(signed, price, o.crypto)
        elif (p.qty > 0) == (signed > 0):
            new = p.qty + signed
            p.avg = (p.avg * abs(p.qty) + price * qty) / abs(new)
            p.qty = new
        else:
            p.qty += signed
            if abs(p.qty) < 1e-9:
                del self.pos[o.symbol]
        self.marks.setdefault(o.symbol, price)
        self.orders.pop(o.id, None)
        if o.oco:
            for k in [k for k, x in self.orders.items() if x.oco == o.oco]:
                del self.orders[k]
        self.fills.append(
            {
                "symbol": o.symbol,
                "side": o.side,
                "type": o.type,
                "filled_qty": str(qty),
                "filled_avg_price": str(price),
                "filled_at": at.isoformat(),
                "client_order_id": o.client_order_id,
            }
        )
        self.version += 1
        if o.bracket:
            tp, sl = o.bracket
            self._oco(o.symbol, "sell" if o.side == "buy" else "buy", qty, tp, sl, at, False)

    def on_bar(
        self, sym: str, bar_start: datetime, o_: float, h: float, l_: float, c: float, crypto: bool
    ) -> None:
        """Fill what this bar would have filled: queued market orders at the open, then stops
        (checked before targets) and take-profits on the bar's range."""
        slip = self.crypto_slip if crypto else self.stock_slip
        mine = [o for o in self.orders.values() if o.symbol == sym and o.placed_at <= bar_start]
        for o in [o for o in mine if o.type == "market"]:
            px = o_ * (1 + slip) if o.side == "buy" else o_ * (1 - slip)
            self._fill(o, px, bar_start)
        for typ in ("stop", "stop_limit", "limit"):
            for o in [
                x
                for x in self.orders.values()
                if x.symbol == sym
                and x.type == typ
                and x.placed_at <= bar_start + (HOUR if crypto else BAR)
            ]:
                if o.id not in self.orders:
                    continue  # an OCO sibling already filled on this bar
                if typ in ("stop", "stop_limit"):
                    if o.side == "sell" and l_ <= o.stop_price:
                        self._fill(o, min(o.stop_price, o_) * (1 - slip), bar_start)
                    elif o.side == "buy" and h >= o.stop_price:
                        self._fill(o, max(o.stop_price, o_) * (1 + slip), bar_start)
                else:
                    if o.side == "sell" and h >= o.limit_price:
                        self._fill(o, max(o.limit_price, o_), bar_start)
                    elif o.side == "buy" and l_ <= o.limit_price:
                        self._fill(o, min(o.limit_price, o_), bar_start)
        self.marks[sym] = c


# ---------- prepared market data ----------


class Market:
    def __init__(self, data: dict):
        self.days: dict[str, dict[date, dict]] = {}  # sym -> day -> arrays
        self.bar_at: dict[str, dict[datetime, tuple]] = {}
        for sym, rows in (data.get("intraday") or {}).items():
            per: dict[date, list] = {}
            idx: dict[datetime, tuple] = {}
            for r in sorted(rows, key=lambda r: r["t"]):
                t = _dt(r["t"])
                bar = (
                    t,
                    float(r["o"]),
                    float(r["h"]),
                    float(r["l"]),
                    float(r["c"]),
                    float(r.get("v") or 0),
                    float(r.get("vw") or r["c"]),
                )
                per.setdefault(t.astimezone(ET).date(), []).append(bar)
                idx[t] = bar
            self.bar_at[sym] = idx
            self.days[sym] = {}
            for d, bars in per.items():
                cum_v, cum_pv, tv = [], [], 0.0
                pv = 0.0
                for b in bars:
                    tv += b[5]
                    pv += b[5] * b[6]
                    cum_v.append(tv)
                    cum_pv.append(pv)
                self.days[sym][d] = {
                    "ends": [b[0] + BAR for b in bars],
                    "bars": bars,
                    "cum_v": cum_v,
                    "cum_pv": cum_pv,
                }
        self.daily: dict[str, pd.DataFrame] = {}
        for sym, rows in (data.get("daily") or {}).items():
            rows = sorted(rows, key=lambda r: r["t"])
            if rows:
                self.daily[sym] = pd.DataFrame(
                    {
                        "open": [float(r["o"]) for r in rows],
                        "high": [float(r["h"]) for r in rows],
                        "low": [float(r["l"]) for r in rows],
                        "close": [float(r["c"]) for r in rows],
                        "volume": [float(r["v"]) for r in rows],
                    },
                    index=[_dt(r["t"]).astimezone(ET).date() for r in rows],
                )
        self.crypto: dict[str, pd.DataFrame] = {}
        self.crypto_at: dict[str, dict[datetime, tuple]] = {}
        # Bar end times per pair. Not in df.attrs: pandas deep-copies attrs into every slice.
        self.crypto_ends: dict[str, list[datetime]] = {}
        for pair, rows in (data.get("crypto") or {}).items():
            rows = sorted(rows, key=lambda r: r["t"])
            if not rows:
                continue
            ts = [_dt(r["t"]) for r in rows]
            df = pd.DataFrame(
                {
                    k: [float(r[c]) for r in rows]
                    for k, c in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"))
                },
                index=[r["t"] for r in rows],
            )
            self.crypto[pair] = df
            self.crypto_at[pair] = {
                t: (float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]))
                for t, r in zip(ts, rows, strict=True)
            }
            self.crypto_ends[pair] = [t + HOUR for t in ts]
        self.assets = {
            s: Asset(
                bool(a.get("tradable", True)),
                bool(a.get("shortable", False)),
                bool(a.get("easy_to_borrow", False)),
            )
            for s, a in (data.get("assets") or {}).items()
        }
        news = sorted(data.get("news") or [], key=lambda a: str(a.get("created_at")))
        self.news = news
        self.news_t = [_dt(a["created_at"]) for a in news]
        self.news_cache: dict = {}
        self.news_ignore: frozenset[str] = frozenset()  # what-if "clean_news"
        self.trading_days = sorted({d for s in self.days.values() for d in s})
        self._daily_cache: dict[tuple[str, date], pd.DataFrame] = {}

    def prior_daily(self, sym: str, d: date) -> pd.DataFrame | None:
        key = (sym, d)
        if key not in self._daily_cache:
            df = self.daily.get(sym)
            self._daily_cache[key] = None if df is None else df[df.index < d].tail(60)
        return self._daily_cache[key]

    def snapshot(self, sym: str, now: datetime) -> Snapshot | None:
        d = now.astimezone(ET).date()
        day = self.days.get(sym, {}).get(d)
        if not day:
            return None
        i = bisect.bisect_right(day["ends"], now)
        if i == 0:
            return None
        prior = self.prior_daily(sym, d)
        if prior is None or prior.empty:
            return None
        bars = day["bars"]
        v, pv = day["cum_v"][i - 1], day["cum_pv"][i - 1]
        return Snapshot(
            last=bars[i - 1][4],
            prev_close=float(prior["close"].iloc[-1]),
            open=bars[0][1],
            vwap=pv / v if v > 0 else bars[i - 1][4],
            volume=v,
        )

    def crypto_bars(self, now: datetime, keep: int = 120) -> dict[str, pd.DataFrame]:
        out = {}
        for pair, df in self.crypto.items():
            i = bisect.bisect_right(self.crypto_ends[pair], now)
            if i:
                out[pair] = df.iloc[max(0, i - keep) : i]
        return out

    def news_scores(self, now: datetime) -> dict[str, NewsScore]:
        lo = bisect.bisect_right(self.news_t, now - NEWS_LOOKBACK)
        hi = bisect.bisect_right(self.news_t, now)
        scored = score_articles(self.news[lo:hi], self.news_cache, self.news_ignore)
        return {
            s.upper(): NewsScore(v["score"], str(v.get("why", ""))[:120]) for s, v in scored.items()
        }


# ---------- the replay ----------


@dataclass(frozen=True)
class Variant:
    """A what-if change to test on the same data (not live rules until moved into the planner).

    flat_overnight   close every stock position at 15:50 ET (crypto keeps trading 24/7)
    no_leveraged     never trade LEVERAGED_ETFS
    only_kinds       open only these signal kinds (learning.KINDS codes), e.g. {"nl"}
    skip_kinds       never open these signal kinds, e.g. {"ml", "ms"}
    cfg_changes      BotConfig fields to change, e.g. (("stop_atr_mult", 1.0),)
    clean_news       ignore news.PRICE_WORDS (words that only describe a price move)
    trend_filter     stock buys only if SPY closed above its 20-day average the day before,
                     shorts only if below (no filter when SPY data is missing)
    """

    name: str = "baseline"
    label: str = "Current rules"
    flat_overnight: bool = False
    no_leveraged: bool = False
    only_kinds: frozenset[str] | None = None
    skip_kinds: frozenset[str] | None = None
    cfg_changes: tuple[tuple[str, Any], ...] = ()
    clean_news: bool = False
    trend_filter: bool = False


WIDE_STOPS = (("stop_atr_mult", 1.0), ("max_stop_pct", 8.0))
# The rules before the owner's 2026-12-01 switch (every signal kind, 3x funds, 0.5x ATR stops).
OLD_RULES = tuple(
    (f, getattr(DEFAULT, f))
    for f in ("stop_atr_mult", "max_stop_pct", "entry_kinds", "skip_leveraged_etfs")
)
MOMENTUM = frozenset({"ml", "ms"})
ONE_A_DAY = (("one_entry_per_day", True),)
NO_ADAPT = (("adapt", False),)
PR61_OFF = (
    ("alloc_ignore_best", 0),
    ("alloc_step_up", 0.0),
    ("reentry_wait_days", 0),
    ("max_per_theme", 0),
)
# Before 2026-12-07 a losing strategy and the loss brakes stopped new trades (now 1/4 size).
PAUSE_STOPS = (("alloc_pause_mult", 0.0), ("soft_risk_brakes", False))
TREND_DAYS = 20


def spy_trend(m: Market, day: date) -> str | None:
    """'up' if SPY's last close before `day` is above its 20-day average, 'down' if below."""
    prior = m.prior_daily("SPY", day)
    if prior is None or len(prior) < TREND_DAYS:
        return None
    closes = prior["close"].tail(TREND_DAYS)
    last, avg = float(closes.iloc[-1]), float(closes.mean())
    return "up" if last > avg else "down" if last < avg else None


VARIANTS = {
    v.name: v
    for v in (
        Variant(),
        # Since 2026-12-01 "baseline" is the live rules (good-news buys, no 3x, wide stops);
        # the what-ifs below change those live rules, except old_rules.
        Variant("old_rules", "Rules before Dec 1, 2026", cfg_changes=OLD_RULES),
        Variant("flat_overnight", "Close all stocks before 4 PM", flat_overnight=True),
        Variant("no_leveraged", "No 3x leveraged funds", no_leveraged=True),
        Variant("news_long_only", "Only good-news buys", only_kinds=frozenset({"nl"})),
        Variant(
            "all_three",
            "All three together",
            flat_overnight=True,
            no_leveraged=True,
            only_kinds=frozenset({"nl"}),
        ),
        # 2026-12-01 ideas from the first backtest (thread "Find ways to make the bot better")
        Variant("wide_stops", "Stops twice as wide", cfg_changes=WIDE_STOPS),
        Variant("no_chase", "No momentum (chasing) trades", skip_kinds=MOMENTUM),
        Variant("clean_news", "Ignore price words in news", clean_news=True),
        Variant("trend_filter", "Trade with the market's trend", trend_filter=True),
        Variant(
            "all_four",
            "All four new ideas together",
            cfg_changes=WIDE_STOPS,
            skip_kinds=MOMENTUM,
            clean_news=True,
            trend_filter=True,
        ),
        # 2026-12-01 combos of what helped in BOTH the tune and the check period of the 12-month run
        Variant(
            "best_mix",
            "No 3x funds + wide stops + no chasing",
            no_leveraged=True,
            cfg_changes=WIDE_STOPS,
            skip_kinds=MOMENTUM,
        ),
        Variant(
            "news_long_wide",
            "Good-news buys + no 3x funds + wide stops",
            no_leveraged=True,
            only_kinds=frozenset({"nl"}),
            cfg_changes=WIDE_STOPS,
        ),
        # 2026-12-01: SLGL was bought, stopped out and re-bought 3 times in one day
        # 2026-12-23: self-adjusting (adapt.py) is part of the live rules; this is without it
        Variant("no_adapt", "Without self-adjusting", cfg_changes=(("adapt", False),)),
        # 2026-12-24: why did the 12-month result fall from +20% (Dec 1-3) to -1%? Everything
        # below runs without self-adjusting, so each one differs from "no_adapt" only as named.
        Variant("dec3_rules", "Rules as of Dec 3", cfg_changes=NO_ADAPT + PAUSE_STOPS + PR61_OFF),
        Variant("no_pr61", "Without the Dec 23 fixes", cfg_changes=NO_ADAPT + PR61_OFF),
        Variant("best_counts", "Best 2 trades count", cfg_changes=NO_ADAPT + PR61_OFF[0:1]),
        Variant("fast_growth", "Size may grow fast", cfg_changes=NO_ADAPT + PR61_OFF[1:2]),
        Variant("no_wait", "No 3-day re-buy wait", cfg_changes=NO_ADAPT + PR61_OFF[2:3]),
        Variant("no_theme", "No one-per-theme limit", cfg_changes=NO_ADAPT + PR61_OFF[3:4]),
        Variant("pause_stops", "A losing strategy stops", cfg_changes=NO_ADAPT + PAUSE_STOPS),
        # The two candidates to put right, tested as they would run live (self-adjusting on)
        Variant("live_best_counts", "Live, best 2 trades count", cfg_changes=PR61_OFF[0:1]),
        Variant("live_ignore_one", "Live, best 1 ignored", cfg_changes=(("alloc_ignore_best", 1),)),
        Variant("one_a_day", "No re-buy of a stock already bought today", cfg_changes=ONE_A_DAY),
        # 2026-12-03: switched-off strategies kept a budget share, so live buys shrank to 1 share
        Variant(
            "old_budget",
            "Budget still shared with switched-off strategies",
            cfg_changes=(("budget_live_only", False),),
        ),
        Variant(
            "old_rules_one_a_day",
            "Old rules + no same-day re-buy",
            cfg_changes=OLD_RULES + ONE_A_DAY,
        ),
    )
}
FLATTEN_AT = (15, 50)


def _apply_variant(
    v: Variant, actions: list[Action], sim: Sim, et: datetime, prefix: str, m: Market
):
    out = []
    trend = spy_trend(m, et.date()) if v.trend_filter else None
    for a in actions:
        if a.action in ("buy", "short", "crypto_buy"):
            kind = (a.client_order_id or "").removeprefix(f"{prefix}-entry-").split("-", 1)[0]
            if v.only_kinds is not None and kind not in v.only_kinds:
                continue
            if v.skip_kinds is not None and kind in v.skip_kinds:
                continue
            if (a.action == "buy" and trend == "down") or (a.action == "short" and trend == "up"):
                continue
            if v.no_leveraged and a.symbol in LEVERAGED_ETFS:
                continue
            if v.flat_overnight and a.action != "crypto_buy" and (et.hour, et.minute) >= FLATTEN_AT:
                continue
        out.append(a)
    if v.flat_overnight and (et.hour, et.minute) >= FLATTEN_AT and et.hour < 16:
        closing = {a.symbol for a in out if a.action in ("sell", "cover")}
        for sym, p in sim.pos.items():
            if p.crypto or sym in closing:
                continue
            for oid in [k for k, o in sim.orders.items() if o.symbol == sym]:
                out.append(Action("cancel", sym, "flatten before the close", order_id=oid))
            long = p.qty > 0
            out.append(
                Action(
                    "sell" if long else "cover",
                    sym,
                    "flatten before the close",
                    side="sell" if long else "buy",
                    qty=abs(p.qty),
                    client_order_id=f"{prefix}-exit-{sym}-{et:%Y%m%d-%H%M}",
                )
            )
    return out


def _session(now: datetime) -> bool:
    et = now.astimezone(ET)
    return et.weekday() < 5 and (9, 35) <= (et.hour, et.minute) < SESSION_CLOSE


def run_backtest(
    data: dict,
    *,
    cfg: BotConfig = DEFAULT,
    step_minutes: int = 5,
    start_equity: float = 100_000.0,
    stock_slippage_bps: float = 5.0,
    crypto_slippage_bps: float = 10.0,
    costs: Costs = Costs(),
    max_candidates: int = 100,
    variant: Variant = Variant(),
    check_from: datetime | None = None,
    log=lambda m: print(m, file=sys.stderr),
) -> dict:
    from app.services.trading.engine import _stock_like

    m = Market(data)
    if variant.clean_news:
        m.news_ignore = PRICE_WORDS
    cfg = replace(
        cfg,
        crypto_pairs=tuple(p for p in cfg.crypto_pairs if p in m.crypto),
        **dict(variant.cfg_changes),
    )
    sim = Sim(start_equity, stock_slippage_bps / 1e4, crypto_slippage_bps / 1e4, costs)
    start, end = _dt(data["start"]), _dt(data["end"])
    t = start.replace(second=0, microsecond=0)
    t -= timedelta(minutes=t.minute % 5)
    trading_days = set(m.trading_days)
    eq_hist: list[tuple[datetime, float]] = []  # daily closes (planner + scorecard)
    curve: list[tuple[datetime, float]] = [(t, start_equity)]
    last_equity = start_equity
    learn_cache: tuple[int, Any] = (-1, None)
    decisions = actions = 0
    skipped_reasons: dict[str, int] = {}
    closed_today: date | None = None
    ad = adapt.Adapt() if cfg.adapt else None
    base_cfg = cfg
    while t <= end:
        et = t.astimezone(ET)
        # 1) the bar that just closed fills / triggers resting orders
        prev = t - BAR
        # sorted(): set order changes between runs (hash seed), and fill order can matter
        for sym in sorted(
            {o.symbol for o in sim.orders.values() if not o.crypto}
            | {s for s, p in sim.pos.items() if not p.crypto}
        ):
            bar = m.bar_at.get(sym, {}).get(prev)
            if bar:
                sim.on_bar(sym, prev, bar[1], bar[2], bar[3], bar[4], crypto=False)
        if t.minute == 0:
            for pair in sorted(
                {o.symbol for o in sim.orders.values() if o.crypto}
                | {s for s, p in sim.pos.items() if p.crypto}
            ):
                bar = m.crypto_at.get(pair, {}).get(t - HOUR)
                if bar:
                    sim.on_bar(pair, t - HOUR, *bar, crypto=True)
        if ad is not None and ad.open:
            bars = {}
            for sym in {r["symbol"] for r in ad.open}:
                bar = m.bar_at.get(sym, {}).get(prev)
                if bar:
                    bars[sym] = [dict(zip(("t", "o", "h", "l", "c"), bar[:5], strict=True))]
            if bars:
                ad.advance(bars, t, cfg)
        # 2) end of a trading day: record the close (planner's daily loss cap / drawdown)
        if (
            (et.hour, et.minute) >= SESSION_CLOSE
            and et.date() in trading_days
            and (closed_today != et.date())
        ):
            closed_today = et.date()
            last_equity = sim.equity()
            eq_hist.append((t, last_equity))
        if t.minute == 0:
            curve.append((t, sim.equity()))
        # 3) decide
        stock_open = _session(t) and et.date() in trading_days
        decide = (stock_open and et.minute % step_minutes == 0) or t.minute == 0
        if decide and t >= start:
            decisions += 1
            if ad is not None and stock_open and et.minute % 15 == 0:
                ad.decide(t, base_cfg)
                cfg = ad.config(base_cfg)
            news = m.news_scores(t)
            snaps, daily = {}, {}
            if stock_open:
                held = [s for s, p in sim.pos.items() if not p.crypto]
                news_syms = [s for s in news if _stock_like(s)]
                cands = list(dict.fromkeys([*news_syms, *DEFAULT_UNIVERSE, *m.days]))
                for sym in cands:
                    if len(snaps) >= max_candidates and sym not in held:
                        continue
                    if variant.no_leveraged and sym in LEVERAGED_ETFS and sym not in held:
                        continue
                    snap = m.snapshot(sym, t)
                    if snap is None:
                        continue
                    if sym not in news_syms and sym not in held:  # engine.screen()
                        prior = m.prior_daily(sym, et.date())
                        dv = float(prior["volume"].iloc[-1] * prior["close"].iloc[-1])
                        if (
                            snap.last < cfg.screener_min_price
                            or dv < cfg.screener_min_dollar_volume
                        ):
                            continue
                    snaps[sym] = snap
                    daily[sym] = m.prior_daily(sym, et.date())
                for sym in held:
                    if sym not in snaps:
                        snap = m.snapshot(sym, t)
                        if snap:
                            snaps[sym], daily[sym] = snap, m.prior_daily(sym, et.date())
                spy = m.prior_daily(MARKET, et.date())
                if spy is not None:  # the planner's theme limit needs the market's own move
                    daily.setdefault(MARKET, spy)
            window = t - timedelta(days=HISTORY_DAYS)
            recent_fills = [f for f in sim.fills if _dt(f["filled_at"]) >= window]
            if learn_cache[0] != sim.version or et.minute == 0:
                # Same as cli.state_from_responses: learning report + strategies.allocate sizes.
                _, learning = learn(
                    recent_fills, cfg.order_prefix, cfg.learn_window, cfg.learn_min_trades
                )
                alloc = strategies.allocate(
                    trades_from_orders(recent_fills, cfg.order_prefix), cfg, t
                )
                learn_cache = (
                    sim.version,
                    ({k: a.mult for k, a in alloc.items()}, learning, strategies.report(alloc)),
                )
            size_mult, learning, allocation = learn_cache[1]
            equity = sim.equity()
            gross_stock = sum(
                abs(p.qty) * sim.marks.get(s, p.avg) for s, p in sim.pos.items() if not p.crypto
            )
            longs = sum(p.qty * sim.marks.get(s, p.avg) for s, p in sim.pos.items() if p.qty > 0)
            shorts = sum(-p.qty * sim.marks.get(s, p.avg) for s, p in sim.pos.items() if p.qty < 0)
            st = State(
                now=t,
                equity=equity,
                last_equity=last_equity,
                buying_power=max(0.0, 2 * equity - gross_stock),
                account_is_paper=True,
                shorting_enabled=True,
                positions=[
                    Position(
                        s,
                        abs(p.qty),
                        p.avg,
                        sim.marks.get(s, p.avg),
                        "long" if p.qty > 0 else "short",
                        "crypto" if p.crypto else "us_equity",
                    )
                    for s, p in sim.pos.items()
                ],
                open_orders=[
                    OpenOrder(
                        o.id, o.symbol, o.side, o.type, o.qty, o.stop_price, o.client_order_id
                    )
                    for o in sim.orders.values()
                ],
                closed_orders=[
                    ClosedOrder(f["symbol"], f["side"], _dt(f["filled_at"]), f["client_order_id"])
                    for f in recent_fills
                ],
                equity_history=[e for d, e in eq_hist if d >= t - timedelta(days=92)],
                snapshots=snaps,
                daily=daily,
                news=news,
                assets=m.assets,
                cash=max(0.0, equity - longs - shorts),
                crypto_bars=m.crypto_bars(t),
                size_mult=size_mult,
                allocation=allocation,
                learning=learning,
                adapt=ad,
            )
            plan = make_plan(st, cfg)
            if ad is not None:
                ad.observe(plan.signals, t, base_cfg)
            plan.actions = _apply_variant(variant, plan.actions, sim, et, cfg.order_prefix, m)
            for a in plan.actions:
                sim.place(a, t)
            actions += len(plan.actions)
            for s in plan.skipped:
                r = str(s.get("reason", ""))
                if "signal OK, but" in r:
                    key = r.split("but", 1)[1].strip()
                    skipped_reasons[key] = skipped_reasons.get(key, 0) + 1
        t += BAR
    curve.append((end, sim.equity()))
    trades = trades_from_orders(sim.fills, cfg.order_prefix)
    spy = []
    if "SPY" in m.daily:
        df = m.daily["SPY"]
        s0, e0 = start.astimezone(ET).date(), end.astimezone(ET).date()
        prior = df[df.index < s0]
        if not prior.empty:
            spy.append((start, float(prior["close"].iloc[-1])))
        spy += [
            (datetime.combine(d, datetime.min.time(), UTC), float(c))
            for d, c in df["close"].items()
            if s0 <= d <= e0
        ]
    card = build(trades, curve, spy, costs, log_rows=100_000)
    card["backtest"] = {
        "variant": variant.name,
        "variant_label": variant.label,
        "decisions": decisions,
        "orders_planned": actions,
        "fills": len(sim.fills),
        "open_positions_at_end": {s: round(p.qty, 6) for s, p in sim.pos.items()},
        "fees_charged": round(sim.fees, 2),
        "stocks_with_data": len(m.days),
        "crypto_pairs": list(cfg.crypto_pairs),
        "news_articles": len(m.news),
        "trading_days": len(m.trading_days),
        "step_minutes": step_minutes,
        "stock_slippage_bps": stock_slippage_bps,
        "crypto_slippage_bps": crypto_slippage_bps,
        "signals_blocked_by": dict(sorted(skipped_reasons.items(), key=lambda kv: -kv[1])[:8]),
    }
    if ad is not None:
        card["backtest"]["adapt"] = {**ad.summary(end, base_cfg), "changes": ad.log}
    card["equity_curve"] = [(d.isoformat(), round(e, 2)) for d, e in curve]
    if check_from is None:  # tune on the first two thirds, check on the last third
        check_from = (start + (end - start) * 2 / 3).replace(hour=0, minute=0, second=0)
    card["backtest"]["check_from"] = check_from.isoformat()
    card["periods"] = period_stats(card, check_from)
    log(f"done: {decisions} decisions, {len(sim.fills)} fills, {len(trades)} trades")
    return card


def _period(trades: list[dict], curve: list[tuple[str, float]]) -> dict:
    pnls = [float(t["pnl"]) for t in trades]
    won, lost = sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)
    eq = [float(e) for _, e in curve]
    return {
        "start": curve[0][0] if curve else None,
        "end": curve[-1][0] if curve else None,
        "return_pct": round((eq[-1] / eq[0] - 1) * 100, 4) if len(eq) >= 2 and eq[0] else 0.0,
        "max_drawdown_pct": round(max_drawdown_pct(eq), 2),
        "trades": len(pnls),
        "win_rate_pct": round(100 * sum(p > 0 for p in pnls) / len(pnls), 1) if pnls else 0,
        "pnl": round(sum(pnls), 2),
        "profit_factor": round(won / lost, 2) if lost > 0 else None,
    }


def period_stats(card: dict, check_from: datetime) -> dict:
    """Split a result into the tune period (before check_from) and the check period (after).

    The first equity point of the check period also ends the tune period, so the two returns chain.
    """
    curve = [(str(d), e) for d, e in card["equity_curve"]]
    check_curve = [(d, e) for d, e in curve if _dt(d) >= check_from]
    tune_curve = [(d, e) for d, e in curve if _dt(d) < check_from] + check_curve[:1]
    trades = card["trade_log"]
    return {
        "tune": _period([t for t in trades if _dt(t["closed_at"]) < check_from], tune_curve),
        "check": _period([t for t in trades if _dt(t["closed_at"]) >= check_from], check_curve),
    }


def report_markdown(card: dict) -> str:
    bt = card["backtest"]
    title = "Backtest of the current strategy"
    if bt.get("variant", "baseline") != "baseline":
        title = f"Backtest what-if: {bt['variant_label']}"
    md = to_markdown(card, title)
    extra = [
        "### Backtest details",
        "",
        f"- {bt['trading_days']} stock trading days, {bt['stocks_with_data']} stocks with data, "
        f"crypto pairs: {', '.join(bt['crypto_pairs']) or 'none'}",
        f"- {bt['news_articles']} news articles replayed; a decision every {bt['step_minutes']} "
        "min in market hours, hourly for crypto",
        f"- Slippage {bt['stock_slippage_bps']:g} bps stocks / {bt['crypto_slippage_bps']:g} bps "
        f"crypto per fill; fees charged {_m(bt['fees_charged'])}",
        f"- Still open at the end (not counted as trades): "
        f"{', '.join(bt['open_positions_at_end']) or 'none'}",
    ]
    if bt["signals_blocked_by"]:
        extra.append(
            "- Signals the risk rules blocked: "
            + "; ".join(f"{k} ({v}x)" for k, v in bt["signals_blocked_by"].items())
        )
    if bt.get("adapt"):
        extra += ["", "### What the bot changed by itself", ""]
        extra += [
            f"- Practice, {k}: {p['practice_trades']} trades on {p['days']} days, "
            f"average {p['avg_r']:+.2f} R"
            for k, p in bt["adapt"]["practice"].items()
        ]
        extra += [
            f"- {c['at'][:10]}: {c['what']} ({c['why']})" for c in bt["adapt"]["changes"]
        ] or ["- No changes"]
    extra += [
        "",
        "Backtests are optimistic (hand-picked universe, every run on time, no partial fills). "
        "A good result means 'worth paper trading', not 'proven'.",
        "",
    ]
    return md + "\n" + "\n".join(extra)


def _m(x: float) -> str:
    return f"${x:,.2f}"


_DATA: dict = {}
_ARGS: Any = None


def _run_one(name: str) -> dict:
    return run_backtest(
        _DATA,
        cfg=LIVE,  # the rules the automatic runner trades with
        step_minutes=_ARGS.step,
        stock_slippage_bps=_ARGS.stock_slippage_bps,
        crypto_slippage_bps=_ARGS.crypto_slippage_bps,
        variant=VARIANTS[name],
        check_from=(
            datetime.fromisoformat(_ARGS.check_from).replace(tzinfo=ET).astimezone(UTC)
            if _ARGS.check_from
            else None
        ),
    )


def comparison_markdown(cards: list[dict]) -> str:
    L = [
        "## Backtest comparison (same data, same costs)",
        "",
        "| What-if | Return | vs SPY | Max drawdown | Trades | Win rate | Avg win / loss "
        "| Profit factor |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in cards:
        spy = c["spy_return_pct"]
        pf = "n/a" if c["profit_factor"] is None else c["profit_factor"]
        L.append(
            f"| {c['backtest']['variant_label']} | {c['return_pct']:+.2f}% | "
            + (f"{spy:+.2f}%" if spy is not None else "n/a")
            + f" | {c['max_drawdown_pct']:.1f}% | {c['trades']} | {c['win_rate_pct']:g}% | "
            f"{_m(c['avg_win'])} / {_m(abs(c['avg_loss']))} | {pf} |"
        )
    withp = [c for c in cards if c.get("periods")]
    if withp:
        cf = withp[0]["backtest"]["check_from"][:10]
        for key, title in (
            ("tune", f"Tune period (before {cf})"),
            ("check", f"Check period (from {cf}): an idea only counts if it also helps here"),
        ):
            L += [
                "",
                f"### {title}",
                "",
                "| What-if | Return | Max drawdown | Trades | Win rate | P&L | Profit factor |",
                "|---|---|---|---|---|---|---|",
            ]
            for c in withp:
                p = c["periods"][key]
                pf = "n/a" if p["profit_factor"] is None else p["profit_factor"]
                L.append(
                    f"| {c['backtest']['variant_label']} | {p['return_pct']:+.2f}% | "
                    f"{p['max_drawdown_pct']:.1f}% | {p['trades']} | {p['win_rate_pct']:g}% | "
                    f"{_m(p['pnl'])} | {pf} |"
                )
    return "\n".join(L) + "\n"


def compare_folder(folder: Path) -> str | None:
    """Comparison table from every report.json under `folder` (one per what-if job)."""
    order = list(VARIANTS)
    cards = [json.loads(f.read_text()) for f in sorted(folder.rglob("report.json"))]
    if not cards:
        return None
    cards.sort(
        key=lambda c: (
            order.index(c["backtest"]["variant"]) if c["backtest"]["variant"] in order else 99
        )
    )
    return comparison_markdown(cards)


def _write_outputs(card: dict, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(report_markdown(card))
    (out / "report.json").write_text(json.dumps(card, indent=2, default=str))
    cols = [
        "closed_at",
        "opened_at",
        "symbol",
        "side",
        "reason",
        "qty",
        "entry_price",
        "exit_price",
        "exit_how",
        "fees",
        "pnl",
        "ret_pct",
    ]
    with (out / "trades.csv").open("w") as fh:
        fh.write(",".join(cols) + "\n")
        for r in card["trade_log"]:
            fh.write(",".join(str(r.get(c, "")) for c in cols) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay history through the current strategy")
    ap.add_argument("--days", type=int, default=60, help="Calendar days to replay (to yesterday)")
    ap.add_argument("--end", help="Last day to replay, YYYY-MM-DD (default: yesterday)")
    ap.add_argument("--step", type=int, default=5, help="Minutes between decisions (5, 10, 15...)")
    ap.add_argument("--stock-slippage-bps", type=float, default=5.0)
    ap.add_argument("--crypto-slippage-bps", type=float, default=10.0)
    ap.add_argument("--no-stocks", action="store_true")
    ap.add_argument("--no-crypto", action="store_true")
    ap.add_argument("--data", help="Use data saved earlier with --save-data (no download)")
    ap.add_argument("--save-data", help="Save the downloaded data here (JSON)")
    ap.add_argument(
        "--download-only", action="store_true", help="Only download (needs --save-data)"
    )
    ap.add_argument(
        "--check-from", help="First day of the check period, YYYY-MM-DD (default: last third)"
    )
    ap.add_argument("--compare", help="Print one comparison of every report.json in this folder")
    ap.add_argument("--out", default="backtest-out", help="Folder for report.md / report.json")
    ap.add_argument(
        "--variants",
        default="baseline",
        help="Comma-separated what-ifs on the same data, or 'all': " + ", ".join(VARIANTS),
    )
    args = ap.parse_args(argv)
    if args.compare:
        md = compare_folder(Path(args.compare))
        if md is None:
            print(f"No report.json found under {args.compare}")
            return 2
        (Path(args.compare) / "comparison.md").write_text(md)
        print(md)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(md + "\n")
        return 0
    if args.download_only and not args.save_data:
        print("--download-only needs --save-data")
        return 2
    names = list(VARIANTS) if args.variants == "all" else args.variants.split(",")
    unknown = [n for n in names if n not in VARIANTS]
    if unknown:
        print(f"Unknown variant(s): {', '.join(unknown)}. Choose from {', '.join(VARIANTS)}.")
        return 2
    if args.step % 5 or args.step <= 0:
        print("--step must be a multiple of 5 minutes")
        return 2
    if args.data:
        data = json.loads(Path(args.data).read_text())
    else:
        from app.services.trading.engine import EngineError, PaperBroker, data_feed

        last = (
            date.fromisoformat(args.end)
            if args.end
            else (datetime.now(ET) - timedelta(days=1)).date()
        )
        end = datetime(last.year, last.month, last.day, 23, 59, tzinfo=ET).astimezone(UTC)
        start = (end - timedelta(days=args.days)).replace(hour=0, minute=0)
        try:
            b = PaperBroker(
                os.environ.get("ALPACA_API_KEY_ID", ""), os.environ.get("ALPACA_API_SECRET_KEY", "")
            )
            try:
                data = fetch_data(
                    b,
                    start,
                    end,
                    stocks=not args.no_stocks,
                    crypto=not args.no_crypto,
                    feed=data_feed(),
                )
            finally:
                b.close()
        except EngineError as exc:
            print(f"Backtest failed: {exc}")
            return 2
        if args.save_data:
            Path(args.save_data).parent.mkdir(parents=True, exist_ok=True)
            Path(args.save_data).write_text(json.dumps(data))
        if args.download_only:
            print(f"Saved data to {args.save_data}")
            return 0
    global _DATA, _ARGS
    _DATA, _ARGS = data, args
    if len(names) == 1:
        cards = [_run_one(names[0])]
    else:
        import multiprocessing as mp

        with mp.get_context("fork").Pool(min(len(names), os.cpu_count() or 1)) as pool:
            cards = pool.map(_run_one, names)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    parts = []
    if len(cards) > 1:
        parts.append(comparison_markdown(cards))
    for card in cards:
        sub = out if len(cards) == 1 else out / card["backtest"]["variant"]
        _write_outputs(card, sub)
        parts.append(report_markdown(card))
    md = "\n\n".join(parts)
    (out / "summary.md").write_text(md)
    print(md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(md + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
