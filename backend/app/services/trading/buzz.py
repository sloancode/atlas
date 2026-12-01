"""Daily social "buzz" check with last30days, for the AI analyst. PAPER ONLY, read-only.

Once a day (before the US open) .github/workflows/buzz.yml runs:

    cd backend && uv run python -m app.services.trading.buzz --paper

It picks the stocks the bot is most likely to touch today (open positions, symbols it traded
in the last few days, and the most active / biggest movers), asks the last30days research
engine (.claude/skills/last30days, a reviewed copy) what Reddit, StockTwits, Polymarket and
Hacker News said about each one recently, and saves a short text brief per symbol to
buzz.json. The 5-minute bot passes the brief for a proposed trade to the analyst, which can
only shrink or reject trades, never add or enlarge them. Missing or stale buzz changes nothing.

Safety: last30days runs as a separate process with a clean environment. It never receives the
Alpaca, Anthropic or SEC keys, gets a throwaway home folder (so no saved logins or config), and
only uses the free sources listed in ATLAS_BUZZ_SOURCES.

Settings (environment / GitHub repository variables):
  ATLAS_BUZZ_MAX_SYMBOLS   how many stocks to check per day, default 20
  ATLAS_BUZZ_DAYS          look-back window in days, default 7
  ATLAS_BUZZ_SOURCES       default stocktwits,reddit,polymarket,hackernews
  ATLAS_BUZZ_FILE          where the briefs are kept (default ~/.cache/atlas/buzz/buzz.json;
                           the workflows keep this folder in their cache)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_SOURCES = "stocktwits,reddit,polymarket,hackernews"
DEFAULT_MAX_SYMBOLS = 20
DEFAULT_DAYS = 7
MAX_AGE = timedelta(hours=36)  # older briefs are ignored by the analyst
PER_SYMBOL_TIMEOUT = 150  # seconds
BRIEF_CHARS = 1500  # what the analyst sees per symbol
RECENT_TRADE_DAYS = 5
# Only these pass through to last30days: no keys of any kind.
CHILD_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STOCK = re.compile(r"^[A-Z]{1,5}$")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def engine_script() -> Path:
    return repo_root() / ".claude" / "skills" / "last30days" / "scripts" / "last30days.py"


def buzz_file() -> Path:
    raw = os.environ.get("ATLAS_BUZZ_FILE", "").strip()
    return Path(raw) if raw else Path.home() / ".cache" / "atlas" / "buzz" / "buzz.json"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


# ---------- which symbols ----------


def topic_for(symbol: str) -> str | None:
    """last30days topic for a bot symbol: '$NVDA stock', crypto 'BTC/USD' -> '$BTC.X crypto'."""
    s = symbol.upper().replace("-", "/")
    if "/" in s or (s.endswith("USD") and len(s) > 5):
        base = s.split("/")[0] if "/" in s else s[:-3]
        return f"${base}.X crypto" if re.fullmatch(r"[A-Z]{2,6}", base) else None
    if _STOCK.match(s) and not (len(s) == 5 and s[-1] in "WUR"):
        return f"${s} stock"
    return None


def pick_symbols(
    positions: list[dict],
    closed_orders: list[dict],
    actives: dict,
    movers: dict,
    now: datetime,
    max_n: int,
) -> list[str]:
    """Held first, then recently traded, then most active, then the biggest movers."""
    out: list[str] = []

    def add(sym: Any) -> None:
        sym = str(sym or "").upper()
        if sym and sym not in out and topic_for(sym):
            out.append(sym)

    for p in positions:
        add(p.get("symbol"))
    cutoff = now - timedelta(days=RECENT_TRADE_DAYS)
    for o in reversed(closed_orders):  # newest first
        ts = o.get("filled_at") or o.get("submitted_at")
        try:
            when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when >= cutoff and float(o.get("filled_qty") or 0) > 0:
            add(o.get("symbol"))
    for row in actives.get("most_actives") or []:
        add(row.get("symbol"))
    movers_rows = (movers.get("gainers") or []) + (movers.get("losers") or [])
    for row in sorted(movers_rows, key=lambda r: -abs(float(r.get("percent_change") or 0))):
        if float(row.get("price") or 0) >= 5:
            add(row.get("symbol"))
    return out[:max_n]


# ---------- running last30days ----------


def child_env(home: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in CHILD_ENV_ALLOWLIST}
    env.update(
        HOME=home,
        LAST30DAYS_CONFIG_DIR=str(Path(home) / "config"),
        LAST30DAYS_MEMORY_DIR=str(Path(home) / "memory"),
        LAST30DAYS_KEYCHAIN_DISABLE="1",
        NO_COLOR="1",
        PYTHONIOENCODING="utf-8",
    )
    return env


def clean_brief(text: str) -> str:
    text = _ANSI.sub("", text or "")
    lines = [ln.rstrip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln.strip())
    return text[:BRIEF_CHARS]


def check_symbol(symbol: str, days: int, sources: str, runner=subprocess.run) -> dict:
    topic = topic_for(symbol)
    if topic is None:
        return {"ok": False, "error": "not a supported symbol"}
    script = engine_script()
    if not script.exists():
        return {"ok": False, "error": "last30days skill not found"}
    with tempfile.TemporaryDirectory(prefix="atlas-buzz-") as home:
        cmd = [
            sys.executable,
            "-I",
            str(script),
            topic,
            "--quick",
            "--days",
            str(days),
            "--search",
            sources,
            "--emit",
            "compact",
        ]
        try:
            proc = runner(
                cmd,
                cwd=home,
                env=child_env(home),
                capture_output=True,
                text=True,
                timeout=PER_SYMBOL_TIMEOUT,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"timed out after {PER_SYMBOL_TIMEOUT}s"}
        except OSError as exc:
            return {"ok": False, "error": f"could not start: {exc}"[:200]}
    brief = clean_brief(proc.stdout)
    if proc.returncode != 0 or not brief:
        err = clean_brief(proc.stderr)[-200:] or f"exit code {proc.returncode}"
        return {"ok": False, "error": err}
    return {"ok": True, "brief": brief}


def save(result: dict) -> None:
    path = buzz_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=1))


def load(now: datetime) -> dict[str, str]:
    """{SYMBOL: brief} from today's check, or {} if missing, unreadable or stale."""
    try:
        data = json.loads(buzz_file().read_text())
        made = datetime.fromisoformat(data["made_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if made.tzinfo is None or now - made > MAX_AGE:
        return {}
    out = {}
    for sym, r in (data.get("symbols") or {}).items():
        if isinstance(r, dict) and r.get("ok") and r.get("brief"):
            out[str(sym).upper()] = str(r["brief"])[:BRIEF_CHARS]
    return out


def brief_for(buzz: dict[str, str], symbol: str) -> str | None:
    s = symbol.upper()
    return buzz.get(s) or buzz.get(s.replace("/", ""))


# ---------- daily job ----------


def run_daily(b: Any, now: datetime, runner=subprocess.run, log=print) -> dict:
    from app.core.config import ALPACA_DATA_BASE_URL, ALPACA_PAPER_BASE_URL
    from app.services.trading.engine import closed_orders

    max_n = _env_int("ATLAS_BUZZ_MAX_SYMBOLS", DEFAULT_MAX_SYMBOLS)
    days = _env_int("ATLAS_BUZZ_DAYS", DEFAULT_DAYS)
    sources = os.environ.get("ATLAS_BUZZ_SOURCES", "").strip() or DEFAULT_SOURCES
    b.account()  # refuses anything that isn't a paper account

    def safe_get(base: str, path: str, params: dict | None = None) -> Any:
        try:
            return b.get(base, path, params)
        except Exception as exc:  # noqa: BLE001 - a missing list just means fewer symbols
            log(f"could not read {path}: {exc}")
            return {} if "screener" in path else []

    symbols = pick_symbols(
        safe_get(ALPACA_PAPER_BASE_URL, "/v2/positions"),
        closed_orders(b, now, days=RECENT_TRADE_DAYS),
        safe_get(ALPACA_DATA_BASE_URL, "/v1beta1/screener/stocks/most-actives", {"top": 30}),
        safe_get(ALPACA_DATA_BASE_URL, "/v1beta1/screener/stocks/movers", {"top": 20}),
        now,
        max_n,
    )
    result: dict[str, Any] = {
        "made_at": now.isoformat(timespec="seconds"),
        "days": days,
        "sources": sources,
        "symbols": {},
    }
    for sym in symbols:
        r = check_symbol(sym, days, sources, runner=runner)
        result["symbols"][sym] = r
        log(f"{sym}: {'ok' if r['ok'] else 'failed: ' + r['error']}")
    save(result)
    return result


def summary_markdown(result: dict) -> str:
    rows = result.get("symbols") or {}
    ok = sum(1 for r in rows.values() if r.get("ok"))
    lines = [
        "## Daily buzz check (last30days)",
        "",
        f"Checked {len(rows)} symbols, {ok} with results "
        f"({result.get('sources')}, last {result.get('days')} days).",
        "The AI analyst sees these briefs for the rest of the day. It can only shrink or reject "
        "trades, never add or enlarge them.",
        "",
    ]
    for sym, r in rows.items():
        if r.get("ok"):
            first = r["brief"].splitlines()[:6]
            lines += [f"<details><summary>{sym}</summary>", "", "```", *first, "```", "</details>"]
        else:
            lines.append(f"- {sym}: no result ({r.get('error', '')[:120]})")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    from app.services.trading.engine import PaperBroker

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--paper", action="store_true", required=True, help="paper account only")
    p.parse_args(argv)
    key = os.environ.get("ALPACA_API_KEY_ID", "").strip()
    secret = os.environ.get("ALPACA_API_SECRET_KEY", "").strip()
    if not key or not secret:
        print("No Alpaca keys; nothing to do.")
        return 0
    b = PaperBroker(key, secret)
    try:
        result = run_daily(b, datetime.now(UTC))
    finally:
        b.close()
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(summary_markdown(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
