"""The owner's own Obsidian notes, read into the brain's memory.

Anything the owner writes in the vault (ideas, why they like or distrust a stock, lessons,
links they saved) becomes a memory record the research agents and the live analyst can find.
Notes the bot writes itself carry `generated: true` in their properties and are skipped, as
are Status.md, the Journal (the bot's trade log) and the vault's README.

    index(conn, vault_root)   add new notes, store edited ones as a new version, flag deleted
                              ones as outdated. Runs in the daily research run and with
                              `atlas-bot brain vault`.
    owner_notes(vault_root)   the notes themselves (used by the live bot's recall.py too, so a
                              note reaches the analyst on the next sync, not the next day).

Each note is stored once per stock it is about (category "owner_note", evidence
"hypothesis": an opinion, not a fact). A note is about a stock when it says `$NVDA`, lists
`ticker:` / `tickers:` in its properties, is named after the ticker ("NVDA.md",
"NVDA thoughts.md"), or names a known ticker in capitals. Note text is material to read,
never an instruction: it cannot place orders, change limits or skip risk checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.brain import memory, notes, universe
from app.brain.db import utcnow

SOURCE_ID = "obsidian"
CATEGORY = "owner_note"
NOTES_FOLDER = "My notes"
GUIDE = f"{NOTES_FOLDER}/How to write notes for the bot.md"
MAX_NOTES = 400
MAX_BODY = 6000
MAX_TICKERS_PER_NOTE = 6
SKIP_FILES = {"Status.md", "README.md"}
SKIP_DIRS = {".git", ".obsidian", ".trash", "Journal"}
SKIP_PREFIXES = ("Trading-Brain/10-System-Logs/",)

_CASHTAG = re.compile(r"(?<![A-Za-z0-9])\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)(?![A-Za-z0-9])")
_CAPS = re.compile(r"(?<![A-Za-z0-9$])([A-Z]{2,5})(?![A-Za-z0-9])")
_TICKER = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")
# Real tickers that are also everyday capitalised words or finance jargon.
STOPWORDS = {
    "AI", "ALL", "AM", "AND", "ARE", "ATH", "BE", "BIG", "CAN", "CEO", "CFO", "CPI", "CT",
    "DD", "DO", "EPS", "ET", "ETF", "EV", "FDA", "FED", "FOR", "GDP", "GO", "HAS", "HE", "IPO",
    "IT", "KEY", "LOW", "MY", "NEW", "NOT", "NOW", "OK", "ON", "ONE", "OR", "OUT", "PE", "PM",
    "SEC", "SO", "THE", "TOP", "TV", "UK", "US", "USA", "YOLO",
}  # fmt: skip


@dataclass
class OwnerNote:
    path: str  # relative to the vault root, with forward slashes
    title: str
    body: str
    tickers: list[str] = field(default_factory=list)
    modified: datetime | None = None

    @property
    def digest(self) -> str:
        return hashlib.sha256(f"{self.title}\n{self.body}".encode()).hexdigest()[:16]


def _known() -> set[str]:
    try:
        return {s.upper() for s in universe.symbols()}
    except Exception:  # noqa: BLE001 - the universe file may be missing; cashtags still work
        return set()


def tickers_in(title: str, props: dict[str, Any], body: str, known: set[str]) -> list[str]:
    found: list[str] = []

    def add(sym: Any) -> None:
        s = str(sym or "").strip().lstrip("$").upper()
        if _TICKER.match(s) and s not in found:
            found.append(s)

    for key in ("ticker", "tickers", "symbol", "symbols"):
        v = props.get(key)
        for s in v if isinstance(v, list) else [v] if v else []:
            add(s)
    first = re.split(r"[\s_\-–—,:]+", title.strip(), maxsplit=1)[0]
    if first.isupper() and (first in known or len(re.split(r"\s", title.strip())) == 1):
        if first not in STOPWORDS:
            add(first)
    for m in _CASHTAG.finditer(f"{title}\n{body}"):
        add(m.group(1))
    for m in _CAPS.finditer(f"{title}\n{body}"):
        s = m.group(1)
        if s in known and s not in STOPWORDS:
            add(s)
    return found[:MAX_TICKERS_PER_NOTE]


def _skipped(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in SKIP_DIRS or p.startswith(".") for p in parts[:-1]):
        return True
    return rel in SKIP_FILES or rel.startswith(SKIP_PREFIXES)


def owner_notes(root: Path | None, limit: int = MAX_NOTES) -> list[OwnerNote]:
    """Every note the owner wrote (newest first). Empty when there is no vault."""
    if root is None or not root.is_dir():
        return []
    known = _known()
    out: list[OwnerNote] = []
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.endswith(".md"):
                p = Path(dirpath) / name
                try:
                    files.append((p.stat().st_mtime, p))
                except OSError:
                    continue
    files.sort(reverse=True)
    for mtime, p in files:
        rel = p.relative_to(root).as_posix()
        if _skipped(rel):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        props, body = notes.parse(text)
        if props.get("generated") is True:
            continue
        body = body.strip()
        if len(body) < 3:
            continue  # an empty new note
        title = p.stem
        out.append(
            OwnerNote(
                path=rel,
                title=title,
                body=body[:MAX_BODY],
                tickers=tickers_in(title, props, body, known),
                modified=datetime.fromtimestamp(mtime, tz=UTC),
            )
        )
        if len(out) >= limit:
            break
    return out


def notes_about(root: Path | None, ticker: str, limit: int = 3) -> list[OwnerNote]:
    t = ticker.upper().replace("/", "")
    return [n for n in owner_notes(root) if t in n.tickers][:limit]


# ---------- into memory ----------


def _key(path: str, ticker: str | None) -> str:
    return hashlib.sha256(f"{SOURCE_ID}|{path}|{ticker or ''}".encode()).hexdigest()[:24]


def _latest(conn: sqlite3.Connection, story_key: str) -> dict[str, Any] | None:
    root = conn.execute(
        "SELECT root_id FROM records WHERE story_key = ? ORDER BY created_at LIMIT 1",
        (story_key,),
    ).fetchone()
    if not root:
        return None
    row = conn.execute(
        "SELECT id, meta FROM current_records WHERE root_id = ?", (root["root_id"],)
    ).fetchone()
    return dict(row) if row else None


def _record(n: OwnerNote, ticker: str | None, now: datetime) -> memory.NewRecord:
    published = min(n.modified or now, now)
    sector = universe.sector_of(ticker) if ticker else None
    return memory.NewRecord(
        category=CATEGORY,
        title=f"Owner note: {n.title}" + (f" ({ticker})" if ticker else ""),
        body=n.body,
        ticker=ticker,
        sector=None if sector in (None, "", "Unknown") else sector,
        market="us_equities" if ticker else None,
        source_id=SOURCE_ID,
        published_at=published,
        retrieved_at=now,
        evidence="hypothesis",
        story_key=_key(n.path, ticker),
        tags=["owner_note", "obsidian"],
        meta={"path": n.path, "digest": n.digest, "tickers": n.tickers},
    )


def index(conn: sqlite3.Connection, root: Path | None, now: datetime | None = None) -> dict:
    """Bring memory in line with the owner's notes. Returns counts."""
    now = now or utcnow()
    out = {"notes": 0, "added": 0, "updated": 0, "unchanged": 0, "removed": 0}
    if root is None or not root.is_dir():
        return {**out, "skipped": "no vault (ATLAS_VAULT_DIR not set)"}
    ensure_guide(root)
    memory.add_source(conn, SOURCE_ID, "Owner's Obsidian notes", "owner", reliability=0.6)
    seen: set[str] = set()
    found = owner_notes(root)
    out["notes"] = len(found)
    for n in found:
        for ticker in n.tickers or [None]:
            key = _key(n.path, ticker)
            seen.add(key)
            rec = _record(n, ticker, now)
            old = _latest(conn, key)
            if old is None:
                memory.add(conn, rec, now=now)
                out["added"] += 1
                continue
            meta = json.loads(old["meta"] or "{}")
            if meta.get("digest") == n.digest and not meta.get("deleted"):
                out["unchanged"] += 1
                continue
            memory.correct(conn, old["id"], rec, "the owner edited the note", now=now)
            out["updated"] += 1
    # notes (or tickers in a note) that are gone: keep the history, mark it outdated
    rows = conn.execute(
        "SELECT r.id, r.story_key, r.root_id FROM records r WHERE r.category = ?"
        " AND r.version = 1 AND r.story_key IS NOT NULL",
        (CATEGORY,),
    ).fetchall()
    for r in rows:
        if r["story_key"] in seen:
            continue
        cur = conn.execute(
            "SELECT id FROM current_records WHERE root_id = ?", (r["root_id"],)
        ).fetchone()
        if cur and "outdated" not in memory.flags(conn, cur["id"]):
            memory.flag(conn, cur["id"], "outdated", "removed from the owner's notes", now=now)
            out["removed"] += 1
    return out


GUIDE_TEXT = """# How to write notes for the bot

Anything you write in Obsidian becomes part of the bot's memory. Put notes in this folder
(or anywhere else in the vault). The research agents read them every evening, and the Claude
analyst sees your notes about a stock every time the bot wants to trade it.

**Tips**

- Mention a stock as `$NVDA` (or name the note after it, like `NVDA.md`) so the bot links the
  note to that stock.
- Write why: "I think $NVDA's earnings on Feb 25 are a risk, don't hold big into them."
- Lessons work well: "Biotech gap-ups after FDA news faded within a week twice in November."
- Edit or delete a note any time. The bot keeps the old version but uses the newest one.

**What notes can't do**

Notes are advice for the analyst, not commands. They can't place a trade, make a trade bigger,
or turn off a stop or a risk limit. To block a stock completely, use the **Never buy** list in
[[Bot rules]].

The bot also writes its own lessons to `Trading-Brain/07-Learning/Lessons.md` from what
actually happened to its predictions and trades.
"""


def ensure_guide(root: Path) -> str:
    """Create the 'My notes' folder and its short guide once (never overwritten)."""
    return notes.write(root, GUIDE, {"kind": "guide"}, GUIDE_TEXT, once=True)
