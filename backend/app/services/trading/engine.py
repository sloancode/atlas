"""Automatic runner: scan the market, score the news, plan, and place the orders. PAPER ONLY.

Runs every 5 minutes from GitHub Actions (.github/workflows/bot.yml), or by hand:

    cd backend && ALPACA_API_KEY_ID=... ALPACA_API_SECRET_KEY=... \\
        uv run python -m app.services.trading.engine --paper [--dry-run]

It uses the same planner as everything else (planner.py / crypto.py), so the rules and risk
limits are identical; only the news read differs (keyword scoring in news.py instead of
Claude). It talks only to Alpaca's paper trading host and the market-data host, refuses any
account whose number doesn't start with "PA", and never logs the keys.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from app.core.config import ALPACA_DATA_BASE_URL, ALPACA_PAPER_BASE_URL
from app.services.trading import adapt, analyst, edgar, prediction, regime, rss, vault
from app.services.trading.cli import parse_daily, state_from_responses
from app.services.trading.config import DEFAULT, LIVE, BotConfig
from app.services.trading.news import score_articles
from app.services.trading.planner import ET, MARKET, Action, PlannerError, make_plan

ALLOWED_HOSTS = (ALPACA_PAPER_BASE_URL, ALPACA_DATA_BASE_URL)
MAX_CANDIDATES = 100  # stocks scanned per run (one snapshot call, one daily-bars page)
NEWS_LOOKBACK_MINUTES = 60
# Alpaca's free plan allows ~200 requests a minute. On HTTP 429 wait and try again this many times.
RATE_LIMIT_WAITS = (2.0, 5.0)
# Crypto strategy codes (learning.KINDS). When none of them may open trades, the bot only needs
# bars for coins it holds and for the prediction-market price model, not the whole crypto list.
CRYPTO_KINDS = frozenset({"cb", "cn"})
NEWS_MAX_PAGES = 10  # Alpaca returns at most 50 articles per page
FEEDS = ("iex", "sip", "delayed_sip")


def data_feed() -> str:
    """ALPACA_DATA_FEED (default iex, the free feed); sip needs Algo Trader Plus."""
    feed = os.environ.get("ALPACA_DATA_FEED", "iex").strip().lower() or "iex"
    if feed not in FEEDS:
        raise EngineError(f"ALPACA_DATA_FEED must be one of {', '.join(FEEDS)}.")
    return feed


MAX_ROUNDS = 3  # plan -> place -> re-plan after fills


class EngineError(RuntimeError):
    pass


class PaperBroker:
    """Minimal Alpaca client for the runner. Paper trading host + data host only."""

    def __init__(
        self,
        key: str,
        secret: str,
        transport: httpx.BaseTransport | None = None,
        waits: tuple[float, ...] = RATE_LIMIT_WAITS,
        sleep=time.sleep,
    ):
        if not key or not secret:
            raise EngineError("Set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY (paper keys).")
        self._http = httpx.Client(
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=30.0,
            transport=transport,
        )
        self._waits = waits
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    def _req(self, method: str, base: str, path: str, **kw) -> httpx.Response:
        if base not in ALLOWED_HOSTS:
            raise EngineError("Refusing to call a non-paper Alpaca host.")
        for wait in (*self._waits, None):
            try:
                resp = self._http.request(method, f"{base}{path}", **kw)
            except httpx.HTTPError as exc:
                raise EngineError(f"Alpaca network error: {type(exc).__name__}") from None
            if resp.status_code != 429 or wait is None:
                break
            try:  # Alpaca may say how long to wait; never wait more than 10 s inside a cycle
                wait = min(max(float(resp.headers.get("retry-after", wait)), wait), 10.0)
            except ValueError:
                pass
            self._sleep(wait)
        # 401 is always the keys. A 403 on an order (POST/DELETE) is Alpaca refusing that one
        # order (say, shares reserved by another order): submit()/cancel() report it and the
        # rest of the cycle goes on. A 403 on reading data stops the cycle.
        if resp.status_code == 401 or (resp.status_code == 403 and method == "GET"):
            try:
                why = str(resp.json().get("message") or "")[:120]
            except ValueError:
                why = (resp.text or "")[:120]
            what = (
                "rejected the keys (they must be PAPER keys)"
                if resp.status_code == 401
                else ("refused this request (HTTP 403)")
            )
            raise EngineError(
                f"Alpaca {what}: {method} {path}" + (f" said {why!r}" if why else "") + "."
            )
        return resp

    def get(self, base: str, path: str, params: dict | None = None) -> Any:
        resp = self._req("GET", base, path, params=params)
        if resp.status_code >= 400:
            raise EngineError(f"Alpaca GET {path} failed (HTTP {resp.status_code}).")
        return resp.json()

    def paged(self, path: str, params: dict, key: str = "bars") -> dict[str, list]:
        out: dict[str, list] = {}
        params = dict(params)
        for _ in range(20):
            data = self.get(ALPACA_DATA_BASE_URL, path, params)
            for sym, rows in (data.get(key) or {}).items():
                out.setdefault(sym, []).extend(rows)
            if not data.get("next_page_token"):
                break
            params["page_token"] = data["next_page_token"]
        return out

    def news(self, start: datetime, max_pages: int = NEWS_MAX_PAGES) -> list[dict]:
        """Every article since `start` (newest first), following next_page_token."""
        out: list[dict] = []
        params: dict = {"start": start.isoformat(), "limit": 50, "sort": "desc"}
        for _ in range(max_pages):
            data = self.get(ALPACA_DATA_BASE_URL, "/v1beta1/news", params)
            out.extend(data.get("news") or [])
            if not data.get("next_page_token"):
                break
            params["page_token"] = data["next_page_token"]
        return out

    def account(self) -> dict:
        acct = self.get(ALPACA_PAPER_BASE_URL, "/v2/account")
        if not str(acct.get("account_number", "")).upper().startswith("PA"):
            raise EngineError("These keys are not for a paper account; refusing to trade.")
        return acct

    def submit(self, payload: dict) -> tuple[bool, str]:
        resp = self._req("POST", ALPACA_PAPER_BASE_URL, "/v2/orders", json=payload)
        if resp.status_code < 300:
            body = resp.json()
            return True, f"{body.get('status')} (id {body.get('id')})"
        text = resp.text[:200]
        if resp.status_code == 422 and "client_order_id" in text:
            return True, "already placed (same client_order_id)"
        return False, f"HTTP {resp.status_code}: {text}"

    def cancel(self, order_id: str) -> tuple[bool, str]:
        resp = self._req("DELETE", ALPACA_PAPER_BASE_URL, f"/v2/orders/{order_id}")
        if resp.status_code < 300 or resp.status_code in (404, 422):
            return True, "canceled" if resp.status_code < 300 else "already closed"
        return False, f"HTTP {resp.status_code}"


# ---------- data gathering ----------


def closed_orders(b: PaperBroker, now: datetime, days: int = 60) -> list[dict]:
    """Closed orders of the last `days` days (oldest first), for the limits and learning.

    Pages newest-first with `until`. Alpaca can return far fewer than `limit` rows on a page
    that is not the last one (its status filter runs after its own row cap), so a short page
    does not mean "done": the old oldest-first loop stopped there and silently lost days of
    fills, which froze the strategy scorecard. Stop only on an empty page or one that adds
    nothing new.
    """
    after = (now - timedelta(days=days)).isoformat()
    seen: dict = {}
    until: str | None = None

    def key(o: dict):
        return o.get("id") or (o.get("client_order_id"), o.get("symbol"), o.get("submitted_at"))

    for _ in range(40):
        params = {
            "status": "closed",
            "limit": 500,
            "after": after,
            "direction": "desc",
            "nested": "true",
        }
        if until:
            params["until"] = until
        page = b.get(ALPACA_PAPER_BASE_URL, "/v2/orders", params)
        if not isinstance(page, list):
            break
        new = [o for o in page if key(o) not in seen]
        if not new:
            break
        for o in new:
            seen[key(o)] = o
        oldest = min(str(o.get("submitted_at") or "") for o in page)
        if not oldest or oldest == until:
            break
        until = oldest
    return sorted(seen.values(), key=lambda o: str(o.get("submitted_at") or ""))


def broker_state(b: PaperBroker, now: datetime) -> dict:
    """Account, positions and orders. Prediction-market contracts (prediction.py) go into
    their own event_* keys so the stock and crypto rules never see or touch them."""
    out = {
        "account": b.account(),
        "positions": b.get(ALPACA_PAPER_BASE_URL, "/v2/positions"),
        "open_orders": b.get(
            ALPACA_PAPER_BASE_URL, "/v2/orders", {"status": "open", "limit": 500, "nested": "true"}
        ),
        "closed_orders": closed_orders(b, now),
        "history": b.get(
            ALPACA_PAPER_BASE_URL,
            "/v2/account/portfolio/history",
            {"period": "3M", "timeframe": "1D"},
        ),
    }
    for key in ("positions", "open_orders", "closed_orders"):
        rows = out[key] if isinstance(out[key], list) else []
        out[f"event_{key}"] = [r for r in rows if prediction.is_event(r)]
        out[key] = [r for r in rows if not prediction.is_event(r)]
    return out


_PLAIN = re.compile(r"^[A-Z]{1,5}$")


def _stock_like(sym: str) -> bool:
    # Skip warrants/units/rights (5-letter symbols ending in W, U or R) and odd tickers.
    return bool(_PLAIN.match(sym)) and not (len(sym) == 5 and sym[-1] in "WUR")


def pick_candidates(
    actives: dict, movers: dict, news_syms: list[str], held: list[str]
) -> list[str]:
    """News symbols first (a news trade needs its symbol scanned), then actives and movers."""
    seen: list[str] = []

    def add(sym: str) -> None:
        if sym and _stock_like(sym) and sym not in seen:
            seen.append(sym)

    for sym in news_syms:
        add(sym)
    for row in actives.get("most_actives") or []:
        add(row.get("symbol", ""))
    for row in (movers.get("gainers") or []) + (movers.get("losers") or []):
        if float(row.get("price") or 0) >= DEFAULT.min_price:
            add(row.get("symbol", ""))
    picked = seen[:MAX_CANDIDATES]
    return picked + [s for s in held if _stock_like(s) and s not in picked]


def drawdown_reset_date() -> date | None:
    """ATLAS_DRAWDOWN_RESET_DATE=YYYY-MM-DD: the owner reviewed a drawdown pause on that day."""
    raw = os.environ.get("ATLAS_DRAWDOWN_RESET_DATE", "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise EngineError("ATLAS_DRAWDOWN_RESET_DATE must look like 2026-12-01.") from None


def merge_scores(*sources: dict[str, dict]) -> dict[str, dict]:
    """Add the -2..+2 scores per symbol across sources (clamped); keep the strongest 'why'."""
    total: dict[str, int] = {}
    why: dict[str, tuple[int, str]] = {}
    for src in sources:
        for sym, v in src.items():
            total[sym] = total.get(sym, 0) + int(v["score"])
            if abs(v["score"]) > why.get(sym, (0, ""))[0]:
                why[sym] = (abs(v["score"]), v.get("why", ""))
    return {sym: {"score": max(-2, min(2, t)), "why": why[sym][1]} for sym, t in total.items() if t}


def collect_news(b: PaperBroker, now: datetime, log=None) -> tuple[list[dict], dict, dict]:
    """(raw Alpaca articles, merged {SYMBOL: score}, per-source status for the report).

    Each source returns the news.py shape {SYMBOL: {"score": -2..2, "why": str}}. To add a
    source (e.g. X posts later), fetch + score it here, append it to `scored`, and wrap it
    in try/except like EDGAR so a broken source never stops the run.
    """
    log = log or (lambda msg: print(msg, file=sys.stderr))
    since = now - timedelta(minutes=NEWS_LOOKBACK_MINUTES)
    articles = b.news(since)
    alpaca = score_articles(articles)
    scored, status = [alpaca], {"alpaca": f"{len(articles)} articles, {len(alpaca)} scored"}
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if not ua:
        status["sec_edgar"] = "skipped (set SEC_USER_AGENT to 'name email' to enable)"
    else:
        try:
            sec = edgar.fetch_scores(ua, since)
            scored.append(sec)
            status["sec_edgar"] = f"{len(sec)} scored"
        except (edgar.EdgarError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            status["sec_edgar"] = f"error, skipped: {exc}"
            log(f"SEC EDGAR skipped: {exc}")
    # Future source (X news/leads) plugs in here, same shape, same fail-soft pattern.
    return articles, merge_scores(*scored), status


def add_feed_news(
    data: dict, alpaca_articles: list[dict], now: datetime, held: list[str], cands: list[str]
) -> None:
    """Ask the free per-ticker feeds (rss.py) about held stocks and the scanned candidates that
    Alpaca had no scored news for, and add what they find to data["news"]. Never raises."""
    want = [s for s in dict.fromkeys([*held, *cands]) if s not in data["news"]]
    since = now - timedelta(minutes=NEWS_LOOKBACK_MINUTES)
    seen = {str(a.get("headline") or "") for a in alpaca_articles}
    try:
        scores, status, headlines = rss.fetch_scores(want, since, seen)
    except Exception as exc:  # noqa: BLE001 - optional source: a failure never stops the run
        data["news_sources"]["rss"] = f"error, skipped: {exc}"
        return
    data["news_sources"].update(status)
    data["feed_headlines"] = headlines
    data["news"] = merge_scores(data["news"], scores)


def _crypto_bars(b: PaperBroker, pairs, now: datetime) -> dict[str, list]:
    return b.paged(
        "/v1beta3/crypto/us/bars",
        {
            "symbols": ",".join(pairs),
            "timeframe": "1Hour",
            "start": (now - timedelta(days=4)).isoformat(),
            "limit": 10000,
        },
    )


def dollar_volume_24h(rows: list[dict], now: datetime) -> float:
    """Sum of volume x price over the last 24 closed hourly bars."""
    closed = [
        r
        for r in sorted(rows, key=lambda r: r["t"])
        if datetime.fromisoformat(str(r["t"]).replace("Z", "+00:00")) + timedelta(hours=1) <= now
    ][-24:]
    return sum(float(r.get("v") or 0) * float(r.get("vw") or r.get("c") or 0) for r in closed)


def prediction_pairs() -> tuple[str, ...]:
    """Coins the prediction-market price model reads (prediction.CRYPTO_SERIES)."""
    return tuple(sorted(set(prediction.CRYPTO_SERIES.values())))


def crypto_universe(
    b: PaperBroker, now: datetime, cfg: BotConfig, held: list[str]
) -> tuple[tuple[str, ...], dict[str, list], str]:
    """(pairs to trade, their hourly bars, note). Held coins are always kept so they're managed.

    Alpaca crypto is spot, long-only; the planner still only sends market / stop_limit orders
    (simple class), so new pairs need nothing else. Falls back to cfg.crypto_pairs on error.
    """

    def norm(s: str) -> str:
        return s.replace("/", "").upper()

    def fallback(note: str):
        pairs = tuple(dict.fromkeys([*cfg.crypto_pairs, *held_pairs(cfg.crypto_pairs)]))
        return pairs, _crypto_bars(b, pairs, now), note

    def held_pairs(known) -> list[str]:
        by_norm = {norm(p): p for p in known}
        out = []
        for h in held:
            if norm(h) in by_norm:
                out.append(by_norm[norm(h)])
            elif norm(h).endswith("USD"):
                out.append(f"{norm(h)[:-3]}/USD")
        return out

    if cfg.entry_kinds is not None and not (cfg.entry_kinds & CRYPTO_KINDS):
        # No crypto entries allowed (config.LIVE): skip the asset list and the all-coin download
        # every cycle. Keep held coins (stops and exits) and the prediction model's coins.
        pairs = tuple(dict.fromkeys([*held_pairs(cfg.crypto_pairs), *prediction_pairs()]))
        return pairs, _crypto_bars(b, pairs, now), "held and prediction coins only"
    if not cfg.crypto_discover:
        return fallback("fixed list (crypto_discover off)")
    try:
        assets = b.get(
            ALPACA_PAPER_BASE_URL, "/v2/assets", {"asset_class": "crypto", "status": "active"}
        )
        found = sorted(
            {
                a["symbol"]
                for a in assets or []
                if a.get("tradable") and str(a.get("symbol", "")).endswith("/USD")
            }
        )
        if not found:
            return fallback("fixed list (no tradable USD pairs listed)")
        keep = list(dict.fromkeys([*found, *held_pairs(found)]))
        bars = _crypto_bars(b, keep, now)
    except EngineError as exc:
        return fallback(f"fixed list (discovery failed: {exc})")
    liquid = sorted(
        (
            p
            for p in found
            if dollar_volume_24h(bars.get(p, []), now) >= cfg.crypto_min_24h_dollar_volume
        ),
        key=lambda p: dollar_volume_24h(bars.get(p, []), now),
        reverse=True,
    )[: cfg.crypto_max_pairs]
    # The fixed core list always stays in: Alpaca's own crypto venue is thin, so few coins pass
    # the floor, and discovery should add coins, never shrink the list the bot already trades.
    core = [p for p in cfg.crypto_pairs if p in found]
    pairs = tuple(dict.fromkeys([*liquid, *core, *held_pairs(found)]))
    if not pairs:
        return fallback("fixed list (no pair passed the liquidity floor)")
    note = (
        f"{len(liquid)} of {len(found)} tradable USD pairs passed the liquidity floor; "
        f"{len(pairs)} traded with the core list"
    )
    return pairs, {p: bars.get(p, []) for p in pairs}, note


def screen(snaps: dict, keep: set[str], cfg: BotConfig) -> tuple[dict, list[dict]]:
    """Drop screener/mover picks (not news or held symbols) that are cheap or thin."""
    out, dropped = {}, []
    for sym, s in snaps.items():
        if sym not in keep:
            s = s or {}
            price = float(
                (s.get("latestTrade") or {}).get("p") or (s.get("dailyBar") or {}).get("c") or 0
            )
            prev = s.get("prevDailyBar") or {}
            dv = float(prev.get("v") or 0) * float(prev.get("c") or 0)
            if price < cfg.screener_min_price:
                dropped.append(
                    {"symbol": sym, "reason": f"screener: under ${cfg.screener_min_price:g}"}
                )
                continue
            if dv < cfg.screener_min_dollar_volume:
                dropped.append({"symbol": sym, "reason": "screener: too thin yesterday"})
                continue
        out[sym] = s
    return out, dropped


def market_regime(b: PaperBroker, now: datetime) -> dict:
    """Market health (regime.py) from SPY/QQQ/sector ETF daily bars, cached for the day.
    Read-only context for the analyst; any failure just leaves it out."""
    today = now.astimezone(ET).date()
    cache = analyst.state_dir() / "regime.json"
    try:
        saved = json.loads(cache.read_text())
        if saved.get("date") == str(today) and saved.get("regime"):
            return saved["regime"]
    except (OSError, ValueError, AttributeError):
        pass
    try:
        bars = b.paged(
            "/v2/stocks/bars",
            {
                "symbols": ",".join(regime.REGIME_SYMBOLS),
                "timeframe": "1Day",
                "feed": data_feed(),
                "adjustment": "all",
                "limit": 10000,
                "start": (now - timedelta(days=regime.LOOKBACK_CALENDAR_DAYS)).strftime("%Y-%m-%d"),
            },
        )
        result = regime.assess(parse_daily({"bars": bars}, today))
    except Exception as exc:  # noqa: BLE001 - optional context, never blocks trading
        return {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
    if result:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"date": str(today), "regime": result}))
        except OSError:
            pass
    return result


def gather(b: PaperBroker, now: datetime, cfg: BotConfig) -> dict:
    data = broker_state(b, now)
    clock = b.get(ALPACA_PAPER_BASE_URL, "/v2/clock")
    feed = data_feed()
    news, data["news"], data["news_sources"] = collect_news(b, now)
    data["articles"] = news
    held_crypto = [p["symbol"] for p in data["positions"] if p.get("asset_class") == "crypto"]
    pairs, bars, data["crypto_universe"] = crypto_universe(b, now, cfg, held_crypto)
    data["crypto_pairs"] = pairs
    data["crypto_bars"] = {"bars": bars}
    data["market_open"] = bool(clock.get("is_open"))
    data["market_regime"] = market_regime(b, now)
    if not data["market_open"]:
        return data
    held = [p["symbol"] for p in data["positions"] if p.get("asset_class") != "crypto"]
    # Only symbols whose news actually scored; neutral headlines don't need a scan slot.
    news_syms = [s for s in data["news"] if "/" not in s and not s.endswith("USD")]
    cands = pick_candidates(
        b.get(ALPACA_DATA_BASE_URL, "/v1beta1/screener/stocks/most-actives", {"top": 50}),
        b.get(ALPACA_DATA_BASE_URL, "/v1beta1/screener/stocks/movers", {"top": 50}),
        news_syms,
        held,
    )
    data["candidates"] = cands
    if not cands:
        return data
    snaps = b.get(
        ALPACA_DATA_BASE_URL, "/v2/stocks/snapshots", {"symbols": ",".join(cands), "feed": feed}
    )
    snaps, data["screened_out"] = screen(snaps, set(news_syms) | set(held), cfg)
    cands = [c for c in cands if c in snaps]
    data["snapshots"] = snaps
    add_feed_news(data, news, now, held, cands)
    if not cands:
        data["assets"] = []
        return data
    data["daily"] = {
        "bars": b.paged(
            "/v2/stocks/bars",
            {
                # SPY too: the planner's theme limit takes the market's move out of each stock's
                "symbols": ",".join(dict.fromkeys([*cands, MARKET])),
                "timeframe": "1Day",
                "feed": feed,
                "adjustment": "all",
                "limit": 10000,
                "start": (now - timedelta(days=45)).strftime("%Y-%m-%d"),
            },
        )
    }
    # Borrow info only where a short could trigger: bad news or down >= the gap threshold.
    assets = []
    for sym, s in snaps.items():
        day, prev = (s or {}).get("dailyBar"), (s or {}).get("prevDailyBar")
        down = day and prev and prev.get("c") and (day["c"] / prev["c"] - 1) * 100 <= -cfg.gap_pct
        if down or data["news"].get(sym, {}).get("score", 0) < 0:
            try:
                assets.append(b.get(ALPACA_PAPER_BASE_URL, f"/v2/assets/{sym}"))
            except EngineError:
                pass
    data["assets"] = assets
    return data


# ---------- orders ----------


def _num(x: float) -> str:
    return f"{x:.9f}".rstrip("0").rstrip(".") if isinstance(x, float) else str(x)


def payload_for(a: Action) -> dict | None:
    """Alpaca order body for one planner action (None for cancels)."""
    base = {"symbol": a.symbol, "side": a.side, "client_order_id": a.client_order_id}
    if a.qty is not None:
        base["qty"] = _num(a.qty)
    if a.action in ("buy", "short"):
        return {
            **base,
            "type": "market",
            "time_in_force": "gtc",
            "order_class": "bracket",
            "take_profit": {"limit_price": _num(a.take_profit_limit_price)},
            "stop_loss": {"stop_price": _num(a.stop_loss_stop_price)},
        }
    if a.action in ("sell", "cover"):
        return {**base, "type": "market", "time_in_force": "day"}
    if a.action == "stop":
        return {
            **base,
            "type": "limit",
            "time_in_force": "gtc",
            "order_class": "oco",
            "take_profit": {"limit_price": _num(a.take_profit_limit_price)},
            "stop_loss": {"stop_price": _num(a.stop_loss_stop_price)},
        }
    if a.action in ("crypto_buy", "crypto_sell"):
        return {**base, "type": "market", "time_in_force": "gtc"}
    if a.action == "crypto_stop":
        return {
            **base,
            "type": "stop_limit",
            "time_in_force": "gtc",
            "stop_price": _num(a.stop_price),
            "limit_price": _num(a.limit_price),
        }
    return None


def execute(b: PaperBroker, actions: list[Action]) -> list[dict]:
    results = []
    for a in actions:
        if a.action == "cancel":
            ok, msg = b.cancel(a.order_id)
        else:
            body = payload_for(a)
            if body is None:
                ok, msg = False, f"unknown action {a.action}"
            else:
                ok, msg = b.submit(body)
        results.append(
            {
                "action": a.action,
                "symbol": a.symbol,
                "qty": a.qty,
                "ok": ok,
                "result": msg,
                "reason": a.reason,
            }
        )
    return results


# ---------- one run ----------


def check_with_analyst(
    plan,
    data: dict,
    state,
    now: datetime,
    prev,
    advise_only: bool = False,
    reject_mult: float = 0.0,
):
    """First round with new entries: Claude reviews them (analyst.py). Later rounds reuse that
    answer; entries it never saw are held back for the next run so nothing skips review."""
    entries = [a for a in plan.actions if a.action in analyst.ENTRY_ACTIONS]
    if not entries:
        return prev
    if prev is None:
        prev = analyst.review(plan.actions, data, state, now)
    elif prev.status.startswith("reviewed"):
        unseen = [a for a in entries if a.symbol not in prev.decisions]
        for a in unseen:
            plan.skipped.append({"symbol": a.symbol, "reason": "analyst reviews it next run"})
        plan.actions = [a for a in plan.actions if a not in unseen]
    plan.actions = analyst.apply(plan.actions, prev, plan.skipped, advise_only, reject_mult)
    return prev


def practice_bars(b: PaperBroker, symbols: list[str], start: datetime, end: datetime) -> dict:
    """5-minute bars for the open practice trades (adapt.py)."""
    return b.paged(
        "/v2/stocks/bars",
        {
            "symbols": ",".join(symbols),
            "timeframe": "5Min",
            "feed": data_feed(),
            "adjustment": "raw",
            "limit": 10000,
            "start": start.astimezone(UTC).isoformat(),
            "end": end.astimezone(UTC).isoformat(),
        },
    )


def start_adapting(b: PaperBroker, cfg: BotConfig, now: datetime, open_: bool, report: dict):
    """Load the self-adjusting memory and update it from new prices (adapt.py). None = off or
    broken: the bot then trades on the fixed rules, as it did before."""
    if not adapt.enabled(cfg):
        return None
    try:
        ad = adapt.load(analyst.state_dir())
        if open_:
            try:
                changes = adapt.refresh(ad, lambda *a: practice_bars(b, *a), now, cfg)
                if changes:
                    report["adapt_changes"] = changes
            except EngineError as exc:  # no prices now: keep what it knows, try again next cycle
                report["adapt_error"] = str(exc)
        return ad
    except Exception as exc:  # noqa: BLE001 - an extra: a bug here must never stop trading
        report["adapt_error"] = f"{type(exc).__name__}: {exc}"
        report.pop("adapt_changes", None)
        return None


def finish_adapting(
    ad: adapt.Adapt, signals: list[dict], cfg: BotConfig, now: datetime, report: dict, keep: bool
) -> None:
    """Start practice trades for this cycle's signals, save, and add the state to the report."""
    try:
        ad.observe(signals, now, cfg)
        report["adapt"] = {
            **ad.summary(now, cfg),
            "always_on": sorted(cfg.entry_kinds or adapt.KINDS),
        }
        if keep:
            adapt.save(ad, analyst.state_dir())
    except Exception as exc:  # noqa: BLE001 - see start_adapting
        report["adapt_error"] = f"{type(exc).__name__}: {exc}"


def run(
    b: PaperBroker,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    cfg: BotConfig = DEFAULT,
    sleep=time.sleep,
    predict: bool = False,
) -> dict:
    now = now or datetime.now(UTC)
    reset = drawdown_reset_date()
    data = gather(b, now, cfg)
    rules = vault.read_rules()  # owner's "Bot rules" note in the Obsidian vault, if set up
    if rules.analyst_notes:
        data["owner_notes"] = rules.analyst_notes
    cfg = dataclasses.replace(cfg, crypto_pairs=tuple(data["crypto_pairs"]))
    report: dict[str, Any] = {
        "ran_at": now.isoformat(timespec="seconds"),
        "market_open": data["market_open"],
        "news_sources": data["news_sources"],
        "market_regime": regime.one_line(data.get("market_regime") or {})
        if not (data.get("market_regime") or {}).get("error")
        else data["market_regime"]["error"],
        "news_scores": data["news"],
        "crypto_universe": data["crypto_universe"],
        "crypto_pairs": list(cfg.crypto_pairs),
        "screened_out": data.get("screened_out", []),
        "feed_headlines": data.get("feed_headlines", [])[:40],
        "rounds": [],
    }
    base_cfg = cfg
    adapting = start_adapting(b, cfg, now, data["market_open"], report)
    if adapting is not None:
        cfg = adapting.config(cfg)
    review: analyst.Review | None = None
    for rnd in range(MAX_ROUNDS):
        state, skipped = state_from_responses(
            account=data["account"],
            positions=data["positions"],
            open_orders=data["open_orders"],
            closed_orders=data["closed_orders"],
            history=data["history"],
            now=datetime.now(UTC) if rnd else now,
            paper=True,
            snapshots=data.get("snapshots"),
            daily=data.get("daily"),
            news=data["news"],
            assets=data.get("assets"),
            crypto_bars=data["crypto_bars"],
            drawdown_reset=reset,
            cfg=cfg,
        )
        state.adapt = adapting
        plan = make_plan(state, cfg)
        if rnd == 0 and adapting is not None:
            finish_adapting(adapting, plan.signals, base_cfg, now, report, keep=not dry_run)
        plan.skipped.extend(skipped)
        plan.actions = vault.filter_entries(plan.actions, rules.never_buy, plan.skipped)
        if not dry_run:
            review = check_with_analyst(
                plan,
                data,
                state,
                now,
                review,
                cfg.analyst_advise_only,
                cfg.analyst_reject_mult,
            )
            if review is not None and review.decisions:
                report["analyst"] = {
                    "status": review.status,
                    "market_note": review.market_note,
                    "decisions": review.decisions,
                    "advise_only": cfg.analyst_advise_only,
                    "reject_mult": cfg.analyst_reject_mult,
                }
            elif review is not None:
                report["analyst"] = {"status": review.status}
        entry = {"summary": plan.summary, "actions": plan.to_dict()["actions"]}
        if rnd == 0:
            entry["skipped"] = plan.skipped
        report["rounds"].append(entry)
        if dry_run or not plan.actions:
            break
        entry["results"] = execute(b, plan.actions)
        placed_new = any(
            r["ok"] and r["action"] != "cancel" and "already placed" not in r["result"]
            for r in entry["results"]
        )
        if not placed_new:
            break
        sleep(5)  # let market orders fill, then re-plan (places crypto stops, frees slots)
        data.update(broker_state(b, datetime.now(UTC)))
    if predict:  # separate strategy, own budget; never raises (prediction.py)
        report["predictions"] = prediction.safe_cycle(b, data, now, dry_run=dry_run)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ATLAS automatic paper-trading runner")
    ap.add_argument("--paper", action="store_true", help="Confirm PAPER trading (required).")
    ap.add_argument("--dry-run", action="store_true", help="Plan only; place nothing.")
    args = ap.parse_args(argv)
    if not args.paper:
        print(json.dumps({"error": "Pass --paper. Live trading is not supported."}))
        return 2
    try:
        b = PaperBroker(
            os.environ.get("ALPACA_API_KEY_ID", ""), os.environ.get("ALPACA_API_SECRET_KEY", "")
        )
        try:
            report = run(b, dry_run=args.dry_run, cfg=LIVE, predict=True)
        finally:
            b.close()
    except (EngineError, PlannerError, KeyError, ValueError, TypeError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, default=str))
    failed = [r for rd in report["rounds"] for r in rd.get("results", []) if not r["ok"]]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
