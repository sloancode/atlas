"""Always-on server mode for the paper bot. PAPER ONLY.

Instead of being started every 5 minutes by GitHub Actions, this keeps running on a small server
(see docs/SERVER.md) and:

  * runs the normal bot cycle (engine.run: same planner, same rules, same risk limits)
    every ATLAS_SERVER_INTERVAL seconds (default 60),
  * listens to Alpaca's live news stream and runs a cycle within seconds of a new headline,
  * listens to the paper account's order updates and re-plans right after a fill
    (so protective stops and freed slots are handled straight away),
  * runs the daily social buzz check on weekdays before the US open (buzz.py).

It changes no trading logic: every decision still comes from engine.run. Runs never overlap,
and a burst of headlines is collapsed so cycles start at most every ATLAS_SERVER_MIN_GAP seconds.

    cd backend && uv run python -m app.services.trading.server --paper [--dry-run] [--once]

Settings (environment, all optional except the keys):
  ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY   Alpaca PAPER keys
  ATLAS_SERVER_INTERVAL   seconds between regular cycles, default 60
  ATLAS_SERVER_MIN_GAP    least seconds between two cycles, default 30
  ATLAS_STREAMS           which live streams to use: news,trades (default), or none
  ATLAS_SERVER_BUZZ       1 (default) runs the daily buzz check, 0 turns it off
  ATLAS_REPORT_DIR        where each cycle's full report is kept (default ~/.cache/atlas/reports,
                          one file per day, 14 days kept)
plus everything engine.py / analyst.py read (ALPACA_DATA_FEED, ANTHROPIC_API_KEY, ...).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.trading import analyst, engine, vault
from app.services.trading.config import LIVE
from app.services.trading.planner import ET, PlannerError

NEWS_STREAM_URL = "wss://stream.data.alpaca.markets/v1beta1/news"
TRADE_STREAM_URL = "wss://paper-api.alpaca.markets/stream"  # paper host only
DEFAULT_INTERVAL = 60
DEFAULT_MIN_GAP = 30
REPORT_KEEP_DAYS = 14
BUZZ_TIME_ET = (7, 17)  # weekdays, like .github/workflows/buzz.yml
FILL_EVENTS = {"fill", "partial_fill"}


def _env_int(name: str, default: int, low: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(low, int(raw)) if raw else default
    except ValueError:
        return default


def log(msg: str) -> None:
    stamp = datetime.now(UTC).astimezone(ET).strftime("%Y-%m-%d %H:%M:%S ET")
    print(f"{stamp}  {msg}", flush=True)


# ---------- wake-ups ----------


class Trigger:
    """Collects reasons to run a cycle now (news, fills) until the main loop takes them."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reasons: list[str] = []

    def fire(self, reason: str) -> None:
        with self._lock:
            if len(self._reasons) < 20:
                self._reasons.append(reason)
        self._event.set()

    def wait(self, timeout: float) -> bool:
        return self._event.wait(max(0.0, timeout))

    def take(self) -> list[str]:
        with self._lock:
            reasons, self._reasons = self._reasons, []
            self._event.clear()
        return reasons


def news_symbols(messages: Iterable[dict]) -> list[str]:
    """Symbols named by the news items ("T": "n") in one stream frame."""
    out: list[str] = []
    for m in messages:
        if m.get("T") == "n":
            for s in m.get("symbols") or []:
                if s not in out:
                    out.append(s)
    return out


def trade_fill(msg: dict) -> str | None:
    """'fill AAPL' for an order fill on the trade_updates stream, else None."""
    if msg.get("stream") != "trade_updates":
        return None
    data = msg.get("data") or {}
    event = data.get("event")
    if event not in FILL_EVENTS:
        return None
    return f"{event} {(data.get('order') or {}).get('symbol', '?')}"


def _frames(raw: str | bytes) -> list[dict]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    items = data if isinstance(data, list) else [data]
    return [m for m in items if isinstance(m, dict)]


def _auth_failed(frames: list[dict]) -> str | None:
    for m in frames:
        if m.get("T") == "error":  # data stream
            return f"{m.get('code')} {m.get('msg')}"
        data = m.get("data") or {}
        if m.get("stream") == "authorization" and data.get("status") != "authorized":
            return str(data.get("message") or data.get("status") or "not authorized")
    return None


def stream_loop(
    name: str,
    url: str,
    hello: list[dict],
    on_frames: Callable[[list[dict]], None],
    stop: threading.Event,
    connect: Callable[..., Any] | None = None,
) -> None:
    """Keep one websocket open (reconnecting with backoff) and pass every frame to on_frames."""
    if connect is None:
        from websockets.sync.client import connect
    delay = 5.0
    while not stop.is_set():
        try:
            with connect(url, open_timeout=20, close_timeout=5) as ws:
                for msg in hello:
                    ws.send(json.dumps(msg))
                log(f"{name} stream connected")
                authed_at = time.monotonic()
                while not stop.is_set():
                    try:
                        raw = ws.recv(timeout=30)
                    except TimeoutError:
                        continue
                    frames = _frames(raw)
                    err = _auth_failed(frames)
                    if err:
                        raise RuntimeError(f"rejected: {err}")
                    on_frames(frames)
                    if time.monotonic() - authed_at > 60:
                        delay = 5.0  # it stayed up, so the next drop retries quickly
        except Exception as exc:  # noqa: BLE001 - any failure: log, wait, reconnect
            if stop.is_set():
                break
            log(
                f"{name} stream dropped ({type(exc).__name__}: {str(exc)[:160]}); "
                f"retrying in {int(delay)}s"
            )
            stop.wait(delay)
            delay = min(delay * 2, 300.0)


def start_streams(key: str, secret: str, trigger: Trigger, stop: threading.Event) -> list[str]:
    wanted = {
        s.strip().lower()
        for s in os.environ.get("ATLAS_STREAMS", "news,trades").split(",")
        if s.strip()
    }
    started: list[str] = []
    if "news" in wanted:

        def on_news(frames: list[dict]) -> None:
            syms = news_symbols(frames)
            if syms:
                trigger.fire("news " + ",".join(syms[:5]))

        hello = [
            {"action": "auth", "key": key, "secret": secret},
            {"action": "subscribe", "news": ["*"]},
        ]
        threading.Thread(
            target=stream_loop, args=("news", NEWS_STREAM_URL, hello, on_news, stop), daemon=True
        ).start()
        started.append("news")
    if "trades" in wanted:

        def on_trade(frames: list[dict]) -> None:
            for m in frames:
                why = trade_fill(m)
                if why:
                    trigger.fire(why)

        hello = [
            {"action": "auth", "key": key, "secret": secret},
            {"action": "listen", "data": {"streams": ["trade_updates"]}},
        ]
        threading.Thread(
            target=stream_loop,
            args=("orders", TRADE_STREAM_URL, hello, on_trade, stop),
            daemon=True,
        ).start()
        started.append("trades")
    return started


# ---------- reports ----------


def report_dir() -> Path:
    raw = os.environ.get("ATLAS_REPORT_DIR", "").strip()
    return Path(raw) if raw else Path.home() / ".cache" / "atlas" / "reports"


def save_report(report: dict, now: datetime, folder: Path | None = None) -> None:
    folder = folder or report_dir()
    folder.mkdir(parents=True, exist_ok=True)
    day = now.astimezone(ET).date()
    with open(folder / f"{day.isoformat()}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(report, default=str) + "\n")
    cutoff = (day - timedelta(days=REPORT_KEEP_DAYS)).isoformat()
    for old in folder.glob("*.jsonl"):
        if old.stem < cutoff:
            old.unlink(missing_ok=True)


def summarize(report: dict) -> str:
    """One log line per cycle: what was placed or why nothing was."""
    if "error" in report:
        return f"ERROR {report['error']}"
    placed, failed = [], []
    for rd in report.get("rounds", []):
        for r in rd.get("results", []):
            (placed if r.get("ok") else failed).append(r)
    first = (report.get("rounds") or [{}])[0]
    market = "open" if report.get("market_open") else "closed"
    parts = [f"market {market}", f"{len(report.get('news_scores') or {})} news scores"]
    if placed:
        parts.append("placed: " + "; ".join(str(r.get("result", ""))[:80] for r in placed[:6]))
    elif first.get("summary"):
        parts.append(str(first["summary"])[:160])
    if failed:
        parts.append(
            f"{len(failed)} FAILED: " + "; ".join(str(r.get("result", ""))[:80] for r in failed[:3])
        )
    for c in report.get("adapt_changes") or []:
        parts.append(f"adjusted itself: {c['what']}")
    if report.get("adapt_error"):
        parts.append(f"self-adjusting ERROR {str(report['adapt_error'])[:100]}")
    an = report.get("analyst") or {}
    if an.get("status"):  # shows whether the Claude analyst is on, reviewing, or failing
        n = len(an.get("decisions") or [])
        parts.append(f"analyst: {str(an['status'])[:80]}" + (f" ({n} decisions)" if n else ""))
    pm = report.get("predictions") or {}
    if pm.get("orders"):
        done = [o for o in pm["orders"] if o.get("placed")]
        parts.append(
            f"predictions: {len(done)}/{len(pm['orders'])} orders "
            + "; ".join(f"{o['action']} {o['qty']} {o['symbol']} {o['outcome']}" for o in done[:3])
        )
    elif pm.get("error"):
        parts.append(f"predictions ERROR {str(pm['error'])[:100]}")
    elif pm.get("priced"):  # a full check that bet nothing: say how close it came
        best = (pm.get("best_ideas") or [{}])[0]
        edge = f", best edge {best['edge']:+.2f} ({best['symbol']})" if best.get("symbol") else ""
        parts.append(f"predictions: {pm['priced']}{edge}, {pm.get('status', '')}")
    return " | ".join(parts)


def write_heartbeat(status: dict) -> None:
    try:
        d = analyst.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / "server_heartbeat.json").write_text(json.dumps(status, default=str))
    except OSError:
        pass


# ---------- daily buzz ----------


def buzz_due(now: datetime, last_day: str | None) -> bool:
    et = now.astimezone(ET)
    if et.weekday() >= 5 or et.date().isoformat() == last_day:
        return False
    return (et.hour, et.minute) >= BUZZ_TIME_ET and et.hour < 16


def run_buzz_in_background() -> None:
    def go() -> None:
        log("daily buzz check started")
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, our own module
                [sys.executable, "-m", "app.services.trading.buzz", "--paper"],
                capture_output=True,
                text=True,
                timeout=3600,
                check=False,
            )
            log(f"daily buzz check finished (exit {done.returncode})")
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"daily buzz check failed: {exc}")

    threading.Thread(target=go, daemon=True).start()


# ---------- main loop ----------


def one_cycle(key: str, secret: str, dry_run: bool, why: str) -> dict:
    now = datetime.now(UTC)
    try:
        b = engine.PaperBroker(key, secret)
        try:
            report = engine.run(b, dry_run=dry_run, now=now, cfg=LIVE, predict=True)
        finally:
            b.close()
    except (engine.EngineError, PlannerError, KeyError, ValueError, TypeError) as exc:
        report = {"ran_at": now.isoformat(timespec="seconds"), "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - keep the server alive on surprises (network, ...)
        report = {
            "ran_at": now.isoformat(timespec="seconds"),
            "error": f"{type(exc).__name__}: {exc}",
        }
    report["trigger"] = why
    try:
        save_report(report, now)
    except OSError as exc:
        log(f"could not save the report: {exc}")
    return report


def serve(
    key: str,
    secret: str,
    *,
    dry_run: bool,
    stop: threading.Event,
    trigger: Trigger,
    cycle: Callable[[str, str, bool, str], dict] = one_cycle,
    clock: Callable[[], float] = time.monotonic,
    buzz: bool = True,
) -> int:
    interval = _env_int("ATLAS_SERVER_INTERVAL", DEFAULT_INTERVAL, 15)
    min_gap = _env_int("ATLAS_SERVER_MIN_GAP", DEFAULT_MIN_GAP, 5)
    last_start = -1e18
    next_due = clock()
    buzz_day: str | None = None
    errors_in_row = 0
    cycles = 0
    vault_folder = vault.vault_dir()  # Obsidian vault (docs/OBSIDIAN.md); None = off
    syncer = vault.Syncer(vault_folder, log, clock=clock) if vault_folder else None
    if vault_folder:
        log(f"Obsidian vault: writing notes to {vault_folder}")
    while not stop.is_set():
        woke = trigger.wait(next_due - clock())
        if stop.is_set():
            break
        now_m = clock()
        if now_m - last_start < min_gap:  # too soon after the last cycle: wait out the gap
            stop.wait(min_gap - (now_m - last_start))
            if stop.is_set():
                break
        reasons = trigger.take()
        why = ", ".join(reasons[:3]) if reasons else ("schedule" if not woke else "wake")
        last_start = clock()
        report = cycle(key, secret, dry_run, why)
        cycles += 1
        line = summarize(report)
        log(f"[{why[:60]}] {line}")
        errors_in_row = errors_in_row + 1 if "error" in report else 0
        write_heartbeat(
            {
                "last_cycle": report.get("ran_at"),
                "trigger": why,
                "summary": line,
                "errors_in_row": errors_in_row,
                "dry_run": dry_run,
            }
        )
        if vault_folder and syncer:
            try:
                vault.record_cycle(report, datetime.now(UTC), line, vault_folder)
            except OSError as exc:
                log(f"vault note not written: {exc}")
            syncer.maybe_sync()
        # Back off on repeated errors (bad keys, Alpaca down) so we don't hammer the API.
        wait = interval if errors_in_row < 3 else min(interval * errors_in_row, 900)
        next_due = last_start + wait
        if buzz and buzz_due(datetime.now(UTC), buzz_day):
            buzz_day = datetime.now(UTC).astimezone(ET).date().isoformat()
            run_buzz_in_background()
    if syncer:  # push the last notes before stopping
        syncer.maybe_sync(force=True, background=False)
    return cycles


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ATLAS always-on paper-trading server")
    ap.add_argument("--paper", action="store_true", help="Confirm PAPER trading (required).")
    ap.add_argument("--dry-run", action="store_true", help="Plan only; place nothing.")
    ap.add_argument("--once", action="store_true", help="Run one cycle, print it, and exit.")
    args = ap.parse_args(argv)
    if not args.paper:
        print("Pass --paper. Live trading is not supported.")
        return 2
    key = os.environ.get("ALPACA_API_KEY_ID", "").strip()
    secret = os.environ.get("ALPACA_API_SECRET_KEY", "").strip()
    if not key or not secret:
        print("ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY are not set (see docs/SERVER.md).")
        return 2
    if args.once:
        report = one_cycle(key, secret, args.dry_run, "once")
        print(json.dumps(report, indent=2, default=str))
        return 1 if "error" in report else 0

    stop = threading.Event()
    trigger = Trigger()

    def on_signal(signum, _frame) -> None:
        log(f"stopping (signal {signum}); the current cycle finishes first")
        stop.set()
        trigger.fire("stop")  # wake the main loop now instead of at the next scheduled cycle

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    streams = start_streams(key, secret, trigger, stop)
    buzz = os.environ.get("ATLAS_SERVER_BUZZ", "1").strip() != "0"
    log(
        f"ATLAS server started ({'DRY RUN, ' if args.dry_run else ''}paper account; "
        f"streams: {', '.join(streams) or 'none'}; buzz: {'on' if buzz else 'off'})"
    )
    serve(key, secret, dry_run=args.dry_run, stop=stop, trigger=trigger, buzz=buzz)
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
