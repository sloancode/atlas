"""The daily research download: each step runs on its own, so one failing source never stops
the others, and every failure, stale price and missing symbol is written down.

Steps (all free; none needs a new key):
    universe  S&P 500 member list, refreshed weekly          (no key; public CSV on GitHub)
    prices    Alpaca daily bars for the universe            (paper keys, already on the server)
    news      Alpaca news since the last run                (paper keys)
    rss       Yahoo + Google headlines for the core stocks  (no key; ~120 names, not all 500)
    macro     FRED yields, inflation, jobs, dollar, credit   (no key; Treasury/Cboe fallback)
    filings   SEC 8-K/10-Q/10-K events and Form 4 trades     (needs ATLAS_BRAIN_SEC_USER_AGENT)
    facts     SEC company numbers (cached a week)            (needs ATLAS_BRAIN_SEC_USER_AGENT)
    short_interest  FINRA short interest, twice a month      (no key; public CSV)
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from typing import Any

from app.brain import activity, macro, market_data, news_ingest, sec, short_interest, universe
from app.brain.db import utcnow
from app.brain.fetch import Fetcher

STEPS = ("universe", "prices", "news", "rss", "macro", "filings", "facts", "short_interest")
ONE_TIME_STEPS = ("earnings_history",)  # only when asked for with --steps


def _short(out: dict[str, Any]) -> str:
    if "failed" in out:
        return f"FAILED {out['failed'][:200]}"
    if "unavailable" in out:
        return f"unavailable ({out['unavailable'][:160]})"
    parts = [
        f"{k} {v}" for k, v in out.items() if isinstance(v, int | float) and not isinstance(v, bool)
    ]
    errs = out.get("errors") or []
    if errs:
        parts.append(f"{out.get('error_count', len(errs))} errors, first: {errs[0][:120]}")
    return ", ".join(parts) or "done"


def _prune_cache(conn: sqlite3.Connection, max_bytes: int = 2_000_000) -> None:
    """Drop very large cached downloads (whole SEC company files). They are re-downloadable
    and only made brain.db and its daily backups big; the research tables keep the data."""
    with conn:
        conn.execute("DELETE FROM cache WHERE length(value) > ?", (max_bytes,))


def broker_from_env():
    from app.services.trading.engine import PaperBroker

    return PaperBroker(
        os.environ.get("ALPACA_API_KEY_ID", "").strip(),
        os.environ.get("ALPACA_API_SECRET_KEY", "").strip(),
    )


def run(
    conn: sqlite3.Connection,
    broker=None,
    steps: tuple[str, ...] = STEPS,
    now: datetime | None = None,
    fetchers: dict[str, Fetcher] | None = None,
    progress=None,
) -> dict[str, Any]:
    """progress: optional callable(str), told when each step starts and ends."""
    now = now or utcnow()
    fetchers = dict(fetchers or {})
    _prune_cache(conn)
    report: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "steps": {}}

    def step(name: str, fn) -> None:
        if name not in steps:
            return
        if progress:
            progress(f"{name}: running...")
        try:
            out = fn()
        except sec.SecUnavailable as exc:
            out = {"unavailable": str(exc)}
        except Exception as exc:  # noqa: BLE001 - isolate every step
            out = {"failed": f"{type(exc).__name__}: {exc}"}
        report["steps"][name] = out
        if progress:
            progress(f"{name}: {_short(out)}")
        bad = out.get("failed") or out.get("errors") or out.get("unavailable")
        activity.record(
            conn, "ingest", name, str(out)[:1500], level="warning" if bad else "info", now=now
        )

    def needs_broker():
        if broker is None:
            raise RuntimeError("Alpaca keys not set (ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY)")
        return broker

    def universe_step():
        fetchers.setdefault("github", Fetcher(conn, "github", min_interval=1.0))
        out = universe.refresh_sp500(fetchers["github"], now)
        out["symbols"] = len(universe.symbols())
        return out

    step("universe", universe_step)
    syms = universe.symbols()
    stocks = [s for s in syms if not universe.is_etf(s)]
    core_stocks = [s for s in universe.core_symbols() if not universe.is_etf(s)]

    def prices():
        b = needs_broker()
        from app.services.trading.engine import data_feed

        out = market_data.update(conn, b, syms, now, feed=data_feed())
        out["freshness"] = market_data.freshness(conn, syms, market_data.expected_day(b, now))
        out["freshness"]["fresh"] = len(out["freshness"]["fresh"])
        return out

    def news():
        b = needs_broker()
        since = news_ingest.default_since(conn, now)
        return news_ingest.ingest_alpaca(conn, b, set(syms), since, now)

    def rss_step():
        for src in ("yahoo", "google"):
            fetchers.setdefault(
                src,
                Fetcher(
                    conn,
                    f"{src}_rss",
                    min_interval=1.0,
                    user_agent="Mozilla/5.0 (compatible; atlas-research)",
                ),
            )
        since = news_ingest.default_since(conn, now)
        return news_ingest.ingest_rss(
            conn, {k: fetchers[k] for k in ("yahoo", "google")}, core_stocks, since, now
        )

    def macro_step():
        fetchers.setdefault("fred", Fetcher(conn, "fred", min_interval=0.5, timeout=30.0))
        fetchers.setdefault("treasury", Fetcher(conn, "treasury", min_interval=1.0))
        fetchers.setdefault("cboe", Fetcher(conn, "cboe", min_interval=1.0))
        return macro.update(
            conn, fetchers["fred"], now=now, treasury=fetchers["treasury"], cboe=fetchers["cboe"]
        )

    def sec_fetcher() -> Fetcher:
        if "sec" not in fetchers:
            fetchers["sec"] = sec.fetcher(conn)
        return fetchers["sec"]

    step("prices", prices)
    step("news", news)
    step("rss", rss_step)
    step("macro", macro_step)
    step(
        "filings",
        lambda: sec.update_filings(conn, sec_fetcher(), stocks, now=now, progress=progress),
    )
    step(
        "facts",
        lambda: sec.update_fundamentals(conn, sec_fetcher(), stocks, now=now, progress=progress),
    )

    def short_step():
        fetchers.setdefault(
            "finra",
            Fetcher(
                conn,
                "finra",
                min_interval=1.0,
                user_agent="Mozilla/5.0 (compatible; atlas-research)",
                max_failures=3,
            ),
        )
        return short_interest.update(conn, fetchers["finra"], stocks, now)

    step("short_interest", short_step)
    step(
        "earnings_history",
        lambda: sec.backfill_earnings(conn, sec_fetcher(), stocks, now=now, progress=progress),
    )
    for f in fetchers.values():
        f.close()
    return report
