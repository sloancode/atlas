"""Opportunity scanner: which stocks match a strategy's entry rules on the latest closed day.

It reuses the backtested entry rules in swing.py exactly, so what the scanner finds is what
the backtest measured. A match is only a lead: each strategy's latest backtest verdict is shown
next to it, and the research agents and the risk check decide what happens to it. Nothing here
trades.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from app.brain import market_data, notes, swing, universe

LOOKBACK_DAYS = 300  # enough for the 200-day average and 126-day returns


def strategy_verdicts(conn: sqlite3.Connection) -> dict[str, str]:
    """Latest test-period verdict per strategy name ("not backtested" if none)."""
    from app.brain.validation import verdict

    out: dict[str, str] = {}
    rows = conn.execute(
        "SELECT v.name, b.metrics FROM backtests b JOIN strategy_versions v "
        "ON v.id = b.strategy_version_id WHERE b.split = 'test' ORDER BY b.created_at"
    ).fetchall()
    for r in rows:  # later rows overwrite earlier ones
        out[r["name"]] = verdict(json.loads(r["metrics"]))[0]
    return out


def scan(
    conn: sqlite3.Connection,
    day: str | None = None,
    strategies: list[str] | None = None,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Match every strategy's entry rule on `day` (default: the latest stored SPY day)."""
    syms = symbols or universe.symbols()
    raw = {s: market_data.bars(conn, s, until=day, limit_days=LOOKBACK_DAYS) for s in syms}
    panel = swing.prepare({s: d for s, d in raw.items() if not d.empty})
    bench = panel.get(universe.BENCHMARK)
    if bench is None or len(bench) < 2:
        return {"error": "no SPY prices stored yet; run 'ingest --steps prices' first"}
    today = bench.index[-1]
    prev = bench.index[-2]
    verdicts = strategy_verdicts(conn)
    # research, risk checks and the ledger are long-only, so short-side rules aren't scanned
    names = strategies or [n for n, st in swing.STRATEGIES.items() if st.side == "long"]
    by_symbol: dict[str, dict[str, Any]] = {}
    skipped_stale = 0
    earnings = swing.earnings_days(conn)
    for name in names:
        strat = swing.STRATEGIES[name]
        ctx = swing._context(panel, today, prev, strat, earnings)  # noqa: SLF001
        for sym, d in panel.items():
            if sym == universe.BENCHMARK or today not in d.index:
                if sym != universe.BENCHMARK and name == names[0]:
                    skipped_stale += 1
                continue
            if not swing.fast_panel(panel).member(sym, today):  # not in the index yet (replays)
                continue
            row = d.loc[today]
            if row["close"] < swing.SimConfig().min_price:
                continue
            score = strat.entry(row, ctx, strat.params)
            if score is None or pd.isna(score):
                continue
            hit = by_symbol.setdefault(
                sym,
                {"ticker": sym, "close": round(float(row["close"]), 2), "strategies": []},
            )
            hit["strategies"].append(
                {
                    "name": name,
                    "score": round(float(score), 4),
                    "verdict": verdicts.get(name, "not backtested"),
                }
            )
    for hit in by_symbol.values():
        hit["validated"] = any(s["verdict"] == "validated" for s in hit["strategies"])
        hit["best_strategy"] = max(
            hit["strategies"], key=lambda s: (s["verdict"] == "validated", s["score"])
        )["name"]
    ranked = sorted(
        by_symbol.values(),
        key=lambda h: (h["validated"], len(h["strategies"])),
        reverse=True,
    )
    return {
        "day": str(today.date()),
        "candidates": ranked,
        "strategies": {n: verdicts.get(n, "not backtested") for n in names},
        "symbols_scanned": len(panel) - 1,
        "symbols_without_today": skipped_stale,
    }


def note(result: dict[str, Any]) -> tuple[dict[str, Any], str]:
    lines = [
        f"# Opportunity scan, {result['day']}",
        "",
        "*Generated from stored prices with the backtested entry rules. A match is a lead, not "
        "a recommendation: the research agents and the risk check decide what happens to it.*",
        "",
        "## Strategy verdicts (latest backtest)",
        "",
        *(f"- {n}: {v}" for n, v in result["strategies"].items()),
        "",
        f"## Matches ({len(result['candidates'])} of {result['symbols_scanned']} symbols)",
        "",
    ]
    if not result["candidates"]:
        lines.append("No stock matched any entry rule today.")
    else:
        lines += ["| Ticker | Close | Strategies | Any validated? |", "|---|---|---|---|"]
        for c in result["candidates"]:
            strats = ", ".join(f"{s['name']} ({s['verdict']})" for s in c["strategies"])
            lines.append(
                f"| {notes.wikilink(c['ticker'])} | {c['close']} | {strats} | "
                f"{'yes' if c['validated'] else 'no'} |"
            )
    props = {"kind": "scan", "day": result["day"], "matches": len(result["candidates"])}
    return props, "\n".join(lines)


def write_note(root: Path, result: dict[str, Any], now: datetime) -> str:
    props, body = note(result)
    rel = f"05-Trade-Intelligence/Opportunity-Scanner/{result['day']} scan.md"
    notes.write(root, rel, {**props, "updated": now.isoformat(timespec="seconds")}, body)
    return rel
