"""Trade journal, prediction tracking, calibration, and the simulated paper ledger.

Every research run with a complete idea (price, stop, invalidation) is written down BEFORE its
outcome is known, whatever the verdict, rejected ones included:

  * a `proposals` row (the thesis, evidence for and against, risks, verdict) and its risk check;
  * two `predictions` with a due date and a stated confidence:
      - "up after 20 trading days" (confidence = how often similar past setups were up,
        from the history agent when it had 30+ observations, else 0.5);
      - "holds above the stop for 20 trading days" (confidence 0.5: no model for it yet).

`review()` scores predictions once the prices exist and runs the simulated paper ledger:
only strong candidates that passed the risk check are "bought", at the next day's open plus
slippage, sized by the risk rules, and sold at the stop (or the open, if it gaps through) or
after 20 trading days. Nothing is sent to any broker; these are rows in brain.db.

All of these tables are append-only: a prediction is never edited after the fact.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from app.brain import market_data, notes, truth
from app.brain.db import iso, utcnow

HORIZON = 20  # trading days
START_CAPITAL = 100_000.0
SLIPPAGE_BPS = 10.0
RISK_PCT = 1.0
MAX_POSITION_PCT = 15.0
MISSING_DATA_GRACE = timedelta(days=10)


def _j(x: Any) -> str:
    return json.dumps(x, default=str)


def _report(result: dict[str, Any], agent: str) -> dict[str, Any] | None:
    return next((r for r in result["reports"] if r["agent"] == agent), None)


def _due(day: str, n: int = HORIZON) -> str:
    """Estimated due date: n weekdays after `day` (holidays aren't known; scoring counts real
    trading days in the stored prices, this is only when to start trying)."""
    return (pd.Timestamp(day) + pd.offsets.BDay(n)).date().isoformat()


def history_confidence(result: dict[str, Any]) -> tuple[float, str]:
    h = _report(result, "history")
    m = (h or {}).get("metrics") or {}
    if m.get("observations", 0) >= 30 and m.get("hit_rate_pct") is not None:
        p = min(0.95, max(0.05, m["hit_rate_pct"] / 100))
        return round(p, 3), f"history agent: {m['observations']} similar setups"
    return 0.5, "no reliable estimate (fewer than 30 similar setups)"


def record(conn: sqlite3.Connection, result: dict[str, Any], now: datetime | None = None) -> str:
    """Write a research result into the journal. Returns the proposal id, or "" when the
    idea is incomplete (no price or stop) and nothing could be predicted. Running research on
    the same stock, day and strategy again doesn't add a second entry."""
    now = now or utcnow()
    prop = result.get("proposal")
    if not prop or not prop.get("price") or not prop.get("stop"):
        return ""
    pid = f"p:{prop['price_day']}:{result['ticker']}:{result.get('strategy') or 'none'}"
    if conn.execute("SELECT 1 FROM proposals WHERE id = ?", (pid,)).fetchone():
        return pid
    reports = {r["agent"]: r for r in result["reports"]}
    risk = reports.get("risk") or {}
    regime = reports.get("regime", {}).get("metrics", {}).get("label")
    conf, why = history_confidence(result)
    for_ = [
        f"{a}: {' '.join(r['interpretation'])}"
        for a, r in reports.items()
        if r["stance"] == "supportive"
    ]
    against = [
        f"{a}: {' '.join(r['interpretation'] or r['findings'][:1])}"
        for a, r in reports.items()
        if r["stance"] in ("against", "rejected")
    ]
    with conn:
        conn.execute(
            "INSERT INTO proposals (id, created_at, ticker, side, strategy, strategy_version, "
            "regime, price, price_at, entry, exit, invalidation, hold_days, confidence, "
            "evidence_for, evidence_against, catalysts, risks, comparisons, sources, verdict, "
            "model_version, data_timestamp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                iso(now),
                result["ticker"],
                "long",
                result.get("strategy") or "none",
                None,
                regime,
                prop["price"],
                prop["price_day"],
                _j({"rule": "buy at the next day's open", "reference_close": prop["price"]}),
                _j({"stop": prop["stop"], "max_hold_days": HORIZON}),
                prop["invalidation"],
                HORIZON,
                conf,
                _j(for_),
                _j(against),
                _j(reports.get("catalyst", {}).get("findings", [])[:5]),
                _j((risk.get("findings") or []) + (risk.get("warnings") or [])),
                _j([]),
                _j([d for r in reports.values() for d in r["data_used"]]),
                result["conclusion"],
                result["model_version"],
                prop["price_day"],
            ),
        )
        reasons = [
            f[len("Rejected: ") :] for f in risk.get("findings", []) if f.startswith("Rejected: ")
        ]
        conn.execute(
            "INSERT INTO risk_checks (proposal_id, created_at, passed, reasons, limits) "
            "VALUES (?,?,?,?,?)",
            (
                pid,
                iso(now),
                int(risk.get("stance") == "supportive"),
                _j(reasons),
                _j(risk.get("metrics", {}).get("size") or {}),
            ),
        )
        common = (iso(now), result.get("record_id"), pid, result["ticker"])
        tail = (HORIZON, _due(prop["price_day"]))
        conn.execute(
            "INSERT INTO predictions (id, created_at, record_id, proposal_id, ticker, statement, "
            "metric, direction, threshold, horizon_days, due_at, confidence, reference_price, "
            "reference_at, model_version, data_timestamp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"{pid}:up20",
                *common,
                f"{result['ticker']} closes above {prop['price']} after {HORIZON} trading days "
                f"({why})",
                "return_pct",
                "above",
                0.0,
                *tail,
                conf,
                prop["price"],
                prop["price_day"],
                result["model_version"],
                prop["price_day"],
            ),
        )
        conn.execute(
            "INSERT INTO predictions (id, created_at, record_id, proposal_id, ticker, statement, "
            "metric, direction, threshold, horizon_days, due_at, confidence, reference_price, "
            "reference_at, model_version, data_timestamp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"{pid}:stop20",
                *common,
                f"{result['ticker']} never closes below {prop['stop']} in {HORIZON} trading days",
                "min_close",
                "above",
                prop["stop"],
                *tail,
                0.5,
                prop["price"],
                prop["price_day"],
                result["model_version"],
                prop["price_day"],
            ),
        )
    truth.record_research(conn, pid, result, now)
    return pid


# ---------- scoring ----------


def _after(conn: sqlite3.Connection, ticker: str, day: str) -> pd.DataFrame:
    df = market_data.bars(conn, ticker)
    return df if df.empty else df[df.index > pd.Timestamp(day)]


def score_predictions(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    rows = conn.execute(
        "SELECT p.* FROM predictions p WHERE p.due_at <= ? AND NOT EXISTS "
        "(SELECT 1 FROM prediction_outcomes o WHERE o.prediction_id = p.id)",
        (now.date().isoformat(),),
    ).fetchall()
    scored = missing = waiting = 0
    for p in rows:
        after = _after(conn, p["ticker"], p["reference_at"]).head(p["horizon_days"])
        if len(after) < p["horizon_days"]:
            if now.date() > pd.Timestamp(p["due_at"]).date() + MISSING_DATA_GRACE:
                with conn:
                    conn.execute(
                        "INSERT INTO prediction_outcomes (prediction_id, scored_at, actual, hit, "
                        "note) VALUES (?,?,?,?,?)",
                        (
                            p["id"],
                            iso(now),
                            None,
                            None,
                            f"only {len(after)} of {p['horizon_days']} trading days of prices",
                        ),
                    )
                missing += 1
            else:
                waiting += 1
            continue
        if p["metric"] == "return_pct":
            actual = (float(after["close"].iloc[-1]) / p["reference_price"] - 1) * 100
        elif p["metric"] == "min_close":
            actual = float(after["close"].min())
        else:
            continue
        hit = actual > p["threshold"] if p["direction"] == "above" else actual < p["threshold"]
        with conn:
            conn.execute(
                "INSERT INTO prediction_outcomes (prediction_id, scored_at, actual, hit, note) "
                "VALUES (?,?,?,?,?)",
                (
                    p["id"],
                    iso(now),
                    round(actual, 4),
                    int(hit),
                    f"through {after.index[-1].date()}",
                ),
            )
        scored += 1
    return {"scored": scored, "missing_data": missing, "waiting_for_prices": waiting}


def calibration(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT p.id, p.confidence, p.metric, pr.verdict, o.hit FROM predictions p "
        "JOIN prediction_outcomes o ON o.prediction_id = p.id "
        "JOIN proposals pr ON pr.id = p.proposal_id WHERE o.hit IS NOT NULL"
    ).fetchall()
    open_n = conn.execute(
        "SELECT COUNT(*) FROM predictions p WHERE NOT EXISTS "
        "(SELECT 1 FROM prediction_outcomes o WHERE o.prediction_id = p.id)"
    ).fetchone()[0]
    out: dict[str, Any] = {"scored": len(rows), "open": open_n}
    if not rows:
        out["note"] = "no predictions scored yet (each needs 20 trading days)"
        return out
    out["hit_rate_pct"] = round(sum(r["hit"] for r in rows) / len(rows) * 100, 1)
    out["brier"] = round(sum((r["confidence"] - r["hit"]) ** 2 for r in rows) / len(rows), 4)
    groups: dict[str, dict[str, list]] = {"by_verdict": {}, "by_kind": {}, "by_confidence": {}}
    for r in rows:
        b = (
            "under 40%"
            if r["confidence"] < 0.4
            else ("40-60%" if r["confidence"] <= 0.6 else "over 60%")
        )
        for g, key in (
            ("by_verdict", r["verdict"]),
            ("by_kind", r["metric"]),
            ("by_confidence", b),
        ):
            groups[g].setdefault(key, []).append(r)
    for g, d in groups.items():
        out[g] = {
            k: {
                "n": len(v),
                "hit_rate_pct": round(sum(x["hit"] for x in v) / len(v) * 100, 1),
                "avg_confidence_pct": round(sum(x["confidence"] for x in v) / len(v) * 100, 1),
            }
            for k, v in d.items()
        }
    if len(rows) < 30:
        out["warning"] = f"only {len(rows)} scored predictions: too few to judge accuracy"
    return out


# ---------- simulated paper ledger ----------


def _events(conn: sqlite3.Connection, pid: str) -> dict[str, sqlite3.Row]:
    return {
        r["kind"]: r
        for r in conn.execute(
            "SELECT * FROM trade_events WHERE proposal_id = ? ORDER BY id", (pid,)
        )
        if r["kind"] in ("open", "close")
    }


def ledger(conn: sqlite3.Connection) -> dict[str, Any]:
    """Equity, open positions and drawdown of the simulated ledger (marked at last close)."""
    realized, curve, positions, open_list = 0.0, [START_CAPITAL], {}, []
    rows = conn.execute(
        "SELECT pr.id, pr.ticker FROM proposals pr WHERE EXISTS "
        "(SELECT 1 FROM trade_events e WHERE e.proposal_id = pr.id AND e.kind = 'open') "
        "ORDER BY pr.created_at"
    ).fetchall()
    closed = []
    for r in rows:
        ev = _events(conn, r["id"])
        o = ev["open"]
        if "close" in ev:
            c = ev["close"]
            pnl = (c["price"] - o["price"]) * o["qty"]
            closed.append((c["at"], pnl, r["ticker"], json.loads(c["detail"])))
        else:
            last = market_data.bars(conn, r["ticker"], limit_days=1)
            px = float(last["close"].iloc[-1]) if not last.empty else o["price"]
            positions[r["ticker"]] = positions.get(r["ticker"], 0.0) + px * o["qty"]
            open_list.append(
                {
                    "ticker": r["ticker"],
                    "qty": o["qty"],
                    "entry": o["price"],
                    "last": round(px, 2),
                    "opened": o["at"][:10],
                    "pnl": round((px - o["price"]) * o["qty"], 2),
                }
            )
    for _, pnl, _, _ in sorted(closed):
        realized += pnl
        curve.append(START_CAPITAL + realized)
    unrealized = sum(p["pnl"] for p in open_list)
    equity = START_CAPITAL + realized + unrealized
    peak = max([*curve, equity])
    wins = [c for c in closed if c[1] > 0]
    return {
        "equity": round(equity, 2),
        "realized_pnl": round(realized, 2),
        "unrealized_pnl": round(unrealized, 2),
        "drawdown_pct": round((peak - equity) / peak * 100, 2) if peak else 0.0,
        "positions": positions,
        "open": open_list,
        "closed_trades": len(closed),
        "win_rate_pct": round(len(wins) / len(closed) * 100, 1) if closed else None,
    }


def run_ledger(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    slip = SLIPPAGE_BPS / 10_000
    opened = closed = 0
    cands = conn.execute(
        "SELECT pr.* FROM proposals pr JOIN risk_checks rc ON rc.proposal_id = pr.id "
        "WHERE pr.verdict = 'strong_candidate' AND rc.passed = 1 ORDER BY pr.created_at"
    ).fetchall()
    for pr in cands:
        ev = _events(conn, pr["id"])
        stop = json.loads(pr["exit"])["stop"]
        if "open" not in ev:
            after = _after(conn, pr["ticker"], pr["price_at"])
            if after.empty:
                continue
            day, bar = after.index[0], after.iloc[0]
            entry = float(bar["open"]) * (1 + slip)
            if entry <= stop:
                with conn:
                    conn.execute(
                        "INSERT INTO trade_events (proposal_id, at, kind, detail) VALUES (?,?,?,?)",
                        (
                            pr["id"],
                            iso(now),
                            "note",
                            _j(
                                {"skipped": f"opened at {entry:.2f}, already below the stop {stop}"}
                            ),
                        ),
                    )
                continue
            eq = ledger(conn)["equity"]
            qty = math.floor(
                min(eq * RISK_PCT / 100 / (entry - stop), eq * MAX_POSITION_PCT / 100 / entry)
            )
            if qty <= 0:
                continue
            with conn:
                conn.execute(
                    "INSERT INTO trade_events (proposal_id, at, kind, price, qty, slippage, "
                    "detail) VALUES (?,?,?,?,?,?,?)",
                    (
                        pr["id"],
                        f"{day.date()}T14:30:00+00:00",
                        "open",
                        round(entry, 4),
                        qty,
                        round(float(bar["open"]) * slip * qty, 2),
                        _j({"simulated": True, "stop": stop}),
                    ),
                )
            opened += 1
            ev = _events(conn, pr["id"])
        if "close" in ev:
            continue
        o = ev["open"]
        held = _after(conn, pr["ticker"], o["at"][:10])
        held = pd.concat([market_data.bars(conn, pr["ticker"], until=o["at"][:10]).tail(1), held])
        exit_px = reason = exit_day = None
        hi, lo = o["price"], o["price"]
        for i, (day, bar) in enumerate(held.iterrows()):
            hi, lo = max(hi, bar["high"]), min(lo, bar["low"])
            if i > 0 and bar["open"] <= stop:
                exit_px, reason, exit_day = float(bar["open"]), "gapped below the stop", day
                break
            if bar["low"] <= stop:
                exit_px, reason, exit_day = stop, "stop", day
                break
            if i + 1 >= HORIZON:
                exit_px, reason, exit_day = float(bar["close"]), f"{HORIZON} trading days", day
                break
        if exit_px is None:
            continue
        fill = exit_px * (1 - slip)
        with conn:
            conn.execute(
                "INSERT INTO trade_events (proposal_id, at, kind, price, qty, slippage, detail) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    pr["id"],
                    f"{exit_day.date()}T21:00:00+00:00",
                    "close",
                    round(fill, 4),
                    o["qty"],
                    round(exit_px * slip * o["qty"], 2),
                    _j(
                        {
                            "simulated": True,
                            "reason": reason,
                            "mfe_pct": round((hi / o["price"] - 1) * 100, 2),
                            "mae_pct": round((lo / o["price"] - 1) * 100, 2),
                            "followed_plan": True,
                        }
                    ),
                ),
            )
        closed += 1
    return {"opened": opened, "closed": closed}


def review(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    return {
        "predictions": score_predictions(conn, now),
        "paper_ledger": run_ledger(conn, now),
        "calibration": calibration(conn),
        "ledger": ledger(conn),
    }


# ---------- notes ----------


def notes_body(out: dict[str, Any]) -> dict[str, str]:
    cal, led = out["calibration"], out["ledger"]
    acc = [
        "# Prediction accuracy",
        "",
        "*Generated from brain.db. Every prediction was written down before its outcome.*",
        "",
        f"- Scored: {cal['scored']}, still open: {cal['open']}",
    ]
    if cal["scored"]:
        acc += [
            f"- Right {cal['hit_rate_pct']}% of the time; Brier score {cal['brier']} "
            "(0 = perfect, 0.25 = coin flip at 50%)"
        ]
        for g, title in (
            ("by_verdict", "By verdict"),
            ("by_kind", "By prediction"),
            ("by_confidence", "By stated confidence"),
        ):
            acc += ["", f"## {title}", "", "| Group | n | Right | Said |", "|---|---|---|---|"]
            acc += [
                f"| {k} | {v['n']} | {v['hit_rate_pct']}% | {v['avg_confidence_pct']}% |"
                for k, v in cal[g].items()
            ]
    if cal.get("warning") or cal.get("note"):
        acc += ["", f"*{cal.get('warning') or cal.get('note')}*"]
    lg = [
        "# Simulated paper ledger",
        "",
        "*Simulated trades in brain.db only: no orders go to any broker. Only strong "
        "candidates that pass the risk check are entered, at the next open plus slippage.*",
        "",
        f"- Equity ${led['equity']:,} (start ${START_CAPITAL:,.0f}); realized "
        f"${led['realized_pnl']:,}, open ${led['unrealized_pnl']:,}; drawdown "
        f"{led['drawdown_pct']}%",
        f"- Closed trades: {led['closed_trades']}"
        + (f", {led['win_rate_pct']}% winners" if led["win_rate_pct"] is not None else ""),
    ]
    if led["open"]:
        lg += ["", "| Ticker | Qty | Entry | Last | P&L | Opened |", "|---|---|---|---|---|---|"]
        lg += [
            f"| {notes.wikilink(p['ticker'])} | {p['qty']} | {p['entry']} | {p['last']} | "
            f"{p['pnl']} | {p['opened']} |"
            for p in led["open"]
        ]
    return {
        "06-Performance/Prediction-Accuracy/Prediction accuracy.md": "\n".join(acc),
        "05-Trade-Intelligence/Trade-Journal/Paper ledger.md": "\n".join(lg),
    }


def write_notes(root: Path, out: dict[str, Any], now: datetime) -> list[str]:
    paths = []
    for rel, body in notes_body(out).items():
        notes.write(
            root, rel, {"kind": "performance", "updated": now.isoformat(timespec="seconds")}, body
        )
        paths.append(rel)
    return paths
