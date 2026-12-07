"""Daily, weekly and monthly reports and the dashboard, written to the vault from brain.db.

Every number comes from a stored record. When something wasn't available (a source down, too
few scored predictions) the report says so instead of filling the gap.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import activity, agents, journal, market_data, notes, scanner, universe
from app.brain.db import iso


def _since(conn: sqlite3.Connection, table: str, col: str, since: datetime) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT * FROM {table} WHERE {col} >= ? ORDER BY {col}",  # noqa: S608 - fixed names
        (iso(since),),
    ).fetchall()


def _warnings(conn: sqlite3.Connection, since: datetime) -> list[str]:
    return [
        f"{r['at'][:16]} {r['agent']}/{r['action']}: {r['detail'][:200]}"
        for r in _since(conn, "activity_log", "at", since)
        if r["level"] in ("warning", "error")
    ]


def _verdict_counts(rows: list[sqlite3.Row]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        out[r["verdict"]] = out.get(r["verdict"], 0) + 1
    return out


def _counts_text(counts: dict[str, int]) -> str:
    return ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in counts.items()) or "none"


# ---------- daily ----------


def daily(
    conn: sqlite3.Connection,
    day: str,
    now: datetime,
    scan: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    ingest: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], str]:
    reg = agents.regime_analyst(conn, day)
    lines = [
        f"# Daily briefing, {day}",
        "",
        "*Generated from stored data after the close. Research only: nothing here is an "
        "order or advice.*",
        "",
        "## Market",
        "",
    ]
    if reg.stance == "unavailable":
        lines.append(f"Unavailable: {'; '.join(reg.warnings)}")
    else:
        lines += [f"**{reg.interpretation[0]}**", "", *(f"- {f}" for f in reg.findings)]
        lines += [f"- ⚠️ {w}" for w in reg.warnings]
    lines += ["", "## Opportunities", ""]
    if scan and "candidates" in scan:
        lines.append(
            f"{len(scan['candidates'])} stocks matched an entry rule "
            f"(of {scan['symbols_scanned']}); see {notes.wikilink(day + ' scan')}."
        )
        validated = [n for n, v in scan["strategies"].items() if v == "validated"]
        lines.append(
            "Validated strategies: "
            + (
                ", ".join(validated)
                if validated
                else "none yet, so no idea can be a strong candidate"
            )
        )
    else:
        lines.append("Scan not run today." if not scan else f"Scan failed: {scan.get('error')}")
    props_today = _since(conn, "proposals", "created_at", now - timedelta(hours=20))
    if props_today:
        lines += ["", "| Ticker | Strategy | Verdict |", "|---|---|---|"]
        lines += [
            f"| {notes.wikilink(p['ticker'])} | {p['strategy']} | "
            f"{p['verdict'].replace('_', ' ')} |"
            for p in props_today
        ]
    lines += ["", "## Journal", ""]
    if review:
        p, led, cal = review["predictions"], review["ledger"], review["calibration"]
        lines.append(f"- Predictions scored today: {p['scored']}; still open: {cal['open']}")
        if cal["scored"]:
            lines.append(
                f"- All-time: right {cal['hit_rate_pct']}% of {cal['scored']} "
                f"(Brier {cal['brier']})"
            )
        lines.append(
            f"- Simulated ledger: ${led['equity']:,} equity, {len(led['open'])} open, "
            f"drawdown {led['drawdown_pct']}%"
        )
    else:
        lines.append("Journal not reviewed today.")
    lines += ["", "## Data", ""]
    exp = date.fromisoformat(day)
    fr = market_data.freshness(conn, universe.symbols(), exp)
    lines.append(
        f"- Prices: {len(fr['fresh'])} symbols up to date for {day}, "
        f"{len(fr['stale'])} behind, {len(fr['missing'])} missing"
    )
    if ingest:
        for step, out in ingest.get("steps", {}).items():
            bad = out.get("failed") or out.get("unavailable") or (out.get("errors") or [None])[0]
            if bad:
                lines.append(f"- {step}: {str(bad)[:160]}")
    warns = _warnings(conn, now - timedelta(hours=20))
    lines.append(f"- Warnings in the activity log today: {len(warns)}")
    usage = activity.usage_summary(conn, days=1, now=now)
    if usage:
        lines.append(
            "- Data calls today: "
            + ", ".join(
                f"{u['provider']} {u['calls']}"
                + (f" ({u['failed']} failed)" if u["failed"] else "")
                for u in usage
            )
            + " (all free sources, $0)"
        )
    props = {
        "kind": "daily",
        "day": day,
        "regime": reg.metrics.get("label"),
        "ideas": len(props_today),
    }
    return (
        f"01-Market-Intelligence/Daily-Market-Briefings/{day} briefing.md",
        props,
        "\n".join(lines),
    )


# ---------- weekly ----------


def weekly(conn: sqlite3.Connection, day: str, now: datetime) -> tuple[str, dict[str, Any], str]:
    since = now - timedelta(days=7)
    props_w = _since(conn, "proposals", "created_at", since)
    outcomes = conn.execute(
        "SELECT o.hit, p.metric FROM prediction_outcomes o JOIN predictions p "
        "ON p.id = o.prediction_id WHERE o.scored_at >= ? AND o.hit IS NOT NULL",
        (iso(since),),
    ).fetchall()
    closes = conn.execute(
        "SELECT e.*, pr.ticker FROM trade_events e JOIN proposals pr ON pr.id = e.proposal_id "
        "WHERE e.kind = 'close' AND e.at >= ?",
        (iso(since),),
    ).fetchall()
    led = journal.ledger(conn)
    verdicts = scanner.strategy_verdicts(conn)
    iso_week = date.fromisoformat(day).isocalendar()
    title = f"{iso_week.year}-W{iso_week.week:02d}"
    lines = [
        f"# Weekly review, {title} (to {day})",
        "",
        "*Generated from brain.db.*",
        "",
        "## Research",
        "",
        f"- Ideas written down: {len(props_w)} ({_counts_text(_verdict_counts(props_w))})",
        "",
        "## Predictions",
        "",
    ]
    if outcomes:
        hits = sum(o["hit"] for o in outcomes)
        lines.append(
            f"- Scored this week: {len(outcomes)}, right {hits / len(outcomes) * 100:.0f}%"
        )
    else:
        lines.append("- None came due this week (each needs 20 trading days).")
    lines += [
        "",
        "## Simulated ledger",
        "",
        f"- Equity ${led['equity']:,}; drawdown {led['drawdown_pct']}%; "
        f"{len(led['open'])} open; trades closed this week: {len(closes)}",
    ]
    lines += [f"  - {c['ticker']}: {json.loads(c['detail']).get('reason')}" for c in closes]
    lines += ["", "## Strategies (latest backtest verdict)", ""]
    lines += [f"- {n}: {v}" for n, v in sorted(verdicts.items())] or ["- none backtested"]
    warns = _warnings(conn, since)
    lines += ["", "## System", "", f"- Warnings this week: {len(warns)}"]
    lines += [f"  - {w}" for w in warns[-10:]]
    props = {"kind": "weekly", "week": title, "ideas": len(props_w)}
    return f"06-Performance/Weekly-Performance/{title} weekly review.md", props, "\n".join(lines)


# ---------- monthly ----------


def monthly(conn: sqlite3.Connection, month: str, now: datetime) -> tuple[str, dict[str, Any], str]:
    """`month` = YYYY-MM: ideas from that month, all predictions scored so far."""
    rows = conn.execute(
        "SELECT pr.strategy, pr.regime, pr.verdict, p.metric, o.hit, o.actual FROM proposals pr "
        "JOIN predictions p ON p.proposal_id = pr.id JOIN prediction_outcomes o "
        "ON o.prediction_id = p.id WHERE o.hit IS NOT NULL AND substr(pr.price_at, 1, 7) = ?",
        (month,),
    ).fetchall()
    n_ideas = conn.execute(
        "SELECT COUNT(*) FROM proposals WHERE substr(price_at, 1, 7) = ?", (month,)
    ).fetchone()[0]
    cal = journal.calibration(conn)
    lines = [
        f"# Monthly review, {month}",
        "",
        "*Generated from brain.db.*",
        "",
        f"Ideas written down in {month}: {n_ideas}; their predictions scored so far: {len(rows)}.",
        "",
    ]

    def table(key: str, title: str) -> list[str]:
        groups: dict[str, list] = {}
        for r in rows:
            if r["metric"] == "return_pct":
                groups.setdefault(r[key] or "unknown", []).append(r)
        if not groups:
            return []
        out = [
            "",
            f"## {title} (20-day 'up' predictions)",
            "",
            "| Group | n | Right | Avg return |",
            "|---|---|---|---|",
        ]
        for k, v in sorted(groups.items()):
            out.append(
                f"| {k} | {len(v)} | {sum(x['hit'] for x in v) / len(v) * 100:.0f}% | "
                f"{sum(x['actual'] for x in v) / len(v):+.2f}% |"
            )
        return out

    lines += table("strategy", "By strategy")
    lines += table("regime", "By market regime")
    lines += table("verdict", "By verdict")
    if not rows:
        lines.append("No predictions from this month have been scored yet.")
    lines += ["", "## All-time calibration", ""]
    if cal["scored"]:
        lines.append(f"Right {cal['hit_rate_pct']}% of {cal['scored']}; Brier {cal['brier']}.")
        lines += [
            f"- said {k}: right {v['hit_rate_pct']}% (n={v['n']})"
            for k, v in cal["by_confidence"].items()
        ]
    else:
        lines.append(cal.get("note", ""))
    if cal.get("warning"):
        lines.append(f"*{cal['warning']}*")
    lines += [
        "",
        "## Lessons",
        "",
        "*Patterns need 30+ scored predictions in a group before they mean anything; "
        "smaller groups are listed, not acted on. Strategy or risk changes always need "
        "the owner's approval.*",
    ]
    props = {"kind": "monthly", "month": month, "scored": len(rows)}
    return f"06-Performance/Monthly-Performance/{month} monthly review.md", props, "\n".join(lines)


# ---------- dashboard ----------


def dashboard(conn: sqlite3.Connection, day: str, now: datetime) -> tuple[str, dict, str]:
    led = journal.ledger(conn)
    cal = journal.calibration(conn)
    verdicts = scanner.strategy_verdicts(conn)
    counts = dict(
        conn.execute("SELECT verdict, COUNT(*) FROM proposals GROUP BY verdict").fetchall()
    )
    reg = agents.regime_analyst(conn, day)
    lines = [
        "# Trading Brain dashboard",
        "",
        f"*Updated {now.isoformat(timespec='minutes')} from brain.db. Research only.*",
        "",
        f"- Market ({day}): {reg.metrics.get('label', 'unavailable')}",
        f"- Latest briefing: {notes.wikilink(day + ' briefing')}",
        f"- Validated strategies: "
        f"{', '.join(n for n, v in verdicts.items() if v == 'validated') or 'none'} "
        f"(of {len(verdicts)} backtested)",
        f"- Ideas so far: {sum(counts.values())} ({_counts_text(counts)})",
        f"- Predictions: {cal['scored']} scored"
        + (f", right {cal['hit_rate_pct']}%" if cal["scored"] else "")
        + f", {cal['open']} open",
        f"- Simulated ledger: ${led['equity']:,}, drawdown {led['drawdown_pct']}%, "
        f"{len(led['open'])} open, {led['closed_trades']} closed",
        "",
        "Links: [[Master Dashboard]] · [[Prediction accuracy]] · [[Paper ledger]] · "
        "[[Strategy performance]] · [[Paper readiness]] · [[Risk management]]",
    ]
    return "09-Dashboards/Dashboard.md", {"kind": "dashboard"}, "\n".join(lines)


def write(root: Path, rel: str, props: dict, body: str, now: datetime) -> str:
    notes.write(root, rel, {**props, "updated": now.isoformat(timespec="seconds")}, body)
    return rel
