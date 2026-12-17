"""The daily research run, after the US close (systemd timer `atlas-brain.timer`).

    ingest -> owner's Obsidian notes into memory -> scan (research the top 5, written into the
    journal) -> journal review -> lessons from scored results
    -> daily briefing (+ weekly review on Fridays, monthly review once a month) -> dashboard
    -> database backup

Each step is isolated: one failing (a source down) is logged and the rest still run. Research
only: nothing here sends orders, changes the trading bot, or changes any limit.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import (
    activity,
    adversary,
    attribution,
    costs,
    dashboards,
    db,
    embeddings,
    evaluate,
    journal,
    lessons,
    llm,
    notes,
    pipeline,
    portfolio,
    promotion,
    quality,
    reports,
    research,
    scanner,
    truth,
    vault_index,
)
from app.brain.db import utcnow

SCAN_RESEARCH = 5


def run_daily(
    conn: sqlite3.Connection,
    broker,
    vault: Path | None,
    db_path: Path,
    now: datetime | None = None,
    steps: tuple[str, ...] = pipeline.STEPS,
    progress=None,
) -> dict[str, Any]:
    now = now or utcnow()
    say = progress or (lambda m: None)
    out: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "steps": {}}

    def step(name: str, fn):
        say(f"{name}: running...")
        try:
            res = fn()
            out["steps"][name] = "ok"
            say(f"{name}: ok")
            return res
        except Exception as exc:  # noqa: BLE001 - isolate every step
            out["steps"][name] = f"failed: {type(exc).__name__}: {exc}"
            activity.record(conn, "automation", name, out["steps"][name], level="error", now=now)
            say(f"{name}: FAILED {exc}")
            return None

    ingest = step("ingest", lambda: pipeline.run(conn, broker, steps, now=now))
    vault_root = vault.parent if vault is not None else None
    # the owner's own Obsidian notes become memory records (before embedding, so they get vectors)
    out["owner_notes"] = step("owner_notes", lambda: vault_index.index(conn, vault_root, now))
    out["embed"] = step("embed", lambda: embeddings.index(conn, now=now))
    scan = step("scan", lambda: scanner.scan(conn))
    if scan and "candidates" in scan:
        out["scan_forecasts"] = step("forecasts", lambda: truth.record_scan(conn, scan, now))
    out["live_trades"] = step("live_trades", lambda: truth.import_live_fills(conn, broker, now))
    out["fill_costs"] = step("fill_costs", lambda: costs.run(conn, broker, now))
    day = (
        scan["day"] if scan and "day" in scan else research.last_close_day(broker, now).isoformat()
    )
    out["day"] = day
    expected = research.last_close_day(broker, now).isoformat()
    if day < expected:  # the download failed or lagged: don't present old prices as today's
        out["stale_prices"] = f"last stored day {day}, expected {expected}"
        activity.record(
            conn,
            "automation",
            "stale_prices",
            f"{out['stale_prices']}: research skipped",
            level="warning",
            now=now,
        )

    def research_top():
        if not scan or "candidates" not in scan or "stale_prices" in out:
            return []
        done = []
        claude = llm.Claude(conn)  # one per run: its error count pauses Claude for the run
        for c in scan["candidates"][:SCAN_RESEARCH]:
            res = research.research_and_record(
                conn, c["ticker"], date.fromisoformat(day), c["best_strategy"], now, claude
            )
            if vault is not None:
                research.write_note(vault, res)
            adv = res.get("adversary")
            done.append(
                {
                    "ticker": c["ticker"],
                    "conclusion": res["conclusion"],
                    "adversary": adv["review"]["recommendation"] if adv else None,
                    "adversary_source": adv["source"] if adv else None,
                }
            )
        return done

    out["researched"] = step("research", research_top) or []
    review = step("journal", lambda: journal.review(conn, now))
    out["truth"] = step("truth", lambda: truth.score(conn, now))
    learned = step("lessons", lambda: lessons.run(conn, vault_root, now))
    port = step("portfolio", lambda: portfolio.run(conn, broker, day, now))
    out["portfolio_breaches"] = (
        {k: v["breaches"] for k, v in port.items() if isinstance(v, dict)} if port else None
    )

    def write_notes():
        if vault is None:
            return []
        paths = []
        if scan and "candidates" in scan:
            paths.append(scanner.write_note(vault, scan, now))
        if review:
            paths += journal.write_notes(vault, review, now)
        paths.append(
            reports.write(vault, *reports.daily(conn, day, now, scan, review, ingest), now)
        )
        d = date.fromisoformat(day)
        if d.weekday() == 4:  # Friday close
            paths.append(reports.write(vault, *reports.weekly(conn, day, now), now))
        prev_month = d.replace(day=1) - timedelta(days=1)
        month = prev_month.strftime("%Y-%m")
        rel = f"06-Performance/Monthly-Performance/{month} monthly review.md"
        if d.day <= 7 and not notes.resolve(vault, rel).exists():
            paths.append(reports.write(vault, *reports.monthly(conn, month, now), now))
        paths.append(
            evaluate.write(vault, *evaluate.readiness_note(evaluate.readiness(conn, now), now), now)
        )
        paths.append(reports.write(vault, *reports.dashboard(conn, day, now), now))
        paths.append(truth.write_dashboard(vault, truth.report(conn), now))
        paths.append(attribution.write_note(vault, attribution.run(conn), now))
        paths.append(costs.write_note(vault, conn, now))
        paths.append(llm.write_note(vault, llm.status(conn, now), now))
        if learned:
            paths.append(lessons.write_note(vault, learned, now))
        paths.append(adversary.write_index(vault, conn, now))
        paths.append(promotion.write_board(vault, conn, now))
        paths.append(quality.write_dashboard(vault, conn, now))
        paths.append(portfolio.write_dashboard(vault, conn, now))
        paths += dashboards.write_all(vault, conn, day, db_path, now, broker)
        return paths

    out["notes"] = step("reports", write_notes) or []
    out["backup"] = str(step("backup", lambda: db.backup(conn, db_path.parent / "brain-backups")))
    failed = [k for k, v in out["steps"].items() if v != "ok"]
    activity.record(
        conn,
        "automation",
        "daily",
        f"day {day}; failed: {failed or 'none'}",
        level="warning" if failed else "info",
        now=now,
    )
    if vault is not None:
        notes.append(
            vault,
            f"10-System-Logs/Automation-Logs/{day[:7]} automation log.md",
            [
                f"- {out['at']} daily run for {day}: "
                + ", ".join(f"{k} {v}" for k, v in out["steps"].items())
            ],
            header="# Automation log\n\n*One line per daily run (newest last).*\n",
        )
    return out
