"""Finding past knowledge: keyword search, filters, similar situations, and a combined ranking.

    keyword()  full-text search (SQLite FTS5, BM25 ranking) on titles, bodies and tags
    recent()   records by filters only (ticker, category, dates, strategy, regime, source, ...)
    similar()  records whose numeric features (meta["features"]) are closest to a situation,
               e.g. trend, RSI, ATR %, relative strength, gap size: "similar setups"
    search()   all of the above combined and ranked by relevance first, then source
               reliability, then recency, so a closely matching old record beats an unrelated
               new one

Text-embedding ("semantic") search is not available: it needs an embedding API key or a
local model, and neither is installed. `SEMANTIC` says so, and results never pretend
otherwise.

Every hit says how old it is ("historical (40 days old)"), which flags it carries, and how
many outlets reported it. Searches that find nothing return an empty list.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.brain import memory
from app.brain.db import iso, utcnow

SEMANTIC = {"available": False, "reason": "no embedding model or API key installed"}

# Ranking weights. Relevance dominates on purpose; recency only breaks near-ties.
W_RELEVANCE = 0.65
W_RELIABILITY = 0.2
W_RECENCY = 0.15
RECENCY_HALF_LIFE_DAYS = 30.0
FLAG_PENALTY = {"outdated": 0.5, "disputed": 0.5, "duplicate": 0.2}

_FILTER_COLUMNS = (
    "ticker",
    "category",
    "sector",
    "event_type",
    "strategy",
    "regime",
    "source_id",
    "evidence",
    "market",
)
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9.&'-]*")


@dataclass
class Filters:
    ticker: str | None = None
    category: str | None = None
    sector: str | None = None
    event_type: str | None = None
    strategy: str | None = None
    regime: str | None = None
    source_id: str | None = None
    evidence: str | None = None
    market: str | None = None
    since: datetime | None = None  # by publication time (else retrieval time)
    until: datetime | None = None
    include_flagged: bool = True  # flagged records are kept but ranked lower and labelled
    all_versions: bool = False  # default: only the latest version of each record

    def sql(self) -> tuple[str, list[Any]]:
        where, args = [], []
        for col in _FILTER_COLUMNS:
            val = getattr(self, col)
            if val is not None:
                where.append(f"r.{col} = ?")
                args.append(val.upper() if col == "ticker" else val)
        when = "COALESCE(r.published_at, r.retrieved_at)"
        if self.since:
            where.append(f"{when} >= ?")
            args.append(iso(self.since))
        if self.until:
            where.append(f"{when} <= ?")
            args.append(iso(self.until))
        return (" AND ".join(where) or "1=1"), args


@dataclass
class Hit:
    record: dict[str, Any]
    score: float
    parts: dict[str, float] = field(default_factory=dict)
    age: str = ""
    flags: list[str] = field(default_factory=list)
    coverage: int = 1

    def summary(self) -> str:
        r = self.record
        flags = f" [{', '.join(self.flags)}]" if self.flags else ""
        who = f"{r['ticker']} " if r.get("ticker") else ""
        return f"{self.score:.2f} {who}{r['title']} ({self.age}, {r['evidence']}){flags}"


def fts_query(text: str) -> str | None:
    """User text -> a safe FTS5 query: every word quoted (no operators can sneak in), OR-ed."""
    words = [w.strip(".'-") for w in _WORD.findall(text or "")]
    words = [w for w in words if len(w) > 1][:20]
    if not words:
        return None
    return " OR ".join('"' + w.replace('"', "") + '"' for w in words)


def _table(f: Filters) -> str:
    return "records" if f.all_versions else "current_records"


def _rows(conn: sqlite3.Connection, sql: str, args: list[Any]) -> list[dict[str, Any]]:
    out = []
    for row in conn.execute(sql, args):
        d = dict(row)
        d["tags"] = json.loads(d.get("tags") or "[]")
        d["meta"] = json.loads(d.get("meta") or "{}")
        out.append(d)
    return out


def keyword(
    conn: sqlite3.Connection, text: str, f: Filters | None = None, limit: int = 50
) -> list[tuple[dict[str, Any], float]]:
    """(record, relevance 0..1) by BM25; best first."""
    f = f or Filters()
    q = fts_query(text)
    if q is None:
        return []
    where, args = f.sql()
    sql = (
        f"SELECT r.*, bm25(records_fts) AS rank FROM records_fts "  # noqa: S608
        f"JOIN records base ON base.rowid = records_fts.rowid "
        f"JOIN {_table(f)} r ON r.id = base.id "
        f"WHERE records_fts MATCH ? AND {where} ORDER BY rank LIMIT ?"
    )
    rows = _rows(conn, sql, [q, *args, limit])
    if not rows:
        return []
    # bm25: lower is better (negative). Scale to 0..1 against the best hit.
    best = min(r["rank"] for r in rows)
    return [(r, (r["rank"] / best) if best < 0 else 1.0) for r in rows]


def recent(
    conn: sqlite3.Connection, f: Filters | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    f = f or Filters()
    where, args = f.sql()
    sql = (
        f"SELECT r.* FROM {_table(f)} r WHERE {where} "  # noqa: S608
        f"ORDER BY COALESCE(r.published_at, r.retrieved_at) DESC LIMIT ?"
    )
    return _rows(conn, sql, [*args, limit])


def _features(rec: dict[str, Any]) -> dict[str, float]:
    raw = (rec.get("meta") or {}).get("features") or {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v):
            out[k] = float(v)
    return out


def similar(
    conn: sqlite3.Connection,
    features: dict[str, float],
    f: Filters | None = None,
    limit: int = 20,
    pool: int = 2000,
    min_shared: int = 2,
) -> list[tuple[dict[str, Any], float]]:
    """(record, similarity 0..1) for records with numeric features, nearest first.

    Each feature is scaled by its spread across the candidates, so a 1-point RSI gap and a
    1% ATR gap don't count the same. Records sharing fewer than `min_shared` features with
    the situation are skipped (too little to compare).
    """
    cands = [(r, _features(r)) for r in recent(conn, f, limit=pool)]
    cands = [(r, x) for r, x in cands if x]
    if not cands or not features:
        return []
    spread: dict[str, float] = {}
    for k in features:
        vals = [x[k] for _, x in cands if k in x] + [features[k]]
        mean = sum(vals) / len(vals)
        sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
        spread[k] = sd if sd > 0 else 1.0
    out = []
    for r, x in cands:
        shared = [k for k in features if k in x]
        if len(shared) < min_shared:
            continue
        d = math.sqrt(sum(((features[k] - x[k]) / spread[k]) ** 2 for k in shared) / len(shared))
        out.append((r, 1.0 / (1.0 + d)))
    out.sort(key=lambda t: t[1], reverse=True)
    return out[:limit]


def _reliability(conn: sqlite3.Connection, source_id: str | None) -> float:
    if not source_id:
        return 0.5
    row = conn.execute("SELECT reliability FROM sources WHERE id = ?", (source_id,)).fetchone()
    return float(row[0]) if row else 0.5


def _recency(rec: dict[str, Any], now: datetime) -> float:
    when = datetime.fromisoformat(rec.get("published_at") or rec["retrieved_at"])
    days = max(0.0, (now - when).total_seconds() / 86400)
    return 0.5 ** (days / RECENCY_HALF_LIFE_DAYS)


def search(
    conn: sqlite3.Connection,
    text: str | None = None,
    features: dict[str, float] | None = None,
    f: Filters | None = None,
    now: datetime | None = None,
    limit: int = 10,
) -> list[Hit]:
    """Combined search. With text and/or features, relevance comes from them; with only
    filters, every match is equally relevant and recency/reliability order them."""
    f = f or Filters()
    now = now or utcnow()
    rel: dict[str, float] = {}
    recs: dict[str, dict[str, Any]] = {}
    parts_kw: dict[str, float] = {}
    parts_sim: dict[str, float] = {}
    if text:
        for r, s in keyword(conn, text, f, limit=200):
            recs[r["id"]], parts_kw[r["id"]] = r, s
    if features:
        for r, s in similar(conn, features, f, limit=200):
            recs[r["id"]], parts_sim[r["id"]] = r, s
    if not text and not features:
        for r in recent(conn, f, limit=200):
            recs[r["id"]] = r
            rel[r["id"]] = 1.0
    for rid in recs:
        if text or features:
            got = [p[rid] for p in (parts_kw, parts_sim) if rid in p]
            asked = int(bool(text)) + int(bool(features))
            rel[rid] = sum(got) / asked  # missing half of a two-part query counts as 0
    hits = []
    for rid, r in recs.items():
        flags = memory.flags(conn, rid)
        if flags and not f.include_flagged:
            continue
        parts = {
            "relevance": rel[rid],
            "reliability": _reliability(conn, r.get("source_id")),
            "recency": _recency(r, now),
        }
        if rid in parts_kw:
            parts["keyword"] = parts_kw[rid]
        if rid in parts_sim:
            parts["similarity"] = parts_sim[rid]
        score = (
            W_RELEVANCE * parts["relevance"]
            + W_RELIABILITY * parts["reliability"]
            + W_RECENCY * parts["recency"]
        )
        for fl in flags:
            score *= FLAG_PENALTY.get(fl, 1.0)
        hits.append(
            Hit(
                record=r,
                score=round(score, 4),
                parts={k: round(v, 4) for k, v in parts.items()},
                age=memory.age_label(r, now),
                flags=flags,
                coverage=memory.coverage(conn, rid),
            )
        )
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:limit]


def context_for(
    conn: sqlite3.Connection,
    ticker: str | None = None,
    text: str | None = None,
    features: dict[str, float] | None = None,
    now: datetime | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """What an agent sees before a decision: the hits, how many independent stories they
    are, and plain warnings. An empty result says so instead of inventing history."""
    now = now or utcnow()
    # never anything recorded after `now` (a replay of a past day must not see later records)
    hits = search(conn, text, features, Filters(ticker=ticker, until=now), now, limit)
    if not hits:
        return {
            "found": 0,
            "observations": 0,
            "hits": [],
            "semantic": SEMANTIC,
            "note": "No matching history in memory. Do not assume any.",
        }
    stories = memory.independent_evidence(conn, [h.record["id"] for h in hits])
    warnings = []
    if stories < 5:
        warnings.append(f"Only {stories} independent observations: not a statistical pattern.")
    if any(h.age != "current" for h in hits):
        warnings.append("Some results are historical. Check dates before using them.")
    if any(h.flags for h in hits):
        warnings.append("Some results are flagged (outdated or disputed).")
    return {
        "found": len(hits),
        "observations": stories,
        "hits": [h.summary() for h in hits],
        "semantic": SEMANTIC,
        "warnings": warnings,
    }
