"""Prediction markets: Yes/No event contracts (Kalshi, through Alpaca's paper Trading API).

A separate strategy with its own small budget and loss limit. It never touches the stock or
crypto rules: engine.broker_state moves event-contract positions and orders out of the data the
stock planner sees, and everything here runs after the stock cycle inside one try/except.

How it decides (every `every_min` minutes):
  1. Find markets (hourly): Kalshi series in the wanted categories -> their events -> contracts
     that are active, close within min_hours_to_close..max_days_to_close.
  2. Price them: latest Yes bid/ask per contract. Skip wide spreads and near-certain prices.
  3. Estimate the real chance of Yes ("fair value"), two ways:
       crypto model  "Bitcoin above $X at 5 PM?" markets: today's price and recent volatility
                     give the chance directly (no AI needed, free).
       Claude        everything else: Claude reads the market's rules, the time left, the
                     current prices and fresh Google News headlines on the event, and answers
                     a probability with a confidence. Answers are cached for forecast_ttl_hours
                     and Claude has its own monthly spend cap (ATLAS_PREDICT_MONTHLY_USD).
     The estimate is only partly trusted: fair = market middle + weight x (estimate - middle),
     weight 0.25 (low confidence) .. 0.7 (high). Markets are usually right; we only bet when
     we disagree by a lot.
  4. Buy Yes or No when the expected profit per contract, after the $0.02 fee, is at least
     min_edge. Size by quarter-Kelly on the budget, capped per market, per event and in total.
  5. Sell early when the market pays more than our own fair value (profit taken, or the news
     turned against us). Otherwise hold to the result: a winning contract pays $1.00.

Safety: paper only (engine.PaperBroker refuses other hosts and non-"PA" accounts), limit
orders only (Alpaca rejects anything else here), whole contracts, cash only. New entries stop
when the strategy has lost loss_limit_usd (realized + open), or after max_new_per_day.

Settings (environment, e.g. `atlas-bot settings` on the server):
  ATLAS_PREDICT_MODE          off | watch (decide and report, place nothing) | trade (default)
  ATLAS_PREDICT_BUDGET_USD    money it may have in contracts at once, default 2000
  ATLAS_PREDICT_LOSS_LIMIT_USD  stop new bets after losing this much, default 500
  ATLAS_PREDICT_MODEL         default claude-sonnet-5-5 (forecasting needs the stronger model)
  ATLAS_PREDICT_MONTHLY_USD   Claude spend cap for forecasts, default 10 (0 = crypto model only)

Check it by hand on the server (prints what Alpaca sends back, never the keys):
    atlas-bot predict
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.core.config import ALPACA_DATA_BASE_URL, ALPACA_PAPER_BASE_URL

EVENT_CLASS = "event_contract"
EC = "/v1/event_contracts"
GOOGLE_NEWS = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
MAX_PAGES = 5

# Kalshi series -> Alpaca crypto pair, for the "above $X" price markets (crypto model).
CRYPTO_SERIES = {
    "KXBTCD": "BTC/USD",
    "KXBTC": "BTC/USD",
    "KXETHD": "ETH/USD",
    "KXETH": "ETH/USD",
    "KXSOLD": "SOL/USD",
    "KXSOLE": "SOL/USD",
    "KXXRPD": "XRP/USD",
    "KXDOGED": "DOGE/USD",
}
CONF_WEIGHT = {"low": 0.25, "medium": 0.5, "high": 0.7}
MODEL_WEIGHT = 0.6  # crypto model: trusted a bit more than "medium", less than "high"


@dataclass(frozen=True)
class PredictConfig:
    mode: str = "trade"  # off | watch | trade
    budget_usd: float = 2_000.0  # max cost of all open contracts together (2% of $100k)
    max_per_market_usd: float = 150.0
    max_per_event_usd: float = 300.0  # sibling markets of one event move together
    max_positions: int = 12
    max_new_per_day: int = 10
    loss_limit_usd: float = 500.0  # realized + open loss that pauses new bets
    fee: float = 0.02  # per contract per side ($0.01 Kalshi + $0.01 Alpaca)
    min_edge: float = 0.07  # expected profit per $1 contract after the entry fee
    exit_margin: float = 0.02  # sell early only if the bid beats fair value by this much
    min_price: float = 0.05  # don't buy contracts cheaper than 5 cents ...
    max_price: float = 0.93  # ... or dearer than 93 cents (little left to win after fees)
    max_spread: float = 0.08
    min_hours_to_close: float = 1.0
    max_days_to_close: float = 21.0
    kelly_fraction: float = 0.25
    # Kalshi category names, matched loosely (lower-case substring). Sports are left out:
    # those prices come from professional bookmakers and news rarely adds anything.
    categories: tuple[str, ...] = (
        "econom",
        "financ",
        "crypto",
        "politic",
        "elect",
        "weather",
        "climate",
        "compan",
        "tech",
        "science",
        "world",
        "entertain",
        "health",
    )
    max_series: int = 60  # series looked at per discovery
    max_contracts: int = 400  # contracts kept per discovery
    discover_every_min: int = 60
    every_min: int = 5
    forecast_ttl_hours: float = 6.0
    forecasts_per_call: int = 10
    headlines_per_event: int = 5
    order_ttl_min: int = 15  # cancel our unfilled limit orders after this long
    order_prefix: str = "atlasp"


DEFAULT = PredictConfig()
PRICES = {"claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-sonnet-5-5"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def config_from_env(base: PredictConfig = DEFAULT) -> PredictConfig:
    mode = os.environ.get("ATLAS_PREDICT_MODE", "").strip().lower() or base.mode
    if mode not in ("off", "watch", "trade"):
        mode = "watch"  # a typo should never mean "trade"
    return replace(
        base,
        mode=mode,
        budget_usd=max(0.0, _env_float("ATLAS_PREDICT_BUDGET_USD", base.budget_usd)),
        loss_limit_usd=max(0.0, _env_float("ATLAS_PREDICT_LOSS_LIMIT_USD", base.loss_limit_usd)),
    )


# ---------- reading Alpaca's answers (field names checked loosely: the API is days old) ----------


def is_event(row: dict) -> bool:
    return str(row.get("asset_class", "")).lower() == EVENT_CLASS or bool(row.get("event_outcome"))


def rows(data: Any, *keys: str) -> list[dict]:
    """The list inside an answer: a bare list, or {"contracts": [...], ...}, or {SYM: {...}}."""
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if not isinstance(data, dict):
        return []
    for k in (*keys, "data", "results", "items"):
        v = data.get(k)
        if isinstance(v, list):
            return [r for r in v if isinstance(r, dict)]
        if isinstance(v, dict) and v and all(isinstance(x, dict) for x in v.values()):
            return [{"symbol": s, **x} for s, x in v.items()]
    for v in data.values():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return v
    return []


def _price(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if 1.0 < x < 100.0:  # cents
        x /= 100.0
    return x if 0.0 < x < 1.0 else None


def _first(d: dict, *names: str) -> float | None:
    for n in names:
        if n in d:
            p = _price(d[n])
            if p is not None:
                return p
    return None


def parse_quote(q: dict) -> tuple[float, float] | None:
    """(yes_bid, yes_ask) in dollars 0..1, or None if there is no two-sided Yes market."""
    bid = _first(q, "yes_bid", "yb", "bp", "bid_price", "bid", "yes_bid_price")
    ask = _first(q, "yes_ask", "ya", "ap", "ask_price", "ask", "yes_ask_price")
    no_bid = _first(q, "no_bid", "nb", "no_bid_price")
    no_ask = _first(q, "no_ask", "na", "no_ask_price")
    if bid is None and no_ask is not None:
        bid = round(1 - no_ask, 4)
    if ask is None and no_bid is not None:
        ask = round(1 - no_bid, 4)
    if bid is None or ask is None or ask < bid:
        return None
    return bid, ask


def parse_quotes(data: Any) -> dict[str, tuple[float, float]]:
    out = {}
    for r in rows(data, "quotes"):
        sym = r.get("symbol") or r.get("S")
        q = r.get("quote") if isinstance(r.get("quote"), dict) else r
        parsed = parse_quote(q)
        if sym and parsed:
            out[str(sym)] = parsed
    return out


def _ts(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    try:
        if isinstance(v, int | float):
            return datetime.fromtimestamp(float(v) / (1000 if v > 1e11 else 1), UTC)
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _cats(r: dict) -> list[str]:
    c = r.get("categories") or r.get("category") or []
    if isinstance(c, str):
        c = [c]
    return [str(x).lower() for x in c] + [str(t).lower() for t in (r.get("tags") or [])]


def wanted(r: dict, cfg: PredictConfig) -> bool:
    cats = _cats(r)
    return any(w in c for c in cats for w in cfg.categories)


def series_of(symbol: str) -> str:
    return symbol.split("-", 1)[0]


def slim_contract(c: dict) -> dict:
    return {
        "symbol": c.get("symbol"),
        "event": c.get("event_symbol") or "-".join(str(c.get("symbol", "")).split("-")[:2]),
        "title": str(c.get("title") or "")[:200],
        "subtitle": str(c.get("subtitle") or "")[:160],
        "rules": str(c.get("rules_primary") or "")[:700],
        "close": c.get("close_ts") or c.get("close_time") or c.get("expected_resolution_ts"),
        "status": str(c.get("status") or c.get("exchange_status") or "active").lower(),
        "result": str(c.get("result") or "").lower(),
        "categories": _cats(c)[:6],
    }


# ---------- state between runs ----------


def state_path() -> Path:
    from app.services.trading.analyst import state_dir

    return state_dir() / "prediction.json"


def load_state(now: datetime) -> dict:
    try:
        st = json.loads(state_path().read_text())
    except (OSError, ValueError):
        st = {}
    month = now.strftime("%Y-%m")
    if st.get("month") != month:
        st["month"], st["spent_usd"] = month, 0.0
    for k, v in (
        ("contracts", {}),
        ("forecasts", {}),
        ("held", {}),
        ("ledger", []),
        ("entries", {}),
        ("realized_usd", 0.0),
        ("spent_usd", 0.0),
    ):
        st.setdefault(k, v)
    return st


def save_state(st: dict) -> None:
    try:
        p = state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        st["ledger"] = st["ledger"][-100:]
        p.write_text(json.dumps(st, default=str))
    except OSError:
        pass


# ---------- finding markets ----------


def _paged(b, path: str, params: dict, *keys: str) -> list[dict]:
    out: list[dict] = []
    params = dict(params)
    for _ in range(MAX_PAGES):
        data = b.get(ALPACA_DATA_BASE_URL, path, params)
        out.extend(rows(data, *keys))
        tok = data.get("next_page_token") if isinstance(data, dict) else None
        if not tok:
            break
        params["page_token"] = tok
    return out


def _chunks(xs: list[str], n: int) -> list[list[str]]:
    return [xs[i : i + n] for i in range(0, len(xs), n)]


def discover(b, now: datetime, cfg: PredictConfig) -> tuple[dict[str, dict], str]:
    series = _paged(b, f"{EC}/series", {"exchanges": "kalshi"}, "series")
    # The crypto price series come first and are always asked for by name: they are the only
    # markets priced without Claude (crypto model). Before 2026-12-03 they were appended after
    # every other wanted series and then cut at max_series, so they could be left out entirely.
    syms = list(CRYPTO_SERIES)
    for s in series:
        sym = str(s.get("symbol") or s.get("series_symbol") or "")
        if sym and sym not in syms and wanted(s, cfg):
            syms.append(sym)
    syms = syms[: max(cfg.max_series, len(CRYPTO_SERIES))]
    events: list[dict] = []
    for part in _chunks(syms, 20):
        events += _paged(b, f"{EC}/events", {"series_symbols": ",".join(part)}, "events")
    ev_syms = []
    for e in events:
        s = e.get("symbol") or e.get("event_symbol")
        st = str(e.get("status") or "active").lower()
        if s and st in ("active", "open", "initialized", ""):
            ev_syms.append(str(s))
    contracts: dict[str, dict] = {}
    for part in _chunks(ev_syms, 20):
        for c in _paged(b, f"{EC}/contracts", {"event_symbols": ",".join(part)}, "contracts"):
            sc = slim_contract(c)
            if not sc["symbol"] or sc["status"] not in ("active", "open"):
                continue
            close = _ts(sc["close"])
            if close is None:
                continue
            hours = (close - now).total_seconds() / 3600
            if cfg.min_hours_to_close <= hours <= cfg.max_days_to_close * 24:
                contracts[sc["symbol"]] = sc
            if len(contracts) >= cfg.max_contracts:
                break
    note = (
        f"{len(series)} series, {len(syms)} in our categories, {len(ev_syms)} open events, "
        f"{len(contracts)} contracts closing within {cfg.max_days_to_close:g} days"
    )
    return contracts, note


def quotes(b, symbols: list[str]) -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}
    for part in _chunks(symbols, 100):
        data = b.get(
            ALPACA_DATA_BASE_URL,
            f"{EC}/latest/quotes",
            {"symbols": ",".join(part), "exchange": "kalshi"},
        )
        out.update(parse_quotes(data))
    return out


# ---------- fair value: crypto model ----------


def _norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def crypto_estimate(c: dict, bars: dict, now: datetime) -> dict | None:
    """P(price above the strike at close) for "Bitcoin above $X?" style markets."""
    pair = CRYPTO_SERIES.get(series_of(c["symbol"]))
    m = re.search(r"-T(\d+(?:\.\d+)?)$", c["symbol"])
    text = f"{c['title']} {c['subtitle']}".lower()
    if not pair or not m:
        return None
    above = "above" in text or ">" in text or "or more" in text or "higher" in text
    below = "below" in text or "<" in text or "or less" in text or "lower" in text
    if above == below:
        return None  # can't tell which way the market asks
    closes = [float(r["c"]) for r in (bars.get(pair) or []) if r.get("c")][-73:]
    close = _ts(c["close"])
    if len(closes) < 24 or close is None:
        return None
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:], strict=False) if a > 0 and b > 0]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1))
    hours = max(0.05, (close - now).total_seconds() / 3600)
    sigma = max(1e-4, sd * 1.25 * math.sqrt(hours))  # x1.25: crypto has fat tails
    p_above = _norm_cdf(math.log(closes[-1] / float(m.group(1))) / sigma)
    p = p_above if above else 1 - p_above
    return {
        "p_yes": round(min(0.99, max(0.01, p)), 4),
        "confidence": "model",
        "reason": f"{pair} {closes[-1]:,.2f} vs strike {float(m.group(1)):,.2f}, "
        f"{hours:.1f}h left, hourly vol {sd * 100:.2f}%",
        "source": "crypto model",
    }


# ---------- fair value: Claude ----------

SYSTEM = """You are a careful forecaster for an automated PAPER trading bot that trades Kalshi \
Yes/No event contracts. For each market estimate the probability that it resolves YES, using \
the resolution rules exactly as written, the time left, the headlines given, and what you know.

Be calibrated:
- Start from the base rate for this kind of event, then adjust for the specific evidence.
- The market price is the crowd's estimate and is usually right. Move far from it only with a \
concrete reason (a headline it may not have absorbed yet, a rule detail, a scheduled release, \
simple arithmetic on known numbers).
- Your knowledge has a cutoff; anything after it comes only from the headlines. If you lack \
current information, say "low" confidence.
- Read the rules: the exact threshold, source, time zone and date matter.
Confidence: "high" only for near-certain arithmetic/rule cases or decisive fresh news; \
"medium" for a solid reason; "low" otherwise. Give a one-sentence reason."""

SCHEMA = {
    "type": "object",
    "properties": {
        "forecasts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "p_yes": {"type": "number"},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    "reason": {"type": "string"},
                },
                "required": ["symbol", "p_yes", "confidence", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["forecasts"],
    "additionalProperties": False,
}


def headlines_for(title: str, n: int, http: httpx.Client | None = None) -> list[str]:
    """Fresh Google News headlines on a market's question (free, no key)."""
    from app.services.trading.rss import RssError, parse_rss

    words = re.sub(r"[^A-Za-z0-9$%. ]+", " ", title)
    words = re.sub(r"\b(will|the|be|on|in|by|of|a|an|at|before|after)\b", " ", words, flags=re.I)
    q = " ".join(words.split()[:8])
    if not q:
        return []
    own = http is None
    http = http or httpx.Client(timeout=10.0, headers={"User-Agent": "Mozilla/5.0 atlas-bot"})
    try:
        resp = http.get(GOOGLE_NEWS.format(q=quote_plus(f"{q} when:3d")))
        if resp.status_code != 200:
            return []
        items = parse_rss(resp.text)
    except (httpx.HTTPError, RssError):
        return []
    finally:
        if own:
            http.close()
    items.sort(key=lambda i: i["published"], reverse=True)
    return [f"{i['published']:%b %d %H:%M}Z {i['title'][:160]}" for i in items[:n]]


def cost_of(model: str, usage: Any) -> float:
    pin, pout = PRICES.get(model, (4.0, 20.0))
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    return (inp * pin + out * pout) / 1_000_000


def ask_claude(context: dict, model: str, client: Any = None) -> tuple[list[dict], float]:
    import anthropic

    client = client or anthropic.Anthropic(max_retries=1, timeout=120.0)
    kwargs: dict[str, Any] = dict(
        model=model,
        max_tokens=6000,
        system=SYSTEM,
        messages=[{"role": "user", "content": json.dumps(context, separators=(",", ":"))}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    if model.startswith(("claude-opus-5", "claude-fable-5", "claude-sonnet-5-5")):
        resp = client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
        )
    else:
        resp = client.messages.create(**kwargs)
    cost = cost_of(model, resp.usage)
    if resp.stop_reason in ("refusal", "max_tokens"):
        return [], cost
    text = next((x.text for x in resp.content if x.type == "text"), "")
    try:
        return list(json.loads(text).get("forecasts") or []), cost
    except (ValueError, AttributeError):
        return [], cost


def claude_forecasts(
    todo: list[dict],
    prices: dict[str, tuple[float, float]],
    st: dict,
    now: datetime,
    cfg: PredictConfig,
    client: Any = None,
    news=headlines_for,
) -> str:
    """Ask Claude about `todo` contracts and store answers in st["forecasts"]. Never raises."""
    if not todo:
        return "nothing new to forecast"
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip() and client is None:
        return "Claude off (no ANTHROPIC_API_KEY): crypto model only"
    cap = _env_float("ATLAS_PREDICT_MONTHLY_USD", 10.0)
    if cap <= 0 or st["spent_usd"] >= cap:
        return f"Claude skipped: monthly cap ${cap:g} reached (${st['spent_usd']:.2f})"
    # Spread the money over the month: by day N, at most N/30 of the cap (plus one day's share).
    pace = cap * min(1.0, (now.day + 1) / 30)
    if st["spent_usd"] >= pace:
        return f"Claude resting: ${st['spent_usd']:.2f} spent, today's share of ${cap:g} used"
    model = os.environ.get("ATLAS_PREDICT_MODEL", "").strip() or DEFAULT_MODEL
    heads: dict[str, list[str]] = {}
    markets = []
    for c in todo:
        if c["event"] not in heads:
            heads[c["event"]] = news(c["title"], cfg.headlines_per_event)
        bid, ask = prices[c["symbol"]]
        close = _ts(c["close"])
        markets.append(
            {
                "symbol": c["symbol"],
                "question": c["title"],
                "detail": c["subtitle"],
                "rules": c["rules"],
                "closes": c["close"],
                "hours_left": round((close - now).total_seconds() / 3600, 1) if close else None,
                "yes_bid": bid,
                "yes_ask": ask,
                "headlines": heads[c["event"]],
            }
        )
    ctx = {"now_utc": now.isoformat(timespec="minutes"), "markets": markets}
    try:
        answers, cost = ask_claude(ctx, model, client)
    except Exception as exc:  # noqa: BLE001 - optional layer
        return f"Claude error: {type(exc).__name__}: {str(exc)[:120]}"
    st["spent_usd"] = round(st["spent_usd"] + cost, 6)
    asked = {c["symbol"] for c in todo}
    got = 0
    for a in answers:
        sym = str(a.get("symbol", ""))
        try:
            p = float(a.get("p_yes"))
        except (TypeError, ValueError):
            continue
        if sym not in asked or not 0 <= p <= 1:
            continue
        conf = a.get("confidence") if a.get("confidence") in CONF_WEIGHT else "low"
        st["forecasts"][sym] = {
            "p_yes": round(min(0.99, max(0.01, p)), 4),
            "confidence": conf,
            "reason": str(a.get("reason", ""))[:240],
            "source": model,
            "at": now.isoformat(timespec="seconds"),
        }
        got += 1
    cap_note = f"${st['spent_usd']:.2f} of ${cap:g} this month"
    return f"Claude ({model}) forecast {got} of {len(todo)} markets: ${cost:.4f}; {cap_note}"


def fresh(f: dict | None, now: datetime, cfg: PredictConfig) -> bool:
    at = _ts((f or {}).get("at"))
    return bool(at and now - at < timedelta(hours=cfg.forecast_ttl_hours))


def fair_value(mid: float, f: dict) -> float:
    w = MODEL_WEIGHT if f.get("confidence") == "model" else CONF_WEIGHT.get(f["confidence"], 0.25)
    return min(0.99, max(0.01, mid + w * (f["p_yes"] - mid)))


# ---------- decisions (pure: easy to test) ----------


@dataclass
class Order:
    action: str  # buy | sell | cancel
    symbol: str
    outcome: str  # yes | no
    qty: int
    limit: float
    reason: str
    order_id: str | None = None

    def payload(self, cid: str) -> dict:
        return {
            "symbol": self.symbol,
            "qty": str(self.qty),
            "side": self.action,
            "type": "limit",
            "time_in_force": "day",
            "limit_price": f"{self.limit:.2f}",
            "event_outcome": self.outcome,
            "client_order_id": cid,
        }


def _cents_up(x: float) -> float:
    return min(0.99, math.ceil(round(x * 100, 6)) / 100)


def _cents_down(x: float) -> float:
    return max(0.01, math.floor(round(x * 100, 6)) / 100)


def plan(
    *,
    contracts: dict[str, dict],
    prices: dict[str, tuple[float, float]],
    forecasts: dict[str, dict],
    positions: list[dict],
    open_orders: list[dict],
    cash: float,
    realized_usd: float,
    entries_today: int,
    now: datetime,
    cfg: PredictConfig,
) -> tuple[list[Order], list[dict], dict]:
    orders: list[Order] = []
    skipped: list[dict] = []
    held = {str(p["symbol"]): p for p in positions}
    busy = {str(o["symbol"]) for o in open_orders}
    for o in open_orders:  # our stale limit orders
        sub = _ts(o.get("submitted_at") or o.get("created_at"))
        mine = str(o.get("client_order_id") or "").startswith(f"{cfg.order_prefix}-")
        if mine and sub and now - sub > timedelta(minutes=cfg.order_ttl_min):
            orders.append(Order("cancel", o["symbol"], "", 0, 0, "unfilled too long", o.get("id")))

    cost_open = sum(abs(float(p.get("cost_basis") or 0)) for p in positions)
    unreal = sum(float(p.get("unrealized_pl") or 0) for p in positions)
    pnl = realized_usd + unreal
    by_event: dict[str, float] = {}
    for p in positions:
        ev = (contracts.get(p["symbol"]) or {}).get("event") or "-".join(
            str(p["symbol"]).split("-")[:2]
        )
        by_event[ev] = by_event.get(ev, 0.0) + abs(float(p.get("cost_basis") or 0))

    # 1) exits: sell when the market pays more than our fair value of what we hold
    for sym, p in held.items():
        outcome = str(p.get("event_outcome") or "yes").lower()
        qty = int(abs(float(p.get("qty") or 0)))
        f, px = forecasts.get(sym), prices.get(sym)
        if qty < 1 or sym in busy or not f or not px:
            continue
        bid, ask = px
        fair = fair_value((bid + ask) / 2, f)
        mine_fair = fair if outcome == "yes" else 1 - fair
        sell_px = bid if outcome == "yes" else round(1 - ask, 4)
        if sell_px - cfg.fee > mine_fair + cfg.exit_margin:
            orders.append(
                Order(
                    "sell",
                    sym,
                    outcome,
                    qty,
                    _cents_down(sell_px),
                    f"market pays {sell_px:.2f}, we think {outcome} is worth {mine_fair:.2f}",
                )
            )

    # 2) entries
    status = "ok"
    if cfg.mode == "off":
        status = "off"
    elif pnl <= -cfg.loss_limit_usd:
        status = f"paused: strategy is down ${-pnl:,.0f} (limit ${cfg.loss_limit_usd:,.0f})"
    elif entries_today >= cfg.max_new_per_day:
        status = f"max {cfg.max_new_per_day} new bets today"
    ideas = []
    for sym, c in contracts.items():
        f, px = forecasts.get(sym), prices.get(sym)
        if not f or not px:
            continue
        bid, ask = px
        mid = (bid + ask) / 2
        fair = fair_value(mid, f)
        no_ask = round(1 - bid, 4)
        sides = [("yes", ask, fair), ("no", no_ask, 1 - fair)]
        outcome, price, q = max(sides, key=lambda s: s[2] - s[1])
        edge = q - price - cfg.fee
        ideas.append((edge, sym, c, outcome, price, q, bid, ask, f))
    ideas.sort(key=lambda x: x[0], reverse=True)
    room = min(cfg.budget_usd - cost_open, cash)
    slots = cfg.max_positions - len(held)
    new = 0
    for edge, sym, c, outcome, price, q, bid, ask, f in ideas:
        why = None
        if edge < cfg.min_edge:
            why = f"edge {edge:+.2f} below {cfg.min_edge:.2f}"
        elif ask - bid > cfg.max_spread:
            why = f"spread {ask - bid:.2f} too wide"
        elif not cfg.min_price <= price <= cfg.max_price:
            why = f"price {price:.2f} outside {cfg.min_price:.2f}-{cfg.max_price:.2f}"
        elif sym in held or sym in busy:
            why = "already held or ordered"
        elif status != "ok":
            why = status
        elif slots - new <= 0:
            why = f"max {cfg.max_positions} positions"
        elif entries_today + new >= cfg.max_new_per_day:
            why = f"max {cfg.max_new_per_day} new bets today"
        if why:
            if edge >= cfg.min_edge / 2:
                skipped.append({"symbol": sym, "reason": why})
            continue
        cost = price + cfg.fee
        kelly = max(0.0, (q - cost) / (1 - cost))
        stake = min(
            cfg.kelly_fraction * kelly * cfg.budget_usd,
            cfg.max_per_market_usd,
            cfg.max_per_event_usd - by_event.get(c["event"], 0.0),
            room,
        )
        qty = int(stake // cost)
        if qty < 1:
            skipped.append({"symbol": sym, "reason": "no budget left for it"})
            continue
        limit = _cents_up(price)
        orders.append(
            Order(
                "buy",
                sym,
                outcome,
                qty,
                limit,
                f"{c['title'][:80]} | {outcome} at {limit:.2f}, we think {q:.2f} "
                f"({f.get('source')}, {f.get('confidence')}): {f.get('reason', '')[:120]}",
            )
        )
        room -= qty * cost
        by_event[c["event"]] = by_event.get(c["event"], 0.0) + qty * cost
        new += 1
    summary = {
        "status": status,
        "budget_usd": cfg.budget_usd,
        "in_contracts_usd": round(cost_open, 2),
        "open_pl_usd": round(unreal, 2),
        "realized_usd": round(realized_usd, 2),
        "strategy_pl_usd": round(pnl, 2),
        "positions": len(held),
        "best_ideas": [
            {"symbol": s, "side": o, "price": p, "fair": round(q, 3), "edge": round(e, 3)}
            for e, s, _c, o, p, q, *_ in ideas[:5]
        ],
    }
    return orders, skipped, summary


# ---------- bookkeeping: what closed since last time ----------


def settle(st: dict, positions: list[dict], closed_orders: list[dict], now: datetime) -> list[dict]:
    """Positions we held last run that are gone now: sold by us, or resolved."""
    now_held = {str(p["symbol"]): p for p in positions}
    done = []
    for sym, h in list(st["held"].items()):
        if sym in now_held:
            continue
        sells = [
            o
            for o in closed_orders
            if o.get("symbol") == sym
            and str(o.get("side")).lower() == "sell"
            and o.get("filled_avg_price")
        ]
        result = str((st["contracts"].get(sym) or {}).get("result") or "")
        if sells:
            px, how = float(sells[-1]["filled_avg_price"]), "sold"
            fees = h["qty"] * 0.02
        elif result in ("yes", "no"):
            px, how, fees = (1.0 if result == h["outcome"] else 0.0), f"resolved {result}", 0.0
        else:
            px, how, fees = None, "closed (result not known yet)", 0.0
        pnl = round(h["qty"] * (px - h["avg"]) - fees, 2) if px is not None else 0.0
        st["realized_usd"] = round(st["realized_usd"] + pnl, 2)
        row = {"symbol": sym, "outcome": h["outcome"], "qty": h["qty"], "how": how, "pl_usd": pnl}
        st["ledger"].append({**row, "at": now.isoformat(timespec="seconds")})
        done.append(row)
        del st["held"][sym]
    for sym, p in now_held.items():
        st["held"][sym] = {
            "qty": int(abs(float(p.get("qty") or 0))),
            "avg": float(p.get("avg_entry_price") or 0),
            "outcome": str(p.get("event_outcome") or "yes").lower(),
        }
    return done


# ---------- one cycle ----------


def cycle(
    b,
    data: dict,
    now: datetime,
    *,
    dry_run: bool = False,
    cfg: PredictConfig | None = None,
    client: Any = None,
    news=headlines_for,
) -> dict:
    cfg = cfg or config_from_env()
    if cfg.mode == "off":
        return {"status": "off (ATLAS_PREDICT_MODE=off)"}
    st = load_state(now)
    last = _ts(st.get("last_run"))
    if last and now - last < timedelta(minutes=cfg.every_min):
        return {"status": f"next check after {(last + timedelta(minutes=cfg.every_min)):%H:%M}Z"}
    positions = data.get("event_positions") or []
    open_orders = data.get("event_open_orders") or []
    report: dict[str, Any] = {"mode": "watch" if dry_run else cfg.mode}

    disc = _ts(st.get("last_discovery"))
    if not disc or now - disc > timedelta(minutes=cfg.discover_every_min) or not st["contracts"]:
        found, report["discovery"] = discover(b, now, cfg)
        # keep what we hold even if it fell out of the window, to see its result later
        for sym in st["held"]:
            if sym in st["contracts"] and sym not in found:
                found[sym] = st["contracts"][sym]
        st["contracts"], st["last_discovery"] = found, now.isoformat(timespec="seconds")
    if st["held"]:
        gone = [s for s in st["held"] if s not in {p["symbol"] for p in positions}]
        evs = sorted({st["contracts"].get(s, {}).get("event") for s in gone} - {None, ""})
        for part in _chunks(evs, 20):
            try:
                for c in _paged(
                    b, f"{EC}/contracts", {"event_symbols": ",".join(part)}, "contracts"
                ):
                    if c.get("symbol") in st["contracts"]:
                        st["contracts"][c["symbol"]]["result"] = str(c.get("result") or "").lower()
            except Exception as exc:  # noqa: BLE001 - only for the ledger
                report["result_check"] = f"could not read results: {type(exc).__name__}"
    report["closed"] = settle(st, positions, data.get("event_closed_orders") or [], now)

    contracts = st["contracts"]
    syms = sorted(set(contracts) | {p["symbol"] for p in positions})
    prices = quotes(b, syms) if syms else {}
    report["priced"] = f"{len(prices)} of {len(syms)} markets have a two-sided Yes quote"

    # fair values: crypto model (free) every time, Claude for the rest when stale
    forecasts = {s: f for s, f in st["forecasts"].items() if fresh(f, now, cfg)}
    bars = (data.get("crypto_bars") or {}).get("bars") or {}
    for sym, c in contracts.items():
        if sym in prices:
            est = crypto_estimate(c, bars, now)
            if est:
                forecasts[sym] = {**est, "at": now.isoformat(timespec="seconds")}
    todo = []
    for sym, c in contracts.items():
        if sym not in prices or sym in forecasts and fresh(forecasts[sym], now, cfg):
            continue
        bid, ask = prices[sym]
        if ask - bid > cfg.max_spread or not 0.04 <= (bid + ask) / 2 <= 0.96:
            continue
        todo.append(c)
    held_syms = {p["symbol"] for p in positions}
    todo.sort(key=lambda c: (c["symbol"] not in held_syms, _ts(c["close"]) or now))
    st["forecasts"] = forecasts
    report["forecaster"] = claude_forecasts(
        todo[: cfg.forecasts_per_call], prices, st, now, cfg, client, news
    )
    usable = {s: f for s, f in st["forecasts"].items() if fresh(f, now, cfg)}

    today = now.strftime("%Y-%m-%d")
    st["entries"] = {today: st["entries"].get(today, 0)}
    acct = data.get("account") or {}
    orders, skipped, summary = plan(
        contracts=contracts,
        prices=prices,
        forecasts=usable,
        positions=positions,
        open_orders=open_orders,
        cash=float(acct.get("cash") or 0),
        realized_usd=st["realized_usd"],
        entries_today=st["entries"][today],
        now=now,
        cfg=cfg,
    )
    report.update(summary)
    report["skipped"] = skipped[:15]
    results = []
    live = cfg.mode == "trade" and not dry_run
    for i, o in enumerate(orders):
        row = {**asdict(o), "placed": False}
        if live and o.action == "cancel":
            row["placed"], row["result"] = b.cancel(o.order_id)
        elif live:
            cid = f"{cfg.order_prefix}-{'entry' if o.action == 'buy' else 'exit'}-"
            cid += f"{now:%Y%m%d%H%M}-{i}-{o.symbol}"[:100]
            row["placed"], row["result"] = b.submit(o.payload(cid))
            if row["placed"] and o.action == "buy":
                st["entries"][today] += 1
        else:
            row["result"] = "watch only: not placed"
        results.append(row)
    report["orders"] = results
    report["ledger_last"] = st["ledger"][-5:]
    st["last_run"] = now.isoformat(timespec="seconds")
    save_state(st)
    return report


def safe_cycle(b, data: dict, now: datetime, dry_run: bool = False) -> dict:
    """The engine's entry point: a failure here never reaches the stock bot."""
    try:
        return cycle(b, data, now, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


# ---------- `atlas-bot predict`: look at what Alpaca actually sends ----------


def check(b, now: datetime) -> dict:
    out: dict[str, Any] = {"checked_at": now.isoformat(timespec="seconds")}

    def sample(path: str, params: dict) -> Any:
        try:
            data = b.get(ALPACA_DATA_BASE_URL, path, params)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)[:200]}
        if isinstance(data, dict):
            return {
                k: (v[:2] if isinstance(v, list) else dict(list(v.items())[:2]))
                if isinstance(v, list | dict)
                else v
                for k, v in data.items()
            }
        return data[:2] if isinstance(data, list) else data

    out["series"] = sample(f"{EC}/series", {"exchanges": "kalshi"})
    ser = rows(out["series"], "series")
    s_sym = (ser[0].get("symbol") if ser else None) or "KXFED"
    out["events"] = sample(f"{EC}/events", {"series_symbols": s_sym})
    evs = rows(out["events"], "events")
    e_sym = evs[0].get("symbol") or evs[0].get("event_symbol") if evs else None
    out["contracts"] = sample(f"{EC}/contracts", {"event_symbols": e_sym or ""})
    cons = rows(out["contracts"], "contracts")
    c_sym = cons[0].get("symbol") if cons else None
    if c_sym:
        raw = sample(f"{EC}/latest/quotes", {"symbols": c_sym, "exchange": "kalshi"})
        out["quote"] = raw
        out["quote_read_as_yes_bid_ask"] = parse_quotes(raw).get(c_sym)
    pos = b.get(ALPACA_PAPER_BASE_URL, "/v2/positions")
    out["event_positions"] = [p for p in pos if is_event(p)][:5]
    out["last_cycle"] = last_cycle()
    st = load_state(now)
    out["strategy"] = {
        "realized_usd": st["realized_usd"],
        "claude_spent_this_month": st["spent_usd"],
        "markets_cached": len(st["contracts"]),
        "forecasts_cached": len(st["forecasts"]),
        "last_closed": st["ledger"][-5:],
    }
    return out


def last_cycle() -> dict | str:
    """The prediction part of the always-on server's latest saved run report: why it did or
    didn't bet (markets found, how many priced, best ideas and their edge)."""
    from app.services.trading.server import report_dir

    try:
        files = sorted(report_dir().glob("*.jsonl"))
        for f in reversed(files):
            for line in reversed(f.read_text().splitlines()):
                pm = json.loads(line).get("predictions")
                if pm:
                    pm = dict(pm)
                    pm["skipped"] = (pm.get("skipped") or [])[:5]
                    pm.pop("ledger_last", None)
                    return pm
    except (OSError, ValueError):
        pass
    return "no saved server report with predictions yet"


def main(argv: list[str] | None = None) -> int:
    from app.services.trading.engine import EngineError, PaperBroker

    ap = argparse.ArgumentParser(description="ATLAS prediction markets: check the API")
    ap.add_argument("--paper", action="store_true", help="Confirm PAPER (required).")
    args = ap.parse_args(argv)
    if not args.paper:
        print(json.dumps({"error": "Pass --paper."}))
        return 2
    try:
        b = PaperBroker(
            os.environ.get("ALPACA_API_KEY_ID", ""), os.environ.get("ALPACA_API_SECRET_KEY", "")
        )
        try:
            b.account()
            print(json.dumps(check(b, datetime.now(UTC)), indent=2, default=str))
        finally:
            b.close()
    except EngineError as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
