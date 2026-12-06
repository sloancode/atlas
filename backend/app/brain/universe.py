"""The research universe: liquid US ETFs and large stocks, with a sector for each.

The core list below is always included. On top of it, the current S&P 500 members are added
(about 500 stocks, so strategies like PEAD get enough trades to be judged). The member list
is downloaded once a week from a public CSV (github.com/datasets/s-and-p-500-companies) and
saved in the state dir; if it can't be downloaded, the last saved copy is used, and with no
copy at all, the core list alone.

Configurable:
  ATLAS_BRAIN_UNIVERSE=core          core list only (no S&P 500)
  ATLAS_BRAIN_UNIVERSE_EXTRA="ABC"   adds symbols (sector "Unknown" unless known)

Both lists are TODAY's names, so a backtest over them has survivorship bias (companies that
shrank, were removed from the index or vanished aren't in it). Backtests say so in their
results.
"""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

BENCHMARK = "SPY"

INDEX_ETFS = ("SPY", "QQQ", "IWM", "DIA", "MDY", "RSP")
SECTOR_ETFS = {
    "XLK": "Technology",
    "XLF": "Financials",
    "XLE": "Energy",
    "XLV": "Healthcare",
    "XLY": "Consumer Discretionary",
    "XLP": "Consumer Staples",
    "XLI": "Industrials",
    "XLB": "Materials",
    "XLU": "Utilities",
    "XLRE": "Real Estate",
    "XLC": "Communication",
    "SMH": "Semiconductors",
    "IGV": "Technology",
    "XBI": "Healthcare",
    "KRE": "Financials",
    "ITB": "Consumer Discretionary",
    "XRT": "Consumer Discretionary",
    "XOP": "Energy",
}
MACRO_ETFS = {
    "TLT": "Bonds",
    "IEF": "Bonds",
    "HYG": "Credit",
    "LQD": "Credit",
    "GLD": "Commodities",
    "SLV": "Commodities",
    "USO": "Commodities",
    "UUP": "Dollar",
}
STOCKS = {
    "AAPL": "Technology",
    "MSFT": "Technology",
    "ORCL": "Technology",
    "CRM": "Technology",
    "ADBE": "Technology",
    "CSCO": "Technology",
    "NOW": "Technology",
    "PANW": "Technology",
    "IBM": "Technology",
    "INTU": "Technology",
    "PLTR": "Technology",
    "SHOP": "Technology",
    "NVDA": "Semiconductors",
    "AVGO": "Semiconductors",
    "AMD": "Semiconductors",
    "INTC": "Semiconductors",
    "QCOM": "Semiconductors",
    "TXN": "Semiconductors",
    "MU": "Semiconductors",
    "AMAT": "Semiconductors",
    "LRCX": "Semiconductors",
    "KLAC": "Semiconductors",
    "ARM": "Semiconductors",
    "TSM": "Semiconductors",
    "GOOGL": "Communication",
    "META": "Communication",
    "NFLX": "Communication",
    "DIS": "Communication",
    "T": "Communication",
    "VZ": "Communication",
    "AMZN": "Consumer Discretionary",
    "TSLA": "Consumer Discretionary",
    "HD": "Consumer Discretionary",
    "LOW": "Consumer Discretionary",
    "MCD": "Consumer Discretionary",
    "NKE": "Consumer Discretionary",
    "SBUX": "Consumer Discretionary",
    "BKNG": "Consumer Discretionary",
    "UBER": "Consumer Discretionary",
    "TGT": "Consumer Discretionary",
    "WMT": "Consumer Staples",
    "COST": "Consumer Staples",
    "PG": "Consumer Staples",
    "KO": "Consumer Staples",
    "PEP": "Consumer Staples",
    "PM": "Consumer Staples",
    "JPM": "Financials",
    "BAC": "Financials",
    "WFC": "Financials",
    "C": "Financials",
    "GS": "Financials",
    "MS": "Financials",
    "V": "Financials",
    "MA": "Financials",
    "AXP": "Financials",
    "BRK.B": "Financials",
    "SCHW": "Financials",
    "BLK": "Financials",
    "UNH": "Healthcare",
    "LLY": "Healthcare",
    "JNJ": "Healthcare",
    "ABBV": "Healthcare",
    "MRK": "Healthcare",
    "PFE": "Healthcare",
    "TMO": "Healthcare",
    "ABT": "Healthcare",
    "AMGN": "Healthcare",
    "ISRG": "Healthcare",
    "GILD": "Healthcare",
    "VRTX": "Healthcare",
    "XOM": "Energy",
    "CVX": "Energy",
    "COP": "Energy",
    "SLB": "Energy",
    "OXY": "Energy",
    "CAT": "Industrials",
    "DE": "Industrials",
    "BA": "Industrials",
    "GE": "Industrials",
    "HON": "Industrials",
    "LMT": "Industrials",
    "RTX": "Industrials",
    "UPS": "Industrials",
    "UNP": "Industrials",
    "ETN": "Industrials",
    "LIN": "Materials",
    "FCX": "Materials",
    "NEE": "Utilities",
    "DUK": "Utilities",
    "PLD": "Real Estate",
    "AMT": "Real Estate",
}


SP500_URL = (
    "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
)
SP500_FILE = "universe_sp500.json"
SP500_MAX_AGE = timedelta(days=7)
# GICS sector names -> the shorter names used here (sub-industry wins for chip makers)
GICS_SECTORS = {
    "Information Technology": "Technology",
    "Health Care": "Healthcare",
    "Communication Services": "Communication",
}
CHIP_SUB_INDUSTRIES = ("Semiconductors", "Semiconductor Materials & Equipment")


def mode() -> str:
    raw = os.environ.get("ATLAS_BRAIN_UNIVERSE", "").strip().lower()
    return "core" if raw == "core" else "sp500"


def sp500_path() -> Path:
    from app.brain.config import state_dir

    return state_dir() / SP500_FILE


_loaded: dict[str, Any] = {"key": None, "members": {}, "added": {}}


def _load() -> None:
    path = sp500_path()
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        _loaded.update(key=None, members={}, added={})
        return
    if _loaded["key"] != key:
        try:
            data = json.loads(path.read_text())
            members = {str(k).upper(): str(v) for k, v in (data.get("members") or {}).items()}
            added = {str(k).upper(): str(v) for k, v in (data.get("added") or {}).items()}
        except (OSError, ValueError, AttributeError):
            members, added = {}, {}
        _loaded.update(key=key, members=members, added=added)


def sp500() -> dict[str, str]:
    """Saved S&P 500 members as {symbol: sector}; empty when none were downloaded yet."""
    _load()
    return dict(_loaded["members"])


def joined() -> dict[str, str]:
    """{symbol: day it joined the S&P 500} for the saved members (empty with
    ATLAS_BRAIN_UNIVERSE=core). Backtests don't buy a stock before that day, which removes the
    worst of the hindsight in using today's members (buying future winners before they were
    big enough to be picked). Companies that were later dropped are still missing."""
    if mode() == "core":
        return {}
    _load()
    return dict(_loaded["added"])


def parse_sp500_added(text: str) -> dict[str, str]:
    """{symbol: YYYY-MM-DD it was added to the index} from the constituents CSV."""
    out: dict[str, str] = {}
    for r in csv.DictReader(io.StringIO(text)):
        sym = (r.get("Symbol") or "").strip().upper()
        day = (r.get("Date added") or "").strip()[:10]
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            continue
        if sym:
            out[sym] = day
    return out


def parse_sp500(text: str) -> dict[str, str]:
    """The constituents CSV -> {symbol: sector}. Raises ValueError if it doesn't look right."""
    rows = list(csv.DictReader(io.StringIO(text)))
    out: dict[str, str] = {}
    for r in rows:
        sym = (r.get("Symbol") or "").strip().upper()
        if not sym or not sym.replace(".", "").isalnum() or len(sym) > 6:
            continue
        sub = (r.get("GICS Sub-Industry") or "").strip()
        gics = (r.get("GICS Sector") or "").strip()
        sector = "Semiconductors" if sub in CHIP_SUB_INDUSTRIES else GICS_SECTORS.get(gics, gics)
        out[sym] = sector or "Unknown"
    if len(out) < 400:  # a broken or partial download must not shrink the universe
        raise ValueError(f"S&P 500 list looks wrong ({len(out)} members)")
    return out


def refresh_sp500(fetcher, now: datetime | None = None, force: bool = False) -> dict[str, Any]:
    """Download the member list if the saved copy is missing or older than a week.
    fetcher: anything with .text(url, ttl=...) (a fetch.Fetcher)."""
    now = now or datetime.now(UTC)
    if mode() == "core":
        return {"skipped": "ATLAS_BRAIN_UNIVERSE=core"}
    path = sp500_path()
    try:
        saved = json.loads(path.read_text())
        age = now - datetime.fromisoformat(saved["downloaded_at"])
        if not force and age < SP500_MAX_AGE and saved.get("added"):
            return {"members": len(saved.get("members") or {}), "fresh": True}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    text = fetcher.text(SP500_URL, ttl=0)
    members = parse_sp500(text)
    added = {k: v for k, v in parse_sp500_added(text).items() if k in members}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "downloaded_at": now.isoformat(timespec="seconds"),
                "source": SP500_URL,
                "members": members,
                "added": added,
            },
            indent=0,
            sort_keys=True,
        )
    )
    tmp.replace(path)
    return {"members": len(members), "downloaded": True}


def sector_of(symbol: str) -> str:
    s = symbol.upper()
    return (
        STOCKS.get(s)
        or SECTOR_ETFS.get(s)
        or MACRO_ETFS.get(s)
        or ("Index" if s in INDEX_ETFS else None)
        or (sp500().get(s) if mode() == "sp500" else None)
        or "Unknown"
    )


def is_etf(symbol: str) -> bool:
    s = symbol.upper()
    return s in INDEX_ETFS or s in SECTOR_ETFS or s in MACRO_ETFS


def extra_from_env() -> tuple[str, ...]:
    raw = os.environ.get("ATLAS_BRAIN_UNIVERSE_EXTRA", "")
    return tuple(s.strip().upper() for s in raw.split(",") if s.strip())


def core_symbols() -> tuple[str, ...]:
    """The hand-picked list: ETFs first, then the core stocks and any extras."""
    ordered = [*INDEX_ETFS, *SECTOR_ETFS, *MACRO_ETFS, *STOCKS, *extra_from_env()]
    return tuple(dict.fromkeys(ordered))


def symbols() -> tuple[str, ...]:
    """Everything the research side downloads daily bars for: the core list, then the saved
    S&P 500 members (unless ATLAS_BRAIN_UNIVERSE=core)."""
    core = core_symbols()
    if mode() == "core":
        return core
    return tuple(dict.fromkeys([*core, *sorted(sp500())]))
