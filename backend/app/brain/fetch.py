"""Polite downloads for public sources (SEC, FRED, RSS): caching, pacing, retries, usage log.

    * a response is cached in the `cache` table for `ttl` seconds, so repeated runs don't
      download the same thing again;
    * calls to one provider are spaced at least `min_interval` seconds apart;
    * HTTP 429 and 5xx are retried with growing waits; other errors fail at once;
    * every call is counted in `api_usage` (provider, endpoint, ok or not);
    * responses bigger than `max_bytes` are refused (a broken or hostile server can't fill
      the disk or memory).

Downloaded text is data. Nothing here interprets or runs it.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlsplit

import httpx

from app.brain import activity
from app.brain.db import iso, utcnow

RETRY_WAITS = (2.0, 5.0, 15.0)


class FetchError(RuntimeError):
    pass


class Fetcher:
    def __init__(
        self,
        conn: sqlite3.Connection,
        provider: str,
        *,
        user_agent: str = "atlas-research",
        min_interval: float = 0.2,
        max_bytes: int = 30_000_000,
        max_cache_bytes: int = 2_000_000,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = utcnow,
        waits: tuple[float, ...] = RETRY_WAITS,
        timeout: float = 15.0,
        max_failures: int = 2,
    ):
        self.conn = conn
        self.provider = provider
        self.min_interval = min_interval
        self.max_bytes = max_bytes
        self.max_cache_bytes = max_cache_bytes  # bigger bodies aren't kept (keeps brain.db small)
        self._sleep, self._clock, self._now, self._waits = sleep, clock, now, waits
        self._last = -1e9
        self.max_failures = max_failures
        self.failures = 0  # calls in a row that failed after their retries
        self._http = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _cached(self, key: str, ttl: float) -> str | None:
        row = self.conn.execute(
            "SELECT fetched_at, value FROM cache WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return None
        age = self._now() - datetime.fromisoformat(row["fetched_at"])
        return row["value"] if age <= timedelta(seconds=ttl) else None

    def _store(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO cache (key, fetched_at, value) VALUES (?, ?, ?)",
                (key, iso(self._now()), value),
            )

    def _pace(self) -> None:
        wait = self.min_interval - (self._clock() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = self._clock()

    def text(self, url: str, params: dict | None = None, ttl: float = 3600.0) -> str:
        """GET a URL as text (cached for `ttl` seconds; ttl 0 = always download).

        After `max_failures` calls in a row fail (network errors, timeouts, 429/5xx after
        their retries), the provider is skipped for the rest of the run instead of waiting on
        it again and again."""
        try:
            out = self._text(url, params, ttl)
        except FetchError:
            self.failures += 1
            raise
        self.failures = 0
        return out

    def _text(self, url: str, params: dict | None, ttl: float) -> str:
        full = f"{url}?{urlencode(params)}" if params else url
        key = f"{self.provider}:{full}"
        if ttl > 0 and (hit := self._cached(key, ttl)) is not None:
            return hit
        endpoint = urlsplit(url).path or "/"
        if self.failures >= self.max_failures:
            raise FetchError(f"{self.provider}: not responding, skipped for the rest of this run")
        net_tries = 0
        for wait in (*self._waits, None):
            self._pace()
            try:
                resp = self._http.get(url, params=params)
            except httpx.HTTPError as exc:
                activity.usage(self.conn, self.provider, endpoint, ok=False)
                net_tries += 1
                if wait is None or net_tries >= 2:  # a host that doesn't answer: one retry only
                    raise FetchError(
                        f"{self.provider}: network error {type(exc).__name__}"
                    ) from None
                self._sleep(wait)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                activity.usage(self.conn, self.provider, endpoint, ok=False)
                if wait is None:
                    raise FetchError(f"{self.provider}: HTTP {resp.status_code} for {endpoint}")
                self._sleep(wait)
                continue
            if resp.status_code >= 400:
                activity.usage(self.conn, self.provider, endpoint, ok=False)
                raise FetchError(f"{self.provider}: HTTP {resp.status_code} for {endpoint}")
            if len(resp.content) > self.max_bytes:
                activity.usage(self.conn, self.provider, endpoint, ok=False)
                raise FetchError(f"{self.provider}: response too large ({len(resp.content)} bytes)")
            activity.usage(self.conn, self.provider, endpoint, ok=True)
            body = resp.text
            if ttl > 0 and len(body) <= self.max_cache_bytes:
                self._store(key, body)
            return body
        raise FetchError(f"{self.provider}: gave up on {endpoint}")  # pragma: no cover
