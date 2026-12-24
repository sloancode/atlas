"""Several strategies side by side, each scored on its own trades, money shifted to the winners.

A "strategy" is a signal kind (learning.KINDS), tagged in every entry's client_order_id, so the
broker's order history is the only record needed. Each run:

  1. finished trades are grouped by strategy (its last `alloc_window` trades count);
  2. each strategy gets a status and a size multiplier:
       learning   fewer than alloc_min_trades finished trades -> alloc_learning_mult (half size):
                  a new idea must prove itself before it trades full size
       active     clamp(1 + avg_return_pct / 2, alloc_min_mult, 1.0)  (learning.py's rule)
       paused     >= alloc_pause_trades trades, losing on average AND profit factor below
                  alloc_pause_profit_factor -> no new trades for alloc_pause_days after its
                  last finished trade
       probation  after a pause: alloc_min_mult (quarter size) until its record recovers
     LIVE lets the multiplier grow by at most alloc_step_up per finished trade; cuts are
     immediate. (alloc_ignore_best can judge a strategy without its best N trades; off.)
  3. stock strategies share the gross-exposure limit (max_gross_pct) by weight:
       weight = mult x (1 + max(avg_return_pct, 0)), a strategy's cap is
       max_gross_pct x clamp(1.5 x its share of the total weight, alloc_min_cap_share,
       alloc_max_cap_share), so the better a strategy does the more of the account it may use,
       no single one can take everything, and every live one keeps a slice to keep being tested.

Nothing here can raise a limit: multipliers are <= 1 and caps sit inside max_gross_pct.
The weekly scorecard (scorecard.py) reports the same strategies by kind.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from app.services.trading.config import BotConfig
from app.services.trading.learning import KINDS, Trade

STOCK_KINDS = ("nl", "ns", "ml", "ms", "rl", "fs")


@dataclass
class Allocation:
    kind: str
    label: str
    status: str  # learning | active | paused | reduced | probation
    trades: int
    win_rate: float
    avg_ret_pct: float
    profit_factor: float | None
    mult: float  # size multiplier, 0 when paused
    cap_pct: float | None  # max gross exposure for this strategy, % of equity (stocks only)
    note: str = ""


def _dt(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _profit_factor(rets: list[float]) -> float | None:
    gains = sum(r for r in rets if r > 0)
    losses = -sum(r for r in rets if r < 0)
    if losses == 0:
        return None if gains == 0 else float("inf")
    return gains / losses


def _judge(rets: list[float], cfg: BotConfig) -> tuple[float, bool]:
    """(size multiplier, losing?) a strategy has earned with these returns (its last trades)."""
    if len(rets) < cfg.alloc_min_trades:
        return cfg.alloc_learning_mult, False
    judged = sorted(rets)[: len(rets) - cfg.alloc_ignore_best] or rets
    avg = sum(judged) / len(judged)
    pf = _profit_factor(judged)
    losing = (
        len(rets) >= cfg.alloc_pause_trades
        and avg < 0
        and pf is not None
        and pf < cfg.alloc_pause_profit_factor
    )
    if losing:
        return cfg.alloc_min_mult, True
    return max(cfg.alloc_min_mult, min(1.0, 1 + avg / 2)), False


def _stepped(rets: list[float], cfg: BotConfig) -> float:
    """Multiplier after replaying every finished trade: cuts count at once, growth is at most
    alloc_step_up per trade. Rebuilt from the order history each run, so nothing is stored."""
    mult = cfg.alloc_learning_mult
    for i in range(cfg.alloc_min_trades, len(rets) + 1):
        target, _ = _judge(rets[max(0, i - cfg.alloc_window) : i], cfg)
        mult = min(target, mult + cfg.alloc_step_up)
    return mult


def allocate(trades: list[Trade], cfg: BotConfig, now: datetime) -> dict[str, Allocation]:
    out: dict[str, Allocation] = {}
    for kind, label in KINDS.items():
        mine = [t for t in trades if t.kind == kind]
        recent = mine[-cfg.alloc_window :]
        n = len(recent)
        rets = [t.ret_pct for t in recent]
        avg = sum(rets) / n if n else 0.0
        wins = sum(1 for r in rets if r > 0)
        pf = _profit_factor(rets)
        note = ""
        if n < cfg.alloc_min_trades:
            status, mult = "learning", cfg.alloc_learning_mult
            note = f"{n}/{cfg.alloc_min_trades} trades so far: half size until it proves itself"
        else:
            status = "active"
            mult, losing = _judge(rets, cfg)
            record = f"{avg:+.2f}% avg, profit factor {pf:.2f}" if pf is not None else ""
            if cfg.alloc_ignore_best:
                record += f"; judged without its best {cfg.alloc_ignore_best}"
            if not losing and cfg.alloc_step_up > 0:
                earned, mult = mult, _stepped([t.ret_pct for t in mine], cfg)
                if mult < earned:
                    note = f"stepping up slowly: {mult:.2f}x now, record allows {earned:.2f}x"
            if losing:
                last = _dt(recent[-1].closed_at)
                until = last + timedelta(days=cfg.alloc_pause_days) if last else None
                if until and now < until and cfg.alloc_pause_mult > 0:
                    status, mult = "reduced", cfg.alloc_pause_mult
                    note = (
                        f"losing ({record}): "
                        f"{cfg.alloc_pause_mult:g}x size until {until.date().isoformat()}"
                    )
                elif until and now < until:
                    status, mult = "paused", 0.0
                    note = f"losing ({record}): no new trades until {until.date().isoformat()}"
                else:
                    status, mult = "probation", cfg.alloc_min_mult
                    note = "pause over, trading at minimum size until its record recovers"
        out[kind] = Allocation(
            kind,
            label,
            status,
            n,
            round(wins / n, 3) if n else 0.0,
            round(avg, 3),
            None if pf is None else round(min(pf, 99.0), 2),
            round(mult, 3),
            None,
            note,
        )

    # Share the stock exposure limit by weight, among the strategies that may still open trades
    # (cfg.entry_kinds). A switched-off strategy gets no budget: before 2026-12-03 it still held
    # a share it could never use, so the one live strategy ran out of room (1-share buys).
    live = [k for k in STOCK_KINDS if k in out]
    if cfg.entry_kinds is not None and cfg.budget_live_only:
        for k in live:
            if k not in cfg.entry_kinds:
                out[k].cap_pct = 0.0
                out[k].note = (out[k].note + "; " if out[k].note else "") + "switched off"
        live = [k for k in live if k in cfg.entry_kinds]
    weights = {k: out[k].mult * (1 + max(out[k].avg_ret_pct, 0.0)) for k in live}
    total = sum(weights.values())
    for k, w in weights.items():
        if out[k].mult <= 0 or total <= 0:
            out[k].cap_pct = 0.0 if out[k].mult <= 0 else cfg.max_gross_pct
            continue
        share = min(cfg.alloc_max_cap_share, max(cfg.alloc_min_cap_share, 1.5 * w / total))
        out[k].cap_pct = round(cfg.max_gross_pct * share, 1)
    return out


def report(alloc: dict[str, Allocation]) -> dict:
    """Compact view for the run report: every strategy that has traded or is not 'learning'."""
    return {k: asdict(a) for k, a in alloc.items()}
