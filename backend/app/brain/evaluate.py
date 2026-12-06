"""Phase 10 (replay evaluation) and phase 11 (paper-validation readiness).

Replay: re-run the scanner and the research agents on past days, using only what was stored
by each day (prices up to it, SEC numbers filed by it, news published by it, memory recorded
by it), then look at what happened over the next 20 trading days. That answers, today,
"when the system said rejected / watchlist / strong candidate, was it right?".

What a replay can't do honestly is stated in its result:
  * the validation agent is left out (the backtests were run over these same dates), so no
    replayed idea can be a strong candidate;
  * news and SEC data only go back as far as they were downloaded, so older days run with
    less information than today;
  * the universe is today's list (survivorship bias).
Replay results are NOT written into the journal, the ledger or memory; they're a report.

Readiness: the written gate a strategy must pass before anyone even considers real Alpaca
paper orders for it. It only reports; switching anything on stays the owner's decision.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from app.brain import agents, journal, market_data, notes, research, scanner, universe

HORIZON = journal.HORIZON
REPLAY_CAVEATS = [
    "validation agent left out (the backtests saw these dates): no idea can be a strong candidate",
    "news and SEC data only exist from when they were first downloaded",
    "the universe is today's list of large stocks (survivorship bias)",
    "outcomes overlap in time (same market moves), so they are not independent observations",
]


def _outcome(conn: sqlite3.Connection, ticker: str, day: str, stop: float | None) -> dict | None:
    """Buy at the next open, hold 20 trading days: return, and whether the stop was touched."""
    df = market_data.bars(conn, ticker)
    if df.empty:
        return None
    after = df[df.index > pd.Timestamp(day)].head(HORIZON)
    if len(after) < HORIZON:
        return None
    entry = float(after["open"].iloc[0])
    out = {"return_pct": (float(after["close"].iloc[-1]) / entry - 1) * 100}
    if stop:
        out["stop_hit"] = bool((after["low"] <= stop).any())
    return out


def _summ(rows: list[dict]) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    rets = [r["return_pct"] for r in rows]
    stops = [r["stop_hit"] for r in rows if "stop_hit" in r]
    return {
        "n": len(rows),
        "avg_return_pct": round(sum(rets) / len(rets), 2),
        "up_pct": round(sum(x > 0 for x in rets) / len(rets) * 100, 1),
        "stop_hit_pct": round(sum(stops) / len(stops) * 100, 1) if stops else None,
    }


def replay(
    conn: sqlite3.Connection,
    days: int = 500,
    every: int = 10,
    top: int = 5,
    progress=None,
) -> dict[str, Any]:
    """Replay every `every`-th trading day over the last `days` (ending 20 trading days ago,
    so every outcome is known)."""
    spy = market_data.bars(conn, universe.BENCHMARK)
    if len(spy) < 300 + HORIZON:
        return {"error": "not enough SPY history stored (run 'ingest --steps prices')"}
    usable = list(spy.index[:-HORIZON])[-days:]
    dates = [str(d.date()) for d in usable[::every]]
    frames = agents.feature_frames(conn)
    by_conclusion: dict[str, list[dict]] = {}
    matches_all: list[dict] = []
    spy_rows: list[dict] = []
    ideas = 0
    for i, day in enumerate(dates):
        if progress:
            progress(f"replay {i + 1}/{len(dates)}: {day}")
        s = _outcome(conn, universe.BENCHMARK, day, None)
        if s:
            spy_rows.append(s)
        res = scanner.scan(conn, day=day)
        if "candidates" not in res:
            continue
        for c in res["candidates"]:
            o = _outcome(conn, c["ticker"], day, None)
            if o:
                matches_all.append(o)
        for c in res["candidates"][:top]:
            r = research.research(
                conn,
                c["ticker"],
                date.fromisoformat(day),
                c["best_strategy"],
                now=datetime.fromisoformat(day + "T21:00:00+00:00"),
                replay=True,
                frames=frames,
            )
            stop = (r.get("proposal") or {}).get("stop")
            o = _outcome(conn, c["ticker"], day, stop)
            if o:
                ideas += 1
                by_conclusion.setdefault(r["conclusion"], []).append(o)
    out = {
        "period": [dates[0], dates[-1]] if dates else None,
        "days_replayed": len(dates),
        "ideas": ideas,
        "by_conclusion": {k: _summ(v) for k, v in sorted(by_conclusion.items())},
        "all_scan_matches": _summ(matches_all),
        "spy": _summ(spy_rows),
        "caveats": REPLAY_CAVEATS,
    }
    out["reading"] = _reading(out)
    return out


def _reading(out: dict[str, Any]) -> list[str]:
    """Plain conclusions, only where the numbers support one."""
    lines = []
    bc, base = out["by_conclusion"], out["all_scan_matches"]
    rej, watch = bc.get("rejected", {}), bc.get("watchlist", {})
    if rej.get("n", 0) >= 30 and base.get("n", 0) >= 30:
        diff = rej["avg_return_pct"] - base["avg_return_pct"]
        lines.append(
            f"Rejected ideas averaged {rej['avg_return_pct']:+.2f}% over 20 days vs "
            f"{base['avg_return_pct']:+.2f}% for all scan matches: "
            + ("rejecting them helped." if diff < 0 else "rejecting them did NOT help.")
        )
    if watch.get("n", 0) >= 30:
        lines.append(
            f"Watchlist ideas: {watch['avg_return_pct']:+.2f}% average, up "
            f"{watch['up_pct']}% of the time."
        )
    if not lines:
        lines.append("Too few replayed ideas in a group (under 30) to draw a conclusion.")
    return lines


def replay_note(out: dict[str, Any], now: datetime) -> tuple[str, dict, str]:
    lines = [
        f"# Replay evaluation, {now.date()}",
        "",
        "*The research agents re-run on past days with only the data stored by each day, "
        "then checked against the next 20 trading days. Not written into the journal.*",
        "",
        f"Period {out['period'][0]} to {out['period'][1]}, {out['days_replayed']} days, "
        f"{out['ideas']} ideas researched.",
        "",
        "| Group | n | Avg 20-day return | Up | Stop touched |",
        "|---|---|---|---|---|",
    ]
    rows = [(k.replace("_", " "), v) for k, v in out["by_conclusion"].items()]
    rows += [("all scan matches", out["all_scan_matches"]), ("SPY", out["spy"])]
    for name, v in rows:
        if v.get("n"):
            stop = f"{v['stop_hit_pct']}%" if v.get("stop_hit_pct") is not None else "-"
            lines.append(
                f"| {name} | {v['n']} | {v['avg_return_pct']:+.2f}% | {v['up_pct']}% | {stop} |"
            )
    lines += [
        "",
        "## Reading",
        "",
        *(f"- {x}" for x in out["reading"]),
        "",
        "## Limits",
        "",
        *(f"- {c}" for c in out["caveats"]),
    ]
    rel = f"07-Learning/Model-Evaluations/{now.date()} replay evaluation.md"
    return rel, {"kind": "evaluation", "ideas": out["ideas"]}, "\n".join(lines)


# ---------- phase 11: paper-validation readiness ----------

MIN_SCORED = 30
MIN_LEDGER_TRADES = 20
MIN_LEDGER_DAYS = 63  # about 3 months


def readiness(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    """Each gate, with its current value. All must pass before real paper orders are even
    proposed to the owner; this function never switches anything on."""
    verdicts = scanner.strategy_verdicts(conn)
    cal = journal.calibration(conn)
    led = journal.ledger(conn)
    first_open = conn.execute("SELECT MIN(at) FROM trade_events WHERE kind = 'open'").fetchone()[0]
    ledger_days = (
        (pd.Timestamp(now or datetime.now().astimezone()) - pd.Timestamp(first_open)).days
        if first_open
        else 0
    )
    sc = cal.get("by_verdict", {}).get("strong_candidate", {})
    checks = [
        (
            "A strategy passed its out-of-sample backtest and walk-forward test",
            any(v == "validated" for v in verdicts.values()),
            ", ".join(n for n, v in verdicts.items() if v == "validated") or "none",
        ),
        (
            f"At least {MIN_SCORED} live predictions scored",
            cal["scored"] >= MIN_SCORED,
            str(cal["scored"]),
        ),
        (
            "Strong-candidate 'up' calls right more often than they said (calibrated)",
            bool(sc)
            and sc.get("n", 0) >= MIN_SCORED
            and sc["hit_rate_pct"] >= sc["avg_confidence_pct"] - 5,
            f"{sc.get('hit_rate_pct')}% right vs {sc.get('avg_confidence_pct')}% said "
            f"(n={sc.get('n', 0)})"
            if sc
            else "no scored strong candidates",
        ),
        (
            f"Simulated ledger: {MIN_LEDGER_TRADES}+ closed trades over {MIN_LEDGER_DAYS}+ days",
            led["closed_trades"] >= MIN_LEDGER_TRADES and ledger_days >= MIN_LEDGER_DAYS,
            f"{led['closed_trades']} trades over {ledger_days} days",
        ),
        (
            "Simulated ledger is profitable after costs",
            led["realized_pnl"] > 0 and led["closed_trades"] >= MIN_LEDGER_TRADES,
            f"${led['realized_pnl']:,} realized",
        ),
        (
            "Simulated ledger drawdown under 10%",
            led["drawdown_pct"] < 10,
            f"{led['drawdown_pct']}%",
        ),
        (
            "The owner has approved paper orders for that strategy",
            False,
            "never automatic: the owner decides",
        ),
    ]
    rows = [{"gate": g, "passed": bool(p), "value": v} for g, p, v in checks]
    return {"ready": all(r["passed"] for r in rows), "gates": rows}


def readiness_note(out: dict[str, Any], now: datetime) -> tuple[str, dict, str]:
    lines = [
        "# Paper-trading readiness",
        "",
        f"*Updated {now.isoformat(timespec='minutes')}. Every gate must pass before real "
        "Alpaca paper orders are even proposed. Live trading stays locked regardless.*",
        "",
        "| Gate | Passed | Now |",
        "|---|---|---|",
    ]
    lines += [
        f"| {r['gate']} | {'yes' if r['passed'] else 'no'} | {r['value']} |" for r in out["gates"]
    ]
    lines += ["", f"**Ready: {'yes' if out['ready'] else 'no'}**"]
    return (
        "06-Performance/Strategy-Attribution/Paper readiness.md",
        {"kind": "readiness"},
        "\n".join(lines),
    )


def write(root: Path, rel: str, props: dict, body: str, now: datetime) -> str:
    notes.write(root, rel, {**props, "updated": now.isoformat(timespec="seconds")}, body)
    return rel
