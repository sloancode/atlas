"""Run every research agent on one ticker and keep the result.

The result is saved as a memory record (category "research", evidence "derived": it is the
system's own analysis, not a fact) with every agent's report inside, and written once as a
note in 02-Company-Research/Company-Profiles/. Nothing here trades.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.brain import (
    adversary,
    agents,
    journal,
    llm,
    market_data,
    memory,
    notes,
    quality,
    risk,
)
from app.brain.db import utcnow

MODEL_VERSION = "rules-v1"  # no language model; bump when agent rules change


def research(
    conn: sqlite3.Connection,
    ticker: str,
    day: date,
    strategy: str | None = None,
    equity: float = 100_000.0,
    positions: dict[str, float] | None = None,
    now: datetime | None = None,
    drawdown_pct: float = 0.0,
    replay: bool = False,
    frames: dict | None = None,
) -> dict[str, Any]:
    """`replay=True` re-runs a past day for evaluation: news only up to that day, the
    validation agent left out (the backtests saw those dates), and nothing saved."""
    now = now or utcnow()
    ticker = ticker.upper()
    d = day.isoformat()
    positions = positions or {}
    reg = agents.regime_analyst(conn, d)
    tech = agents.technical_analyst(conn, ticker, d)
    price = tech.metrics.get("close")
    stock = agents.stock_analyst(conn, ticker, d, price)
    cat = agents.catalyst_analyst(conn, ticker, d, until=None if replay else now)
    hist = agents.history_analyst(
        conn,
        ticker,
        d,
        tech.metrics.get("features") or {},
        frames=frames,
        regime=reg.metrics.get("label"),
        strategy=strategy,
    )
    if replay:
        val = agents.Report(
            "validation",
            strategy or "none",
            d,
            "unavailable",
            data_used=["backtests"],
            warnings=["left out of replays: the backtests saw these dates"],
        )
    else:
        val = agents.validation_analyst(conn, strategy)
    reports = [reg, tech, stock, cat, hist, val]
    proposal = None
    if price and tech.metrics.get("invalidation"):
        bars = market_data.bars(conn, ticker, until=d, limit_days=1)
        proposal = risk.Proposal(
            ticker=ticker,
            side="long",
            price=float(price),
            price_day=str(bars.index[-1].date()) if not bars.empty else d,
            stop=float(tech.metrics["invalidation"]),
            invalidation=f"close below {tech.metrics['invalidation']}",
            hold_days=20,
            strategy=strategy,
        )
        rk, _ = agents.risk_analyst(conn, proposal, day, equity, positions, drawdown_pct)
        reports.append(rk)
    review = agents.reviewer(reports)
    out = {
        "ticker": ticker,
        "as_of": d,
        "price": price,
        "strategy": strategy,
        "model_version": MODEL_VERSION,
        "conclusion": review["conclusion"],
        "review": review,
        "proposal": proposal.__dict__ if proposal else None,
        "reports": [r.to_dict() for r in reports],
    }
    rec = memory.NewRecord(
        category="research",
        title=f"{ticker} research {d}: {review['conclusion'].replace('_', ' ')}",
        body="\n".join(f"{r.agent}: {r.stance}. " + " ".join(r.interpretation) for r in reports),
        ticker=ticker,
        market="us_equities",
        strategy=strategy,
        regime=reg.metrics.get("label"),
        retrieved_at=now,
        published_at=None,
        evidence="derived",
        source_id=None,
        tags=["research", review["conclusion"]],
        meta={
            "features": tech.metrics.get("features") or {},
            "conclusion": review["conclusion"],
            "model_version": MODEL_VERSION,
            "reports": json.loads(json.dumps(out["reports"], default=str)),
        },
    )
    if replay:
        out["record_id"] = None
        return out
    out["record_id"], _ = memory.add(conn, rec, now=now)
    return out


def note(result: dict[str, Any]) -> tuple[dict[str, Any], str]:
    conclusion = result["conclusion"].replace("_", " ")
    lines = [
        f"# {result['ticker']} research, {result['as_of']}",
        "",
        f"*Written once by the research agents ({result['model_version']}, no AI model) "
        "from stored data. Historical: check the date before relying on it.*",
        "",
        f"**Conclusion: {conclusion}.** " + " ".join(result["review"]["reasons"]),
        "",
    ]
    if result["review"]["disagreements"]:
        lines += ["**Disagreements:** " + "; ".join(result["review"]["disagreements"]), ""]
    lines.append(f"*{result['review']['note']}*")
    if result.get("adversary"):
        lines += adversary.note_lines(result["adversary"])
    for r in result["reports"]:
        lines += ["", f"## {r['agent'].title()} ({r['stance']})", ""]
        lines += [f"- {notes.untrusted(f, 400)[2:]}" for f in r["findings"]]
        lines += [f"- *{i}*" for i in r["interpretation"]]
        lines += [f"- ⚠️ {w}" for w in r["warnings"]]
        lines.append(f"- Data used: {', '.join(r['data_used'])}")
    props = {
        "kind": "research",
        "ticker": result["ticker"],
        "as_of": result["as_of"],
        "conclusion": result["conclusion"],
        "price": result["price"],
        "strategy": result["strategy"],
        "record": result.get("record_id"),
        "model_version": result["model_version"],
    }
    if result.get("adversary"):
        props["adversary"] = result["adversary"]["review"]["recommendation"]
        props["adversary_source"] = result["adversary"]["source"]
    return props, "\n".join(lines)


def write_note(root: Path, result: dict[str, Any]) -> str:
    props, body = note(result)
    name = f"{result['as_of']} {notes.safe_name(result['ticker'])} research.md"
    rel = f"02-Company-Research/Company-Profiles/{name}"
    notes.write(root, rel, props, body, once=True)
    return rel


def research_and_record(
    conn: sqlite3.Connection,
    ticker: str,
    day: date,
    strategy: str | None = None,
    now: datetime | None = None,
    claude: llm.Claude | None = None,
) -> dict[str, Any]:
    """Research with the simulated ledger's equity, positions and drawdown, let the
    adversarial reviewer challenge it, then write the idea and its predictions into the
    journal (with the verdict after the review)."""
    claude = claude or llm.Claude(conn, now=now)
    quality.assess_ticker(conn, ticker, day.isoformat(), claude, now)  # label news first
    led = journal.ledger(conn)
    out = research(
        conn,
        ticker,
        day,
        strategy=strategy,
        equity=led["equity"],
        positions=led["positions"],
        now=now,
        drawdown_pct=led["drawdown_pct"],
    )
    out = adversary.apply(out, adversary.review(conn, out, claude, now))
    out["journal_id"] = journal.record(conn, out, now)
    adversary.record(conn, out, out["journal_id"], now)
    return out


def last_close_day(broker=None, now: datetime | None = None) -> date:
    """Latest trading day whose close has passed (weekday fallback when there's no broker)."""
    return market_data.expected_day(broker, now or datetime.now(UTC))
