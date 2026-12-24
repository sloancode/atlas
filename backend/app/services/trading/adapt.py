"""Self-adjusting: the bot finds patterns in its own signals and changes its strategies itself.

Paper only, and only inside the hard limits in config.py. Three parts:

  1. Practice trades. Every stock signal the rules find, from strategies that are switched on AND
     off, is followed on paper-inside-the-paper-account: no order, just "bought at this price with
     this stop and this target", then checked against real 5-minute prices until it hits the stop,
     the target or the max-hold rule. Results are in R (1 R = the distance to the stop), after
     costs. This gives far more finished examples than the few trades the bot really makes.
  2. Patterns. Each signal is described with a fixed, short list of traits (features()): how
     strong the news is, how far the stock already moved, volume, time of day, the run before
     today, the market's trend. When signals with one trait clearly do worse than the rest of
     the same strategy, new trades with it are cut to half size; when they clearly do better,
     1.5x. The total multiplier never goes above 1.0, so no hard limit can be exceeded.
  3. Strategies on and off. A switched-off strategy in cfg.adapt_kinds whose practice trades earn
     it (see _should_turn_on) starts trading for real at a quarter size at most, and goes back to
     practice when its results since then turn negative. Strategies outside adapt_kinds (crypto
     breakouts: the owner's choice) are never switched on, and the strategies in cfg.entry_kinds
     are never switched off here (strategies.py already shrinks them).

Guarding against luck, which is the main danger of a bot that tunes itself: the traits and cutoffs
are fixed in advance; signals from one day count together, not as separate proof; every rule needs
a minimum number of trades and days and a result well outside normal noise; gains must survive
without the two best trades; at most one strategy is switched on per day; and after a strategy is
switched off only new practice trades count towards its return. Some changes will still be luck,
which is why they are small and undo themselves as results come in.

State: adapt.json in the state folder. Every change is also a line in adapt_log.jsonl and in the
vault note "Self-adjustments.md". ATLAS_ADAPT=off turns all of it off.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.services.trading.config import BotConfig
from app.services.trading.learning import KINDS

ET = ZoneInfo("America/New_York")
VERSION = 1
STATE_FILE = "adapt.json"
LOG_FILE = "adapt_log.jsonl"
BAR = timedelta(minutes=5)
BAR_GRACE = timedelta(minutes=5)  # leave the newest bars a moment to settle
CHECK_EVERY = timedelta(minutes=15)  # live: how often practice trades are checked against prices
MAX_OPEN = 80
MAX_AGE = timedelta(days=15)  # a practice trade that hit nothing is closed at the price then
R_MIN, R_MAX = -1.5, 3.0  # one freak move must not decide anything

TRAITS = {
    "news=strong": "strong news (2 of 2)",
    "news=mild": "mild news (1 of 2)",
    "news=none": "no news",
    "move=small": "moved under 5% today",
    "move=medium": "moved 5-10% today",
    "move=big": "already moved over 10% today",
    "volume=light": "volume under 2x normal",
    "volume=high": "volume 2-5x normal",
    "volume=extreme": "volume over 5x normal",
    "time=morning": "first hour (before 10:30)",
    "time=midday": "middle of the day",
    "time=afternoon": "after 2 PM",
    "before=falling": "was falling the 20 days before",
    "before=steady": "up 0-20% over the 20 days before",
    "before=hot": "up over 20% in the 20 days before",
    "market=up": "market above its 20-day average",
    "market=down": "market below its 20-day average",
}


def features(
    *,
    last: float,
    prev_close: float,
    volume: float,
    daily: pd.DataFrame,
    news_score: int,
    session_frac: float,
    now: datetime,
    market: pd.DataFrame | None,
) -> list[str]:
    """The traits (keys of TRAITS) of one stock signal, from what is known at that moment."""
    out = [f"news={'none' if news_score == 0 else 'mild' if abs(news_score) == 1 else 'strong'}"]
    if prev_close > 0:
        move = abs(last / prev_close - 1) * 100
        out.append(f"move={'small' if move < 5 else 'medium' if move <= 10 else 'big'}")
    avg_vol = float(daily["volume"].tail(20).mean())
    if avg_vol > 0 and session_frac > 0:
        rvol = volume / (avg_vol * session_frac)
        out.append(f"volume={'light' if rvol < 2 else 'high' if rvol <= 5 else 'extreme'}")
    et = now.astimezone(ET)
    hm = (et.hour, et.minute)
    out.append(f"time={'morning' if hm < (10, 30) else 'midday' if hm < (14, 0) else 'afternoon'}")
    closes = daily["close"]
    if len(closes) > 20 and float(closes.iloc[-21]) > 0:
        run = (float(closes.iloc[-1]) / float(closes.iloc[-21]) - 1) * 100
        out.append(f"before={'falling' if run < 0 else 'steady' if run <= 20 else 'hot'}")
    if market is not None and len(market) >= 20:
        m = market["close"].tail(20)
        out.append(f"market={'up' if float(m.iloc[-1]) >= float(m.mean()) else 'down'}")
    return out


# ---------- statistics ----------


@dataclass
class Score:
    n: int
    days: int
    mean: float  # average R after costs
    se: float  # standard error, with trades opened on the same day counted together

    @property
    def t(self) -> float:
        return self.mean / self.se if self.se > 0 else 0.0


def score(rows: list[dict]) -> Score:
    n = len(rows)
    if n == 0:
        return Score(0, 0, 0.0, math.inf)
    mean = sum(r["r"] for r in rows) / n
    by_day: dict[str, float] = {}
    for r in rows:
        by_day[r["day"]] = by_day.get(r["day"], 0.0) + r["r"] - mean
    g = len(by_day)
    if n < 2 or g < 2:
        return Score(n, g, mean, math.inf)
    clustered = math.sqrt(sum(x * x for x in by_day.values()) * g / (g - 1)) / n
    plain = math.sqrt(sum((r["r"] - mean) ** 2 for r in rows) / (n - 1) / n)
    return Score(n, g, mean, max(clustered, plain))


def _without_best(rows: list[dict], k: int) -> float:
    rest = sorted(r["r"] for r in rows)[: len(rows) - k]
    return sum(rest) / len(rest) if rest else 0.0


# ---------- practice trades ----------


def _dt(s: Any) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def step(rec: dict, bar: dict, cfg: BotConfig) -> dict | None:
    """Run one regular-hours 5-minute bar ({t, o, h, l, c}) over an open practice trade.
    Returns the finished trade, or None while it is still open. If a bar touches both the stop
    and the target, the stop counts."""
    long = rec["side"] == "long"
    entry, stop, target = rec["entry"], rec["stop"], rec["target"]
    o, h, lo, c = (float(bar[k]) for k in ("o", "h", "l", "c"))
    end = _dt(bar["t"]) + BAR
    if not 0.55 < o / entry < 1.8:
        return {**_closed(rec, end, "void"), "r": None}  # most likely a stock split
    age = end - _dt(rec["at"])
    if (lo <= stop) if long else (h >= stop):
        price, how = (min(stop, o) if long else max(stop, o)), "stop"
    elif (h >= target) if long else (lo <= target):
        price, how = (max(target, o) if long else min(target, o)), "target"
    else:
        gain = (c / entry - 1) * 100 * (1 if long else -1)
        stale = age >= timedelta(days=cfg.max_hold_days) and gain < cfg.stale_min_gain_pct
        if not stale and age < MAX_AGE:
            return None
        price, how = c, "time"
    ret = (price / entry - 1) * 100 * (1 if long else -1) - cfg.adapt_cost_pct
    risk = abs(entry - stop) / entry * 100
    return {**_closed(rec, end, how), "r": round(max(R_MIN, min(R_MAX, ret / risk)), 3)}


def _closed(rec: dict, end: datetime, how: str) -> dict:
    keep = {k: rec[k] for k in ("symbol", "kind", "side", "at", "day", "traits")}
    return {**keep, "closed": end.isoformat(timespec="seconds"), "how": how}


def regular_hours(t: datetime) -> bool:
    et = t.astimezone(ET)
    return et.weekday() < 5 and (9, 30) <= (et.hour, et.minute) < (16, 0)


# ---------- the memory and the decisions ----------


@dataclass
class Adapt:
    open: list[dict] = field(default_factory=list)
    done: list[dict] = field(default_factory=list)
    on: dict[str, str] = field(default_factory=dict)  # strategies it switched on -> since when
    off: dict[str, str] = field(default_factory=dict)  # ones it switched off again -> since when
    active: dict[str, float] = field(default_factory=dict)  # "nl|move=big" -> size factor
    last_on_day: str = ""
    checked: str = ""  # live: last time practice trades were checked against prices
    log: list[dict] = field(default_factory=list)  # changes made in this process, newest last

    # ----- what the planner asks -----

    def factor(self, kind: str, traits: Iterable[str]) -> tuple[float, str]:
        """(size factor, reason) for a signal of this strategy with these traits. Signals that
        match both a good and a bad pattern keep their normal size."""
        hits = [(t, self.active[f"{kind}|{t}"]) for t in traits if f"{kind}|{t}" in self.active]
        bad = [(t, f) for t, f in hits if f < 1]
        good = [(t, f) for t, f in hits if f > 1]
        if bool(bad) == bool(good):
            return 1.0, ""
        t, f = (bad or good)[0]
        word = "worse" if bad else "better"
        return f, f"pattern: {TRAITS.get(t, t)} did {word} so far, x{f:g}"

    def max_mult(self, kind: str, cfg: BotConfig) -> float:
        """Strategies the bot switched on by itself never trade above this size."""
        return cfg.adapt_on_mult if kind in self.on else 1.0

    def config(self, cfg: BotConfig) -> BotConfig:
        """The rules with the strategies it switched on added."""
        extra = {k for k in self.on if k in cfg.adapt_kinds}
        if cfg.entry_kinds is None or not extra:
            return cfg
        return replace(cfg, entry_kinds=cfg.entry_kinds | extra)

    # ----- practice trades -----

    def observe(self, signals: list[dict], now: datetime, cfg: BotConfig) -> int:
        """Start a practice trade for each new signal (see planner.Plan.signals)."""
        wait = timedelta(days=max(cfg.reentry_wait_days, 1))
        busy = {(r["kind"], r["symbol"]) for r in self.open} | {
            (r["kind"], r["symbol"]) for r in self.done if now - _dt(r["closed"]) < wait
        }
        added = 0
        for s in signals:
            key = (s["kind"], s["symbol"])
            if key in busy or len(self.open) >= MAX_OPEN:
                continue
            busy.add(key)
            added += 1
            at = now.astimezone(UTC).isoformat(timespec="seconds")
            self.open.append(
                {**s, "at": at, "checked": at, "day": now.astimezone(ET).date().isoformat()}
            )
        return added

    def advance(self, bars: dict[str, list[dict]], upto: datetime, cfg: BotConfig) -> int:
        """Run finished regular-hours bars (ending by `upto`) over the open practice trades."""
        still, finished = [], 0
        for rec in self.open:
            end = None
            since = _dt(rec["checked"])
            for b in sorted(bars.get(rec["symbol"], []), key=lambda b: str(b["t"])):
                t = _dt(b["t"])
                if t < since or t + BAR > upto or not regular_hours(t):
                    continue
                end = step(rec, b, cfg)
                if end:
                    break
            if end is None:
                rec["checked"] = max(since, upto).astimezone(UTC).isoformat(timespec="seconds")
                if upto - _dt(rec["at"]) < MAX_AGE + timedelta(days=5):  # else: no prices at all
                    still.append(rec)
                continue
            finished += 1
            if end["r"] is not None:
                self.done.append(end)
        self.open = still
        return finished

    def _rows(self, kind: str, now: datetime, cfg: BotConfig, since: str = "") -> list[dict]:
        cut = now - timedelta(days=cfg.adapt_days)
        if since:
            cut = max(cut, _dt(since))
        return [r for r in self.done if r["kind"] == kind and _dt(r["at"]) >= cut]

    # ----- decisions -----

    def decide(self, now: datetime, cfg: BotConfig) -> list[dict]:
        """Update the patterns and the on/off list; returns the changes made."""
        changes: list[dict] = []
        oldest = now - timedelta(days=cfg.adapt_days + 30)
        self.done = [r for r in self.done if _dt(r["at"]) >= oldest]
        self._patterns(now, cfg, changes)
        self._switch(now, cfg, changes)
        for c in changes:
            c["at"] = now.astimezone(UTC).isoformat(timespec="seconds")
        self.log += changes
        return changes

    def _patterns(self, now: datetime, cfg: BotConfig, changes: list[dict]) -> None:
        new: dict[str, float] = {}
        why: dict[str, str] = {}
        for kind in KINDS:
            rows = self._rows(kind, now, cfg)
            for trait in TRAITS:
                key = f"{kind}|{trait}"
                f, text = _pattern(rows, trait, cfg, self.active.get(key, 1.0))
                why[key] = text
                if f != 1.0:
                    new[key] = f
        for key in sorted(new.keys() | self.active.keys()):
            before, after = self.active.get(key, 1.0), new.get(key, 1.0)
            if before == after:
                continue
            kind, trait = key.split("|", 1)
            changes.append(
                {
                    "what": f"{KINDS[kind]}, {TRAITS.get(trait, trait)}: size "
                    f"x{before:g} -> x{after:g}",
                    "why": why.get(key, "") or "not enough recent examples any more",
                    "key": key,
                    "from": before,
                    "to": after,
                }
            )
        self.active = new

    def _switch(self, now: datetime, cfg: BotConfig, changes: list[dict]) -> None:
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        for kind in list(self.on):
            if kind not in cfg.adapt_kinds or (cfg.entry_kinds and kind in cfg.entry_kinds):
                del self.on[kind]  # the owner took it off the list, or switched it on for good
                continue
            s = score(self._rows(kind, now, cfg, self.on[kind]))
            if s.n >= cfg.adapt_off_trades and s.mean < 0:
                del self.on[kind]
                self.off[kind] = stamp
                changes.append(
                    {
                        "what": f"{KINDS[kind]}: switched off, back to practice",
                        "why": f"{s.mean:+.2f} R a trade over {s.n} trades since it was "
                        "switched on",
                        "key": kind,
                        "from": "on",
                        "to": "off",
                    }
                )
        today = now.astimezone(ET).date().isoformat()
        if cfg.entry_kinds is None or self.last_on_day == today:
            return
        ready = []
        for kind in sorted(cfg.adapt_kinds - cfg.entry_kinds - self.on.keys()):
            rows = self._rows(kind, now, cfg, self.off.get(kind, ""))
            if _should_turn_on(rows, cfg):
                ready.append((score(rows).t, kind, rows))
        if ready:
            _, kind, rows = max(ready, key=lambda x: x[0])
            s = score(rows)
            self.on[kind] = stamp
            self.last_on_day = today
            changes.append(
                {
                    "what": f"{KINDS[kind]}: switched on, at most x{cfg.adapt_on_mult:g} size",
                    "why": f"{s.mean:+.2f} R a trade after costs over {s.n} practice trades on "
                    f"{s.days} days",
                    "key": kind,
                    "from": "off",
                    "to": "on",
                }
            )

    # ----- reporting -----

    def summary(self, now: datetime, cfg: BotConfig) -> dict:
        kinds = {}
        for kind in KINDS:
            s = score(self._rows(kind, now, cfg))
            waiting = sum(1 for r in self.open if r["kind"] == kind)
            if s.n or waiting:
                kinds[kind] = {
                    "practice_trades": s.n,
                    "days": s.days,
                    "avg_r": round(s.mean, 3),
                    "open": waiting,
                }
        return {
            "practice": kinds,
            "patterns": dict(self.active),
            "switched_on": dict(self.on),
        }

    def to_dict(self) -> dict:
        return {
            "version": VERSION,
            "open": self.open,
            "done": self.done,
            "on": self.on,
            "off": self.off,
            "active": self.active,
            "last_on_day": self.last_on_day,
            "checked": self.checked,
        }


def _pattern(rows: list[dict], trait: str, cfg: BotConfig, now_f: float) -> tuple[float, str]:
    """(size factor, evidence) for one trait: its trades against the strategy's other trades.
    A pattern already in use stays until its evidence is clearly weaker (half the bar), so sizes
    don't flip back and forth around the cutoff."""
    inside = [r for r in rows if trait in r["traits"]]
    rest = [r for r in rows if trait not in r["traits"]]
    a, b = score(inside), score(rest)
    if min(a.n, b.n) < cfg.adapt_pattern_trades or min(a.days, b.days) < cfg.adapt_pattern_days:
        return 1.0, ""
    z = (a.mean - b.mean) / math.hypot(a.se, b.se) if math.hypot(a.se, b.se) > 0 else 0.0
    text = f"{a.mean:+.2f} R a trade over {a.n} trades, {b.mean:+.2f} R for the other {b.n}"
    bad_bar = cfg.adapt_bad_z * (0.5 if now_f < 1 else 1)
    good_bar = cfg.adapt_good_z * (0.5 if now_f > 1 else 1)
    if z <= -bad_bar and a.mean < 0:
        return cfg.adapt_bad_mult, text
    if z >= good_bar and _without_best(inside, 2) > 0:
        return cfg.adapt_good_mult, text
    return 1.0, text


def _should_turn_on(rows: list[dict], cfg: BotConfig) -> bool:
    s = score(rows)
    if s.n < cfg.adapt_on_trades or s.days < cfg.adapt_on_days or s.t < cfg.adapt_on_z:
        return False
    recent = sorted(rows, key=lambda r: r["at"])[s.n // 2 :]
    return _without_best(rows, 2) > 0 and score(recent).mean > 0


# ---------- live: files and prices ----------


def enabled(cfg: BotConfig) -> bool:
    off = os.environ.get("ATLAS_ADAPT", "").strip().lower() in ("off", "0", "false", "no")
    return cfg.adapt and not off


def load(folder: Path) -> Adapt:
    path = folder / STATE_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.pop("version") != VERSION:
            raise ValueError("other version")
        return Adapt(**raw)
    except FileNotFoundError:
        return Adapt()
    except (ValueError, TypeError, KeyError, AttributeError):
        path.replace(path.with_suffix(".bad"))  # keep it for a look, start over
        return Adapt()


def save(ad: Adapt, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if ad.log:
        with open(folder / LOG_FILE, "a", encoding="utf-8") as f:
            f.writelines(json.dumps(c) + "\n" for c in ad.log)
        ad.log = []
    tmp = folder / f"{STATE_FILE}.tmp"
    tmp.write_text(json.dumps(ad.to_dict()), encoding="utf-8")
    tmp.replace(folder / STATE_FILE)


def read_log(folder: Path, last: int = 100) -> list[dict]:
    try:
        lines = (folder / LOG_FILE).read_text(encoding="utf-8").splitlines()[-last:]
        return [json.loads(x) for x in lines if x.strip()]
    except (OSError, ValueError):
        return []


def refresh(ad: Adapt, fetch_bars, now: datetime, cfg: BotConfig) -> list[dict]:
    """Live: check open practice trades against new prices (every CHECK_EVERY) and decide.
    fetch_bars(symbols, start, end) returns {SYMBOL: [5-minute bars]}."""
    if ad.checked and now - _dt(ad.checked) < CHECK_EVERY:
        return []
    upto = now - BAR_GRACE
    if ad.open:
        start = min(_dt(r["checked"]) for r in ad.open)
        ad.advance(fetch_bars(sorted({r["symbol"] for r in ad.open}), start, upto), upto, cfg)
    ad.checked = now.astimezone(UTC).isoformat(timespec="seconds")
    return ad.decide(now, cfg)


def note(summary: dict, log: list[dict], now: datetime) -> str:
    """The vault note: what it is doing now and every change it made."""
    et = now.astimezone(ET)
    out = [
        "---",
        "generated: true",
        "---",
        "# Self-adjustments",
        "",
        f"Updated {et.strftime('%a %b %-d, %-I:%M %p')} New York time (the bot rewrites this "
        "note; edits here are lost).",
        "",
        "1 R is the amount a trade risks: +1 R means it made as much as it could have lost.",
        "",
        "## Practice results",
        "",
        "| Strategy | Trading for real? | Practice trades | Days | Average | Still open |",
        "|---|---|---|---|---|---|",
    ]
    on = summary.get("switched_on") or {}
    always = summary.get("always_on") or []
    for kind, p in (summary.get("practice") or {}).items():
        real = "yes" if kind in always else "yes, the bot switched it on" if kind in on else "no"
        out.append(
            f"| {KINDS.get(kind, kind)} | {real} | {p['practice_trades']} | {p['days']} | "
            f"{p['avg_r']:+.2f} R | {p['open']} |"
        )
    out += ["", "## Patterns it acts on now", ""]
    for key, f in (summary.get("patterns") or {}).items():
        kind, trait = key.split("|", 1)
        out.append(f"- {KINDS.get(kind, kind)}, {TRAITS.get(trait, trait)}: x{f:g} size")
    if not summary.get("patterns"):
        out.append("None yet: nothing has stood out clearly from normal luck.")
    out += ["", "## Changes, newest first", ""]
    for c in reversed(log):
        when = _dt(c["at"]).astimezone(ET).strftime("%Y-%m-%d %H:%M")
        out.append(f"- {when}: {c['what']}. Why: {c['why']}")
    if not log:
        out.append("None yet.")
    return "\n".join([*out, ""])
