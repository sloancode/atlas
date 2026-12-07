"""Finding past knowledge: keyword search, filters, similar situations, and a combined ranking.

    keyword()  full-text search (SQLite FTS5, BM25 ranking) on titles, bodies and tags
    recent()   records by filters only (ticker, category, dates, strategy, regime, source, ...)
    similar()  records whose numeric features (meta["features"]) are closest to a situation,
               e.g. trend, RSI, ATR %, relative strength, gap size: "similar setups"
    semantic() records whose meaning is close to the query (local embedding model,
               embeddings.py); empty when the model isn't available
    search()   hybrid ranking: meaning + keywords + numeric similarity make the relevance;
               same ticker / sector / regime / strategy, source reliability and recency adjust
               it. Weak matches are dropped, one story counts once and no ticker floods the
               list. Every hit says why it was picked.
    context_for()  what an agent reads before analysing a stock: earlier research on it,
               sector news, comparable earnings, similar setups, the owner's Obsidian notes
               on it, lessons from scored results, its past predictions and past mistakes in
               similar situations, each with the reasons it was retrieved.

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

import numpy as np

from app.brain import embeddings, memory, universe
from app.brain.db import iso, utcnow

# Ranking weights. Relevance dominates on purpose; recency only breaks near-ties.
W_RELEVANCE = 0.6
W_CONTEXT = 0.15
W_RELIABILITY = 0.15
W_RECENCY = 0.1
W_SEMANTIC = 0.6  # share of meaning vs keywords when both are available
SEM_FLOOR = 0.55  # cosine at or below this counts as unrelated (bge-small's typical baseline)
MIN_RELEVANCE = 0.12  # with a query, weaker matches are left out instead of padding the list
MAX_PER_TICKER = 3  # without a ticker filter, one stock can't fill the list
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
    why: list[str] = field(default_factory=list)

    @property
    def period(self) -> str:
        return "current" if self.age == "current" else "historical"

    def summary(self) -> str:
        r = self.record
        flags = f" [{', '.join(self.flags)}]" if self.flags else ""
        who = f"{r['ticker']} " if r.get("ticker") else ""
        why = f" because: {'; '.join(self.why)}" if self.why else ""
        return f"{self.score:.2f} {who}{r['title']} ({self.age}, {r['evidence']}){flags}{why}"


@dataclass
class Context:
    """The situation being researched; matching records rank higher (they are not filtered)."""

    ticker: str | None = None
    sector: str | None = None
    regime: str | None = None
    strategy: str | None = None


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


def semantic_status() -> dict[str, Any]:
    return embeddings.available()


def semantic(
    conn: sqlite3.Connection,
    text: str,
    f: Filters | None = None,
    limit: int = 50,
    pool: int = 5000,
) -> list[tuple[dict[str, Any], float, float]]:
    """(record, relevance 0..1, cosine) by meaning; best first. Empty without a model."""
    q, model = embeddings.query_vector(text or "")
    if q is None or model is None:
        return []
    cands = recent(conn, f, limit=pool)
    vecs = embeddings.vectors(conn, [r["id"] for r in cands], model)
    if not vecs:
        return []
    out = []
    for r in cands:
        v = vecs.get(r["id"])
        if v is None:
            continue
        cos = float(np.dot(q, v))
        rel = max(0.0, (cos - SEM_FLOOR) / (1 - SEM_FLOOR))
        if rel > 0:
            out.append((r, rel, cos))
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


def _sector(rec: dict[str, Any]) -> str | None:
    if rec.get("sector"):
        return rec["sector"]
    if rec.get("ticker"):
        s = universe.sector_of(rec["ticker"])
        return None if s in ("", "Unknown") else s
    return None


def _context(rec: dict[str, Any], ctx: Context | None) -> tuple[float, list[str]]:
    if ctx is None:
        return 0.0, []
    got, why = [], []
    if ctx.ticker:
        same = (rec.get("ticker") or "").upper() == ctx.ticker.upper()
        got.append(1.0 if same else 0.0)
        if same:
            why.append(f"same stock ({ctx.ticker.upper()})")
    if ctx.sector:
        sec = _sector(rec)
        same = sec == ctx.sector
        got.append(1.0 if same else 0.0)
        if same and (rec.get("ticker") or "").upper() != (ctx.ticker or "").upper():
            why.append(f"same sector ({sec})")
    if ctx.regime:
        same = rec.get("regime") == ctx.regime
        got.append(1.0 if same else 0.0)
        if same:
            why.append(f"same market regime ({ctx.regime})")
    if ctx.strategy:
        same = rec.get("strategy") == ctx.strategy
        got.append(1.0 if same else 0.0)
        if same:
            why.append(f"same strategy ({ctx.strategy})")
    return (sum(got) / len(got) if got else 0.0), why


def search(
    conn: sqlite3.Connection,
    text: str | None = None,
    features: dict[str, float] | None = None,
    f: Filters | None = None,
    now: datetime | None = None,
    limit: int = 10,
    ctx: Context | None = None,
) -> list[Hit]:
    """Hybrid search. With text and/or features, relevance comes from them (meaning and
    keywords for text, numeric closeness for features); with only filters, every match is
    equally relevant and context, reliability and recency order them."""
    f = f or Filters()
    now = now or utcnow()
    recs: dict[str, dict[str, Any]] = {}
    parts_kw: dict[str, float] = {}
    parts_sem: dict[str, float] = {}
    parts_sim: dict[str, float] = {}
    sem_on = False
    if text:
        for r, s in keyword(conn, text, f, limit=200):
            recs[r["id"]], parts_kw[r["id"]] = r, s
        if embeddings.get() is not None:
            sem_on = True
            for r, s, _ in semantic(conn, text, f, limit=200):
                recs[r["id"]], parts_sem[r["id"]] = r, s
    if features:
        for r, s in similar(conn, features, f, limit=200):
            recs[r["id"]], parts_sim[r["id"]] = r, s
    if not text and not features:
        for r in recent(conn, f, limit=200):
            recs[r["id"]] = r
    hits = []
    for rid, r in recs.items():
        why: list[str] = []
        if text or features:
            got, asked = 0.0, 0
            if text:
                kw, sm = parts_kw.get(rid, 0.0), parts_sem.get(rid, 0.0)
                got += W_SEMANTIC * sm + (1 - W_SEMANTIC) * kw if sem_on else kw
                asked += 1
                if sm:
                    why.append(f"close in meaning ({sm:.2f})")
                if kw:
                    why.append(f"keyword match ({kw:.2f})")
            if features:
                got += parts_sim.get(rid, 0.0)
                asked += 1
                if rid in parts_sim:
                    why.append(f"similar setup ({parts_sim[rid]:.2f})")
            rel = got / asked  # a missing half of a two-part query counts as 0
            if rel < MIN_RELEVANCE:
                continue
        else:
            rel = 1.0
            why.append("matches the filters")
        flags = memory.flags(conn, rid)
        if flags and not f.include_flagged:
            continue
        ctx_score, ctx_why = _context(r, ctx)
        why += ctx_why
        parts = {
            "relevance": rel,
            "context": ctx_score,
            "reliability": _reliability(conn, r.get("source_id")),
            "recency": _recency(r, now),
        }
        for name, src in (
            ("keyword", parts_kw),
            ("semantic", parts_sem),
            ("similarity", parts_sim),
        ):
            if rid in src:
                parts[name] = src[rid]
        if parts["reliability"] >= 0.8:
            why.append(f"reliable source ({parts['reliability']:.1f})")
        score = (
            W_RELEVANCE * parts["relevance"]
            + W_CONTEXT * parts["context"]
            + W_RELIABILITY * parts["reliability"]
            + W_RECENCY * parts["recency"]
        )
        for fl in flags:
            score *= FLAG_PENALTY.get(fl, 1.0)
        age = memory.age_label(r, now)
        why.append("current" if age == "current" else age)
        if flags:
            why.append(f"flagged {', '.join(flags)} (ranked lower)")
        hits.append(
            Hit(
                record=r,
                score=round(score, 4),
                parts={k: round(v, 4) for k, v in parts.items()},
                age=age,
                flags=flags,
                coverage=memory.coverage(conn, rid),
                why=why,
            )
        )
    hits.sort(key=lambda h: h.score, reverse=True)
    out, stories, per_ticker = [], set(), {}
    for h in hits:
        key = h.record.get("story_key")
        if key and key in stories:
            continue  # the same story from another outlet adds nothing new
        t = (h.record.get("ticker") or "").upper()
        if not f.ticker and t and per_ticker.get(t, 0) >= MAX_PER_TICKER:
            continue
        if key:
            stories.add(key)
        if t:
            per_ticker[t] = per_ticker.get(t, 0) + 1
        out.append(h)
        if len(out) >= limit:
            break
    return out


def _hit_view(h: Hit) -> dict[str, Any]:
    r = h.record
    return {
        "id": r["id"],
        "title": r["title"],
        "ticker": r.get("ticker"),
        "category": r["category"],
        "period": h.period,
        "age": h.age,
        "score": h.score,
        "why": h.why,
    }


def past_predictions(
    conn: sqlite3.Connection, ticker: str, until: datetime, limit: int = 20
) -> dict[str, Any]:
    """Scored truth-engine forecasts on this stock made before `until` (20-day horizon)."""
    rows = conn.execute(
        "SELECT f.reference_day, f.source, f.strategy, f.direction, o.actual_return_pct,"
        " o.direction_hit, o.trade_return_pct FROM forecasts f JOIN forecast_outcomes o"
        " ON o.forecast_id = f.id WHERE f.ticker = ? AND f.horizon_days = 20"
        " AND o.actual_return_pct IS NOT NULL AND o.scored_at <= ?"
        " ORDER BY f.reference_day DESC LIMIT ?",
        (ticker.upper(), iso(until), limit),
    ).fetchall()
    if not rows:
        return {"n": 0}
    hits = sum(r["direction_hit"] for r in rows)
    return {
        "n": len(rows),
        "direction_right": hits,
        "latest": [dict(r) for r in rows[:5]],
    }


def past_mistakes(
    conn: sqlite3.Connection,
    until: datetime,
    sector: str | None = None,
    strategy: str | None = None,
    regime: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """The worst scored forecasts (wrong direction, lost as a trade) in similar situations:
    same sector or strategy, preferring the same market regime."""
    if not sector and not strategy:
        return []
    cond, args = [], []
    if sector:
        cond.append("f.sector = ?")
        args.append(sector)
    if strategy:
        cond.append("f.strategy = ?")
        args.append(strategy)
    rows = conn.execute(
        "SELECT f.ticker, f.reference_day, f.strategy, f.sector, f.regime, f.source,"  # noqa: S608 - fixed column names only
        " o.actual_return_pct, o.trade_return_pct FROM forecasts f JOIN forecast_outcomes o"
        " ON o.forecast_id = f.id WHERE f.horizon_days = 20 AND o.direction_hit = 0"
        " AND o.trade_return_pct < 0 AND o.scored_at <= ? AND (" + " OR ".join(cond) + ")"
        " ORDER BY (f.regime = ?) DESC, o.trade_return_pct ASC LIMIT ?",
        (iso(until), *args, regime or "", limit),
    ).fetchall()
    out = []
    for r in rows:
        why = []
        if sector and r["sector"] == sector:
            why.append(f"same sector ({sector})")
        if strategy and r["strategy"] == strategy:
            why.append(f"same strategy ({strategy})")
        if regime and r["regime"] == regime:
            why.append(f"same regime ({regime})")
        out.append({**dict(r), "why": why})
    return out


def context_for(
    conn: sqlite3.Connection,
    ticker: str | None = None,
    text: str | None = None,
    features: dict[str, float] | None = None,
    now: datetime | None = None,
    limit: int = 8,
    sector: str | None = None,
    regime: str | None = None,
    strategy: str | None = None,
) -> dict[str, Any]:
    """What an agent sees before a decision, in sections, each hit with the reasons it was
    picked. Never anything recorded after `now` (a replay of a past day must not see later
    records). An empty result says so instead of inventing history."""
    now = now or utcnow()
    if ticker and not sector:
        s = universe.sector_of(ticker)
        sector = None if s in ("", "Unknown") else s
    ctx = Context(ticker=ticker, sector=sector, regime=regime, strategy=strategy)
    sections: dict[str, list[Hit]] = {}
    sections["company"] = (
        search(conn, text, None, Filters(ticker=ticker, until=now), now, limit, ctx)
        if ticker
        else []
    )
    if sector:
        q = " ".join(x for x in (text, sector, "sector") if x)
        sections["sector"] = [
            h
            for h in search(conn, q, None, Filters(until=now), now, limit * 2, ctx)
            if (h.record.get("ticker") or "").upper() != (ticker or "").upper()
            and _sector(h.record) == sector
        ][:limit]
        sections["earnings"] = [
            h
            for h in search(
                conn, None, None, Filters(event_type="earnings", until=now), now, 200, ctx
            )
            if _sector(h.record) == sector
            and (h.record.get("ticker") or "").upper() != (ticker or "").upper()
        ][: max(3, limit // 2)]
    if ticker:
        # the owner's own Obsidian notes about this stock (vault_index.py)
        sections["owner_notes"] = search(
            conn,
            text,
            None,
            Filters(ticker=ticker, category="owner_note", until=now, include_flagged=False),
            now,
            3,
            ctx,
        )
    # lessons from scored results (lessons.py): this strategy, this stock, or general ones
    sections["lessons"] = [
        h
        for h in search(
            conn,
            None,
            None,
            Filters(category="lesson", until=now, include_flagged=False),
            now,
            60,
            ctx,
        )
        if (h.record.get("strategy") in (None, strategy) or not strategy)
        and h.record.get("ticker") in (None, (ticker or "").upper() or None)
    ][:4]
    if features:
        sections["similar_setups"] = search(
            conn, None, features, Filters(until=now), now, limit, ctx
        )
    preds = past_predictions(conn, ticker, now) if ticker else {"n": 0}
    mistakes = past_mistakes(conn, now, sector, strategy, regime)
    all_hits = [h for hs in sections.values() for h in hs]
    seen: dict[str, Hit] = {}
    for h in all_hits:
        seen.setdefault(h.record["id"], h)
    hits = sorted(seen.values(), key=lambda h: h.score, reverse=True)
    out: dict[str, Any] = {
        "found": len(hits),
        "semantic": semantic_status(),
        "sections": {k: [_hit_view(h) for h in v] for k, v in sections.items()},
        "past_predictions": preds,
        "past_mistakes": mistakes,
    }
    if not hits and not preds["n"] and not mistakes:
        return {
            **out,
            "observations": 0,
            "hits": [],
            "warnings": [],
            "note": "No matching history in memory. Do not assume any.",
        }
    stories = memory.independent_evidence(conn, list(seen)) if seen else 0
    warnings = []
    if stories < 5:
        warnings.append(f"Only {stories} independent observations: not a statistical pattern.")
    if any(h.period == "historical" for h in hits):
        n_hist = sum(h.period == "historical" for h in hits)
        warnings.append(f"{n_hist} of {len(hits)} results are historical. Check dates.")
    if any(h.flags for h in hits):
        warnings.append("Some results are flagged (outdated or disputed).")
    if not out["semantic"]["available"]:
        warnings.append(f"Meaning-based search off: {out['semantic']['reason']}.")
    out.update(
        observations=stories,
        hits=[h.summary() for h in hits[:limit]],
        current=sum(h.period == "current" for h in hits),
        historical=sum(h.period == "historical" for h in hits),
        warnings=warnings,
    )
    return out
