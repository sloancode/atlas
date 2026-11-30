"""SEC EDGAR 8-K filings as a second news source for the runner (free, no key).

Reads the SEC's "latest filings" feed for 8-Ks, maps each filer's CIK to its ticker with the
SEC's company_tickers.json (cached on disk for a day) and scores the 8-K *item numbers* into the
same {SYMBOL: {"score", "why"}} shape as news.py. Only items with a clear direction score; most
8-Ks (results, officer changes, agreements) are neutral and ignored.

SEC rules (https://www.sec.gov/about/developer-resources): identify yourself with a User-Agent
that includes contact info (SEC_USER_AGENT, e.g. "ATLAS bot you@example.com"), and stay under
10 requests per second. Without SEC_USER_AGENT the source is skipped. Any error is the caller's
to swallow: EDGAR is optional, Alpaca news keeps working without it.
"""

from __future__ import annotations

import html
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

FEED_URL = "https://www.sec.gov/cgi-bin/browse-edgar"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
ALLOWED_PREFIXES = ("https://www.sec.gov/",)
MIN_GAP_S = 0.15  # <= ~7 requests/second, under the SEC's 10/s
TICKER_CACHE_TTL = timedelta(days=1)

# 8-K item -> score. Negative items are unambiguous; nothing on the list is reliably positive.
# 3.01 (delisting notice / listing transfer) is left out: it is often just a move between exchanges.
ITEM_SCORES = {
    "1.03": -2,  # Bankruptcy or receivership
    "4.02": -2,  # Non-reliance on previously issued financial statements
    "2.06": -1,  # Material impairments
    "3.02": -1,  # Unregistered sales of equity (dilution)
    "4.01": -1,  # Change in the company's auditor
}


class EdgarError(RuntimeError):
    pass


def default_cache_dir() -> Path:
    return Path(os.environ.get("ATLAS_CACHE_DIR") or Path.home() / ".cache" / "atlas")


class EdgarClient:
    def __init__(
        self,
        user_agent: str,
        transport: httpx.BaseTransport | None = None,
        cache_dir: Path | None = None,
        sleep=time.sleep,
        clock=time.monotonic,
    ):
        if not user_agent.strip():
            raise EdgarError("Set SEC_USER_AGENT (name + contact email) to read EDGAR.")
        self._http = httpx.Client(
            headers={"User-Agent": user_agent},
            timeout=15.0,
            transport=transport,
        )
        self._cache_dir = cache_dir or default_cache_dir()
        self._sleep, self._clock, self._last = sleep, clock, None

    def close(self) -> None:
        self._http.close()

    def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        if not url.startswith(ALLOWED_PREFIXES):
            raise EdgarError("Refusing to call a non-SEC host.")
        if self._last is not None:
            wait = MIN_GAP_S - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        try:
            resp = self._http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise EdgarError(f"EDGAR network error: {type(exc).__name__}") from None
        finally:
            self._last = self._clock()
        if resp.status_code >= 400:
            raise EdgarError(f"EDGAR GET failed (HTTP {resp.status_code}).")
        return resp

    def tickers(self) -> dict[int, str]:
        """CIK -> primary ticker, from a day-old-at-most disk cache or the SEC."""
        path = self._cache_dir / "sec_company_tickers.json"
        try:
            fresh = time.time() - path.stat().st_mtime < TICKER_CACHE_TTL.total_seconds()
        except OSError:
            fresh = False
        raw = None
        if fresh:
            try:
                raw = json.loads(path.read_text())
            except (OSError, ValueError):
                raw = None
        if raw is None:
            raw = self._get(TICKERS_URL).json()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(raw))
            except OSError:
                pass  # read-only disk: just don't cache
        out: dict[int, str] = {}
        for row in raw.values() if isinstance(raw, dict) else []:
            cik, tic = row.get("cik_str"), str(row.get("ticker") or "").upper()
            if cik is not None and tic and int(cik) not in out:  # first listed = primary
                out[int(cik)] = tic
        return out

    def current_8ks(self, count: int = 100) -> list[dict]:
        """Latest 8-K filings: [{"cik", "company", "items", "updated"}], newest first."""
        resp = self._get(
            FEED_URL,
            {"action": "getcurrent", "type": "8-K", "count": count, "output": "atom"},
        )
        return parse_feed(resp.text)


_TITLE = re.compile(r"^(?P<form>\S+) - (?P<company>.+?) \((?P<cik>\d{10})\) \((?P<role>[^)]+)\)")
_ITEM = re.compile(r"Item (\d+\.\d+)")


_ENTRY = re.compile(r"<entry>(.*?)</entry>", re.S)


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block, re.S)
    return html.unescape(m.group(1)).strip() if m else ""


def parse_feed(xml_text: str) -> list[dict]:
    """Parse the Atom feed with plain regexes (only title/summary/updated are needed, and this
    avoids feeding remote XML to an XML parser)."""
    if "<feed" not in xml_text:
        raise EdgarError("EDGAR feed was not an Atom feed.")
    out = []
    for block in _ENTRY.findall(xml_text):
        m = _TITLE.match(_tag(block, "title"))
        if not m or not m["form"].startswith("8-K") or m["role"] != "Filer":
            continue
        try:
            when = datetime.fromisoformat(_tag(block, "updated"))
        except ValueError:
            continue
        out.append(
            {
                "cik": int(m["cik"]),
                "company": m["company"],
                "items": _ITEM.findall(_tag(block, "summary")),
                "updated": when,
            }
        )
    return out


def score_filings(filings: list[dict], tickers: dict[int, str], since: datetime) -> dict:
    """{SYMBOL: {"score": -2..2, "why": "8-K item 1.03 ..."}} for filings since `since`."""
    out: dict[str, dict] = {}
    for f in filings:
        if f["updated"] < since:
            continue
        sym = tickers.get(f["cik"])
        hits = [(i, ITEM_SCORES[i]) for i in f["items"] if i in ITEM_SCORES]
        if not sym or not hits:
            continue
        score = max(-2, min(2, sum(s for _, s in hits)))
        items = ", ".join(i for i, _ in hits)
        prev = out.get(sym)
        if prev is None or abs(score) > abs(prev["score"]):
            out[sym] = {"score": score, "why": f"8-K item {items} ({f['company'][:40]})"}
    return out


def fetch_scores(user_agent: str, since: datetime, **kw) -> dict:
    """One EDGAR read for a run: two requests at most (feed + tickers when the cache is old)."""
    client = EdgarClient(user_agent, **kw)
    try:
        filings = client.current_8ks()
        if not filings:
            return {}
        return score_filings(filings, client.tickers(), since)
    finally:
        client.close()
