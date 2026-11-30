"""SEC EDGAR 8-K source (mocked HTTP, no network)."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.services.trading import edgar

NOW = datetime(2026, 11, 27, 22, 30, tzinfo=UTC)
UA = "ATLAS test test@example.com"


def _entry(company: str, cik: str, items: list[str], updated: str, form: str = "8-K") -> str:
    lines = "".join(f"&lt;br&gt;Item {i}: Something\n" for i in items)
    return (
        f"<entry><title>{form} - {company} ({cik}) (Filer)</title>"
        f'<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-11-27\n{lines}</summary>'
        f"<updated>{updated}</updated></entry>"
    )


FEED = (
    '<?xml version="1.0" encoding="ISO-8859-1" ?><feed xmlns="http://www.w3.org/2005/Atom">'
    + _entry("BROKE CO", "0000000001", ["1.03", "9.01"], "2026-11-27T17:20:00-05:00")
    + _entry("FINE &amp; DANDY INC", "0000000002", ["2.02", "9.01"], "2026-11-27T17:10:00-05:00")
    + _entry("DILUTE CORP", "0000000003", ["3.02"], "2026-11-27T17:05:00-05:00")
    + _entry("OLD NEWS INC", "0000000004", ["1.03"], "2026-11-27T10:00:00-05:00")
    + _entry("AMEND CO", "0000000005", ["4.02"], "2026-11-27T17:00:00-05:00", form="8-K/A")
    + "</feed>"
)
TICKERS = {
    "0": {"cik_str": 1, "ticker": "BRKE", "title": "Broke Co"},
    "1": {"cik_str": 1, "ticker": "BRKE-PA", "title": "Broke Co pref"},
    "2": {"cik_str": 2, "ticker": "FINE", "title": "Fine"},
    "3": {"cik_str": 3, "ticker": "DLUT", "title": "Dilute"},
    "4": {"cik_str": 4, "ticker": "OLDN", "title": "Old"},
    "5": {"cik_str": 5, "ticker": "AMND", "title": "Amend"},
}


def test_parse_feed_reads_items_and_unescapes_names():
    rows = edgar.parse_feed(FEED)
    assert [r["cik"] for r in rows] == [1, 2, 3, 4, 5]
    assert rows[0]["items"] == ["1.03", "9.01"] and rows[1]["company"] == "FINE & DANDY INC"
    with pytest.raises(edgar.EdgarError):
        edgar.parse_feed("<html>blocked</html>")


def test_score_filings_only_directional_items_in_window():
    tickers = {1: "BRKE", 2: "FINE", 3: "DLUT", 4: "OLDN", 5: "AMND"}
    got = edgar.score_filings(edgar.parse_feed(FEED), tickers, NOW - timedelta(minutes=60))
    assert got["BRKE"]["score"] == -2 and "1.03" in got["BRKE"]["why"]
    assert got["DLUT"]["score"] == -1 and got["AMND"]["score"] == -2  # 8-K/A counts
    assert "FINE" not in got and "OLDN" not in got  # neutral item / too old


@respx.mock
def test_fetch_scores_sends_user_agent_caches_tickers_and_paces(tmp_path):
    feed = respx.get(edgar.FEED_URL).respond(text=FEED)
    tick = respx.get(edgar.TICKERS_URL).respond(json=TICKERS)
    waits = []
    kw = dict(cache_dir=tmp_path, sleep=waits.append, clock=lambda: 0.0)
    got = edgar.fetch_scores(UA, NOW - timedelta(minutes=60), **kw)
    assert set(got) == {"BRKE", "DLUT", "AMND"}  # BRKE is the primary ticker for CIK 1
    assert feed.calls[0].request.headers["User-Agent"] == UA
    assert waits and waits[0] == pytest.approx(edgar.MIN_GAP_S)  # second call was paced
    edgar.fetch_scores(UA, NOW - timedelta(minutes=60), **kw)
    assert tick.call_count == 1  # tickers came from the disk cache the second time


def test_client_requires_user_agent_and_sec_host():
    with pytest.raises(edgar.EdgarError):
        edgar.EdgarClient("  ")
    c = edgar.EdgarClient(UA, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(edgar.EdgarError):
        c._get("https://example.com/x")
