"""The overview dashboards: Master, Strategy and System (the Intelligence Dashboard is in
truth.py). Every number is read from brain.db records at the time of writing; nothing is
estimated or filled in. Where there are no records yet, the page says so.

- Master Dashboard: one screen of what matters and what needs attention, linking the rest.
- Strategy Dashboard: per strategy, backtest (test period), promotion stage, and how its
  live scan forecasts have actually done.
- System Dashboard: data freshness, API calls and failures, errors, the last daily run,
  database size and integrity, meaning-search coverage, backups.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import (
    activity,
    db,
    journal,
    llm,
    notes,
    portfolio,
    promotion,
    quality,
    swing,
    trading_view,
    truth,
    validation,
)
from app.brain.db import iso, utcnow

MASTER = "09-Dashboards/Master Dashboard.md"
STRATEGY = "09-Dashboards/Strategy Dashboard.md"
SYSTEM = "09-Dashboards/System Dashboard.md"
STALE_PRICE_DAYS = 4  # calendar days without a new SPY bar before prices count as stale
CAP_WARN = 0.8  # warn when Claude spending reaches this share of a cap


def _v(x: Any, suffix: str = "") -> str:
    return "n/a" if x is None else f"{x}{suffix}"


# ---------- data gathering (records only) ----------


def strategy_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    by_strat = truth.report(conn)["by_strategy"]
    rows = []
    for name, strat in swing.STRATEGIES.items():
        bt = promotion._latest_backtests(conn, strat)
        test = bt.get("test", {}).get("metrics")
        st = promotion.status(conn, strat)
        live = by_strat.get(name)
        rows.append(
            {
                "name": name,
                "version": strat.version,
                "tested": test is not None,
                "test_return_pct": test.get("total_return_pct") if test else None,
                "test_sharpe": test.get("sharpe") if test else None,
                "spy_sharpe": (test.get("benchmark") or {}).get("sharpe") if test else None,
                "test_trades": test.get("trades") if test else None,
                "test_max_dd_pct": test.get("max_drawdown_pct") if test else None,
                "verdict": validation.verdict(test)[0] if test else "not backtested",
                "tested_at": bt["test"]["at"][:10] if test else None,
                "stage": st["stage"],
                "stage_outcome": st["outcome"],
                "approved_by": st.get("approved_by"),
                "live_forecasts": live["n"] if live else 0,
                "live_hit_pct": live["direction_accuracy_pct"] if live else None,
                "live_avg_trade_pct": live["avg_trade_pct"] if live else None,
                "live_enough": bool(live and live["enough"]),
            }
        )
    return rows


def system_status(
    conn: sqlite3.Connection, db_path: Path | None, now: datetime | None = None
) -> dict[str, Any]:
    now = now or utcnow()
    week = iso(now - timedelta(days=7))
    spy_day = conn.execute("SELECT MAX(day) FROM daily_bars WHERE symbol='SPY'").fetchone()[0]
    sym_total = conn.execute("SELECT COUNT(DISTINCT symbol) FROM daily_bars").fetchone()[0]
    sym_current = (
        conn.execute(
            "SELECT COUNT(DISTINCT symbol) FROM daily_bars WHERE day = ?", (spy_day,)
        ).fetchone()[0]
        if spy_day
        else 0
    )
    latest_by_cat = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT category, MAX(COALESCE(published_at, retrieved_at)) FROM records "
            "WHERE category IN ('news', 'filing') GROUP BY category"
        )
    }
    macro_day = conn.execute("SELECT MAX(day) FROM macro_series").fetchone()[0]
    si_day = conn.execute("SELECT MAX(settlement_date) FROM short_interest").fetchone()[0]
    usage = activity.usage_summary(conn, days=7, now=now)
    errors = [
        dict(r)
        for r in conn.execute(
            "SELECT at, agent, action, detail FROM activity_log WHERE level = 'error' "
            "AND at >= ? ORDER BY id DESC LIMIT 10",
            (week,),
        )
    ]
    daily = conn.execute(
        "SELECT at, level, detail FROM activity_log WHERE agent = 'automation' "
        "AND action = 'daily' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    records = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    embedded = conn.execute("SELECT COUNT(DISTINCT record_id) FROM record_embeddings").fetchone()[0]
    backups: list[str] = []
    size_mb = None
    if db_path is not None and str(db_path) != ":memory:":
        p = Path(db_path)
        if p.exists():
            size_mb = round(p.stat().st_size / 1e6, 1)
        bdir = p.parent / "brain-backups"
        if bdir.exists():
            backups = sorted(x.name for x in bdir.glob("brain-*.db.gz"))
    stale = None
    if spy_day:
        stale = (now.date() - date.fromisoformat(spy_day)).days > STALE_PRICE_DAYS
    return {
        "prices": {
            "spy_last_day": spy_day,
            "symbols": sym_total,
            "symbols_on_last_day": sym_current,
            "stale": stale,
        },
        "latest": {
            "news": latest_by_cat.get("news"),
            "filings": latest_by_cat.get("filing"),
            "macro": macro_day,
            "short_interest": si_day,
        },
        "api_7d": usage,
        "errors_7d": errors,
        "last_daily": dict(daily) if daily else None,
        "rows": db.counts(conn),
        "records": records,
        "embedded": embedded,
        "db_size_mb": size_mb,
        "schema_version": db.SCHEMA_VERSION,
        "problems": db.check(conn),
        "backups": backups,
    }


def attention(
    conn: sqlite3.Connection,
    sysst: dict[str, Any],
    strategies: list[dict[str, Any]],
    now: datetime,
) -> list[str]:
    """Things a person should look at, each tied to a stored record."""
    out = []
    for scope, a in portfolio.latest(conn).items():
        for b in a.get("breaches", []):
            out.append(f"Portfolio ({scope}): {b}")
    cl = llm.status(conn, now)
    if not cl["enabled"]:
        out.append(f"Claude research layer off: {cl['why_off']}")
    caps = cl["caps"]
    if caps["daily_usd"] and cl["today"]["usd"] >= CAP_WARN * caps["daily_usd"]:
        out.append(f"Claude spending today ${cl['today']['usd']} of ${caps['daily_usd']}")
    if caps["monthly_usd"] and cl["month"]["usd"] >= CAP_WARN * caps["monthly_usd"]:
        out.append(f"Claude spending this month ${cl['month']['usd']} of ${caps['monthly_usd']}")
    if not sysst["prices"]["spy_last_day"]:
        out.append("No prices stored yet: run `ingest`")
    elif sysst["prices"]["stale"]:
        out.append(f"Prices are stale: last SPY bar {sysst['prices']['spy_last_day']}")
    d = sysst["last_daily"]
    if d and d["level"] != "info":
        out.append(f"Last daily run had failures ({d['at'][:16]}): {d['detail']}")
    if sysst["problems"]:
        out.append(f"Database check: {'; '.join(sysst['problems'][:3])}")
    for s in strategies:
        if s["stage"] == "promotion_review" and s["stage_outcome"] == "passed":
            out.append(f"{s['name']} passed promotion review and waits for the owner's decision")
    return out


# ---------- pages ----------


def master_body(
    conn: sqlite3.Connection, day: str, sysst: dict, strategies: list[dict], now: datetime
) -> str:
    led = journal.ledger(conn)
    tr = truth.report(conn)
    cl = llm.status(conn, now)
    q = quality.report(conn, now)
    port = portfolio.latest(conn)
    validated = [s["name"] for s in strategies if s["verdict"] == "validated"]
    furthest = [s for s in strategies if s["stage"] in ("paper", "promotion_review", "approved")]
    att = attention(conn, sysst, strategies, now)
    o, c = tr["overall"], tr["counts"]
    lines = [
        "# Master Dashboard",
        "",
        f"*Generated {now:%Y-%m-%d %H:%M} UTC from brain.db for market day {day}. Research only;"
        " nothing here places orders.*",
        "",
        "## Needs attention",
        "",
        *([f"- {a}" for a in att] or ["- Nothing flagged."]),
        "",
        "## At a glance",
        "",
        "| Area | Now | Details |",
        "|---|---|---|",
        f"| Forecasts | {c['recorded']} recorded, {c['scored']} scored, direction right "
        f"{_v(o['direction_accuracy_pct'], '%')}"
        f"{'' if o['enough'] else ' (too few to judge)'} | [[Intelligence Dashboard]] |",
        f"| Strategies | {len(validated)} of {len(strategies)} validated"
        f"{': ' + ', '.join(validated) if validated else ''}; "
        f"{len(furthest)} at paper stage or later | [[Strategy Dashboard]] · "
        "[[Promotion board]] |",
        f"| Simulated ledger | ${led['equity']:,.0f}, drawdown {led['drawdown_pct']}%, "
        f"{len(led['open'])} open, {led['closed_trades']} closed | [[Paper ledger]] |",
    ]
    for scope, title in (("research", "Research book risk"), ("live", "Live paper account risk")):
        a = port.get(scope)
        if a and a.get("scenarios"):
            m = a["scenarios"]["market_shock"]
            lines.append(
                f"| {title} | SPY -10% costs {m['loss_pct']}%; "
                f"{len(a['breaches'])} limit(s) broken ({a['day']}) | [[Portfolio risk]] |"
            )
        elif a:
            lines.append(f"| {title} | no open positions ({a['day']}) | [[Portfolio risk]] |")
    lines += [
        f"| Claude (research) | {'on' if cl['enabled'] else 'off'}; today ${cl['today']['usd']}"
        f" of ${cl['caps']['daily_usd']}, month ${cl['month']['usd']} of "
        f"${cl['caps']['monthly_usd']} | [[Claude usage]] |",
        f"| News quality (30 days) | {q['labelled']} stories labelled, "
        f"{q['unverifiable']} unverifiable, {q['conflicts']} conflicts | [[Research quality]] |",
        f"| System | prices to {_v(sysst['prices']['spy_last_day'])}, "
        f"{len(sysst['errors_7d'])} errors this week, "
        f"{'healthy' if not sysst['problems'] else 'database problems'} | [[System Dashboard]] |",
        "",
        "Other pages: [[Trading Dashboard]] · [[Dashboard]] · [[Prediction accuracy]] · "
        "[[Paper readiness]] · [[Adversarial reviews]]",
    ]
    return "\n".join(lines) + "\n"


def strategy_body(rows: list[dict], now: datetime) -> str:
    lines = [
        "# Strategy Dashboard",
        "",
        f"*Generated {now:%Y-%m-%d %H:%M} UTC from `backtests`, `strategy_stages` and "
        "`forecasts`.*",
        "",
        "Backtest columns are the latest test period (data the rules were not tuned on). "
        "Live columns are scan forecasts scored after the fact, all horizons together; "
        f"fewer than {truth.MIN_SAMPLE} is too few to judge. A backtest can look good by luck: "
        "the promotion stages and live results are the stronger evidence.",
        "",
        "| Strategy | Test return % | Sharpe (SPY) | Trades | Max DD % | Verdict | Stage |"
        " Live forecasts | Live right % | Live avg trade % |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in sorted(rows, key=lambda r: -(r["test_sharpe"] or -99)):
        stage = (
            f"{r['stage']} ({r['stage_outcome']})" if r["stage"] else r["stage_outcome"] or "n/a"
        )
        if r["approved_by"]:
            stage += f", approved by {r['approved_by']}"
        right = _v(r["live_hit_pct"])
        if r["live_forecasts"] and not r["live_enough"]:
            right += " (too few)"
        lines.append(
            f"| {r['name']} | {_v(r['test_return_pct'])} | {_v(r['test_sharpe'])} "
            f"({_v(r['spy_sharpe'])}) | {_v(r['test_trades'])} | {_v(r['test_max_dd_pct'])} | "
            f"{r['verdict']} | {stage} | {r['live_forecasts']} | {right} | "
            f"{_v(r['live_avg_trade_pct'])} |"
        )
    untested = [r["name"] for r in rows if not r["tested"]]
    if untested:
        lines += ["", f"Not backtested yet: {', '.join(untested)}."]
    return "\n".join(lines) + "\n"


def system_body(s: dict[str, Any], now: datetime) -> str:
    p, lt = s["prices"], s["latest"]
    lines = [
        "# System Dashboard",
        "",
        f"*Generated {now:%Y-%m-%d %H:%M} UTC from brain.db.*",
        "",
        "## Data freshness",
        "",
        f"- Prices: last SPY bar {_v(p['spy_last_day'])}"
        f"{' (STALE)' if p['stale'] else ''}; {p['symbols_on_last_day']} of {p['symbols']} "
        "symbols have that day",
        f"- Newest news: {_v(lt['news'])}",
        f"- Newest filing: {_v(lt['filings'])}",
        f"- Macro series: {_v(lt['macro'])}",
        f"- Short interest settlement: {_v(lt['short_interest'])}",
        "",
        "## Outside services, last 7 days",
        "",
    ]
    if s["api_7d"]:
        lines += ["| Service | Calls | Failed | Cost $ |", "|---|---|---|---|"]
        for u in s["api_7d"]:
            lines.append(
                f"| {u['provider']} | {u['calls']} | {u['failed']} | "
                f"{round(u['cost_usd'] or 0, 4)} |"
            )
    else:
        lines.append("No calls recorded.")
    lines += ["", "## Errors, last 7 days", ""]
    lines += [
        f"- {e['at'][:16]} {e['agent']}/{e['action']}: {notes.untrusted(e['detail'], 200)}"
        for e in s["errors_7d"]
    ] or ["None."]
    d = s["last_daily"]
    lines += [
        "",
        "## Last daily run",
        "",
        f"{d['at'][:16]} ({d['level']}): {d['detail']}" if d else "No daily run recorded yet.",
        "",
        "## Database",
        "",
        f"- Schema v{s['schema_version']}, size {_v(s['db_size_mb'], ' MB')}, check: "
        + ("healthy" if not s["problems"] else "; ".join(s["problems"])),
        f"- Records {s['records']}, with meaning vectors {s['embedded']}",
        f"- Backups kept: {len(s['backups'])}"
        + (f", newest {s['backups'][-1]}" if s["backups"] else ""),
        "",
        "| Table | Rows |",
        "|---|---|",
        *[f"| {t} | {n} |" for t, n in s["rows"].items()],
    ]
    return "\n".join(lines) + "\n"


def write_all(
    vault: Path,
    conn: sqlite3.Connection,
    day: str,
    db_path: Path | None = None,
    now: datetime | None = None,
    broker=None,
) -> list[str]:
    """The three overview pages, plus the Trading Dashboard (live paper account) when a
    broker is given. All use the dark `atlas-dash` style from the vault's CSS snippet."""
    now = now or utcnow()
    sysst = system_status(conn, db_path, now)
    strategies = strategy_rows(conn)
    props = trading_view.props(now)
    trading_view.write_snippet(vault)
    notes.write(vault, MASTER, props, master_body(conn, day, sysst, strategies, now))
    notes.write(vault, STRATEGY, props, strategy_body(strategies, now))
    notes.write(vault, SYSTEM, props, system_body(sysst, now))
    paths = [MASTER, STRATEGY, SYSTEM]
    if broker is not None:
        paths.append(trading_view.write(vault, broker, now))
    return paths


def summary(conn: sqlite3.Connection, day: str, db_path: Path | None = None) -> dict[str, Any]:
    now = utcnow()
    sysst = system_status(conn, db_path, now)
    strategies = strategy_rows(conn)
    return {
        "attention": attention(conn, sysst, strategies, now),
        "validated": [s["name"] for s in strategies if s["verdict"] == "validated"],
        "prices_to": sysst["prices"]["spy_last_day"],
        "errors_7d": len(sysst["errors_7d"]),
        "database": "healthy" if not sysst["problems"] else sysst["problems"],
        "day": day,
    }
