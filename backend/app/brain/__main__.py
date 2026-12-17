"""Command line: python -m app.brain <command>

status   where the files are, the mode, and how many records of each kind exist
check    database health (integrity, links, append-only guards); exit 1 on problems
backup   write a gzipped copy to <state dir>/brain-backups (keeps the newest 7)
notes    create the Trading-Brain folders and starter notes in the vault
search   look things up in memory
ingest   download prices, news, macro and SEC data
backtest test the swing strategies (train/validation/test + walk-forward)
research run every research agent on one ticker (research only, never trades)
scan     find stocks matching the strategies' entry rules, research the top ones
journal  score predictions that are due, update the simulated paper ledger, show accuracy
daily    the whole after-close run: ingest, scan, research, journal, reports, backup
replay   re-run the research on past days and check what happened next (evaluation)
readiness  the gates a strategy must pass before real paper orders are even proposed
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta

from app.brain import (
    activity,
    adversary,
    attribution,
    automation,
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
    research,
    retrieval,
    scanner,
    sec,
    swing,
    truth,
    universe,
    validation,
    vault_index,
)
from app.brain.config import BrainConfig, ModeError


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.brain")
    p.add_argument(
        "command",
        choices=[
            "status",
            "check",
            "backup",
            "notes",
            "search",
            "ingest",
            "backtest",
            "research",
            "scan",
            "journal",
            "daily",
            "replay",
            "readiness",
            "truth",
            "claude",
            "promote",
            "memory",
            "quality",
            "portfolio",
            "dashboards",
            "vault",
            "lessons",
            "attribution",
            "costs",
        ],
    )
    p.add_argument(
        "text", nargs="?", default="", help="search: words to look for; research: the ticker"
    )
    p.add_argument("--ticker")
    p.add_argument("--category")
    p.add_argument("--days", type=int, help="only records from the last N days")
    p.add_argument(
        "--limit", type=int, default=None, help="search: results (10); scan: stocks to research (5)"
    )
    p.add_argument("--every", type=int, default=10, help="replay: every Nth trading day")
    p.add_argument("--steps", help="ingest only: comma-separated steps")
    p.add_argument(
        "--strategy", help="backtest: one strategy (default all); research: strategy to check"
    )
    p.add_argument(
        "--check", action="store_true", help="claude: one tiny paid call to prove the key works"
    )
    p.add_argument("--approve", action="store_true", help="promote: owner approves stage 6")
    p.add_argument("--by", help="promote --approve: who approves")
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
            unknown = [s for s in steps if s not in pipeline.STEPS + pipeline.ONE_TIME_STEPS]
            if unknown:
                print(
                    f"error: unknown steps {unknown}; "
                    f"choose from {pipeline.STEPS + pipeline.ONE_TIME_STEPS}",
                    file=sys.stderr,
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
            sue = (
                sec.sue_events(conn)
                if any("sue" in swing.STRATEGIES[n].needs for n in names)
                else None
            )
            results = []
            for n in names:
                res = validation.evaluate(
                    conn, panel, swing.STRATEGIES[n], earnings=earnings, sue=sue
                )
                results.append(res)
                t = (res.get("splits") or {}).get("test") or {}
                print(
                    f"{n:18} test return {t.get('total_return_pct')}%  sharpe {t.get('sharpe')}"
                    f"  trades {t.get('trades')}  -> {res.get('verdict', res.get('error'))}"
                )
                d = (t.get("significance") or {}).get("deflated_sharpe") or {}
                b = ((t.get("significance") or {}).get("bootstrap") or {}).get(
                    "sharpe_minus_spy"
                ) or {}
                if d or b:
                    print(
                        f"{'':18} luck check: deflated Sharpe {d.get('probability')}"
                        f" (tries {(t['significance'].get('ledger') or {}).get('trials')}),"
                        f" Sharpe-SPY 95% range {b.get('low')}..{b.get('high')}"
                    )
            if cfg.vault_dir is not None:
                paths = notes.write_strategy_notes(
                    cfg.vault_dir, results, swing.STRATEGIES, swing.RULES, db.utcnow()
                )
                print(f"{len(paths)} strategy notes written to the vault")
            activity.record(conn, "backtest", "evaluate", ", ".join(names))
            return 0
        if args.command == "research":
            ticker = (args.text or args.ticker or "").strip().upper()
            if not ticker:
                print("error: give a ticker, e.g. 'research AAPL'", file=sys.stderr)
                return 2
            if args.strategy and args.strategy not in swing.STRATEGIES:
                print(
                    f"error: unknown strategy; choose from {list(swing.STRATEGIES)}",
                    file=sys.stderr,
                )
                return 2
            try:
                broker = pipeline.broker_from_env()
            except Exception:  # noqa: BLE001 - weekday fallback for the date
                broker = None
            day = research.last_close_day(broker)
            out = research.research_and_record(conn, ticker, day, args.strategy)
            print(f"{ticker} as of {day}: {out['conclusion'].replace('_', ' ').upper()}")
            if out.get("adversary"):
                adv = out["adversary"]
                rv = adv["review"]
                print(
                    f"  adversary ({adv['source']}): {rv['recommendation'].replace('_', ' ')}, "
                    f"objections {rv['severity']}: {rv['strongest_argument'][:140]}"
                )
                if (adv.get("rebuttal") or {}).get("revised_view"):
                    print(f"  rebuttal: research view {adv['rebuttal']['revised_view']}")
            print("  " + " ".join(out["review"]["reasons"]))
            for d in out["review"]["disagreements"]:
                print(f"  disagreement: {d}")
            for r in out["reports"]:
                first = r["findings"][0] if r["findings"] else (r["warnings"] or [""])[0]
                print(f"  {r['agent']:10} {r['stance']:12} {first[:110]}")
                for line in r["findings"][1:]:
                    if line.startswith("Rejected:"):
                        print(f"  {'':10} {'':12} {line[:110]}")
            if cfg.vault_dir is not None:
                print(f"note: {research.write_note(cfg.vault_dir, out)}")
                adversary.write_index(cfg.vault_dir, conn)
            if out.get("journal_id"):
                print(f"journal: {out['journal_id']} (2 predictions due in 20 trading days)")
            activity.record(conn, "research", ticker, out["conclusion"])
            return 0
        if args.command == "scan":
            names = [args.strategy] if args.strategy else None
            if names and names[0] not in swing.STRATEGIES:
                print(
                    f"error: unknown strategy; choose from {list(swing.STRATEGIES)}",
                    file=sys.stderr,
                )
                return 2
            res = scanner.scan(conn, strategies=names)
            if "error" in res:
                print(f"error: {res['error']}", file=sys.stderr)
                return 2
            print(
                f"scan {res['day']}: {len(res['candidates'])} matches in "
                f"{res['symbols_scanned']} symbols"
            )
            for c in res["candidates"][:20]:
                strats = ", ".join(f"{s['name']} ({s['verdict']})" for s in c["strategies"])
                print(f"  {c['ticker']:6} {c['close']:>9}  {strats}")
            if cfg.vault_dir is not None:
                print(f"note: {scanner.write_note(cfg.vault_dir, res, db.utcnow())}")
            top = res["candidates"][: max(0, 5 if args.limit is None else args.limit)]
            if top:
                print(f"researching the top {len(top)}:")
            day = date.fromisoformat(res["day"])
            claude = llm.Claude(conn)
            for c in top:
                out = research.research_and_record(
                    conn, c["ticker"], day, c["best_strategy"], claude=claude
                )
                adv = out.get("adversary")
                tag = (
                    f" [adversary {adv['source']}: {adv['review']['recommendation']}]"
                    if adv
                    else ""
                )
                print(
                    f"  {c['ticker']:6} {out['conclusion'].replace('_', ' ')}"
                    f" ({c['best_strategy']}){tag}: {' '.join(out['review']['reasons'])}"
                )
                if cfg.vault_dir is not None:
                    research.write_note(cfg.vault_dir, out)
            if top and cfg.vault_dir is not None:
                adversary.write_index(cfg.vault_dir, conn)
            activity.record(conn, "scan", res["day"], f"{len(res['candidates'])} matches")
            return 0
        if args.command == "daily":
            try:
                broker = pipeline.broker_from_env()
            except Exception:  # noqa: BLE001 - steps that need Alpaca will say so
                broker = None
            out = automation.run_daily(
                conn,
                broker,
                cfg.vault_dir,
                cfg.db_path,
                progress=lambda m: print(m, file=sys.stderr, flush=True),
            )
            print(json.dumps(out, indent=2, default=str))
            return 0 if all(v == "ok" for v in out["steps"].values()) else 1
        if args.command == "replay":
            out = evaluate.replay(
                conn,
                days=args.days or 500,
                every=max(1, args.every),
                top=5 if args.limit is None else args.limit,
                progress=lambda m: print(m, file=sys.stderr, flush=True),
            )
            if "error" in out:
                print(f"error: {out['error']}", file=sys.stderr)
                return 2
            print(
                f"replay {out['period'][0]} to {out['period'][1]}: {out['days_replayed']} days,"
                f" {out['ideas']} ideas"
            )
            rows = [
                *out["by_conclusion"].items(),
                ("all scan matches", out["all_scan_matches"]),
                ("SPY", out["spy"]),
            ]
            for k, v in rows:
                if v.get("n"):
                    print(
                        f"  {k.replace('_', ' '):18} n={v['n']:<5} 20-day avg "
                        f"{v['avg_return_pct']:+.2f}%  up {v['up_pct']}%"
                    )
            for line in out["reading"]:
                print(f"  -> {line}")
            if cfg.vault_dir is not None:
                now = db.utcnow()
                print(
                    f"note: {evaluate.write(cfg.vault_dir, *evaluate.replay_note(out, now), now)}"
                )
            activity.record(conn, "evaluate", "replay", json.dumps(out["by_conclusion"]))
            return 0
        if args.command == "truth":
            sc = truth.score(conn)
            rep = truth.report(conn)
            c, o = rep["counts"], rep["overall"]
            print(
                f"forecasts: {c['recorded']} recorded, {c['scored']} scored "
                f"({sc['scored']} just now), {c['open']} open, {c['unscorable']} unscorable"
            )
            if o["n"]:
                print(
                    f"direction right {o['direction_accuracy_pct']}% "
                    f"(95% range {o['accuracy_range_pct'][0]}-{o['accuracy_range_pct'][1]}%); "
                    f"as trades: win {o['trade_win_rate_pct']}%, avg {o['avg_trade_pct']}%"
                )
                for k, v in rep["by_source"].items():
                    print(
                        f"  {k:9} n={v['n']:5} right {v['direction_accuracy_pct']}%  "
                        f"avg trade {v['avg_trade_pct']}%"
                    )
            else:
                print("no forecast has reached its horizon yet")
            if cfg.vault_dir is not None:
                print(f"note: {truth.write_dashboard(cfg.vault_dir, rep)}")
            return 0
        if args.command == "promote":
            name = (args.text or args.strategy or "").strip()
            if name and name not in swing.STRATEGIES:
                print(
                    f"error: unknown strategy; choose from {list(swing.STRATEGIES)}",
                    file=sys.stderr,
                )
                return 2
            if args.approve:
                if not name:
                    print("error: name the strategy to approve", file=sys.stderr)
                    return 2
                out = promotion.approve(conn, swing.STRATEGIES[name], args.by or "")
                print(json.dumps(out, indent=2, default=str))
                if cfg.vault_dir is not None:
                    promotion.write_board(cfg.vault_dir, conn)
                return 0 if out["ok"] else 1
            cache: dict = {}

            def load():
                if not cache:
                    panel = swing.load_panel(conn, universe.symbols())
                    names_ = [name] if name else list(swing.STRATEGIES)
                    needs_sue = any("sue" in swing.STRATEGIES[n].needs for n in names_)
                    cache["v"] = (
                        panel,
                        swing.earnings_days(conn),
                        sec.sue_events(conn) if needs_sue else None,
                    )
                return cache["v"]

            for n in [name] if name else list(swing.STRATEGIES):
                res = promotion.assess(conn, swing.STRATEGIES[n], load)
                last = res["stages"][-1]
                print(
                    f"{n:18} {promotion.LABEL[last['stage']]:26} {last['outcome']:8} "
                    f"{'; '.join(last['reasons'])[:150]}"
                )
            if cfg.vault_dir is not None:
                print(f"note: {promotion.write_board(cfg.vault_dir, conn)}")
            activity.record(conn, "promote", "assess", name or "all")
            return 0
        if args.command == "claude":
            if args.check:
                r = llm.check(conn)
                print(
                    f"check: {'OK' if r.ok else 'FAILED'} ({r.status}) with {r.model}, "
                    f"cost ${r.cost_usd:.5f}" + (f": {r.reason}" if r.reason else "")
                )
            st = llm.status(conn)
            print(json.dumps(st, indent=2, default=str))
            if cfg.vault_dir is not None:
                print(f"note: {llm.write_note(cfg.vault_dir, st)}")
            return 0 if not args.check or r.ok else 1
        if args.command == "readiness":
            out = evaluate.readiness(conn)
            for r in out["gates"]:
                print(f"  [{'x' if r['passed'] else ' '}] {r['gate']}: {r['value']}")
            print(f"ready for paper orders: {'yes' if out['ready'] else 'no'}")
            if cfg.vault_dir is not None:
                now = db.utcnow()
                rel = evaluate.write(cfg.vault_dir, *evaluate.readiness_note(out, now), now)
                print(f"note: {rel}")
            return 0
        if args.command == "journal":
            out = journal.review(conn)
            p, led, cal = out["predictions"], out["ledger"], out["calibration"]
            print(
                f"predictions: {p['scored']} scored now, {p['waiting_for_prices']} waiting "
                f"for prices, {p['missing_data']} unscorable; {cal['open']} still open"
            )
            if cal["scored"]:
                print(
                    f"accuracy: right {cal['hit_rate_pct']}% of {cal['scored']} "
                    f"(Brier {cal['brier']})"
                )
                for k, v in cal["by_verdict"].items():
                    print(
                        f"  {k:22} n={v['n']:<4} right {v['hit_rate_pct']}%"
                        f"  (said {v['avg_confidence_pct']}%)"
                    )
            else:
                print(f"accuracy: {cal['note']}")
            if cal.get("warning"):
                print(f"  ({cal['warning']})")
            print(
                f"paper ledger (simulated): equity ${led['equity']:,}, "
                f"{len(led['open'])} open, {led['closed_trades']} closed, "
                f"drawdown {led['drawdown_pct']}%"
            )
            if cfg.vault_dir is not None:
                for rel in journal.write_notes(cfg.vault_dir, out, db.utcnow()):
                    print(f"note: {rel}")
            activity.record(conn, "journal", "review", json.dumps(out["predictions"]))
            return 0
        if args.command == "search":
            now = db.utcnow()
            since = now - timedelta(days=args.days) if args.days else None
            f = retrieval.Filters(ticker=args.ticker, category=args.category, since=since)
            hits = retrieval.search(conn, args.text or None, None, f, now, args.limit or 10)
            if not hits:
                print("Nothing found in memory.")
            for h in hits:
                print(h.summary())
            sem = retrieval.semantic_status()
            state = f"on, {sem['model']}" if sem["available"] else f"off, {sem['reason']}"
            print(f"(meaning-based search: {state})")
            return 0
        if args.command == "quality":
            ticker = (args.text or args.ticker or "").strip().upper()
            if ticker:
                try:
                    broker = pipeline.broker_from_env()
                except Exception:  # noqa: BLE001 - weekday fallback for the date
                    broker = None
                day = research.last_close_day(broker).isoformat()
                out = quality.assess_ticker(conn, ticker, day)
                print(f"{ticker}: {json.dumps(out)}")
                recs = [
                    r
                    for r in retrieval.recent(conn, retrieval.Filters(ticker=ticker), limit=15)
                    if r["category"] == "news"
                ]
                labels = quality.latest(conn, [r["id"] for r in recs])
                for r in recs:
                    lab = labels.get(r["id"])
                    if lab:
                        conf = (
                            "filing-confirmed"
                            if lab["confirmed_by"]
                            else ("verifiable" if lab["verifiable"] else "unverifiable")
                        )
                        print(
                            f"  {lab['claim_type']:8} {conf:16} {lab['freshness']:9} "
                            f"{r['title'][:90]}"
                        )
            rep = quality.report(conn, db.utcnow())
            print(json.dumps({k: v for k, v in rep.items() if k != "by_source"}, indent=2))
            if cfg.vault_dir is not None:
                print(f"note: {quality.write_dashboard(cfg.vault_dir, conn)}")
            return 0
        if args.command == "dashboards":
            try:
                broker = pipeline.broker_from_env()
            except Exception:  # noqa: BLE001 - weekday fallback for the date
                broker = None
            day = research.last_close_day(broker).isoformat()
            print(json.dumps(dashboards.summary(conn, day, cfg.db_path), indent=2, default=str))
            if cfg.vault_dir is not None:
                paths = dashboards.write_all(cfg.vault_dir, conn, day, cfg.db_path, broker=broker)
                for path in paths:
                    print(f"note: {path}")
            return 0
        if args.command == "portfolio":
            try:
                broker = pipeline.broker_from_env()
            except Exception:  # noqa: BLE001 - research ledger still works without keys
                broker = None
            day = research.last_close_day(broker).isoformat()
            res = portfolio.run(conn, broker, day)
            for scope in ("research", "live"):
                a = res.get(scope)
                if not a:
                    continue
                sc = a.get("scenarios", {})
                print(
                    f"{scope}: equity ${a['equity']:,.0f}, {a['positions']} positions, "
                    f"exposure {json.dumps(a['exposure'])}"
                )
                for k in (
                    "market_shock",
                    "sector_shock",
                    "event_concentration",
                    "volatility",
                    "gap_all",
                ):
                    if k in sc:
                        print(f"  {k}: {json.dumps(sc[k])}")
                for b in a["breaches"]:
                    print(f"  OVER LIMIT: {b}")
                for w in a["warnings"]:
                    print(f"  note: {w}")
            if "live_error" in res:
                print(f"live account: unavailable ({res['live_error']})")
            if cfg.vault_dir is not None:
                print(f"note: {portfolio.write_dashboard(cfg.vault_dir, conn)}")
            return 0
        if args.command == "vault":
            root = cfg.vault_dir.parent if cfg.vault_dir else None
            out = vault_index.index(conn, root)
            found = vault_index.owner_notes(root)
            out["your_notes"] = [
                {"note": n.path, "stocks": n.tickers or "none (general note)"} for n in found[:30]
            ]
            print(json.dumps(out, indent=2))
            return 0
        if args.command == "costs":
            try:
                broker = pipeline.broker_from_env()
            except Exception as exc:  # noqa: BLE001
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(costs.run(conn, broker, days=args.days or 30), default=str))
            rep = costs.report(conn)
            m = rep["market_orders"]
            print(
                f"verdict: {rep['verdict']}"
                + (
                    f" (median {m['median_bps']} bps, {m['n']} market orders;"
                    f" model {rep['model_bps']:g})"
                    if m["n"]
                    else ""
                )
            )
            for k, g in rep["groups"].items():
                print(f"  {k:22} n={g['n']:4} median {g['median_bps']} bps  p90 {g['p90_bps']}")
            if rep["recommendation"]:
                print(rep["recommendation"])
            if cfg.vault_dir is not None:
                print(f"note: {costs.write_note(cfg.vault_dir, conn)}")
            return 0
        if args.command == "attribution":
            truth.score(conn)
            rep = attribution.run(conn)
            for st in rep["strategies"]:
                print(
                    f"{st['strategy_version']:24} "
                    + (
                        st["error"]
                        if "error" in st
                        else f"beta {st['beta']}  alpha {st['alpha_annual_pct']}%/yr"
                        f"  t {st['alpha_t']}  edge {st['edge']}"
                    )
                )
            for k, g in rep["predictions"]["groups"].items():
                print(
                    f"{k:30} n={g['n']:4} market {g['avg_market_pct']}%  sector"
                    f" {g['avg_sector_pct']}%  stock {g['avg_stock_pct']}%"
                )
            if cfg.vault_dir is not None:
                print(f"note: {attribution.write_note(cfg.vault_dir, rep)}")
            return 0
        if args.command == "lessons":
            root = cfg.vault_dir.parent if cfg.vault_dir else None
            res = lessons.run(conn, root)
            if cfg.vault_dir:
                lessons.write_note(cfg.vault_dir, res)
            print(json.dumps(res, indent=2, default=str))
            return 0
        if args.command == "memory":
            arg = (args.text or "").strip()
            if arg.lower() == "index":
                out = embeddings.index(
                    conn, args.limit, progress=lambda m: print(m, file=sys.stderr, flush=True)
                )
                print(json.dumps(out, indent=2))
                return 0
            if not arg:
                print("error: 'memory index' or 'memory TICKER'", file=sys.stderr)
                return 2
            ctx = retrieval.context_for(conn, ticker=arg.upper(), strategy=args.strategy)
            print(
                f"{arg.upper()}: {ctx['found']} records retrieved; meaning-based search "
                f"{'on' if ctx['semantic']['available'] else 'off'}"
            )
            for name, hits in ctx["sections"].items():
                print(f"[{name}] {len(hits)}")
                for h in hits[:5]:
                    print(
                        f"  {h['score']:.2f} {h['title'][:80]} ({h['age']}): {'; '.join(h['why'])}"
                    )
            p_ = ctx["past_predictions"]
            if p_["n"]:
                print(f"[past predictions] {p_['direction_right']} of {p_['n']} right")
            for m in ctx["past_mistakes"]:
                print(
                    f"[past mistake] {m['ticker']} {m['reference_day']} {m['strategy']}: "
                    f"{m['trade_return_pct']:+.2f}% ({'; '.join(m['why'])})"
                )
            for w in ctx.get("warnings", []):
                print(f"warning: {w}")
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
