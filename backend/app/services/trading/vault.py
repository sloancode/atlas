"""The bot's memory as an Obsidian vault: Markdown notes in a git repo the owner opens in Obsidian.

Turned on by ATLAS_VAULT_DIR (a clone of the private vault repo, see docs/OBSIDIAN.md); without
it nothing here runs. The bot's own working state stays in its JSON files, so a bad note can
never break trading. What it does:

    writes  Status.md            rewritten every cycle: last cycle, account, strategy scorecard
            Self-adjustments.md  rewritten every cycle: patterns, practice results and every
                                 change the bot made to its own strategies (adapt.py)
            Journal/<day>.md     appended: orders placed, failures, analyst verdicts, errors
    reads   Bot rules.md         "## Never buy" tickers (no new entries in them) and
                                 "## Notes for the analyst" (shown to the Claude analyst)

Sync: every ATLAS_VAULT_SYNC_MINUTES (default 15) a background thread commits, pulls (rebase)
and pushes. Failures are logged and retried next time; they never stop the bot.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.services.trading import adapt

ET = ZoneInfo("America/New_York")
RULES_FILE = "Bot rules.md"
STATUS_FILE = "Status.md"
ADAPT_FILE = "Self-adjustments.md"
JOURNAL_DIR = "Journal"
ENTRY_ACTIONS = ("buy", "short", "crypto_buy")
MAX_NOTES_CHARS = 2000
_TICKER = re.compile(r"^[A-Z][A-Z0-9.]{0,9}(/[A-Z]{2,5})?$")


def vault_dir() -> Path | None:
    raw = os.environ.get("ATLAS_VAULT_DIR", "").strip()
    return Path(raw).expanduser() if raw else None


# ---------- reading the owner's rules ----------


@dataclass
class Rules:
    never_buy: set[str] = field(default_factory=set)
    analyst_notes: str = ""


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        m = re.match(r"^\s*##\s+(.+?)\s*$", line)
        if m:
            current = m.group(1).strip().lower()
            out[current] = []
        elif current is not None:
            out[current].append(line)
    return out


def parse_rules(text: str) -> Rules:
    sec = _sections(text)
    never: set[str] = set()
    for line in sec.get("never buy", []):
        # "- TSLA" or "- TSLA (too wild)"; a bullet of ordinary words is not a ticker.
        m = re.match(r"^\s*[-*+]\s*(?:\[.\]\s*)?`?([A-Za-z0-9./]+)`?\s*(?:$|[-–—(:#,])", line)
        if m:
            sym = m.group(1).upper()
            if _TICKER.match(sym):
                never.add(sym)
    notes_lines = []
    for line in sec.get("notes for the analyst", []):
        s = line.strip()
        # Skip the starter note's own instructions (they are written for the owner, not Claude).
        if not s or s.startswith(("Anything written here", "(only when", "For example")):
            continue
        notes_lines.append(s)
    return Rules(never_buy=never, analyst_notes="\n".join(notes_lines)[:MAX_NOTES_CHARS])


def read_rules(folder: Path | None = None) -> Rules:
    folder = folder or vault_dir()
    if folder is None:
        return Rules()
    try:
        return parse_rules((folder / RULES_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return Rules()


def _norm(sym: str) -> str:
    return sym.upper().replace("/", "")


def filter_entries(actions: list, never_buy: set[str], skipped: list) -> list:
    """Drop new entries in tickers on the owner's Never buy list. Exits are never touched."""
    if not never_buy:
        return actions
    blocked = {_norm(s) for s in never_buy}
    out = []
    for a in actions:
        if a.action in ENTRY_ACTIONS and _norm(a.symbol) in blocked:
            skipped.append({"symbol": a.symbol, "reason": f"on your Never buy list ({RULES_FILE})"})
            continue
        out.append(a)
    return out


# ---------- writing notes ----------


def _fmt(x: Any, nd: int = 2) -> str:
    try:
        return f"{float(x):,.{nd}f}"
    except (TypeError, ValueError):
        return "?"


def journal_lines(report: dict, now_et: datetime) -> list[str]:
    """What is worth remembering from one cycle (empty when nothing happened)."""
    t = now_et.strftime("%H:%M")
    lines: list[str] = []
    if "error" in report:
        lines.append(f"- {t} ⚠️ cycle error: {str(report['error'])[:200]}")
        return lines
    for rd in report.get("rounds", []):
        for r in rd.get("results", []) or []:
            text = str(r.get("result", ""))[:160]
            if not r.get("ok"):
                lines.append(f"- {t} ❌ failed {r.get('action')} {r.get('symbol')}: {text}")
            elif r.get("action") not in ("cancel", "stop", "crypto_stop") and (
                "already placed" not in text
            ):
                lines.append(f"- {t} ✅ {r.get('action')} {r.get('symbol')}: {text}")
    for c in report.get("adapt_changes") or []:
        lines.append(f"- {t} 🔧 the bot adjusted itself: {c['what']}. Why: {c['why']}")
    advice = (report.get("analyst") or {}).get("advise_only")
    reject_mult = (report.get("analyst") or {}).get("reject_mult") or 0
    for sym, d in ((report.get("analyst") or {}).get("decisions") or {}).items():
        if d.get("repeat"):
            continue  # same rejection as earlier in the last 30 min: once is enough
        if d.get("verdict") in ("reject", "shrink"):
            size = f" x{d.get('size')}" if d.get("verdict") == "shrink" else ""
            if d.get("verdict") == "reject" and reject_mult and not advice:
                size = f" (kept at x{reject_mult:g} to keep learning)"
            what = (
                f"would {d['verdict']}{size} (advice only)" if advice else f"{d['verdict']}{size}"
            )
            lines.append(f"- {t} 🧠 analyst {what} {sym}: {d.get('reason', '')}")
    for o in (report.get("predictions") or {}).get("orders") or []:
        if o.get("placed"):
            lines.append(
                f"- {t} 🎲 prediction {o.get('action')} {o.get('qty')} {o.get('symbol')} "
                f"{o.get('outcome')}"
            )
    for s in (report.get("rounds") or [{}])[0].get("skipped") or []:
        if RULES_FILE in str(s.get("reason", "")):
            lines.append(f"- {t} 🚫 skipped {s.get('symbol')}: {s['reason']}")
    return lines


def append_journal(folder: Path, report: dict, now: datetime) -> int:
    now_et = now.astimezone(ET)
    lines = journal_lines(report, now_et)
    if not lines:
        return 0
    path = folder / JOURNAL_DIR / f"{now_et.date().isoformat()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    if lines[0].split(" ", 2)[-1].startswith("⚠️") and path.exists():
        # Don't repeat the same error every minute while Alpaca is down.
        last = path.read_text(encoding="utf-8").rstrip().splitlines()[-1:]
        if last and last[0].split(" ", 2)[-1] == lines[0].split(" ", 2)[-1]:
            return 0
    new = not path.exists()
    with open(path, "a", encoding="utf-8") as f:
        if new:
            f.write(f"# {now_et.strftime('%A %B %-d, %Y')}\n\nTimes are New York time.\n\n")
        f.write("\n".join(lines) + "\n")
    return len(lines)


def status_note(report: dict, now: datetime, summary_line: str) -> str:
    now_et = now.astimezone(ET)
    s = (report.get("rounds") or [{}])[0].get("summary") or {}
    out = [
        "# Bot status",
        "",
        f"Updated {now_et.strftime('%a %b %-d, %-I:%M %p')} New York time "
        "(the bot rewrites this note; edits here are lost).",
        "",
        f"**Last cycle:** {summary_line}",
        "",
    ]
    if report.get("market_regime"):
        out += [f"**Market:** {report['market_regime']}", ""]
    if s:
        out += [
            "## Account",
            "",
            f"- Equity: ${_fmt(s.get('equity'))}",
            f"- Today: {_fmt(s.get('day_pnl_pct'))}%  ·  drawdown from peak: "
            f"{_fmt(s.get('drawdown_pct'))}%",
            f"- Open positions: {s.get('positions', '?')} ({s.get('longs', 0)} long, "
            f"{s.get('shorts', 0)} short)  ·  new trades today: {s.get('entries_today', '?')}",
        ]
        if s.get("new_trades_blocked"):
            out.append(f"- New trades paused: {s['new_trades_blocked']}")
        out.append("")
        strategies = s.get("strategies") or {}
        if strategies:
            out += [
                "## What it has learned (strategy scorecard)",
                "",
                "| Strategy | Status | Finished trades | Avg return % | Size multiplier |",
                "|---|---|---|---|---|",
            ]
            for kind, a in sorted(strategies.items()):
                out.append(
                    f"| {kind} | {a.get('status') or '-'} | {a.get('trades') or 0} | "
                    f"{_fmt(a.get('avg_ret_pct'))} | {_fmt(a.get('mult'))} |"
                )
            out.append("")
    if "error" in report:
        out += [f"⚠️ Last cycle failed: {str(report['error'])[:300]}", ""]
    if report.get("adapt"):
        out += ["What it changed by itself, and why: [[Self-adjustments]].", ""]
    out += ["See [[Journal]] for every trade, and edit [[Bot rules]] to steer the bot.", ""]
    return "\n".join(out)


def record_cycle(
    report: dict, now: datetime, summary_line: str, folder: Path | None = None
) -> None:
    folder = folder or vault_dir()
    if folder is None:
        return
    append_journal(folder, report, now)
    (folder / STATUS_FILE).write_text(status_note(report, now, summary_line), encoding="utf-8")
    if report.get("adapt"):
        from app.services.trading import analyst  # here, because analyst imports this module

        log = adapt.read_log(analyst.state_dir())
        (folder / ADAPT_FILE).write_text(adapt.note(report["adapt"], log, now), encoding="utf-8")


# ---------- git sync ----------


Runner = Callable[[list[str], Path], subprocess.CompletedProcess]


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - fixed argv
        ["git", *args],  # noqa: S607 - git from PATH
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def sync_once(folder: Path, run: Runner = _git) -> str:
    """Commit the bot's notes, take the owner's edits, push. Returns a short status."""
    run(["add", "-A"], folder)
    if run(["diff", "--cached", "--quiet"], folder).returncode != 0:
        run(["commit", "-q", "-m", "Bot notes"], folder)
    # -X theirs: if both sides changed the same lines (say Status.md), keep the bot's version.
    pull = run(["pull", "-q", "--rebase", "--autostash", "-X", "theirs"], folder)
    if pull.returncode != 0:
        run(["rebase", "--abort"], folder)
        return "pull failed: " + (pull.stderr or pull.stdout).strip()[:200]
    push = run(["push", "-q"], folder)
    if push.returncode != 0:
        return "push failed: " + (push.stderr or push.stdout).strip()[:200]
    return "ok"


class Syncer:
    def __init__(
        self,
        folder: Path,
        log: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
        run: Runner = _git,
    ) -> None:
        minutes = os.environ.get("ATLAS_VAULT_SYNC_MINUTES", "").strip()
        try:
            self.every = max(1.0, float(minutes)) * 60 if minutes else 15 * 60
        except ValueError:
            self.every = 15 * 60
        self.folder, self.log, self.clock, self.run = folder, log, clock, run
        self.last = -1e18
        self.busy = threading.Lock()
        self.last_status = ""

    def _go(self) -> None:
        try:
            status = sync_once(self.folder, self.run)
        except (OSError, subprocess.SubprocessError) as exc:
            status = f"failed: {exc}"
        finally:
            self.busy.release()
        if status != "ok" or self.last_status != "ok":
            self.log(f"vault sync: {status}")
        self.last_status = status

    def maybe_sync(self, force: bool = False, background: bool = True) -> bool:
        if not force and self.clock() - self.last < self.every:
            return False
        if not self.busy.acquire(blocking=False):
            return False
        self.last = self.clock()
        if background:
            threading.Thread(target=self._go, daemon=True).start()
        else:
            self._go()
        return True
