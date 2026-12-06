"""S&P 500 research universe: download, weekly refresh, sectors, fallbacks, and the cache
limits that keep brain.db small with ~500 companies. All network calls are mocked."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.brain import db, pipeline, sec, universe
from app.brain.fetch import Fetcher

NOW = datetime(2026, 12, 7, 23, 0, tzinfo=UTC)
HEADER = "Symbol,Security,GICS Sector,GICS Sub-Industry,Headquarters Location,Date added,CIK\n"


def csv_text(n=450, extra=""):
    rows = [f'S{i:03d},Co {i},Industrials,Machinery,"Town, ST",2000-01-01,{i}' for i in range(n)]
    rows += [
        "NVDA,Nvidia,Information Technology,Semiconductors,x,2001-01-01,1",
        "KLAC,KLA,Information Technology,Semiconductor Materials & Equipment,x,2001-01-01,2",
        "MRK,Merck,Health Care,Pharmaceuticals,x,2001-01-01,3",
        "BRK.B,Berkshire,Financials,Multi-Sector Holdings,x,2001-01-01,4",
        "ZZNEW,New Co,Information Technology,Application Software,x,2001-01-01,5",
        "META,Meta,Communication Services,Interactive Media,x,2001-01-01,6",
        "bad sym!,Broken,Industrials,x,x,2001-01-01,7",
    ]
    return HEADER + "\n".join(rows) + "\n" + extra


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def fetcher(conn, provider="github", **kw):
    return Fetcher(conn, provider, sleep=lambda s: None, now=lambda: NOW, waits=(1, 1), **kw)


def test_parse_maps_sectors_and_rejects_partial_lists():
    m = universe.parse_sp500(csv_text())
    assert m["NVDA"] == m["KLAC"] == "Semiconductors"
    assert m["MRK"] == "Healthcare" and m["ZZNEW"] == "Technology" and m["META"] == "Communication"
    assert m["BRK.B"] == "Financials" and "BAD SYM!" not in m
    with pytest.raises(ValueError, match="looks wrong"):
        universe.parse_sp500(csv_text(n=10))
    with pytest.raises(ValueError):
        universe.parse_sp500("<html>rate limited</html>")


@respx.mock
def test_refresh_downloads_then_waits_a_week(conn):
    route = respx.get(universe.SP500_URL).mock(return_value=httpx.Response(200, text=csv_text()))
    out = universe.refresh_sp500(fetcher(conn), NOW)
    assert out["downloaded"] and out["members"] > 450
    assert universe.refresh_sp500(fetcher(conn), NOW + timedelta(days=3))["fresh"]
    assert route.call_count == 1
    universe.refresh_sp500(fetcher(conn), NOW + timedelta(days=8))
    assert route.call_count == 2


@respx.mock
def test_symbols_add_sp500_after_the_core_list(conn, monkeypatch):
    core = universe.core_symbols()
    assert universe.symbols() == core  # nothing downloaded yet: core list only
    respx.get(universe.SP500_URL).mock(return_value=httpx.Response(200, text=csv_text()))
    universe.refresh_sp500(fetcher(conn), NOW)
    syms = universe.symbols()
    assert syms[: len(core)] == core and "ZZNEW" in syms and len(syms) == len(set(syms))
    assert syms.count("NVDA") == 1
    assert universe.sector_of("ZZNEW") == "Technology"
    assert universe.sector_of("NVDA") == "Semiconductors"  # core list still wins
    assert not universe.is_etf("ZZNEW")
    monkeypatch.setenv("ATLAS_BRAIN_UNIVERSE", "core")
    assert universe.symbols() == core and universe.sector_of("ZZNEW") == "Unknown"
    assert "skipped" in universe.refresh_sp500(fetcher(conn), NOW)


@respx.mock
def test_failed_or_broken_download_keeps_the_saved_list(conn):
    respx.get(universe.SP500_URL).mock(return_value=httpx.Response(200, text=csv_text()))
    universe.refresh_sp500(fetcher(conn), NOW)
    n = len(universe.symbols())
    respx.get(universe.SP500_URL).mock(return_value=httpx.Response(200, text=csv_text(n=5)))
    with pytest.raises(ValueError):
        universe.refresh_sp500(fetcher(conn), NOW + timedelta(days=8))
    assert len(universe.symbols()) == n


@respx.mock
def test_pipeline_universe_step_runs_first_and_rss_stays_on_core(conn, monkeypatch):
    respx.get(universe.SP500_URL).mock(return_value=httpx.Response(200, text=csv_text()))
    rep = pipeline.run(conn, None, ("universe",), now=NOW, fetchers={"github": fetcher(conn)})
    out = rep["steps"]["universe"]
    assert out["downloaded"] and out["symbols"] == len(universe.symbols())
    assert pipeline.STEPS[0] == "universe"
    seen = {}

    def fake_rss(conn_, fetchers, stocks, since, now):
        seen["stocks"] = list(stocks)
        return {"added": 0}

    monkeypatch.setattr(pipeline.news_ingest, "ingest_rss", fake_rss)
    pipeline.run(
        conn,
        None,
        ("rss",),
        now=NOW,
        fetchers={"yahoo": fetcher(conn, "y"), "google": fetcher(conn, "g")},
    )
    assert "ZZNEW" not in seen["stocks"] and "AAPL" in seen["stocks"]


@respx.mock
def test_big_downloads_are_not_kept_in_the_cache(conn):
    respx.get("https://example.com/big").mock(return_value=httpx.Response(200, text="x" * 5000))
    respx.get("https://example.com/small").mock(return_value=httpx.Response(200, text="ok"))
    f = fetcher(conn, "test", max_cache_bytes=1000)
    f.text("https://example.com/big", ttl=3600)
    f.text("https://example.com/small", ttl=3600)
    keys = [r[0] for r in conn.execute("SELECT key FROM cache")]
    assert keys == ["test:https://example.com/small"]


def test_pipeline_prunes_old_big_cache_rows(conn):
    with conn:
        conn.execute(
            "INSERT INTO cache (key, fetched_at, value) VALUES ('sec:big', ?, ?)",
            (NOW.isoformat(), "x" * 2_000_001),
        )
        conn.execute(
            "INSERT INTO cache (key, fetched_at, value) VALUES ('k', ?, 'v')", (NOW.isoformat(),)
        )
    pipeline.run(conn, None, (), now=NOW)
    assert [r[0] for r in conn.execute("SELECT key FROM cache")] == ["k"]


@respx.mock
def test_company_numbers_download_at_most_weekly(conn, monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_SEC_USER_AGENT", "Test test@example.com")
    respx.get(sec.TICKERS_URL).mock(
        return_value=httpx.Response(200, json={"0": {"ticker": "AAPL", "cik_str": 320193}})
    )
    facts = respx.get(sec.FACTS_URL.format(cik=320193)).mock(
        return_value=httpx.Response(200, text=json.dumps({"facts": {}}) + " " * 3_000_000)
    )
    f = fetcher(conn, "sec")
    sec.update_fundamentals(conn, f, ["AAPL"], now=NOW)
    sec.update_fundamentals(conn, f, ["AAPL"], now=NOW + timedelta(days=2))
    assert facts.call_count == 1  # body too big to cache, but the weekly check still holds
    sec.update_fundamentals(conn, f, ["AAPL"], now=NOW + timedelta(days=8))
    assert facts.call_count == 2


def test_fast_rows_read_like_pandas_rows():
    import pandas as pd

    from app.brain import swing

    days = pd.bdate_range("2026-01-01", periods=40)
    df = pd.DataFrame(
        {"open": 10.0, "high": 11.0, "low": 9.0, "close": range(40), "volume": 1e6}, index=days
    )
    panel = swing.prepare({"SPY": df, "AAA": df})
    fp = swing.fast_panel(panel)
    assert swing.fast_panel(panel) is fp  # built once per panel
    r = fp.row("AAA", days[-1])
    pr = panel["AAA"].loc[days[-1]]
    assert r.close == pr.close and r.name_sym == "AAA" and "rs63" in r and "nope" not in r
    assert r.get("nope", 1) == 1 and bool(r.get("rs_high")) == bool(pr.get("rs_high"))
    assert fp.row("AAA", pd.Timestamp("2025-01-01")) is None
    with pytest.raises(AttributeError):
        r.nope  # noqa: B018


@respx.mock
def test_join_dates_are_saved_and_old_files_refreshed(conn):
    text = csv_text().replace(
        "NVDA,Nvidia,Information Technology,Semiconductors,x,2001-01-01",
        "NVDA,Nvidia,Information Technology,Semiconductors,x,2001-11-30",
    )
    route = respx.get(universe.SP500_URL).mock(return_value=httpx.Response(200, text=text))
    # a file saved by the previous version (no join dates) is refreshed even if recent
    path = universe.sp500_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"downloaded_at": NOW.isoformat(), "members": {"AAA": "X"}}))
    universe.refresh_sp500(fetcher(conn), NOW)
    assert route.call_count == 1
    assert universe.joined()["NVDA"] == "2001-11-30" and "BAD SYM!" not in universe.joined()


def test_backtest_does_not_buy_before_a_stock_joined_the_index(monkeypatch):
    import pandas as pd

    from app.brain import swing

    days = pd.bdate_range("2025-01-01", periods=120)
    df = pd.DataFrame(
        {"open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0, "volume": 1e6}, index=days
    )
    join = days[80]
    monkeypatch.setattr(universe, "joined", lambda: {"AAA": str(join.date())})
    panel = swing.prepare({"SPY": df, "AAA": df.copy()})

    def entry(r, ctx, p):
        return 1.0 if r.name_sym == "AAA" else None

    strat = swing.Strategy("t", "1", "T", "", "", "", entry, swing._no_exit, max_hold=500)
    res = swing.simulate(panel, strat, str(days[40].date()), str(days[-1].date()))
    assert res.trades == [] or res.trades[0]["entry_day"] > str(join.date())
    assert max(res.exposure[:40]) == 0 and res.exposure[45] > 0  # sim starts at day 40


def test_long_sec_steps_report_progress(conn, monkeypatch):
    monkeypatch.setattr(sec, "ticker_map", lambda f: {})
    seen = []
    sec.update_filings(conn, None, [f"T{i}" for i in range(120)], now=NOW, progress=seen.append)
    assert seen == ["  50/120 companies", "  100/120 companies"]
