"""Strategy promotion: six stages with a stored history (Phase 2-D).

  1 idea              the hypothesis, when it should work and when it should fail are written down
  2 backtest          the in-sample (train) backtest with costs: 30+ trades and a profit
  3 robustness        out of sample (the validation verdict), walk-forward, market regimes,
                      2x slippage, parameters +/-25%, drawdown
  4 paper             30+ scanner matches scored by the truth engine over 60+ days, profitable
                      after costs and better than SPY over the same windows
  5 promotion_review  against SPY, against the other strategies, and stable across windows
  6 approved          only a person can grant it (`promote NAME --approve --by NAME`)

Every assessment is a new set of rows in the append-only `strategy_stages` table. A strategy
stops at the first stage it doesn't pass; "waiting" means the evidence doesn't exist yet. A high
return alone never promotes anything, nothing here changes the live bot, and an approval
lapses (is reported, not deleted) if a later assessment no longer passes the review.

Stages 2-3 read the latest stored backtests from `brain backtest` for the current strategy
version; only strategies that already pass out of sample get the extra robustness runs.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import market_data, notes, swing, universe, validation
from app.brain.db import iso, utcnow
from app.brain.memory import new_id

STAGES = ("idea", "backtest", "robustness", "paper", "promotion_review", "approved")
LABEL = {
    "idea": "1 Idea",
    "backtest": "2 Initial backtest",
    "robustness": "3 Robustness",
    "paper": "4 Paper trading",
    "promotion_review": "5 Promotion review",
    "approved": "6 Approved research strategy",
}
PAPER_MIN = 30
PAPER_MIN_DAYS = 60
PAPER_HORIZON = 20
WF_MIN_POSITIVE = 0.6  # share of walk-forward windows that must make money
PARAM_STEP = 0.25
NOTE_PATH = "04-Strategies/Promotion board.md"

Loader = Callable[[], tuple[Any, Any, Any]]  # () -> (panel, earnings, sue)


def _latest_backtests(conn: sqlite3.Connection, strat: swing.Strategy) -> dict[str, dict]:
    sv = f"{strat.name}@{strat.version}"
    out: dict[str, dict] = {}
    for r in conn.execute(
        "SELECT id, created_at, split, data_start, data_end, metrics, config FROM backtests"
        " WHERE strategy_version_id = ? AND note NOT LIKE 'promotion:%' ORDER BY created_at",
        (sv,),
    ):
        out[r["split"]] = {
            "id": r["id"],
            "at": r["created_at"],
            "period": [r["data_start"], r["data_end"]],
            "metrics": json.loads(r["metrics"]),
            "config": json.loads(r["config"]),
        }
    return out


def _finite(x: Any) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else (1e9 if f > 0 else None)


# ---------- the stages ----------


def stage_idea(strat: swing.Strategy) -> tuple[str, list[str], dict]:
    missing = [k for k in ("hypothesis", "works_when", "fails_when") if not getattr(strat, k)]
    ev = {k: getattr(strat, k) for k in ("hypothesis", "works_when", "fails_when")}
    if missing:
        return "failed", [f"not written down: {', '.join(missing)}"], ev
    return "passed", ["hypothesis and expected failure conditions are documented"], ev


def stage_backtest(bt: dict[str, dict]) -> tuple[str, list[str], dict]:
    train = bt.get("train")
    if not train:
        return "waiting", ["no stored backtest for this version; run 'brain backtest'"], {}
    m = train["metrics"]
    ev = {
        "period": train["period"],
        "backtest_id": train["id"],
        **{k: m.get(k) for k in ("total_return_pct", "sharpe", "trades", "profit_factor")},
    }
    reasons = []
    if (m.get("trades") or 0) < validation.MIN_TRADES:
        reasons.append(f"only {m.get('trades') or 0} in-sample trades")
    if (m.get("total_return_pct") or 0) <= 0:
        reasons.append("lost money in sample, after costs")
    if reasons:
        return "failed", reasons, ev
    return "passed", [f"{m['trades']} trades, {m['total_return_pct']}% in sample after costs"], ev


def _regime_check(by_regime: dict[str, dict]) -> tuple[bool, str]:
    usable = {k: v for k, v in (by_regime or {}).items() if v.get("days", 0) >= 20}
    if not usable:
        return False, "no market-regime results"
    good = [k for k, v in usable.items() if (v.get("annualized_pct") or 0) > 0]
    ok = len(good) * 2 >= len(usable)
    return ok, f"made money in {len(good)} of {len(usable)} market regimes"


def _variants(strat: swing.Strategy) -> list[tuple[str, swing.Strategy]]:
    out = []
    for k, v in strat.params.items():
        if isinstance(v, bool) or not isinstance(v, int | float):
            continue
        for f in (1 - PARAM_STEP, 1 + PARAM_STEP):
            nv = round(v * f) if isinstance(v, int) else round(v * f, 4)
            if nv != v:
                out.append((f"{k}={nv}", strat.with_params(**{k: nv})))
    for f in (1 - PARAM_STEP, 1 + PARAM_STEP):
        stop = round(strat.stop_atr * f, 2)
        out.append((f"stop_atr={stop}", replace(strat, stop_atr=stop)))
    return out


def stage_robustness(
    conn: sqlite3.Connection,
    strat: swing.Strategy,
    bt: dict[str, dict],
    load: Loader | None,
    now: datetime,
) -> tuple[str, list[str], dict]:
    test, wf = bt.get("test"), bt.get("walk_forward")
    if not test:
        return "waiting", ["no stored out-of-sample test; run 'brain backtest'"], {}
    m = test["metrics"]
    verdict, why = validation.verdict(m)
    ev: dict[str, Any] = {
        "out_of_sample": {
            "period": test["period"],
            "backtest_id": test["id"],
            **{
                k: m.get(k)
                for k in (
                    "total_return_pct",
                    "sharpe",
                    "max_drawdown_pct",
                    "trades",
                    "profit_factor",
                    "benchmark",
                )
            },
            "verdict": verdict,
        }
    }
    reasons = [f"out of sample: {r}" for r in why]
    ok_reg, reg_msg = _regime_check(m.get("by_regime") or {})
    ev["regimes"] = {"result": reg_msg, "by_regime": m.get("by_regime")}
    if not ok_reg:
        reasons.append(reg_msg)
    if wf:
        wm = wf["metrics"]
        windows = (wf["config"] or {}).get("windows") or []
        pos = sum(1 for w in windows if (w.get("test_return_pct") or 0) > 0)
        share = pos / len(windows) if windows else 0
        wb = wm.get("benchmark") or {}
        ev["walk_forward"] = {
            "backtest_id": wf["id"],
            "total_return_pct": wm.get("total_return_pct"),
            "sharpe": wm.get("sharpe"),
            "benchmark": wb,
            "windows": len(windows),
            "positive_windows": pos,
        }
        if (wm.get("total_return_pct") or 0) <= 0:
            reasons.append("walk-forward lost money")
        if wm.get("sharpe") is None or (
            wb.get("sharpe") is not None and wm["sharpe"] < wb["sharpe"]
        ):
            reasons.append(f"walk-forward Sharpe {wm.get('sharpe')} below SPY {wb.get('sharpe')}")
        if share < WF_MIN_POSITIVE:
            reasons.append(f"only {pos} of {len(windows)} walk-forward windows made money")
    else:
        reasons.append("no walk-forward result stored")
    if reasons:  # don't spend robustness runs on a strategy that already fails
        return "failed", reasons, ev
    if load is None:
        return "waiting", ["cost and parameter sensitivity runs not done yet"], ev

    panel, earnings, sue = load()
    a, b = test["period"]
    sens: dict[str, Any] = {}
    base_cfg = swing.SimConfig()
    for mult in (2, 3):
        cfg = swing.SimConfig(slippage_bps=base_cfg.slippage_bps * mult)
        r = swing.simulate(panel, strat, a, b, cfg, earnings, sue=sue).metrics()
        sens[f"slippage_x{mult}"] = {
            k: r.get(k) for k in ("total_return_pct", "sharpe", "profit_factor", "trades")
        }
        validation.save(conn, strat, "test", a, b, r, cfg, now=now, note=f"promotion: x{mult} slip")
    s2 = sens["slippage_x2"]
    if (s2["total_return_pct"] or 0) <= 0 or (_finite(s2["profit_factor"]) or 0) < 1.0:
        reasons.append("does not survive double slippage")
    params: dict[str, Any] = {}
    for label, v in _variants(strat):
        r = swing.simulate(panel, v, a, b, base_cfg, earnings, sue=sue).metrics()
        params[label] = {k: r.get(k) for k in ("total_return_pct", "sharpe", "trades")}
        validation.save(conn, v, "test", a, b, r, base_cfg, now=now, note=f"promotion: {label}")
    losers = [k for k, r in params.items() if (r["total_return_pct"] or 0) <= 0]
    if losers:
        reasons.append(f"loses money when a setting moves 25%: {', '.join(losers)}")
    ev["costs"] = sens
    ev["parameters"] = params
    if reasons:
        return "failed", reasons, ev
    return "passed", ["out of sample, walk-forward, regimes, costs and settings all hold"], ev


def paper_record(conn: sqlite3.Connection, strategy: str) -> dict[str, Any]:
    """The strategy's scanner matches, scored by the truth engine at 20 trading days."""
    rows = conn.execute(
        "SELECT f.reference_day, f.created_at, o.exit_day, o.trade_return_pct,"
        " o.direction_hit FROM forecasts f JOIN forecast_outcomes o ON o.forecast_id = f.id"
        " WHERE f.source = 'scan' AND f.strategy = ? AND f.horizon_days = ?"
        " AND o.trade_return_pct IS NOT NULL ORDER BY f.reference_day",
        (strategy, PAPER_HORIZON),
    ).fetchall()
    first = conn.execute(
        "SELECT MIN(reference_day) FROM forecasts WHERE source = 'scan' AND strategy = ?",
        (strategy,),
    ).fetchone()[0]
    out: dict[str, Any] = {"scored": len(rows), "first_match": first}
    if not rows:
        return out
    spy = market_data.bars(conn, universe.BENCHMARK)
    closes = spy["close"] if not spy.empty else None
    excess = []
    for r in rows:
        if closes is None or not r["exit_day"]:
            continue
        try:
            a = closes.loc[: r["reference_day"]].iloc[-1]
            b = closes.loc[: r["exit_day"]].iloc[-1]
        except IndexError:
            continue
        excess.append(r["trade_return_pct"] - (b / a - 1) * 100)
    trades = [r["trade_return_pct"] for r in rows]
    out.update(
        avg_trade_pct=round(sum(trades) / len(trades), 3),
        win_rate_pct=round(sum(t > 0 for t in trades) / len(trades) * 100, 1),
        avg_vs_spy_pct=round(sum(excess) / len(excess), 3) if excess else None,
        last_exit=rows[-1]["exit_day"],
    )
    return out


def stage_paper(conn: sqlite3.Connection, strat: swing.Strategy, now: datetime):
    p = paper_record(conn, strat.name)
    ev = {**p, "note": "Entry at the signal day's close with 0.2% costs (live fills differ)."}
    if not p.get("first_match"):
        return "waiting", ["no scanner matches recorded yet (the daily run records them)"], ev
    days = (now.date() - datetime.fromisoformat(p["first_match"]).date()).days
    reasons = []
    if p["scored"] < PAPER_MIN:
        reasons.append(f"{p['scored']} of {PAPER_MIN} paper trades scored so far")
    if days < PAPER_MIN_DAYS:
        reasons.append(f"{days} of {PAPER_MIN_DAYS} days of paper trading so far")
    if reasons:
        return "waiting", reasons, ev
    fails = []
    if (p.get("avg_trade_pct") or 0) <= 0:
        fails.append(f"paper trades averaged {p.get('avg_trade_pct')}% after costs")
    if p.get("avg_vs_spy_pct") is None or p["avg_vs_spy_pct"] <= 0:
        fails.append(f"paper trades vs SPY over the same days: {p.get('avg_vs_spy_pct')}%")
    if fails:
        return "failed", fails, ev
    return "passed", [f"{p['scored']} paper trades, {p['avg_trade_pct']}% average after costs"], ev


def stage_review(
    conn: sqlite3.Connection, strat: swing.Strategy, bt: dict[str, dict]
) -> tuple[str, list[str], dict]:
    m = bt["test"]["metrics"]
    others = []
    for name, s in swing.STRATEGIES.items():
        if name == strat.name:
            continue
        t = _latest_backtests(conn, s).get("test")
        if t and t["metrics"].get("sharpe") is not None:
            others.append((name, t["metrics"]["sharpe"]))
    others.sort(key=lambda x: -x[1])
    sharpes = sorted(x[1] for x in others)
    median = sharpes[len(sharpes) // 2] if sharpes else None
    rank = 1 + sum(1 for _, s in others if s > (m.get("sharpe") or -1e9))
    wf = bt["walk_forward"]["metrics"]
    ev = {
        "sharpe": m.get("sharpe"),
        "spy": m.get("benchmark"),
        "walk_forward_return_pct": wf.get("total_return_pct"),
        "walk_forward_spy_return_pct": (wf.get("benchmark") or {}).get("total_return_pct"),
        "rank_by_sharpe": f"{rank} of {len(others) + 1}",
        "competitors": others[:5],
        "competitor_median_sharpe": median,
    }
    reasons = []
    if median is not None and (m.get("sharpe") or 0) < median:
        reasons.append(f"Sharpe {m.get('sharpe')} below the other strategies' median {median}")
    if (wf.get("total_return_pct") or 0) < (
        (wf.get("benchmark") or {}).get("total_return_pct") or 0
    ):
        reasons.append("walk-forward return below buy-and-hold SPY over the same windows")
    if reasons:
        return "failed", reasons, ev
    return (
        "passed",
        [f"beats SPY, ranks {rank} of {len(others) + 1} by Sharpe; ready for the owner's review"],
        ev,
    )


# ---------- runs and status ----------


def _store(conn, run_id, strat, stage, outcome, reasons, ev, now, by="system") -> None:
    with conn:
        conn.execute(
            "INSERT INTO strategy_stages (at, run_id, strategy, version, stage, outcome, reasons,"
            " evidence, decided_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                iso(now),
                run_id,
                strat.name,
                strat.version,
                stage,
                outcome,
                json.dumps(reasons),
                json.dumps(ev, default=str),
                by,
            ),
        )


def assess(
    conn: sqlite3.Connection,
    strat: swing.Strategy,
    load: Loader | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Walk the stages in order and store each result; stop at the first one not passed."""
    now = now or utcnow()
    run_id = new_id("promo")
    bt = _latest_backtests(conn, strat)
    steps = [
        ("idea", lambda: stage_idea(strat)),
        ("backtest", lambda: stage_backtest(bt)),
        ("robustness", lambda: stage_robustness(conn, strat, bt, load, now)),
        ("paper", lambda: stage_paper(conn, strat, now)),
        ("promotion_review", lambda: stage_review(conn, strat, bt)),
    ]
    results = []
    for stage, fn in steps:
        outcome, reasons, ev = fn()
        _store(conn, run_id, strat, stage, outcome, reasons, ev, now)
        results.append({"stage": stage, "outcome": outcome, "reasons": reasons})
        if outcome != "passed":
            break
    return {"strategy": strat.name, "run_id": run_id, "stages": results, **status(conn, strat)}


def approve(
    conn: sqlite3.Connection, strat: swing.Strategy, by: str, now: datetime | None = None
) -> dict[str, Any]:
    """Stage 6, by a person only, and only right after a passed promotion review. It records
    the decision; it does not change the live bot (that stays a separate, manual change)."""
    by = (by or "").strip()
    if not by:
        return {"ok": False, "reason": "say who approves it (--by NAME)"}
    st = status(conn, strat)
    if st["stage"] != "promotion_review" or st["outcome"] != "passed":
        return {
            "ok": False,
            "reason": f"it is at {LABEL.get(st['stage'], st['stage'])}, "
            f"{st['outcome']}; only a passed promotion review can be approved",
        }
    now = now or utcnow()
    _store(
        conn,
        st["run_id"],
        strat,
        "approved",
        "passed",
        ["approved as a research strategy; the live bot is unchanged"],
        {},
        now,
        by=f"owner:{by}",
    )
    return {"ok": True, **status(conn, strat)}


def status(conn: sqlite3.Connection, strat: swing.Strategy) -> dict[str, Any]:
    row = conn.execute(
        "SELECT run_id, at FROM strategy_stages WHERE strategy = ? AND version = ?"
        " AND stage != 'approved' ORDER BY id DESC LIMIT 1",
        (strat.name, strat.version),
    ).fetchone()
    if row is None:
        return {"stage": None, "outcome": "not assessed", "run_id": None, "approved_by": None}
    rows = conn.execute(
        "SELECT stage, outcome, reasons FROM strategy_stages WHERE run_id = ? AND strategy = ?"
        " AND stage != 'approved' ORDER BY id",
        (row["run_id"], strat.name),
    ).fetchall()
    last = rows[-1]
    out = {
        "stage": last["stage"],
        "outcome": last["outcome"],
        "reasons": json.loads(last["reasons"]),
        "run_id": row["run_id"],
        "assessed_at": row["at"],
        "approved_by": None,
    }
    appr = conn.execute(
        "SELECT decided_by, at FROM strategy_stages WHERE strategy = ? AND version = ?"
        " AND stage = 'approved' ORDER BY id DESC LIMIT 1",
        (strat.name, strat.version),
    ).fetchone()
    if appr:
        if last["stage"] == "promotion_review" and last["outcome"] == "passed":
            out.update(stage="approved", outcome="passed", approved_by=appr["decided_by"])
        else:
            out["approval_lapsed"] = f"approved by {appr['decided_by']} on {appr['at'][:10]}"
    return out


def history(conn: sqlite3.Connection, name: str, limit: int = 12) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT at, stage, outcome, reasons, decided_by FROM strategy_stages"
            " WHERE strategy = ? ORDER BY id DESC LIMIT ?",
            (name, limit),
        )
    ]


# ---------- notes ----------


def board(conn: sqlite3.Connection, now: datetime) -> tuple[dict, str]:
    lines = [
        "# Strategy promotion board",
        "",
        f"Updated {now:%Y-%m-%d %H:%M} UTC from `strategy_stages`. Stages: "
        + " → ".join(LABEL[s] for s in STAGES)
        + ". Only a person can approve stage 6, and approval never changes the live bot.",
        "",
        "| Strategy | Furthest stage | Result | What's missing | Assessed |",
        "|---|---|---|---|---|",
    ]
    counts: dict[str, int] = {}
    for name, s in swing.STRATEGIES.items():
        st = status(conn, s)
        stage = LABEL.get(st["stage"], "not assessed") if st["stage"] else "not assessed"
        why = "; ".join(st.get("reasons") or []) if st["outcome"] != "passed" else ""
        if st.get("approval_lapsed"):
            why = f"approval lapsed ({st['approval_lapsed']}); " + why
        if st.get("approved_by"):
            why = f"approved by {st['approved_by'].removeprefix('owner:')}"
        lines.append(
            f"| {name} | {stage} | {st['outcome']} | {why.replace('|', '/')} | "
            f"{(st.get('assessed_at') or '')[:10]} |"
        )
        key = st["outcome"].replace(" ", "_")
        counts[key] = counts.get(key, 0) + 1
    lines += ["", "## Recent decisions", ""]
    recent = conn.execute(
        "SELECT at, strategy, stage, outcome, reasons, decided_by FROM strategy_stages"
        " WHERE at >= ? AND (outcome != 'waiting' OR stage = 'approved') ORDER BY id DESC"
        " LIMIT 25",
        (iso(now - timedelta(days=90)),),
    ).fetchall()
    if not recent:
        lines.append("No assessments yet. Run `brain promote` after `brain backtest`.")
    for r in recent:
        why = "; ".join(json.loads(r["reasons"]))
        lines.append(
            f"- {r['at'][:10]} **{r['strategy']}** {LABEL[r['stage']]}: {r['outcome']} "
            f"({r['decided_by']}) {why}"
        )
    return {"kind": "dashboard", "updated": iso(now), **counts}, "\n".join(lines) + "\n"


def write_board(vault: Path, conn: sqlite3.Connection, now: datetime | None = None) -> str:
    now = now or utcnow()
    props, body = board(conn, now)
    notes.write(vault, NOTE_PATH, props, body)
    return NOTE_PATH
