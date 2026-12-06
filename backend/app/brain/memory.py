"""Memory records: add, correct (as a new version), flag, link and read them back.

Rules this module enforces (see Trading-Brain/00-System/MEMORY-RULES.md in the vault):
  * every record has an id, timestamps, category, source, retrieval time and evidence level;
  * a record is never edited: `correct()` writes version n+1 that supersedes version n;
  * staleness is a flag row, never a deletion;
  * the same underlying story (same story_key) is stored once; more outlets are attached as
    extra coverage and do not count as extra evidence;
  * a lookup that finds nothing returns None or [] and never a made-up record.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.brain.db import BrainDBError, iso, utcnow

EVIDENCE = ("verified", "reported", "derived", "hypothesis")
FLAGS = ("outdated", "disputed", "duplicate", "cleared")
_NORM = re.compile(r"[^a-z0-9]+")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def story_key(title: str, ticker: str | None = None) -> str:
    """Same headline from different outlets -> same key (drops outlet suffix, case, punctuation)."""
    t = re.sub(r"\s+-\s+[^-]{2,40}$", "", title.strip())
    norm = _NORM.sub(" ", t.lower()).strip()
    return hashlib.sha256(f"{(ticker or '').upper()}|{norm}".encode()).hexdigest()[:24]


@dataclass
class NewRecord:
    category: str
    title: str
    retrieved_at: datetime
    evidence: str
    body: str = ""
    ticker: str | None = None
    market: str | None = None
    sector: str | None = None
    event_type: str | None = None
    strategy: str | None = None
    regime: str | None = None
    source_id: str | None = None
    source_url: str | None = None
    published_at: datetime | None = None
    confidence: float | None = None
    story_key: str | None = None
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.category.strip() or not self.title.strip():
            raise BrainDBError("A record needs a category and a title.")
        if self.evidence not in EVIDENCE:
            raise BrainDBError(f"evidence must be one of {EVIDENCE}")
        if self.confidence is not None and not 0 <= self.confidence <= 1:
            raise BrainDBError("confidence must be between 0 and 1")
        for dt in (self.retrieved_at, self.published_at):
            iso(dt)  # refuses times without a zone
        if self.published_at and self.published_at > self.retrieved_at + timedelta(minutes=5):
            raise BrainDBError("published_at is after retrieved_at: check the source's clock")


def add_source(
    conn: sqlite3.Connection,
    source_id: str,
    name: str,
    kind: str,
    url: str | None = None,
    reliability: float = 0.5,
) -> str:
    """Register a source once (later calls with the same id are ignored)."""
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO sources (id, name, kind, url, reliability, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (source_id, name, kind, url, reliability, iso(utcnow())),
        )
    return source_id


def _insert(
    conn: sqlite3.Connection,
    rec: NewRecord,
    rid: str,
    root: str,
    version: int,
    supersedes: str | None,
    now: datetime,
) -> None:
    conn.execute(
        """INSERT INTO records (id, root_id, version, supersedes, created_at, category, title,
        body, ticker, market, sector, event_type, strategy, regime, source_id, source_url,
        published_at, retrieved_at, evidence, confidence, story_key, tags, meta)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rid,
            root,
            version,
            supersedes,
            iso(now),
            rec.category.strip(),
            rec.title.strip(),
            rec.body,
            rec.ticker.upper() if rec.ticker else None,
            rec.market,
            rec.sector,
            rec.event_type,
            rec.strategy,
            rec.regime,
            rec.source_id,
            rec.source_url,
            iso(rec.published_at),
            iso(rec.retrieved_at),
            rec.evidence,
            rec.confidence,
            rec.story_key,
            json.dumps(sorted(set(rec.tags))),
            json.dumps(rec.meta, default=str),
        ),
    )


def add(conn: sqlite3.Connection, rec: NewRecord, now: datetime | None = None) -> tuple[str, bool]:
    """Store a record. Returns (id, created). If the same story is already stored (same
    story_key), nothing new is created: this outlet is attached as extra coverage instead."""
    rec.validate()
    now = now or utcnow()
    if rec.story_key:
        row = conn.execute(
            "SELECT id FROM records WHERE story_key = ? ORDER BY created_at LIMIT 1",
            (rec.story_key,),
        ).fetchone()
        if row:
            with conn:
                conn.execute(
                    "INSERT INTO record_sources (record_id, source_id, url, published_at,"
                    " retrieved_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        row["id"],
                        rec.source_id,
                        rec.source_url,
                        iso(rec.published_at),
                        iso(rec.retrieved_at),
                    ),
                )
            return row["id"], False
    rid = new_id("rec")
    with conn:
        _insert(conn, rec, rid, rid, 1, None, now)
    return rid, True


def correct(
    conn: sqlite3.Connection,
    record_id: str,
    rec: NewRecord,
    reason: str,
    now: datetime | None = None,
) -> str:
    """Write a corrected version of a record. The old version stays exactly as it was."""
    if not reason.strip():
        raise BrainDBError("A correction needs a reason.")
    rec.validate()
    old = get(conn, record_id)
    if old is None:
        raise BrainDBError(f"No record {record_id} to correct.")
    latest = conn.execute(
        "SELECT id, version FROM records WHERE root_id = ? ORDER BY version DESC LIMIT 1",
        (old["root_id"],),
    ).fetchone()
    if latest["id"] != record_id:
        raise BrainDBError(f"{record_id} is not the latest version; correct {latest['id']}.")
    now = now or utcnow()
    rid = new_id("rec")
    rec.meta = {**rec.meta, "correction_reason": reason.strip()}
    rec.story_key = None  # the story is already counted once
    with conn:
        _insert(conn, rec, rid, old["root_id"], latest["version"] + 1, record_id, now)
    return rid


def flag(
    conn: sqlite3.Connection, record_id: str, name: str, reason: str, now: datetime | None = None
) -> None:
    if name not in FLAGS:
        raise BrainDBError(f"flag must be one of {FLAGS}")
    if get(conn, record_id) is None:
        raise BrainDBError(f"No record {record_id} to flag.")
    with conn:
        conn.execute(
            "INSERT INTO record_flags (record_id, flag, reason, created_at) VALUES (?, ?, ?, ?)",
            (record_id, name, reason, iso(now or utcnow())),
        )


def link(
    conn: sqlite3.Connection,
    from_id: str,
    to_id: str,
    relation: str = "related",
    now: datetime | None = None,
) -> None:
    for rid in (from_id, to_id):
        if get(conn, rid) is None:
            raise BrainDBError(f"No record {rid} to link.")
    with conn:
        conn.execute(
            "INSERT INTO record_links (from_id, to_id, relation, created_at) VALUES (?, ?, ?, ?)",
            (from_id, to_id, relation, iso(now or utcnow())),
        )


def _row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["tags"] = json.loads(d.get("tags") or "[]")
    d["meta"] = json.loads(d.get("meta") or "{}")
    return d


def get(conn: sqlite3.Connection, record_id: str) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    return _row(r) if r else None


def history(conn: sqlite3.Connection, record_id: str) -> list[dict[str, Any]]:
    """Every version of the record's family, oldest first."""
    rec = get(conn, record_id)
    if rec is None:
        return []
    rows = conn.execute(
        "SELECT * FROM records WHERE root_id = ? ORDER BY version", (rec["root_id"],)
    ).fetchall()
    return [_row(r) for r in rows]


def flags(conn: sqlite3.Connection, record_id: str) -> list[str]:
    """Active flags: a later 'cleared' flag cancels the earlier ones."""
    active: list[str] = []
    for r in conn.execute(
        "SELECT flag FROM record_flags WHERE record_id = ? ORDER BY id", (record_id,)
    ):
        active = [] if r["flag"] == "cleared" else [*active, r["flag"]]
    return sorted(set(active))


def coverage(conn: sqlite3.Connection, record_id: str) -> int:
    """How many outlets reported this story (1 + extra coverage). Still ONE piece of evidence."""
    n = conn.execute(
        "SELECT COUNT(*) FROM record_sources WHERE record_id = ?", (record_id,)
    ).fetchone()[0]
    return 1 + n


def independent_evidence(conn: sqlite3.Connection, record_ids: list[str]) -> int:
    """Distinct underlying stories among these records (duplicates and versions count once)."""
    keys = set()
    for rid in record_ids:
        rec = get(conn, rid)
        if rec is None:
            continue
        root = rec if rec["root_id"] == rec["id"] else get(conn, rec["root_id"])
        keys.add(root["story_key"] or root["id"])
    return len(keys)


def age_label(rec: dict[str, Any], now: datetime, fresh_days: float = 3.0) -> str:
    """'current' or 'historical (N days old)', from the publication (else retrieval) time."""
    when = datetime.fromisoformat(rec.get("published_at") or rec["retrieved_at"])
    days = (now - when).total_seconds() / 86400
    return "current" if days <= fresh_days else f"historical ({days:.0f} days old)"
