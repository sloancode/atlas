"""Trading Dashboard: the live Alpaca paper account drawn like a trading journal app.

Dark stat tiles (net P&L, win rate, profit factor...), cumulative P&L, drawdown, daily
account change bars, a month calendar, per-trade bars, strategy cards and the recent
trades table. Everything is plain HTML and inline SVG inside the note, so it needs no
Obsidian plugins: only the CSS snippet this module also writes into the vault
(`.obsidian/snippets/atlas-dashboard.css`), turned on once in Obsidian's Appearance settings.

Every number comes from the paper account itself (closed orders paired into trades by
learning.trades_from_orders, the account's daily equity history) through scorecard.py.
Fees are estimates (see scorecard.Costs). When the account can't be reached the page
says so and shows no numbers. Read only: nothing here places orders.

SVG note: Obsidian shares one page for all inline SVG, so the charts use no ids
(no gradients or clip paths), which is what breaks in reading view.
"""

from __future__ import annotations

import calendar
import html
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.brain import notes
from app.brain.config import VAULT_SUBDIR
from app.brain.db import iso, utcnow

NOTE = "09-Dashboards/Trading Dashboard.md"
CSS_CLASS = "atlas-dash"
SNIPPET_NAME = "atlas-dashboard.css"
MIN_TRADES = 20  # fewer closed trades than this is too few to call a strategy stable
STABLE_PF = 1.2  # profit factor a strategy needs (with enough trades) to show STABLE
RECENT_ROWS = 15
CAL_MONTHS = 2
ET = ZoneInfo("America/New_York")  # Alpaca stamps daily equity at the ET close

GREEN, RED, GREY, GRID, TEXT = "#22c55e", "#ef4444", "#6b7280", "#2a2f3a", "#9ca3af"
LINE_COLORS = ["#22c55e", "#60a5fa", "#f59e0b", "#a78bfa", "#f472b6", "#2dd4bf", "#f87171"]

# ---------- data (from the scorecard; nothing estimated here) ----------


@dataclass
class View:
    card: dict[str, Any]  # scorecard.build output
    trades: list[dict[str, Any]]  # every closed trade, oldest first, with pnl
    equity: list[tuple[date, float]]  # daily account equity, oldest first
    now: datetime


def from_inputs(trades, equity, spy, now: datetime) -> View:
    from app.services.trading import scorecard
    from app.services.trading.learning import KINDS

    card = scorecard.build(trades, equity, spy, log_rows=len(trades) or 1)
    rows = [
        {
            "symbol": t.symbol,
            "side": t.side,
            "strategy": KINDS.get(t.kind, "untagged"),
            "closed": scorecard._dt(t.closed_at).astimezone(ET),
            "exit_how": t.exit_how or "other",
            "pnl": round(scorecard.trade_pnl(t), 2),
        }
        for t in trades
    ]
    rows.sort(key=lambda r: r["closed"])
    eq = [(ts.astimezone(ET).date(), float(e)) for ts, e in equity]
    return View(card, rows, eq, now)


def fetch(broker, now: datetime | None = None, days: int = 90) -> View:
    from app.services.trading import scorecard

    now = now or utcnow()
    broker.account()  # refuses non-paper keys
    return from_inputs(*scorecard.live_inputs(broker, now, days), now)


def daily_changes(equity: list[tuple[date, float]]) -> list[tuple[date, float]]:
    """Account change per day (realized and unrealized), from consecutive equity closes."""
    return [(d, round(e - equity[i][1], 2)) for i, (d, e) in enumerate(equity[1:])]


def drawdowns(equity: list[tuple[date, float]]) -> list[tuple[date, float]]:
    out, peak = [], 0.0
    for d, e in equity:
        peak = max(peak, e)
        out.append((d, round((e / peak - 1) * 100, 2) if peak > 0 else 0.0))
    return out


def cumulative(values: list[float]) -> list[float]:
    out, s = [], 0.0
    for v in values:
        s += v
        out.append(round(s, 2))
    return out


def strategy_cards(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        by[t["strategy"]].append(t)
    cards = []
    for name, ts in by.items():
        p = [t["pnl"] for t in ts]
        win, loss = sum(x for x in p if x > 0), -sum(x for x in p if x <= 0)
        pf = round(win / loss, 2) if loss > 0 else None
        n = len(p)
        if n < MIN_TRADES:
            badge = "too few"
        elif sum(p) > 0 and (pf is None or pf >= STABLE_PF):
            badge = "stable"
        else:
            badge = "review"
        cards.append(
            {
                "name": name,
                "trades": n,
                "pnl": round(sum(p), 2),
                "expectancy": round(sum(p) / n, 2),
                "profit_factor": pf,
                "win_rate_pct": round(sum(1 for x in p if x > 0) / n * 100, 1),
                "curve": cumulative(p),
                "last": ts[-1]["closed"],
                "badge": badge,
            }
        )
    return sorted(cards, key=lambda c: -c["pnl"])


# ---------- formatting ----------


def money(x: float | None, cents: bool = True) -> str:
    if x is None:
        return "n/a"
    s = f"${abs(x):,.2f}" if cents else f"${abs(x):,.0f}"
    return f"-{s}" if x < 0 else s


def _tone(x: float | None) -> str:
    if x is None or x == 0:
        return ""
    return "pos" if x > 0 else "neg"


def _e(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _ago(then: datetime, now: datetime) -> str:
    d = (now.date() - then.date()).days
    return "today" if d <= 0 else "yesterday" if d == 1 else f"{d} days ago"


# ---------- SVG charts (no ids, see module note) ----------

W, H, PAD_L, PAD_B, PAD_T, PAD_R = 600, 220, 58, 22, 10, 8
WIDE = 1200  # full-width charts keep the same height on screen


def _scale(lo: float, hi: float):
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    span = hi - lo
    ih = H - PAD_T - PAD_B
    return lambda v: PAD_T + (hi - v) / span * ih


def _axes(lo: float, hi: float, y, fmt, xlabels: tuple[str, str], w: int = W) -> list[str]:
    out = []
    for v in (hi, (hi + lo) / 2, lo):
        yy = y(v)
        out.append(
            f'<line x1="{PAD_L}" y1="{yy:.1f}" x2="{w - PAD_R}" y2="{yy:.1f}" '
            f'stroke="{GRID}" stroke-width="1"/>'
        )
        out.append(
            f'<text x="{PAD_L - 6}" y="{yy + 4:.1f}" fill="{TEXT}" font-size="11" '
            f'text-anchor="end">{_e(fmt(v))}</text>'
        )
    out.append(
        f'<text x="{PAD_L}" y="{H - 5}" fill="{TEXT}" font-size="11">{_e(xlabels[0])}</text>'
    )
    out.append(
        f'<text x="{w - PAD_R}" y="{H - 5}" fill="{TEXT}" font-size="11" '
        f'text-anchor="end">{_e(xlabels[1])}</text>'
    )
    return out


def _svg(parts: list[str], w: int = W) -> str:
    return (
        f'<svg viewBox="0 0 {w} {H}" width="100%" xmlns="http://www.w3.org/2000/svg">'
        + "".join(parts)
        + "</svg>"
    )


def _xs(n: int, w: int = W) -> list[float]:
    iw = w - PAD_L - PAD_R
    return [PAD_L + (i / (n - 1) * iw if n > 1 else iw / 2) for i in range(n)]


def area_chart(values: list[float], xlabels: tuple[str, str], fmt=None, color=None) -> str:
    """Line with a filled area down to zero; green when it ends above zero, else red."""
    fmt = fmt or (lambda v: money(v, cents=False))
    lo, hi = min(0.0, *values), max(0.0, *values)
    y = _scale(lo, hi)
    xs = _xs(len(values))
    color = color or (GREEN if values[-1] >= 0 else RED)
    pts = " ".join(f"{x:.1f},{y(v):.1f}" for x, v in zip(xs, values, strict=True))
    z = y(0)
    poly = f"{xs[0]:.1f},{z:.1f} {pts} {xs[-1]:.1f},{z:.1f}"
    return _svg(
        _axes(lo, hi, y, fmt, xlabels)
        + [
            f'<polygon points="{poly}" fill="{color}" fill-opacity="0.18"/>',
            f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2"/>',
        ]
    )


def bar_chart(values: list[float], xlabels: tuple[str, str], fmt=None) -> str:
    fmt = fmt or (lambda v: money(v, cents=False))
    lo, hi = min(0.0, *values), max(0.0, *values)
    y = _scale(lo, hi)
    iw = W - PAD_L - PAD_R
    step = iw / len(values)
    bw = max(1.0, step * 0.7)
    z = y(0)
    bars = []
    for i, v in enumerate(values):
        x = PAD_L + i * step + (step - bw) / 2
        top, bot = sorted((y(v), z))
        bars.append(
            f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{max(bot - top, 1):.1f}" '
            f'fill="{GREEN if v >= 0 else RED}"/>'
        )
    return _svg(_axes(lo, hi, y, fmt, xlabels) + bars)


def lines_chart(series: list[tuple[str, list[float]]]) -> str:
    """Cumulative P&L per strategy against its own trade number."""
    allv = [v for _, s in series for v in s]
    lo, hi = min(0.0, *allv), max(0.0, *allv)
    y = _scale(lo, hi)
    n = max(len(s) for _, s in series)
    xs = _xs(max(n, 2), WIDE)
    parts = _axes(lo, hi, y, lambda v: money(v, cents=False), ("trade 1", f"trade {n}"), WIDE)
    for i, (_, s) in enumerate(series):
        c = LINE_COLORS[i % len(LINE_COLORS)]
        pts = " ".join(f"{xs[j]:.1f},{y(v):.1f}" for j, v in enumerate(s))
        if len(s) == 1:
            parts.append(f'<circle cx="{xs[0]:.1f}" cy="{y(s[0]):.1f}" r="3" fill="{c}"/>')
        else:
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{c}" stroke-width="2"/>')
    return _svg(parts, WIDE)


def sparkline(values: list[float]) -> str:
    w, h = 200, 40
    vals = [0.0, *values]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    xs = [i / (len(vals) - 1) * w for i in range(len(vals))]
    pts = " ".join(
        f"{x:.1f},{h - 3 - (v - lo) / span * (h - 6):.1f}" for x, v in zip(xs, vals, strict=True)
    )
    c = GREEN if vals[-1] >= 0 else RED
    return (
        f'<svg viewBox="0 0 {w} {h}" width="100%" height="40" preserveAspectRatio="none" '
        f'xmlns="http://www.w3.org/2000/svg"><polyline points="{pts}" fill="none" '
        f'stroke="{c}" stroke-width="2" vector-effect="non-scaling-stroke"/></svg>'
    )


# ---------- page pieces (each one HTML line, no blank lines: Obsidian HTML blocks) ----------


def _tile(label: str, value: str, tone: str = "", sub: str = "") -> str:
    s = f'<div class="ad-sub">{_e(sub)}</div>' if sub else ""
    return (
        f'<div class="ad-tile"><div class="ad-label">{_e(label)}</div>'
        f'<div class="ad-value {tone}">{_e(value)}</div>{s}</div>'
    )


def tiles(v: View) -> str:
    c = v.card
    losing = c["trades"] - c["wins"]
    acct = c["end_equity"] - c["start_equity"] if c["start_equity"] else None
    spy = c["spy_return_pct"]
    t = [
        _tile("Net P&L", money(c["pnl"]), _tone(c["pnl"]), "closed trades, after est. fees"),
        _tile("Expectancy", money(c["expectancy"]), _tone(c["expectancy"]), "per trade"),
        _tile("Total trades", str(c["trades"])),
        _tile("Winning trades", str(c["wins"]), "pos" if c["wins"] else ""),
        _tile("Losing trades", str(losing), "neg" if losing else ""),
        _tile(
            "Profit factor",
            _fmt_num(c["profit_factor"]),
            "" if c["profit_factor"] is None else ("pos" if c["profit_factor"] >= 1 else "neg"),
        ),
        _tile("Win rate", f"{c['win_rate_pct']:g}%" if c["trades"] else "n/a"),
        _tile("Avg win", money(c["avg_win"]), "pos" if c["avg_win"] else ""),
        _tile("Avg loss", money(c["avg_loss"]), "neg" if c["avg_loss"] else ""),
        _tile(
            "Account change",
            money(acct),
            _tone(acct),
            f"{c['return_pct']:+g}%" + ("" if spy is None else f" vs SPY {spy:+g}%"),
        ),
        _tile(
            "Max drawdown", f"-{c['max_drawdown_pct']:g}%", "neg" if c["max_drawdown_pct"] else ""
        ),
    ]
    return f'<div class="ad-tiles">{"".join(t)}</div>'


def _fmt_num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:g}"


def _panel(title: str, inner: str, extra: str = "") -> str:
    return (
        f'<div class="ad-panel {extra}"><div class="ad-panel-title">{_e(title)}</div>{inner}</div>'
    )


def _empty(msg: str) -> str:
    return f'<div class="ad-empty">{_e(msg)}</div>'


def _d(x: date | datetime) -> str:
    return f"{x:%b %d}"


def charts(v: View) -> str:
    tr = v.trades
    if tr:
        cum = area_chart(
            cumulative([t["pnl"] for t in tr]), (_d(tr[0]["closed"]), _d(tr[-1]["closed"]))
        )
        per = bar_chart([t["pnl"] for t in tr], ("trade 1", f"trade {len(tr)}"))
    else:
        cum = per = _empty("No closed trades yet.")
    ch = daily_changes(v.equity)
    if ch:
        daily = bar_chart([x for _, x in ch], (_d(ch[0][0]), _d(ch[-1][0])))
    else:
        daily = _empty("Needs at least two days of account history.")
    dd = drawdowns(v.equity)
    if len(dd) > 1:
        draw = area_chart(
            [x for _, x in dd], (_d(dd[0][0]), _d(dd[-1][0])), lambda x: f"{x:.1f}%", RED
        )
    else:
        draw = _empty("Needs at least two days of account history.")
    return (
        '<div class="ad-grid">'
        + _panel("Cumulative P&L (closed trades)", cum)
        + _panel("Daily account change", daily)
        + _panel("P&L per trade", per)
        + _panel("Drawdown from peak", draw)
        + "</div>"
    )


def month_calendar(v: View, year: int, month: int) -> str:
    change = dict(daily_changes(v.equity))
    count: dict[date, int] = defaultdict(int)
    for t in v.trades:
        count[t["closed"].date()] += 1
    cells = [
        f'<div class="ad-dow">{d}</div>' for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    ]
    for week in calendar.Calendar().monthdatescalendar(year, month):
        for d in week:
            if d.month != month:
                cells.append('<div class="ad-day out"></div>')
                continue
            x = change.get(d)
            body = ""
            if x is not None:
                body += f'<div class="ad-day-pnl">{_e(money(x, cents=False))}</div>'
            if count.get(d):
                n = count[d]
                body += f'<div class="ad-day-n">{n} trade{"s" if n != 1 else ""}</div>'
            today = " today" if d == v.now.date() else ""
            cells.append(f'<div class="ad-day {_tone(x)}{today}"><span>{d.day}</span>{body}</div>')
    title = f"{calendar.month_name[month]} {year}"
    return _panel(title, f'<div class="ad-cal">{"".join(cells)}</div>', "ad-cal-panel")


def calendars(v: View) -> str:
    if not v.equity:
        return ""
    months: list[tuple[int, int]] = []
    for d, _ in reversed(v.equity):
        ym = (d.year, d.month)
        if ym not in months:
            months.append(ym)
        if len(months) == CAL_MONTHS:
            break
    return '<div class="ad-grid">' + "".join(month_calendar(v, y, m) for y, m in months) + "</div>"


def strategies(v: View) -> str:
    cards = strategy_cards(v.trades)
    if not cards:
        return ""
    legend = "".join(
        f'<span class="ad-key"><i style="background:{LINE_COLORS[i % len(LINE_COLORS)]}"></i>'
        f"{_e(c['name'])}</span>"
        for i, c in enumerate(cards)
    )
    top = _panel(
        "P&L curve by strategy",
        f'<div class="ad-legend">{legend}</div>'
        + lines_chart([(c["name"], c["curve"]) for c in cards]),
    )
    out = []
    for c in cards:
        out.append(
            '<div class="ad-card">'
            f'<div class="ad-card-head"><b>{_e(c["name"])}</b>'
            f'<span class="ad-badge {c["badge"].replace(" ", "-")}">'
            f"{_e(c['badge'].upper())}</span></div>"
            '<div class="ad-card-stats">'
            f'<div><div class="ad-label">Expected value</div>'
            f'<div class="ad-value {_tone(c["expectancy"])}">'
            f"{_e(money(c['expectancy']))}</div></div>"
            f'<div><div class="ad-label">Profit factor</div>'
            f'<div class="ad-value">{_e(_fmt_num(c["profit_factor"]))}</div></div>'
            f'<div><div class="ad-label">Win rate</div>'
            f'<div class="ad-value">{c["win_rate_pct"]:g}%</div></div></div>'
            f"{sparkline(c['curve'])}"
            f'<div class="ad-card-foot"><span>Last traded {_e(_ago(c["last"], v.now))}</span>'
            f"<span>{c['trades']} trades · {_e(money(c['pnl']))}</span></div></div>"
        )
    return top + f'<div class="ad-cards">{"".join(out)}</div>'


def recent_table(v: View) -> str:
    rows = list(reversed(v.trades[-RECENT_ROWS:]))
    if not rows:
        return _panel("Recent trades", _empty("No closed trades yet."))
    body = "".join(
        f"<tr><td>{_e(t['closed'].strftime('%m/%d %H:%M'))}</td><td><b>{_e(t['symbol'])}</b></td>"
        f"<td>{_e(t['side'].title())}</td><td>{_e(t['strategy'])}</td><td>{_e(t['exit_how'])}</td>"
        f'<td class="{_tone(t["pnl"])}">{_e(money(t["pnl"]))}</td></tr>'
        for t in rows
    )
    head = (
        "<tr>"
        + "".join(
            f"<th>{h}</th>"
            for h in ("Closed (ET)", "Ticker", "Side", "Strategy", "Exit", "P&amp;L")
        )
        + "</tr>"
    )
    return _panel(
        f"Recent trades (last {len(rows)} of {len(v.trades)})",
        f'<table class="ad-table"><thead>{head}</thead><tbody>{body}</tbody></table>',
    )


def body(v: View) -> str:
    c = v.card
    period = ""
    if v.equity:
        period = f" Account history {v.equity[0][0]} to {v.equity[-1][0]}."
    return "\n".join(
        [
            "# Trading Dashboard",
            "",
            f"*Live Alpaca paper account, refreshed {v.now:%Y-%m-%d %H:%M} UTC.{period} "
            "P&L is from closed trades after estimated fees; the daily bars and calendar are the "
            "whole account's daily change (open positions included). Read only.*",
            "",
            tiles(v),
            "",
            charts(v),
            "",
            calendars(v) or "*No account history yet.*",
            "",
            strategies(v) or "",
            "",
            recent_table(v),
            "",
            f"Strategy badges: TOO FEW under {MIN_TRADES} closed trades; STABLE = profitable with "
            f"profit factor {STABLE_PF} or more; REVIEW = the rest. Fees so far (estimated): "
            f"{money(c['fees_total'])}.",
            "",
            "Other pages: [[Master Dashboard]] · [[Strategy Dashboard]] · [[System Dashboard]]",
        ]
    )


def unavailable_body(reason: str, now: datetime) -> str:
    return (
        "# Trading Dashboard\n\n"
        f"*Tried {now:%Y-%m-%d %H:%M} UTC.*\n\n"
        f"The live paper account could not be read, so no numbers are shown: "
        f"{notes.untrusted(reason, 200)}\n\n"
        "Other pages: [[Master Dashboard]] · [[Strategy Dashboard]] · [[System Dashboard]]\n"
    )


# ---------- writing ----------


def props(now: datetime) -> dict[str, Any]:
    return {"kind": "dashboard", "updated": iso(now), "cssclasses": [CSS_CLASS]}


def snippet_path(vault: Path) -> Path | None:
    """`.obsidian/snippets/` of the vault that holds the Trading-Brain folder."""
    if vault.name != VAULT_SUBDIR:
        return None
    return vault.parent / ".obsidian" / "snippets" / SNIPPET_NAME


def write_snippet(vault: Path) -> str | None:
    path = snippet_path(vault)
    if path is None:
        return None
    css = (Path(__file__).parent / "assets" / SNIPPET_NAME).read_text(encoding="utf-8")
    if path.exists() and path.read_text(encoding="utf-8") == css:
        return str(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(css, encoding="utf-8")
    return str(path)


def write(vault: Path, broker, now: datetime | None = None) -> str:
    now = now or utcnow()
    write_snippet(vault)
    if broker is None:
        text = unavailable_body("Alpaca keys not set", now)
    else:
        try:
            text = body(fetch(broker, now))
        except Exception as exc:  # noqa: BLE001 - say why on the page instead of failing the run
            text = unavailable_body(f"{type(exc).__name__}: {exc}", now)
    notes.write(vault, NOTE, props(now), text)
    return NOTE
