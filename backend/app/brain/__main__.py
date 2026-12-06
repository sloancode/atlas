"""Command line: python -m app.brain {status,backup,check}

status   where the files are, the mode, and how many records of each kind exist
check    database health (integrity, links, append-only guards); exit 1 on problems
backup   write a gzipped copy to <state dir>/brain-backups (keeps the newest 7)
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta

from app.brain import activity, db, notes, pipeline, retrieval, swing, universe, validation
from app.brain.config import BrainConfig, ModeError


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.brain")
    p.add_argument(
        "command", choices=["status", "check", "backup", "notes", "search", "ingest", "backtest"]
    )
    p.add_argument("text", nargs="?", default="", help="words to search for (search only)")
    p.add_argument("--ticker")
    p.add_argument("--category")
    p.add_argument("--days", type=int, help="only records from the last N days")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--steps", help="ingest only: comma-separated steps")
    p.add_argument("--strategy", help="backtest only: one strategy name (default: all)")
    args = p.parse_args(argv)
    try:
        cfg = BrainConfig.from_env()
        conn = db.connect(cfg.db_path)
    except (ModeError, db.BrainDBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        if args.command == "status":
            out = {
                "mode": cfg.mode.value,
                "database": str(cfg.db_path),
                "notes": str(cfg.vault_dir) if cfg.vault_dir else "not set (ATLAS_VAULT_DIR)",
                "schema_version": db.SCHEMA_VERSION,
                "rows": db.counts(conn),
                "api_usage_30d": activity.usage_summary(conn),
            }
            print(json.dumps(out, indent=2))
            return 0
        if args.command == "check":
            problems = db.check(conn)
            print("healthy" if not problems else "\n".join(problems))
            return 1 if problems else 0
        if args.command == "ingest":
            steps = tuple(args.steps.split(",")) if args.steps else pipeline.STEPS
            unknown = [s for s in steps if s not in pipeline.STEPS]
            if unknown:
                print(
                    f"error: unknown steps {unknown}; choose from {pipeline.STEPS}", file=sys.stderr
                )
                return 2
            try:
                broker = pipeline.broker_from_env()
            except Exception:  # noqa: BLE001 - steps that need Alpaca will say so
                broker = None
            report = pipeline.run(
                conn, broker, steps, progress=lambda m: print(m, file=sys.stderr, flush=True)
            )
            print(json.dumps(report, indent=2, default=str))
            return 0
        if args.command == "backtest":
            names = [args.strategy] if args.strategy else list(swing.STRATEGIES)
            unknown = [n for n in names if n not in swing.STRATEGIES]
            if unknown:
                print(
                    f"error: unknown strategy {unknown}; choose from {list(swing.STRATEGIES)}",
                    file=sys.stderr,
                )
                return 2
            panel = swing.load_panel(conn, universe.symbols())
            if universe.BENCHMARK not in panel:
                print(
                    "error: no SPY prices stored yet; run 'ingest --steps prices' first",
                    file=sys.stderr,
                )
                return 2
            earnings = swing.earnings_days(conn)
            results = []
            for n in names:
                res = validation.evaluate(conn, panel, swing.STRATEGIES[n], earnings=earnings)
                results.append(res)
                t = (res.get("splits") or {}).get("test") or {}
                print(
                    f"{n:18} test return {t.get('total_return_pct')}%  sharpe {t.get('sharpe')}"
                    f"  trades {t.get('trades')}  -> {res.get('verdict', res.get('error'))}"
                )
            if cfg.vault_dir is not None:
                paths = notes.write_strategy_notes(
                    cfg.vault_dir, results, swing.STRATEGIES, swing.RULES, db.utcnow()
                )
                print(f"{len(paths)} strategy notes written to the vault")
            activity.record(conn, "backtest", "evaluate", ", ".join(names))
            return 0
        if args.command == "search":
            now = db.utcnow()
            since = now - timedelta(days=args.days) if args.days else None
            f = retrieval.Filters(ticker=args.ticker, category=args.category, since=since)
            hits = retrieval.search(conn, args.text or None, None, f, now, args.limit)
            if not hits:
                print("Nothing found in memory.")
            for h in hits:
                print(h.summary())
            print(f"(semantic search: unavailable, {retrieval.SEMANTIC['reason']})")
            return 0
        if args.command == "notes":
            if cfg.vault_dir is None:
                print("error: set ATLAS_VAULT_DIR (run 'atlas-bot vault' first)", file=sys.stderr)
                return 2
            made = notes.init_vault(cfg.vault_dir, db.utcnow())
            activity.record(conn, "notes", "init", json.dumps(made))
            print(f"{cfg.vault_dir}: {made['folders']} folders and {made['notes']} notes written")
            return 0
        path = db.backup(conn, cfg.db_path.parent / "brain-backups")
        activity.record(conn, "system", "backup", str(path))
        print(path)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
