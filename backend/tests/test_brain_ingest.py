"""Trading Brain phase 5: downloads, prices, macro, news, SEC, and the daily pipeline.
All network calls are mocked; failure paths are tested as much as success paths."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx

from app.brain import db, macro, market_data, memory, news_ingest, pipeline, sec, universe
from app.brain.fetch import Fetcher, FetchError

NOW = datetime(2026, 12, 7, 23, 0, tzinfo=UTC)  # Monday 6 PM New York, after the close


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def fetcher(conn, provider="test", **kw):
    return Fetcher(conn, provider, sleep=lambda s: None, now=lambda: NOW, waits=(1, 1), **kw)


class FakeBroker:
    """Stands in for engine.PaperBroker: bars, news, calendar."""

    def __init__(self, bars=None, news=None, calendar=None, fail=None):
        self.bars, self.news_items, self.calendar = bars or {}, news or [], calendar
        self.fail, self.calls = fail or set(), []

    def paged(self, path, params, key="bars"):
        self.calls.append(params)
        if "bars" in self.fail:
            raise RuntimeError("Alpaca GET /v2/stocks/bars failed (HTTP 429).")
        syms = params["symbols"].split(",")
        return {
            s: [b for b in self.bars.get(s, []) if b["t"][:10] >= params["start"]]
            for s in syms
            if s in self.bars
        }

    def news(self, since):
        if "news" in self.fail:
            raise RuntimeError("down")
        return self.news_items

    def get(self, base, path, params=None):
        if self.calendar is None:
            raise RuntimeError("no calendar")
        return self.calendar


def bar(day, c=100.0, **kw):
    b = {"t": f"{day}T05:00:00Z", "o": c, "h": c + 1, "l": c - 1, "c": c, "v": 1000, "vw": c}
    b.update(kw)
    return b


# ---------- schema upgrade ----------


def test_v1_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "b.db"
    c = sqlite3.connect(path)
    v1_tables = tuple(
        t
        for t in db.APPEND_ONLY
        if t
        not in (
            "fundamentals",
            "insider_trades",
            "forecasts",
            "forecast_outcomes",
            "llm_calls",
            "adversarial_reviews",
            "strategy_stages",
            "record_quality",
            "portfolio_risk",
            "forecast_excursions",
            "fill_costs",
        )
    )
    c.executescript(db.SCHEMA + db._guards(v1_tables))
    c.execute("PRAGMA user_version = 1")
    c.close()
    c = db.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db.check(c) == []
    c.execute("INSERT INTO macro_series VALUES ('DGS10','2026-12-01',4.1,'x')")
    c.close()


# ---------- fetcher ----------


@respx.mock
def test_fetcher_caches_paces_and_counts_usage(conn):
    route = respx.get("https://example.com/a").respond(text="hello")
    f = fetcher(conn)
    assert f.text("https://example.com/a", ttl=60) == "hello"
    assert f.text("https://example.com/a", ttl=60) == "hello"
    assert route.call_count == 1  # second answer came from the cache
    assert f.text("https://example.com/a", ttl=0) == "hello"
    assert route.call_count == 2
    rows = conn.execute("SELECT provider, ok FROM api_usage").fetchall()
    assert [tuple(r) for r in rows] == [("test", 1), ("test", 1)]


@respx.mock
def test_fetcher_retries_429_then_fails_cleanly(conn):
    route = respx.get("https://example.com/b").mock(
        side_effect=[httpx.Response(429), httpx.Response(503), httpx.Response(200, text="ok")]
    )
    assert fetcher(conn).text("https://example.com/b") == "ok" and route.call_count == 3
    respx.get("https://example.com/c").respond(500)
    with pytest.raises(FetchError, match="HTTP 500"):
        fetcher(conn).text("https://example.com/c")
    respx.get("https://example.com/d").respond(404)
    with pytest.raises(FetchError, match="HTTP 404"):
        fetcher(conn).text("https://example.com/d")
    failed = conn.execute("SELECT COUNT(*) FROM api_usage WHERE ok = 0").fetchone()[0]
    assert failed == 2 + 3 + 1


@respx.mock
def test_fetcher_refuses_huge_responses(conn):
    respx.get("https://example.com/big").respond(text="x" * 2000)
    with pytest.raises(FetchError, match="too large"):
        fetcher(conn, max_bytes=1000).text("https://example.com/big")


# ---------- prices ----------


def test_bad_bars_are_skipped_and_reported(conn):
    n, problems = market_data.store(
        conn,
        {
            "ACME": [
                bar("2026-12-01"),
                bar("2026-12-02", h=90.0),
                bar("2026-12-03", c=0),
                {"t": "x"},
            ]
        },
        "iex",
        NOW,
    )
    assert n == 1 and len(problems) == 3


def test_update_is_incremental_and_one_failed_chunk_does_not_stop_others(conn):
    b = FakeBroker(bars={"SPY": [bar("2026-12-01"), bar("2026-12-02")], "QQQ": [bar("2026-12-02")]})
    out = market_data.update(conn, b, ["SPY", "QQQ"], NOW, history_days=30)
    assert out["stored"] == 3 and out["errors"] == []
    assert b.calls[0]["adjustment"] == "all" and b.calls[0]["start"] == "2026-11-07"
    b.calls.clear()
    market_data.update(conn, b, ["SPY", "QQQ"], NOW, history_days=30)
    assert b.calls[0]["start"] == "2026-11-27"  # last stored day minus 5
    b.calls.clear()
    market_data.update(conn, b, ["SPY"], NOW, history_days=365)
    assert b.calls[0]["start"] == "2025-12-07"  # stored history too short: backfill
    out = market_data.update(conn, FakeBroker(fail={"bars"}), ["SPY"], NOW)
    assert out["stored"] == 0 and "429" in out["errors"][0]


def test_bars_never_include_days_after_until(conn):
    market_data.store(
        conn,
        {"SPY": [bar("2026-12-01", 100), bar("2026-12-02", 101), bar("2026-12-03", 102)]},
        "iex",
        NOW,
    )
    df = market_data.bars(conn, "SPY", until="2026-12-02")
    assert list(df["close"]) == [100, 101]
    assert market_data.bars(conn, "NOPE").empty


def test_expected_day_uses_the_calendar_and_falls_back_to_weekdays():
    cal = [{"date": "2026-12-04", "close": "16:00"}, {"date": "2026-12-07", "close": "16:00"}]
    assert market_data.expected_day(FakeBroker(calendar=cal), NOW) == date(2026, 12, 7)
    before_close = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)  # 1 PM New York
    assert market_data.expected_day(FakeBroker(calendar=cal), before_close) == date(2026, 12, 4)
    sunday = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)
    assert market_data.expected_day(FakeBroker(), sunday) == date(2026, 12, 4)


def test_freshness_lists_stale_and_missing(conn):
    market_data.store(conn, {"SPY": [bar("2026-12-07")], "QQQ": [bar("2026-12-01")]}, "iex", NOW)
    f = market_data.freshness(conn, ["SPY", "QQQ", "IWM"], date(2026, 12, 7))
    assert f["fresh"] == ["SPY"] and f["stale"] == {"QQQ": "2026-12-01"} and f["missing"] == ["IWM"]


# ---------- macro ----------


@pytest.mark.parametrize("head", ["DATE", "observation_date"])
def test_fred_csv_parsing_skips_missing_values(head):
    text = f"{head},DGS10\n2026-12-01,4.10\n2026-12-02,.\n2026-12-03,4.20\nbad,1\n"
    assert macro.parse_csv(text, "DGS10") == [("2026-12-01", 4.1), ("2026-12-03", 4.2)]


@pytest.mark.parametrize("text", ["<html>blocked</html>", "DATE,OTHER\n2026-01-01,1\n", ""])
def test_fred_unexpected_files_are_refused(text):
    with pytest.raises(FetchError):
        macro.parse_csv(text, "DGS10")


@respx.mock
def test_macro_update_stores_and_reports_errors(conn):
    respx.get(macro.FRED_CSV, params={"id": "DGS10"}).respond(text="DATE,DGS10\n2026-12-01,4.1\n")
    respx.get(macro.FRED_CSV, params={"id": "VIXCLS"}).respond(500)
    out = macro.update(conn, fetcher(conn, "fred"), ("DGS10", "VIXCLS"), now=NOW)
    assert out["stored"] == 1 and "HTTP 500" in out["errors"][0]
    assert macro.latest(conn, "DGS10") == [("2026-12-01", 4.1)]
    assert macro.latest(conn, "DGS10", until="2026-11-30") == []


# ---------- news ----------


def test_event_type_guess():
    assert news_ingest.event_type("Acme beats Q3 estimates") == "earnings"
    assert news_ingest.event_type("Acme to acquire Widget Co") == "m&a"
    assert news_ingest.event_type("Weather is nice") is None


def test_alpaca_news_is_stored_once_per_symbol_and_roundups_skipped(conn):
    items = [
        {
            "headline": "Acme beats estimates",
            "summary": "<p>Revenue up</p>",
            "symbols": ["AAPL"],
            "created_at": "2026-12-07T21:05:00Z",
            "url": "https://n.example/1",
        },
        {
            "headline": "Acme beats estimates",
            "summary": "",
            "symbols": ["AAPL"],
            "created_at": "2026-12-07T21:06:00Z",
            "url": "https://n.example/2",
        },
        {
            "headline": "Market wrap",
            "symbols": ["AAPL", "MSFT", "NVDA", "AMZN"],
            "created_at": "2026-12-07T21:00:00Z",
        },
        {"headline": "Not in universe", "symbols": ["ZZZZ"], "created_at": "2026-12-07T21:00:00Z"},
        {"headline": "Broken time", "symbols": ["AAPL"], "created_at": "soon"},
    ]
    out = news_ingest.ingest_alpaca(
        conn, FakeBroker(news=items), set(universe.symbols()), NOW - timedelta(days=1), NOW
    )
    assert out == {"new": 1, "duplicates": 1, "articles": 5, "errors": []}
    rec = conn.execute("SELECT * FROM records").fetchone()
    assert rec["ticker"] == "AAPL" and rec["evidence"] == "reported"
    assert rec["event_type"] == "earnings" and rec["body"] == "Revenue up"
    assert rec["source_id"] == "alpaca_news"
    bad = news_ingest.ingest_alpaca(conn, FakeBroker(fail={"news"}), {"AAPL"}, NOW, NOW)
    assert bad["errors"] == ["alpaca news: down"]


RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Acme beats estimates - Reuters</title><link>https://r.example/x</link>
<description>&lt;b&gt;Big&lt;/b&gt; quarter</description>
<pubDate>Mon, 07 Dec 2026 21:30:00 GMT</pubDate></item>
<item><title>Old story</title><link>javascript:alert(1)</link>
<pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate></item>
<item><title>No date</title></item>
</channel></rss>"""


def test_rss_items_keep_safe_links_only():
    items = news_ingest.parse_feed(RSS)
    assert [i["title"] for i in items] == ["Acme beats estimates - Reuters", "Old story"]
    assert items[0]["url"] == "https://r.example/x" and items[1]["url"] is None
    with pytest.raises(FetchError):
        news_ingest.parse_feed("<html>captcha</html>")


@respx.mock
def test_same_story_on_alpaca_and_rss_counts_once(conn):
    news_ingest.ingest_alpaca(
        conn,
        FakeBroker(
            news=[
                {
                    "headline": "Acme beats estimates",
                    "symbols": ["AAPL"],
                    "created_at": "2026-12-07T21:05:00Z",
                }
            ]
        ),
        {"AAPL"},
        NOW - timedelta(days=1),
        NOW,
    )
    respx.get(url__startswith="https://feeds.finance.yahoo.com/").respond(text=RSS)
    out = news_ingest.ingest_rss(
        conn, {"yahoo": fetcher(conn, "yahoo_rss")}, ["AAPL"], NOW - timedelta(days=1), NOW
    )
    assert out["new"] == 0 and out["duplicates"] == 1  # old story filtered by date
    rid = conn.execute("SELECT id FROM records").fetchone()[0]
    assert memory.coverage(conn, rid) == 2


def test_default_since_overlaps_last_run_but_caps_lookback(conn):
    assert news_ingest.default_since(conn, NOW) == NOW - timedelta(
        days=10
    )  # first run: the catalyst window
    news_ingest.register_sources(conn)
    news_ingest.store_article(
        conn, "alpaca_news", "x", "", None, NOW, ["AAPL"], NOW - timedelta(hours=5)
    )
    assert news_ingest.default_since(conn, NOW) == NOW - timedelta(hours=6)


# ---------- SEC ----------

FACTS = {
    "cik": 320193,
    "facts": {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        {
                            "start": "2026-07-01",
                            "end": "2026-09-30",
                            "val": 100,
                            "accn": "a1",
                            "fy": 2026,
                            "fp": "Q3",
                            "form": "10-Q",
                            "filed": "2026-10-30",
                        },
                        {
                            "start": "2026-07-01",
                            "end": "2026-09-30",
                            "val": 90,
                            "accn": "a2",
                            "fy": 2026,
                            "fp": "Q3",
                            "form": "10-Q/A",
                            "filed": "2026-12-01",
                        },  # restated later
                        {
                            "start": "2026-04-01",
                            "end": "2026-06-30",
                            "val": 80,
                            "accn": "a0",
                            "fy": 2026,
                            "fp": "Q2",
                            "form": "10-Q",
                            "filed": "2026-07-30",
                        },
                        {
                            "end": "bad",
                            "val": 1,
                            "accn": "z",
                            "form": "10-Q",
                            "filed": "2026-01-01",
                        },
                    ]
                }
            }
        }
    },
}


def test_sec_needs_a_contact_line(monkeypatch, conn):
    monkeypatch.delenv("ATLAS_BRAIN_SEC_USER_AGENT", raising=False)
    with pytest.raises(sec.SecUnavailable):
        sec.fetcher(conn)
    monkeypatch.setenv("ATLAS_BRAIN_SEC_USER_AGENT", "no email here")
    with pytest.raises(sec.SecUnavailable):
        sec.user_agent()


def test_fundamentals_are_point_in_time(conn):
    rows = sec.parse_facts(FACTS, "AAPL", NOW)
    assert len(rows) == 3  # the bad row is skipped
    conn.executemany(
        "INSERT INTO fundamentals (cik, ticker, concept, unit, period_start, period_end,"
        " fiscal_year, fiscal_period, form, filed, accession, value, fetched_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    on_nov = sec.known_on(conn, "AAPL", "Revenues", "2026-11-15")
    assert [r["value"] for r in on_nov] == [100, 80]  # the restatement wasn't known yet
    on_dec = sec.known_on(conn, "AAPL", "Revenues", "2026-12-05")
    assert [r["value"] for r in on_dec] == [90, 80]
    assert sec.known_on(conn, "AAPL", "Revenues", "2026-07-01") == []
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE fundamentals SET value = 1")


FORM4 = """<?xml version="1.0"?><ownershipDocument>
<reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
<reportingOwnerRelationship><isDirector>0</isDirector><isOfficer>1</isOfficer>
<officerTitle>Chief Executive Officer</officerTitle></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable>
<nonDerivativeTransaction><transactionDate><value>2026-12-01</value></transactionDate>
<transactionCoding><transactionCode>P</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>1000</value></transactionShares>
<transactionPricePerShare><value>50.5</value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
</nonDerivativeTransaction>
<nonDerivativeTransaction><transactionDate><value>2026-12-02</value></transactionDate>
<transactionCoding><transactionCode>S</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>200</value></transactionShares>
<transactionPricePerShare><value></value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
</nonDerivativeTransaction>
</nonDerivativeTable></ownershipDocument>"""


def test_form4_parsing():
    t = sec.parse_form4(FORM4)
    assert t[0] == {
        "line": 0,
        "owner": "Doe Jane",
        "role": "CEO",
        "date": "2026-12-01",
        "code": "P",
        "shares": 1000.0,
        "price": 50.5,
        "acquired": 1,
    }
    assert t[1]["code"] == "S" and t[1]["price"] is None and t[1]["acquired"] == 0
    with pytest.raises(FetchError):
        sec.parse_form4("<html>nope</html>")


SUBMISSIONS = {
    "filings": {
        "recent": {
            "accessionNumber": [
                "0001-26-000001",
                "0001-26-000002",
                "0001-26-000003",
                "0001-25-000009",
            ],
            "filingDate": ["2026-12-03", "2026-12-02", "2026-11-30", "2025-01-01"],
            "form": ["8-K", "4", "10-Q", "8-K"],
            "primaryDocument": ["x8k.htm", "xslF345X05/form4.xml", "q.htm", "old.htm"],
            "items": ["2.02,9.01", "", "", "5.02"],
            "reportDate": ["", "", "2026-09-30", ""],
        }
    }
}


@respx.mock
def test_filings_and_insider_trades_end_to_end(monkeypatch, conn):
    monkeypatch.setenv("ATLAS_BRAIN_SEC_USER_AGENT", "Test Person test@example.com")
    respx.get(sec.TICKERS_URL).respond(json={"0": {"cik_str": 320193, "ticker": "AAPL"}})
    respx.get(sec.SUBMISSIONS_URL.format(cik=320193)).respond(json=SUBMISSIONS)
    f4 = respx.get(url__regex=r".*/000126000002/form4\.xml$").respond(text=FORM4)
    f = sec.fetcher(conn, sleep=lambda s: None, now=lambda: NOW, waits=(1,))
    out = sec.update_filings(conn, f, ["AAPL", "NOTATSEC"], days=30, now=NOW)
    assert out == {"new_records": 2, "insider_rows": 2, "errors": []}
    recs = {r["event_type"]: dict(r) for r in conn.execute("SELECT * FROM records")}
    assert recs["earnings"]["evidence"] == "verified"
    assert "earnings release" in recs["earnings"]["title"]
    assert recs["10-q"]["source_url"].endswith("/000126000003/")
    again = sec.update_filings(conn, f, ["AAPL"], days=30, now=NOW)
    assert again["new_records"] == 0 and again["insider_rows"] == 0 and f4.call_count == 1
    s = sec.insider_summary(conn, "AAPL", "2026-12-07")
    assert s["buyers"] == 1 and s["buy_usd"] == 50500.0 and s["sellers"] == 1
    assert sec.insider_summary(conn, "AAPL", "2026-12-01")["buyers"] == 0  # not filed yet


# ---------- pipeline ----------


def test_pipeline_isolates_failures_and_reports_unavailable(monkeypatch, conn):
    monkeypatch.delenv("ATLAS_BRAIN_SEC_USER_AGENT", raising=False)
    b = FakeBroker(
        bars={"SPY": [bar("2026-12-07")]},
        fail={"news"},
        calendar=[{"date": "2026-12-07", "close": "16:00"}],
    )
    rep = pipeline.run(conn, b, ("prices", "news", "filings"), now=NOW)
    st = rep["steps"]
    assert st["prices"]["stored"] == 1 and st["prices"]["freshness"]["fresh"] == 1
    assert len(st["prices"]["freshness"]["missing"]) > 50  # fake broker only knows SPY
    assert st["news"]["errors"] == ["alpaca news: down"]
    assert "unavailable" in st["filings"]
    levels = [r[0] for r in conn.execute("SELECT level FROM activity_log ORDER BY id")]
    assert levels == ["info", "warning", "warning"]


def test_pipeline_without_alpaca_keys_says_so(conn):
    rep = pipeline.run(conn, None, ("prices",), now=NOW)
    assert "Alpaca keys not set" in rep["steps"]["prices"]["failed"]


def test_cli_ingest_rejects_unknown_steps(monkeypatch, tmp_path, capsys):
    from app.brain.__main__ import main as cli

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    assert cli(["ingest", "--steps", "prices,bogus"]) == 2
    assert "bogus" in capsys.readouterr().err
    monkeypatch.delenv("ALPACA_API_KEY_ID", raising=False)
    assert cli(["ingest", "--steps", "prices"]) == 0
    assert "Alpaca keys not set" in json.loads(capsys.readouterr().out)["steps"]["prices"]["failed"]


def test_universe_has_sectors_and_extras(monkeypatch):
    monkeypatch.setenv("ATLAS_BRAIN_UNIVERSE_EXTRA", "abc, xyz")
    syms = universe.symbols()
    assert syms[0] == "SPY" and syms[-2:] == ("ABC", "XYZ") and len(syms) == len(set(syms))
    assert universe.sector_of("NVDA") == "Semiconductors" and universe.sector_of("ABC") == "Unknown"
    assert universe.is_etf("XLK") and not universe.is_etf("AAPL")


@respx.mock
def test_rss_feed_that_rate_limits_is_left_alone_for_the_day(conn):
    google = respx.get(url__startswith="https://news.google.com/").respond(429)
    yahoo = respx.get(url__startswith="https://feeds.finance.yahoo.com/").respond(text=RSS)
    out = news_ingest.ingest_rss(
        conn,
        {"google": fetcher(conn, "google_rss"), "yahoo": fetcher(conn, "yahoo_rss")},
        ["AAPL", "MSFT", "NVDA"],
        NOW - timedelta(days=1),
        NOW,
    )
    assert out["rate_limited"] == ["google"]
    assert google.call_count == 3  # one symbol (first try + two retries), then stopped
    assert yahoo.call_count == 3 and out["new"] == 3


@respx.mock
def test_a_host_that_does_not_answer_is_skipped_quickly(conn):
    route = respx.get(url__startswith=macro.FRED_CSV).mock(side_effect=httpx.ConnectTimeout("x"))
    f = fetcher(conn, "fred")
    out = macro.update(conn, f, tuple(macro.SERIES), now=NOW)
    # 2 series x (1 try + 1 retry), then FRED is skipped for the rest of the run
    assert route.call_count == 4
    assert "not responding" in out["errors"][-1] and len(out["errors"]) == 3


def test_pipeline_reports_progress_per_step(conn):
    seen = []
    pipeline.run(conn, None, ("prices",), now=NOW, progress=seen.append)
    assert seen[0] == "prices: running..." and seen[1].startswith("prices: FAILED")


TREASURY_TEXT = (
    'Date,"1 Mo","2 Mo","3 Mo","1 Yr","2 Yr","5 Yr","10 Yr","30 Yr"\n'
    "12/04/2026,4.30,4.31,4.32,4.10,3.90,3.95,4.20,4.50\n"
    "12/03/2026,4.30,4.31,4.32,4.10,3.80,3.95,N/A,4.50\n"
)
VIX_TEXT = (
    "DATE,OPEN,HIGH,LOW,CLOSE\n12/03/2026,15.1,16.0,14.9,15.5\n12/04/2026,15.5,17.0,15.2,16.25\n"
)


def test_parse_treasury_and_vix():
    t = macro.parse_treasury(TREASURY_TEXT)
    assert t["DGS10"] == [("2026-12-04", 4.2)]  # N/A skipped, never filled in
    assert t["DGS2"] == [("2026-12-04", 3.9), ("2026-12-03", 3.8)]
    assert t["T10Y2Y"] == [("2026-12-04", 0.3)]
    assert macro.parse_vix(VIX_TEXT) == [("2026-12-03", 15.5), ("2026-12-04", 16.25)]
    with pytest.raises(FetchError, match="unexpected columns"):
        macro.parse_treasury("a,b\n1,2\n")


@respx.mock
def test_macro_falls_back_to_treasury_and_cboe_when_fred_times_out(conn):
    respx.get(url__startswith=macro.FRED_CSV).mock(side_effect=httpx.ReadTimeout("x"))
    tr = respx.get(url__startswith="https://home.treasury.gov/").respond(text=TREASURY_TEXT)
    respx.get(macro.CBOE_VIX_CSV).respond(text=VIX_TEXT)
    out = macro.update(
        conn,
        fetcher(conn, "fred"),
        tuple(macro.SERIES),
        now=NOW,
        treasury=fetcher(conn, "treasury"),
        cboe=fetcher(conn, "cboe"),
    )
    assert "not responding" in out["errors"][-1]
    assert out["fallback"]["series"] == ["DGS10", "DGS2", "T10Y2Y", "VIXCLS"]
    assert tr.call_count == 2  # this year and last year
    assert macro.latest(conn, "VIXCLS") == [("2026-12-04", 16.25)]
    assert macro.latest(conn, "T10Y2Y") == [("2026-12-04", 0.3)]


@respx.mock
def test_macro_skips_fallback_when_fred_works(conn):
    respx.get(url__startswith=macro.FRED_CSV).respond(text="DATE,DGS10\n2026-12-01,4.1\n")
    tr = respx.get(url__startswith="https://home.treasury.gov/").respond(text=TREASURY_TEXT)
    out = macro.update(
        conn, fetcher(conn, "fred"), ("DGS10",), now=NOW, treasury=fetcher(conn, "treasury")
    )
    assert "fallback" not in out and tr.call_count == 0


def _cols(rows):
    keys = ("accessionNumber", "filingDate", "form", "primaryDocument", "items", "reportDate")
    return {k: [r.get(k, "") for r in rows] for k in keys}


@respx.mock
def test_earnings_history_backfill_reads_older_pages_and_keeps_only_earnings(monkeypatch, conn):
    monkeypatch.setenv("ATLAS_BRAIN_SEC_USER_AGENT", "Test Person test@example.com")
    respx.get(sec.TICKERS_URL).respond(json={"0": {"cik_str": 320193, "ticker": "AAPL"}})
    recent = [
        {
            "accessionNumber": "0001-26-000001",
            "filingDate": "2026-10-30",
            "form": "8-K",
            "primaryDocument": "a.htm",
            "items": "2.02,9.01",
        },
        {
            "accessionNumber": "0001-26-000002",
            "filingDate": "2026-09-01",
            "form": "8-K",
            "primaryDocument": "b.htm",
            "items": "5.02",
        },
        {
            "accessionNumber": "0001-26-000003",
            "filingDate": "2026-08-01",
            "form": "4",
            "primaryDocument": "c.xml",
        },
    ]
    older = [
        {
            "accessionNumber": "0001-19-000009",
            "filingDate": "2019-01-29",
            "form": "8-K",
            "primaryDocument": "d.htm",
            "items": "2.02",
        },
        {
            "accessionNumber": "0001-10-000001",
            "filingDate": "2010-01-25",
            "form": "8-K",
            "primaryDocument": "e.htm",
            "items": "2.02",
        },  # older than 10 years: skipped
    ]
    sub = {
        "filings": {
            "recent": _cols(recent),
            "files": [
                {
                    "name": "CIK0000320193-submissions-001.json",
                    "filingFrom": "2008-01-01",
                    "filingTo": "2019-12-31",
                },
                {
                    "name": "CIK0000320193-submissions-002.json",
                    "filingFrom": "2001-01-01",
                    "filingTo": "2007-12-31",
                },  # entirely too old: never downloaded
            ],
        }
    }
    respx.get(sec.SUBMISSIONS_URL.format(cik=320193)).respond(json=sub)
    page1 = respx.get(
        sec.SUBMISSIONS_PAGE.format(name="CIK0000320193-submissions-001.json")
    ).respond(json=_cols(older))
    page2 = respx.get(
        sec.SUBMISSIONS_PAGE.format(name="CIK0000320193-submissions-002.json")
    ).respond(json=_cols([]))
    f = sec.fetcher(conn, sleep=lambda s: None, now=lambda: NOW)
    out = sec.backfill_earnings(conn, f, ["AAPL"], now=NOW)
    assert out == {"earnings_added": 2, "companies": 1, "errors": []}
    assert page1.call_count == 1 and page2.call_count == 0
    days = sorted(
        r[0][:10]
        for r in conn.execute("SELECT published_at FROM records WHERE event_type = 'earnings'")
    )
    assert days == ["2019-01-29", "2026-10-30"]
    assert sec.backfill_earnings(conn, f, ["AAPL"], now=NOW)["earnings_added"] == 0


def test_earnings_history_is_a_one_time_step(conn):
    assert "earnings_history" not in pipeline.STEPS
    assert "earnings_history" in pipeline.ONE_TIME_STEPS
