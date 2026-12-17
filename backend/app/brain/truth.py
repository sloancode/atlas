"""Performance truth engine: what the system predicted, before it knew, and what happened.

Every forecast is one row per horizon (1, 5, 20 and 60 trading days), written before its
outcome is known and never changed (database triggers block edits and deletes). Outcomes are
separate rows. Three sources feed it:

  research  ideas from the research agents (direction, expected move from similar past setups,
            confidence, stop, evidence for and against)
  scan      every daily scanner match (what each strategy's rule would have bought)
  live_bot  entries the live paper bot actually filled (imported from Alpaca orders)

Direction and trading results are kept apart: a forecast can be right about direction and
still lose as a trade (stopped out first, or the move didn't cover costs).

Every scored forecast also gets one excursion row (schema v11): the best and worst point it
reached on the way (MFE/MAE, ended early by its stop), and its move compared with the same bet
on SPY and on its sector ETF over the same days. Reports use these for expectancy, profit
factor, drawdown and a per-trade Sharpe by group, and for how winners and losers behaved.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from app.brain import market_data, notes, universe
from app.brain.db import iso, utcnow

HORIZONS = (1, 5, 20, 60)
COST_PCT = 0.2  # round trip: 10 bps slippage each side
MIN_SAMPLE = 30  # below this a group's numbers are labeled "too few to judge"
GRACE_DAYS = 10  # calendar days past due with no price data -> scored as unscorable
CONF_BUCKETS = (
    (0.0, 0.45, "low (<45%)"),
    (0.45, 0.6, "medium (45-60%)"),
    (0.6, 1.01, "high (60%+)"),
)
NOTE_PATH = "09-Dashboards/Intelligence Dashboard.md"


def _j(x: Any) -> str:
    return json.dumps(x, default=str)


def _due(day: str, n: int) -> str:
    return (pd.Timestamp(day) + pd.offsets.BDay(n)).date().isoformat()


def regime_on(conn: sqlite3.Connection, day: str) -> str | None:
    """SPY trend (vs its 200-day) and volatility on `day`, from data known that day."""
    from app.brain.validation import regime_labels

    spy = market_data.bars(conn, universe.BENCHMARK, until=day)
    if len(spy) < 260:
        return None
    lab = regime_labels(spy)
    return str(lab.iloc[-1]) if len(lab) else None


def _insert(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    added = 0
    with conn:
        for r in rows:
            cur = conn.execute(
                "INSERT OR IGNORE INTO forecasts (id, created_at, source, proposal_id, ticker,"
                " sector, strategy, regime, direction, expected_move_pct, horizon_days, due_at,"
                " confidence, reference_price, reference_day, stop, actionable, evidence_for,"
                " evidence_against, model_version, prompt_version, data_timestamp)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["id"],
                    r["created_at"],
                    r["source"],
                    r.get("proposal_id"),
                    r["ticker"],
                    universe.sector_of(r["ticker"]),
                    r.get("strategy"),
                    r.get("regime"),
                    r["direction"],
                    r.get("expected_move_pct"),
                    r["horizon_days"],
                    _due(r["reference_day"], r["horizon_days"]),
                    r.get("confidence"),
                    r["reference_price"],
                    r["reference_day"],
                    r.get("stop"),
                    int(bool(r.get("actionable"))),
                    _j(r.get("evidence_for") or []),
                    _j(r.get("evidence_against") or []),
                    r["model_version"],
                    r.get("prompt_version"),
                    r["data_timestamp"],
                ),
            )
            added += cur.rowcount
    return added


def _expand(base: dict[str, Any], expected_20: float | None, horizons=HORIZONS) -> list[dict]:
    out = []
    for h in horizons:
        row = dict(base, horizon_days=h, id=f"{base['id']}:h{h}")
        # an estimate for 20 days, scaled by time for other horizons (stated as derived)
        row["expected_move_pct"] = (
            round(expected_20 * h / 20, 3) if expected_20 is not None else None
        )
        out.append(row)
    return out


# ---------- recording ----------


def record_research(
    conn: sqlite3.Connection, proposal_id: str, result: dict[str, Any], now: datetime | None = None
) -> int:
    """Forecasts for one research idea (called when its proposal is first written)."""
    now = now or utcnow()
    prop = result.get("proposal") or {}
    if not prop.get("price"):
        return 0
    reports = {r["agent"]: r for r in result.get("reports", [])}
    hist = (reports.get("history") or {}).get("metrics") or {}
    expected = hist.get("avg_fwd20_pct") if (hist.get("observations") or 0) >= 30 else None
    from app.brain.journal import history_confidence

    conf, _ = history_confidence(result)
    risk_ok = (reports.get("risk") or {}).get("stance") == "supportive"
    base = {
        "id": f"f:research:{proposal_id}",
        "created_at": iso(now),
        "source": "research",
        "proposal_id": proposal_id,
        "ticker": result["ticker"],
        "strategy": result.get("strategy"),
        "regime": regime_on(conn, prop["price_day"]),
        "direction": "up",
        "confidence": conf,
        "reference_price": prop["price"],
        "reference_day": prop["price_day"],
        "stop": prop.get("stop"),
        "actionable": result.get("conclusion") == "strong_candidate" and risk_ok,
        "evidence_for": [
            f"{a}: {' '.join(r.get('interpretation') or [])}"
            for a, r in reports.items()
            if r.get("stance") == "supportive"
        ],
        "evidence_against": [
            f"{a}: {' '.join(r.get('interpretation') or r.get('findings', [])[:1])}"
            for a, r in reports.items()
            if r.get("stance") in ("against", "rejected")
        ],
        "model_version": result.get("model_version", "rules-v1"),
        "prompt_version": result.get("prompt_version"),
        "data_timestamp": prop["price_day"],
    }
    return _insert(conn, _expand(base, expected))


def record_scan(conn: sqlite3.Connection, scan: dict[str, Any], now: datetime | None = None) -> int:
    """One forecast set per scanner match and strategy: what that rule would have bought."""
    now = now or utcnow()
    day = scan.get("day")
    if not day:
        return 0
    regime = regime_on(conn, day)
    rows: list[dict] = []
    for c in scan.get("candidates", []):
        for s in c.get("strategies", []):
            base = {
                "id": f"f:scan:{day}:{c['ticker']}:{s['name']}",
                "created_at": iso(now),
                "source": "scan",
                "ticker": c["ticker"],
                "strategy": s["name"],
                "regime": regime,
                "direction": "up",  # the scanner only runs long rules
                "confidence": None,
                "reference_price": c["close"],
                "reference_day": day,
                "actionable": False,
                "evidence_for": [f"{s['name']} entry rule matched (score {s['score']})"],
                "evidence_against": [f"strategy verdict: {s.get('verdict')}"],
                "model_version": "scanner-rules-v1",
                "data_timestamp": day,
            }
            rows += _expand(base, None)
    return _insert(conn, rows)


def _kind_of(client_order_id: str) -> str | None:
    """'atlas-entry-nl-AAPL-20261207-1015' -> 'nl' (None if not an entry order)."""
    parts = (client_order_id or "").split("-")
    if "entry" not in parts:
        return None
    i = parts.index("entry")
    return parts[i + 1] if i + 1 < len(parts) else None


def import_live_fills(
    conn: sqlite3.Connection, broker, now: datetime | None = None, days: int = 7
) -> dict[str, Any]:
    """Record the live paper bot's filled stock entries as forecasts (buy = up, short = down).
    The reference is the fill price and day. Horizons that have already ended by the time
    of import are skipped, so every recorded outcome was still unknown when recorded."""
    from app.core.config import ALPACA_PAPER_BASE_URL

    now = now or utcnow()
    if broker is None:
        return {"skipped": "Alpaca keys not set"}
    after = (now - timedelta(days=days)).isoformat()
    orders = broker.get(
        ALPACA_PAPER_BASE_URL,
        "/v2/orders",
        {"status": "closed", "after": after, "limit": 500, "direction": "asc"},
    )
    rows: list[dict] = []
    for o in orders or []:
        kind = _kind_of(o.get("client_order_id", ""))
        if not kind or o.get("asset_class", "us_equity") != "us_equity":
            continue
        try:
            qty = float(o.get("filled_qty") or 0)
            px = float(o.get("filled_avg_price") or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0 or px <= 0 or not o.get("filled_at"):
            continue
        fill_day = str(pd.Timestamp(o["filled_at"]).tz_convert("America/New_York").date())
        # only horizons that end after today: an outcome already known is never "predicted"
        open_h = tuple(h for h in HORIZONS if _due(fill_day, h) > now.date().isoformat())
        if not open_h:
            continue
        rows += _expand(
            {
                "id": f"f:live:{o.get('id') or o['client_order_id']}",
                "created_at": iso(now),
                "source": "live_bot",
                "ticker": o["symbol"],
                "strategy": f"live:{kind}",
                "regime": regime_on(conn, fill_day),
                "direction": "up" if o.get("side") == "buy" else "down",
                "confidence": None,
                "reference_price": px,
                "reference_day": fill_day,
                "actionable": True,
                "evidence_for": [f"live bot entry kind '{kind}'"],
                "model_version": "live-bot",
                "data_timestamp": o["filled_at"],
            },
            None,
            open_h,
        )
    return {"orders_seen": len(orders or []), "forecasts_added": _insert(conn, rows)}


# ---------- scoring ----------


def _outcome(f: sqlite3.Row, bars: pd.DataFrame) -> dict[str, Any] | None:
    """None while not due yet (fewer than `horizon` bars after the reference day)."""
    if bars.empty:
        return None
    after = bars[bars.index > pd.Timestamp(f["reference_day"])]
    h = f["horizon_days"]
    if len(after) < h:
        return None
    window = after.iloc[:h]
    ref, last = f["reference_price"], float(window["close"].iloc[-1])
    sign = 1 if f["direction"] == "up" else -1
    actual = (last / ref - 1) * 100
    hit = int(sign * actual > 0)
    err = actual - f["expected_move_pct"] if f["expected_move_pct"] is not None else None
    trade, how = sign * actual, "held to the horizon"
    stop = f["stop"]
    if stop:  # walk the days: a stop ends the trade first (a gap through it fills at the open)
        for _, b in window.iterrows():
            if sign > 0 and b["low"] <= stop:
                fill = min(float(b["open"]), stop)
                trade, how = (fill / ref - 1) * 100, "stopped out"
                break
            if sign < 0 and b["high"] >= stop:
                fill = max(float(b["open"]), stop)
                trade, how = -(fill / ref - 1) * 100, "stopped out"
                break
    return {
        "exit_day": str(window.index[-1].date()),
        "actual": round(actual, 4),
        "hit": hit,
        "error": round(err, 4) if err is not None else None,
        "trade": round(trade - COST_PCT, 4),
        "note": how,
    }


def score(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    due = conn.execute(
        "SELECT f.* FROM forecasts f WHERE f.due_at <= ? AND NOT EXISTS"
        " (SELECT 1 FROM forecast_outcomes o WHERE o.forecast_id = f.id)",
        (now.date().isoformat(),),
    ).fetchall()
    cache: dict[str, pd.DataFrame] = {}
    scored = unscorable = waiting = 0
    rows = []
    for f in due:
        t = f["ticker"]
        if t not in cache:
            cache[t] = market_data.bars(conn, t)
        out = _outcome(f, cache[t])
        if out is None:
            late = now.date() - date.fromisoformat(f["due_at"]) > timedelta(days=GRACE_DAYS)
            if late:  # recorded as unscorable; never filled in with made-up prices
                rows.append((f["id"], iso(now), None, None, None, None, None, "no price data"))
                unscorable += 1
            else:
                waiting += 1
            continue
        rows.append(
            (
                f["id"],
                iso(now),
                out["exit_day"],
                out["actual"],
                out["hit"],
                out["error"],
                out["trade"],
                out["note"],
            )
        )
        scored += 1
    with conn:
        conn.executemany(
            "INSERT INTO forecast_outcomes (forecast_id, scored_at, exit_day, actual_return_pct,"
            " direction_hit, error_pct, trade_return_pct, note) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
    return {
        "scored": scored,
        "unscorable": unscorable,
        "waiting_for_prices": waiting,
        "excursions": measure_excursions(conn, now),
    }


# ---------- excursions and benchmark-relative moves ----------

SECTOR_TO_ETF: dict[str, str] = {}
for _etf, _sector in universe.SECTOR_ETFS.items():
    SECTOR_TO_ETF.setdefault(_sector, _etf)  # first listed = the broad XL* fund
GAVE_BACK_PCT = 2.0  # a loser that was up this much first "gave it back"
QUALITY_HORIZON = 20  # trade-quality tables use one horizon so no forecast counts twice


def _window(f: sqlite3.Row, bars: pd.DataFrame) -> pd.DataFrame:
    after = bars[bars.index > pd.Timestamp(f["reference_day"])].iloc[: f["horizon_days"]]
    stop, up = f["stop"], f["direction"] == "up"
    if stop:
        hit = after["low"] <= stop if up else after["high"] >= stop
        if hit.any():
            after = after.loc[: hit.idxmax()]
    return after


def _period_return(bars: pd.DataFrame, start: str, end) -> float | None:
    if bars.empty:
        return None
    a = bars[bars.index <= pd.Timestamp(start)]
    b = bars[bars.index <= end]
    if a.empty or b.empty:
        return None
    return (float(b["close"].iloc[-1]) / float(a["close"].iloc[-1]) - 1) * 100


def measure_excursions(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """One row per scored forecast that has none yet (also fills in older ones once)."""
    now = now or utcnow()
    todo = conn.execute(
        "SELECT f.*, o.actual_return_pct FROM forecasts f JOIN forecast_outcomes o"
        " ON o.forecast_id = f.id WHERE o.direction_hit IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM forecast_excursions x WHERE x.forecast_id = f.id)"
    ).fetchall()
    cache: dict[str, pd.DataFrame] = {}

    def bars(t: str) -> pd.DataFrame:
        if t not in cache:
            cache[t] = market_data.bars(conn, t)
        return cache[t]

    rows = []
    for f in todo:
        w = _window(f, bars(f["ticker"]))
        if w.empty:
            continue
        ref, sign = f["reference_price"], 1 if f["direction"] == "up" else -1
        hi = (float(w["high"].max()) / ref - 1) * 100
        lo = (float(w["low"].min()) / ref - 1) * 100
        mfe, mae = (hi, lo) if sign > 0 else (-lo, -hi)
        end = bars(f["ticker"]).index[bars(f["ticker"]).index > pd.Timestamp(f["reference_day"])][
            : f["horizon_days"]
        ][-1]
        move = f["actual_return_pct"]
        spy = _period_return(bars(universe.BENCHMARK), f["reference_day"], end)
        etf = SECTOR_TO_ETF.get(f["sector"] or "")
        sec = _period_return(bars(etf), f["reference_day"], end) if etf else None
        rows.append(
            (
                f["id"],
                iso(now),
                len(w),
                round(max(mfe, 0.0), 4),
                round(min(mae, 0.0), 4),
                None if spy is None else round(spy, 4),
                None if spy is None else round(sign * (move - spy), 4),
                etf if sec is not None else None,
                None if sec is None else round(sec, 4),
                None if sec is None else round(sign * (move - sec), 4),
            )
        )
    with conn:
        conn.executemany(
            "INSERT INTO forecast_excursions (forecast_id, measured_at, days_held, mfe_pct,"
            " mae_pct, spy_return_pct, vs_spy_pct, sector_etf, sector_return_pct, vs_sector_pct)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


# ---------- reporting ----------


def _bucket(c: float | None) -> str:
    if c is None:
        return "no confidence given"
    return next(lab for lo, hi, lab in CONF_BUCKETS if lo <= c < hi)


def _stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    hits = [r["direction_hit"] for r in rows]
    trades = [r["trade_return_pct"] for r in rows if r["trade_return_pct"] is not None]
    errs = [abs(r["error_pct"]) for r in rows if r["error_pct"] is not None]
    acc = sum(hits) / n if n else None
    out = {
        "n": n,
        "direction_accuracy_pct": round(acc * 100, 1) if acc is not None else None,
        "avg_move_pct": round(sum(r["actual_return_pct"] for r in rows) / n, 3) if n else None,
        "trade_win_rate_pct": (
            round(sum(t > 0 for t in trades) / len(trades) * 100, 1) if trades else None
        ),
        "avg_trade_pct": round(sum(trades) / len(trades), 3) if trades else None,
        "avg_abs_error_pct": round(sum(errs) / len(errs), 3) if errs else None,
        "enough": n >= MIN_SAMPLE,
    }
    if n and acc is not None:  # 95% range for accuracy (normal approximation)
        half = 1.96 * math.sqrt(max(acc * (1 - acc), 1e-9) / n)
        out["accuracy_range_pct"] = [
            round(max(0, acc - half) * 100, 1),
            round(min(1, acc + half) * 100, 1),
        ]
    out.update(_trade_stats(trades, rows))
    conf = [r["confidence"] for r in rows if r["confidence"] is not None]
    if conf:
        out["avg_confidence_pct"] = round(sum(conf) / len(conf) * 100, 1)
    return out


def _avg(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def _trade_stats(trades: list[float], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Expectancy, profit factor, drawdown and per-trade Sharpe of a group's trade results
    (equal size, in forecast order), plus excursions and benchmark-relative moves."""
    out: dict[str, Any] = {"expectancy_pct": _avg(trades)}
    wins = sum(t for t in trades if t > 0)
    losses = -sum(t for t in trades if t < 0)
    out["profit_factor"] = round(wins / losses, 3) if losses else None
    if len(trades) >= 2:
        m = sum(trades) / len(trades)
        sd = math.sqrt(sum((t - m) ** 2 for t in trades) / (len(trades) - 1))
        out["sharpe_per_trade"] = round(m / sd, 3) if sd else None
    cum = peak = dd = 0.0
    for t in trades:
        cum += t
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    out["max_drawdown_pct"] = round(dd, 3) if trades else None
    x = [r for r in rows if r.get("mfe_pct") is not None]
    out["avg_mfe_pct"] = _avg([r["mfe_pct"] for r in x])
    out["avg_mae_pct"] = _avg([r["mae_pct"] for r in x])
    out["avg_vs_spy_pct"] = _avg([r["vs_spy_pct"] for r in x if r.get("vs_spy_pct") is not None])
    out["avg_vs_sector_pct"] = _avg(
        [r["vs_sector_pct"] for r in x if r.get("vs_sector_pct") is not None]
    )
    return out


def winners_and_losers(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """How winning and losing trades behaved on the way, from their excursions."""
    x = [r for r in rows if r.get("mfe_pct") is not None and r["trade_return_pct"] is not None]
    win = [r for r in x if r["trade_return_pct"] > 0]
    lose = [r for r in x if r["trade_return_pct"] <= 0]
    gave = [r for r in lose if r["mfe_pct"] >= GAVE_BACK_PCT]
    return {
        "winners": {
            "n": len(win),
            "avg_trade_pct": _avg([r["trade_return_pct"] for r in win]),
            "avg_mae_pct": _avg([r["mae_pct"] for r in win]),
            "avg_mfe_pct": _avg([r["mfe_pct"] for r in win]),
            "beat_spy_pct": _share([r for r in win if r.get("vs_spy_pct") is not None]),
        },
        "losers": {
            "n": len(lose),
            "avg_trade_pct": _avg([r["trade_return_pct"] for r in lose]),
            "avg_mae_pct": _avg([r["mae_pct"] for r in lose]),
            "avg_mfe_pct": _avg([r["mfe_pct"] for r in lose]),
            "gave_back_n": len(gave),
            "beat_spy_pct": _share([r for r in lose if r.get("vs_spy_pct") is not None]),
        },
    }


def _share(rows: list[dict[str, Any]]) -> float | None:
    if not rows:
        return None
    return round(sum(r["vs_spy_pct"] > 0 for r in rows) / len(rows) * 100, 1)


def report(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT f.source, f.ticker, f.sector, f.strategy, f.regime, f.horizon_days,"
            " f.confidence, f.actionable, o.actual_return_pct, o.direction_hit, o.error_pct,"
            " o.trade_return_pct, x.mfe_pct, x.mae_pct, x.vs_spy_pct, x.vs_sector_pct"
            " FROM forecasts f JOIN forecast_outcomes o ON o.forecast_id = f.id"
            " LEFT JOIN forecast_excursions x ON x.forecast_id = f.id"
            " WHERE o.direction_hit IS NOT NULL ORDER BY f.reference_day, f.id"
        )
    ]
    counts = {
        "recorded": conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0],
        "scored": len(rows),
        "unscorable": conn.execute(
            "SELECT COUNT(*) FROM forecast_outcomes WHERE direction_hit IS NULL"
        ).fetchone()[0],
    }
    counts["open"] = counts["recorded"] - counts["scored"] - counts["unscorable"]
    by_source_recorded = {
        r[0]: r[1] for r in conn.execute("SELECT source, COUNT(*) FROM forecasts GROUP BY source")
    }

    def group(key) -> dict[str, dict[str, Any]]:
        g: dict[str, list] = defaultdict(list)
        for r in rows:
            g[str(key(r))].append(r)
        return {k: _stats(v) for k, v in sorted(g.items())}

    def group20(key) -> dict[str, dict[str, Any]]:
        g: dict[str, list] = defaultdict(list)
        for r in rows:
            if r["horizon_days"] == QUALITY_HORIZON:
                g[str(key(r))].append(r)
        return {k: _stats(v) for k, v in sorted(g.items())}

    return {
        "counts": counts,
        "recorded_by_source": by_source_recorded,
        "overall": _stats(rows),
        "by_source": group(lambda r: r["source"]),
        "by_horizon": group(lambda r: f"{r['horizon_days']} days"),
        "by_strategy": group(lambda r: r["strategy"] or "none"),
        "by_sector": group(lambda r: r["sector"] or "Unknown"),
        "by_regime": group(lambda r: r["regime"] or "unknown"),
        "by_confidence": group(lambda r: _bucket(r["confidence"])),
        "by_ticker": {k: v for k, v in group(lambda r: r["ticker"]).items() if v["n"] >= 5},
        "actionable_only": _stats([r for r in rows if r["actionable"]]),
        "by_strategy_20d": group20(lambda r: r["strategy"] or "none"),
        "by_regime_20d": group20(lambda r: r["regime"] or "unknown"),
        "by_source_20d": group20(lambda r: r["source"]),
        "winners_and_losers": {
            f"{h} days": winners_and_losers([r for r in rows if r["horizon_days"] == h])
            for h in HORIZONS
            if any(r["horizon_days"] == h for r in rows)
        },
    }


def _table(title: str, groups: dict[str, dict[str, Any]], limit: int | None = None) -> list[str]:
    lines = [f"### {title}", ""]
    if not groups:
        return [*lines, "_No scored forecasts yet._", ""]
    lines += [
        "| Group | Scored | Direction right % (95% range) | Avg move % | Trade win % "
        "| Avg trade % | Avg error % | Judge? |",
        "|---|---|---|---|---|---|---|---|",
    ]
    items = sorted(groups.items(), key=lambda kv: -kv[1]["n"])
    for k, s in items[:limit] if limit else items:
        rng = s.get("accuracy_range_pct")
        acc = (
            f"{s['direction_accuracy_pct']} ({rng[0]}-{rng[1]})"
            if rng
            else s["direction_accuracy_pct"]
        )
        judge = "yes" if s["enough"] else f"too few (<{MIN_SAMPLE})"
        err = s["avg_abs_error_pct"] if s["avg_abs_error_pct"] is not None else "n/a"
        lines.append(
            f"| {k} | {s['n']} | {acc} | {s['avg_move_pct']} | {s['trade_win_rate_pct']} "
            f"| {s['avg_trade_pct']} | {err} | {judge} |"
        )
    return [*lines, ""]


def _quality_table(title: str, groups: dict[str, dict[str, Any]]) -> list[str]:
    lines = [f"### {title}", ""]
    if not groups:
        return [*lines, "_No scored 20-day forecasts yet._", ""]
    lines += [
        "| Group | Scored | Expectancy % | Profit factor | Sharpe per trade | Max drawdown % "
        "| Avg MFE % | Avg MAE % | vs SPY % | vs sector % | Judge? |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    def f(v):
        return "n/a" if v is None else v

    for k, s in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        judge = "yes" if s["enough"] else f"too few (<{MIN_SAMPLE})"
        lines.append(
            f"| {k} | {s['n']} | {f(s.get('expectancy_pct'))} | {f(s.get('profit_factor'))} "
            f"| {f(s.get('sharpe_per_trade'))} | {f(s.get('max_drawdown_pct'))} "
            f"| {f(s.get('avg_mfe_pct'))} | {f(s.get('avg_mae_pct'))} "
            f"| {f(s.get('avg_vs_spy_pct'))} | {f(s.get('avg_vs_sector_pct'))} | {judge} |"
        )
    return [*lines, ""]


def _wl_lines(wl: dict[str, dict[str, Any]]) -> list[str]:
    lines = ["## Winners and losers", ""]
    if not wl:
        return [*lines, "_No scored forecasts yet._", ""]
    lines += [
        "MFE = best point reached on the way, MAE = worst. A loser that was up "
        f"{GAVE_BACK_PCT}%+ first gave back a gain (an exit question); a winner with a deep MAE "
        "survived a lot of risk (a stop question).",
        "",
        "| Horizon | Winners | Avg win % | Winners' avg MAE % | Losers | Avg loss % "
        "| Losers' avg MFE % | Gave back a gain | Beat SPY: winners / losers % |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for h, d in wl.items():
        w, lo = d["winners"], d["losers"]
        lines.append(
            f"| {h} | {w['n']} | {w['avg_trade_pct']} | {w['avg_mae_pct']} | {lo['n']} "
            f"| {lo['avg_trade_pct']} | {lo['avg_mfe_pct']} | {lo['gave_back_n']} "
            f"| {w['beat_spy_pct']} / {lo['beat_spy_pct']} |"
        )
    return [*lines, ""]


def notes_body(rep: dict[str, Any], now: datetime) -> tuple[dict[str, Any], str]:
    c = rep["counts"]
    o = rep["overall"]
    lines = [
        "# Intelligence Dashboard",
        "",
        f"*Generated {now:%Y-%m-%d %H:%M} UTC from the forecasts table; edits here are lost.*",
        "",
        "Every forecast was recorded before its outcome and is never changed or deleted. "
        '"Direction right" and "trade" results are separate: a forecast can be right about '
        f"direction and still lose as a trade (stopped out first, or costs of {COST_PCT}%). "
        f"Groups with fewer than {MIN_SAMPLE} scored forecasts are labeled too few to judge.",
        "",
        "## Totals",
        "",
        f"- Recorded: **{c['recorded']}** "
        + "("
        + ", ".join(f"{k} {v}" for k, v in sorted(rep["recorded_by_source"].items()))
        + ")",
        f"- Scored: **{c['scored']}** · still open: {c['open']} · unscorable (no price data): "
        f"{c['unscorable']}",
    ]
    if o["n"]:
        rng = o.get("accuracy_range_pct") or ["?", "?"]
        lines += [
            f"- Direction right: **{o['direction_accuracy_pct']}%** (95% range {rng[0]}-{rng[1]}%)",
            f"- As trades: win rate {o['trade_win_rate_pct']}%, "
            f"average {o['avg_trade_pct']}% after costs",
        ]
        a = rep["actionable_only"]
        if a["n"]:
            lines.append(
                f"- Actionable forecasts only: {a['n']} scored, direction right "
                f"{a['direction_accuracy_pct']}%, average trade {a['avg_trade_pct']}%"
            )
    else:
        lines.append("- No forecast has reached its horizon yet, so there is no accuracy to show.")
    lines.append("")
    lines += ["## Breakdown", ""]
    lines += _table("By source", rep["by_source"])
    lines += _table("By horizon", rep["by_horizon"])
    lines += _table(
        "By confidence (calibration: compare stated confidence with direction right %)",
        rep["by_confidence"],
    )
    lines += _table("By strategy", rep["by_strategy"])
    lines += _table("By market regime", rep["by_regime"])
    lines += _table("By sector", rep["by_sector"])
    lines += _table("By ticker (5+ scored, top 25)", rep["by_ticker"], limit=25)
    lines += [
        "## Trade quality (20-day horizon)",
        "",
        "One result per forecast, equal size, in date order, after costs. vs SPY / vs sector = "
        "the forecast's move minus the same bet on SPY or its sector ETF (stock-specific skill).",
        "",
    ]
    lines += _quality_table("By source", rep.get("by_source_20d") or {})
    lines += _quality_table("By strategy", rep.get("by_strategy_20d") or {})
    lines += _quality_table("By market regime", rep.get("by_regime_20d") or {})
    lines += _wl_lines(rep.get("winners_and_losers") or {})
    props = {
        "kind": "dashboard",
        "dashboard": "intelligence",
        "recorded": c["recorded"],
        "scored": c["scored"],
        "direction_accuracy_pct": o["direction_accuracy_pct"],
    }
    return props, "\n".join(lines)


def write_dashboard(vault: Path, rep: dict[str, Any], now: datetime | None = None) -> str:
    now = now or utcnow()
    props, body = notes_body(rep, now)
    notes.write(vault, NOTE_PATH, props, body)
    return NOTE_PATH
