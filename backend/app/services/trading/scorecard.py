"""Trade log + scorecard: is the bot actually making money, and does it beat just holding SPY?

Works the same for the live paper account and for the backtester (backtest.py):

    trades   finished trades from learning.trades_from_orders (entry, exit, kind = the reason
             it traded, how it exited: stop-loss / take-profit / bot exit)
    equity   (time, equity) points, oldest first
    spy      (time, SPY close) points over the same period, for the "just hold SPY" comparison

Fees are ESTIMATES (Alpaca's fill prices don't include them):
    crypto   0.25% of the value on each side (Alpaca's lowest-volume taker tier)
    stocks   no commission; FINRA TAF on shares sold (tiny), SEC fee configurable (now $0)

Live, from GitHub Actions (also run after every bot run; shows on the run's Summary page):

    cd backend && ALPACA_API_KEY_ID=... ALPACA_API_SECRET_KEY=... \\
        uv run python -m app.services.trading.scorecard --paper [--days 90]

Read-only: it fetches orders, the equity history and SPY bars, and never places an order.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from app.services.trading.learning import KINDS, Trade, trades_from_orders


@dataclass(frozen=True)
class Costs:
    crypto_fee_pct: float = 0.25  # per side, of notional
    stock_taf_per_share: float = 0.000195  # FINRA TAF on sells (2026 rate), capped per trade
    stock_taf_cap: float = 9.79
    stock_sec_fee_pct: float = 0.0  # SEC Section 31 fee on sells (0 since May 2025)


def is_crypto(t: Trade) -> bool:
    return t.kind in ("cb", "cn")


def trade_fees(t: Trade, c: Costs = Costs()) -> float:
    entry_val, exit_val = t.entry_price * t.qty, t.exit_price * t.qty
    if is_crypto(t):
        return (entry_val + exit_val) * c.crypto_fee_pct / 100
    sold_val = exit_val if t.side == "long" else entry_val
    taf = min(t.qty * c.stock_taf_per_share, c.stock_taf_cap)
    return taf + sold_val * c.stock_sec_fee_pct / 100


def trade_pnl(t: Trade, c: Costs = Costs()) -> float:
    """Dollar profit after estimated fees."""
    gross = (t.exit_price - t.entry_price) * t.qty * (1 if t.side == "long" else -1)
    return gross - trade_fees(t, c)


def max_drawdown_pct(equity: list[float]) -> float:
    peak, worst = 0.0, 0.0
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            worst = max(worst, (1 - e / peak) * 100)
    return worst


def _dt(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def _stats(rows: list[tuple[Trade, float]]) -> dict:
    n = len(rows)
    wins = [p for _, p in rows if p > 0]
    losses = [p for _, p in rows if p <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    return {
        "trades": n,
        "wins": len(wins),
        "win_rate_pct": round(len(wins) / n * 100, 1) if n else 0.0,
        "pnl": round(sum(p for _, p in rows), 2),
        "avg_win": round(gross_win / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "expectancy": round(sum(p for _, p in rows) / n, 2) if n else 0.0,
    }


def build(
    trades: list[Trade],
    equity: list[tuple[datetime, float]],
    spy: list[tuple[datetime, float]] | None = None,
    costs: Costs = Costs(),
    log_rows: int = 50,
) -> dict:
    rows = [(t, trade_pnl(t, costs)) for t in trades]
    eq = [e for _, e in equity]
    start_eq, end_eq = (eq[0], eq[-1]) if eq else (0.0, 0.0)
    ret = (end_eq / start_eq - 1) * 100 if start_eq else 0.0
    spy_ret = None
    if spy and len(spy) >= 2 and spy[0][1] > 0:
        spy_ret = (spy[-1][1] / spy[0][1] - 1) * 100

    weekly: dict[str, list] = {}
    for t, p in rows:
        y, w, _ = _dt(t.closed_at).isocalendar()
        weekly.setdefault(f"{y}-W{w:02d}", []).append((t, p))
    weeks = []
    for wk in sorted(weekly):
        s = _stats(weekly[wk])
        weeks.append({"week": wk, **{k: s[k] for k in ("trades", "wins", "win_rate_pct", "pnl")}})

    by_kind = {}
    for kind, label in [*KINDS.items(), ("?", "untagged")]:
        sub = [(t, p) for t, p in rows if t.kind == kind]
        if sub:
            by_kind[label] = _stats(sub)
    by_exit: dict[str, int] = {}
    for t, _ in rows:
        by_exit[t.exit_how or "other"] = by_exit.get(t.exit_how or "other", 0) + 1

    log = [
        {
            **{k: v for k, v in asdict(t).items() if k != "kind"},
            "reason": KINDS.get(t.kind, "untagged"),
            "fees": round(trade_fees(t, costs), 2),
            "pnl": round(p, 2),
        }
        for t, p in rows[-log_rows:]
    ]
    return {
        "period": {
            "start": equity[0][0].isoformat() if equity else None,
            "end": equity[-1][0].isoformat() if equity else None,
        },
        "start_equity": round(start_eq, 2),
        "end_equity": round(end_eq, 2),
        "return_pct": round(ret, 2),
        "spy_return_pct": round(spy_ret, 2) if spy_ret is not None else None,
        "beat_spy": (ret > spy_ret) if spy_ret is not None else None,
        "max_drawdown_pct": round(max_drawdown_pct(eq), 2),
        "fees_total": round(sum(trade_fees(t, costs) for t in trades), 2),
        **_stats(rows),
        "by_kind": by_kind,
        "by_exit": by_exit,
        "weekly": weeks,
        "trade_log": log,
    }


def _money(x: float | None) -> str:
    if x is None:
        return "n/a"
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def verdict(card: dict) -> list[str]:
    """A few plain sentences a beginner can read."""
    out = []
    n = card["trades"]
    if n == 0:
        return ["No finished trades in this period yet, so there is nothing to judge."]
    out.append(
        f"{n} finished trades, {card['wins']} winners ({card['win_rate_pct']:g}%). "
        f"Net result after estimated fees: {_money(card['pnl'])}."
    )
    if card["avg_loss"]:
        ratio = abs(card["avg_win"] / card["avg_loss"]) if card["avg_win"] else 0.0
        out.append(
            f"Average win {_money(card['avg_win'])} vs average loss "
            f"{_money(card['avg_loss'])} (wins are {ratio:.1f}x the size of losses)."
        )
    if card["spy_return_pct"] is not None:
        out.append(
            f"Account {card['return_pct']:+.2f}% vs just holding SPY "
            f"{card['spy_return_pct']:+.2f}%: "
            + ("the bot did better." if card["beat_spy"] else "holding SPY did better.")
        )
    out.append(f"Worst drop from a peak: {card['max_drawdown_pct']:.1f}%.")
    if n < 30:
        out.append(f"Only {n} trades: too few to trust either way (aim for 30+).")
    return out


def to_markdown(card: dict, title: str = "Scorecard", max_log_rows: int = 30) -> str:
    L = [f"## {title}", ""]
    p = card["period"]
    if p["start"]:
        L.append(f"Period: {p['start'][:10]} to {p['end'][:10]}")
        L.append("")
    L += [f"- {s}" for s in verdict(card)]
    L += [
        "",
        "| | |",
        "|---|---|",
        f"| Start / end equity | {_money(card['start_equity'])} / {_money(card['end_equity'])} |",
        f"| Return | {card['return_pct']:+.2f}% |",
        "| Hold SPY instead | "
        + (f"{card['spy_return_pct']:+.2f}%" if card["spy_return_pct"] is not None else "n/a")
        + " |",
        f"| Max drawdown | {card['max_drawdown_pct']:.2f}% |",
        f"| Trades / win rate | {card['trades']} / {card['win_rate_pct']:g}% |",
        f"| Avg win / avg loss | {_money(card['avg_win'])} / {_money(card['avg_loss'])} |",
        f"| Profit factor | {'n/a' if card['profit_factor'] is None else card['profit_factor']} |",
        f"| Expectancy per trade | {_money(card['expectancy'])} |",
        f"| Estimated fees | {_money(card['fees_total'])} |",
        "",
    ]
    if card["by_kind"]:
        L += [
            "### By reason for the trade",
            "",
            "| Reason | Trades | Win rate | P&L | Avg win | Avg loss |",
            "|---|---|---|---|---|---|",
        ]
        for label, s in card["by_kind"].items():
            L.append(
                f"| {label} | {s['trades']} | {s['win_rate_pct']:g}% | {_money(s['pnl'])} | "
                f"{_money(s['avg_win'])} | {_money(s['avg_loss'])} |"
            )
        L.append("")
    if card["by_exit"]:
        L.append(
            "How trades ended: " + ", ".join(f"{k} {v}" for k, v in sorted(card["by_exit"].items()))
        )
        L.append("")
    if card["weekly"]:
        L += ["### Weekly", "", "| Week | Trades | Win rate | P&L |", "|---|---|---|---|"]
        for w in card["weekly"]:
            L.append(
                f"| {w['week']} | {w['trades']} | {w['win_rate_pct']:g}% | {_money(w['pnl'])} |"
            )
        L.append("")
    log = card["trade_log"][-max_log_rows:]
    if log:
        L += [
            f"### Trade log (last {len(log)} of {card['trades']})",
            "",
            "| Closed | Symbol | Side | Reason | Entry | Exit | Qty | How it ended | Fees | P&L |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for r in reversed(log):
            L.append(
                f"| {r['closed_at'][:16].replace('T', ' ')} | {r['symbol']} | {r['side']} | "
                f"{r['reason']} | {r['entry_price']:.6g} | {r['exit_price']:.6g} | {r['qty']:g} | "
                f"{r['exit_how']} | {_money(r['fees'])} | {_money(r['pnl'])} |"
            )
        L.append("")
    return "\n".join(L)


# ---------- live account ----------


def live_inputs(b, now: datetime, days: int = 90):
    """(trades, daily equity, SPY closes) of the live paper account. Read only."""
    from app.core.config import ALPACA_PAPER_BASE_URL
    from app.services.trading.engine import closed_orders, data_feed

    b.account()  # refuses non-paper keys
    orders = closed_orders(b, now, days=days)
    flat = []
    for o in orders:
        flat.append(o)
        flat.extend(o.get("legs") or [])
    trades = trades_from_orders(flat)
    hist = b.get(
        ALPACA_PAPER_BASE_URL, "/v2/account/portfolio/history", {"period": "3M", "timeframe": "1D"}
    )
    equity = [
        (datetime.fromtimestamp(int(ts), UTC), float(e))
        for ts, e in zip(hist.get("timestamp") or [], hist.get("equity") or [], strict=False)
        if e
    ]
    spy = []
    if equity:
        bars = b.paged(
            "/v2/stocks/bars",
            {
                "symbols": "SPY",
                "timeframe": "1Day",
                "feed": data_feed(),
                "adjustment": "all",
                "start": (equity[0][0] - timedelta(days=1)).strftime("%Y-%m-%d"),
                "limit": 10000,
            },
        ).get("SPY", [])
        first_day = equity[0][0].date()
        spy = [(_dt(r["t"]), float(r["c"])) for r in bars if _dt(r["t"]).date() >= first_day]
    return trades, equity, spy


def live_card(b, now: datetime, days: int = 90) -> dict:
    return build(*live_inputs(b, now, days))


def main(argv: list[str] | None = None) -> int:
    from app.services.trading.engine import EngineError, PaperBroker

    ap = argparse.ArgumentParser(description="ATLAS scorecard for the paper account")
    ap.add_argument("--paper", action="store_true", help="Confirm PAPER account (required).")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--json", help="Also write the full scorecard as JSON here.")
    args = ap.parse_args(argv)
    if not args.paper:
        print("Pass --paper. Live trading is not supported.")
        return 2
    try:
        b = PaperBroker(
            os.environ.get("ALPACA_API_KEY_ID", ""), os.environ.get("ALPACA_API_SECRET_KEY", "")
        )
        try:
            card = live_card(b, datetime.now(UTC), args.days)
        finally:
            b.close()
    except (EngineError, KeyError, ValueError, TypeError) as exc:
        print(f"Scorecard failed: {exc}")
        return 2
    md = to_markdown(card, "Paper account scorecard")
    print(md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(md + "\n")
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(card, fh, indent=2, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
