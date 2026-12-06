"""The research universe: liquid US ETFs and large stocks, with a sector for each.

Configurable: ATLAS_BRAIN_UNIVERSE_EXTRA="ABC,XYZ" adds symbols (sector "Unknown" until set
here). The list is today's large, liquid names, so a backtest over it has survivorship bias
(companies that shrank or vanished aren't in it). Backtests say so in their results.
"""

from __future__ import annotations

import os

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


def sector_of(symbol: str) -> str:
    s = symbol.upper()
    return (
        STOCKS.get(s)
        or SECTOR_ETFS.get(s)
        or MACRO_ETFS.get(s)
        or ("Index" if s in INDEX_ETFS else "Unknown")
    )


def is_etf(symbol: str) -> bool:
    s = symbol.upper()
    return s in INDEX_ETFS or s in SECTOR_ETFS or s in MACRO_ETFS


def extra_from_env() -> tuple[str, ...]:
    raw = os.environ.get("ATLAS_BRAIN_UNIVERSE_EXTRA", "")
    return tuple(s.strip().upper() for s in raw.split(",") if s.strip())


def symbols() -> tuple[str, ...]:
    """Everything the research side downloads daily bars for (ETFs first)."""
    ordered = [*INDEX_ETFS, *SECTOR_ETFS, *MACRO_ETFS, *STOCKS, *extra_from_env()]
    return tuple(dict.fromkeys(ordered))
