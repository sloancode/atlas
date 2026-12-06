"""Research quality: what kind of claim each news story makes, whether it can be checked,
whether a primary source confirms it, whether reports conflict, and how fresh it is (Phase 2-F).

For each stock being researched, the latest news (up to 15 stories in the window) is labelled
once:
  * claim type: fact (a reported event), opinion (a view or forecast), rumor (unnamed sources,
    "in talks"), analysis (commentary on numbers), or unclear;
  * the key claim in a few words and the date the event happened if the text gives one;
  * verifiable or not, and why.
Claude (Haiku, through llm.py and its caps) labels them in one call per stock; without Claude,
keyword rules do it and say so. Two things are always done by code, never by a model:
  * primary-source confirmation: a company filing (SEC) on the same stock within 3 days;
  * freshness: publish time vs retrieval time vs research day, and event date vs publish date
    ("old news re-reported").
Conflicting reports become `contradicts` links between the records. AI output (including these
labels and the system's own research) never counts as an independent source: only news reports
and filings do. Labels are append-only in `record_quality`; the newest label per record is used.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import llm, memory, notes, retrieval
from app.brain.db import iso, utcnow

PROMPT_VERSION = "quality-v1"
CLAIM_TYPES = ("fact", "opinion", "rumor", "analysis", "unclear")
MAX_STORIES = 15
DEFAULT_MAX_PER_DAY = 10  # stocks labelled by Claude per day
CONFIRM_DAYS = 3
STALE_DAYS = 3  # published this long before the research day: not fresh
OLD_EVENT_DAYS = 7  # event this long before publication: old news re-reported
NOTE_PATH = "09-Dashboards/Research quality.md"

RUMOR_WORDS = (
    "reportedly",
    "sources say",
    "people familiar",
    "rumor",
    "rumour",
    "said to be",
    "in talks",
    "considering",
    "weighs ",
    "exploring",
    "could be acquired",
    "takeover interest",
)
OPINION_WORDS = (
    "could ",
    "might ",
    "should ",
    "why ",
    "?",
    "top pick",
    "poised",
    "set to ",
    "buy now",
    "is it time",
    "best stock",
    "opinion",
    "price target",
    "upgrade",
    "downgrade",
    "analyst",
)
ANALYSIS_WORDS = ("margin", "valuation", "guidance implies", "breakdown", "explained", "deep dive")
FACT_WORDS = (
    "reports",
    "reported",
    "announces",
    "announced",
    "files",
    "filed",
    "declares",
    "completes",
    "completed",
    "posts",
    "raises",
    "cuts",
    "beats",
    "misses",
    "acquires",
    "agrees to",
    "recalls",
    "approves",
    "approval",
)
_ISO = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_MON_DAY = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})\b")

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "claim_type": {"type": "string", "enum": list(CLAIM_TYPES)},
                    "key_claim": {"type": "string"},
                    "event_date": {"type": "string"},
                    "verifiable": {"type": "boolean"},
                    "why": {"type": "string"},
                },
                "required": ["id", "claim_type", "key_claim", "event_date", "verifiable", "why"],
                "additionalProperties": False,
            },
        },
        "conflicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "a": {"type": "string"},
                    "b": {"type": "string"},
                    "what": {"type": "string"},
                },
                "required": ["a", "b", "what"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["items", "conflicts"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You check the quality of news stories about one stock for a research system \
(research and paper trading only). For each story give:
- claim_type: "fact" (a reported event that happened, e.g. results, a deal signed, an approval), \
"opinion" (a view, forecast, rating or price target), "rumor" (unnamed sources, talks, \
considering), "analysis" (commentary interpreting numbers), or "unclear".
- key_claim: the central claim in under 15 words.
- event_date: the date the event itself happened as YYYY-MM-DD if the text states or clearly \
implies it, else "".
- verifiable: true if the claim could be checked against a primary source (a filing, a press \
release, an official statement or data release); false for unnamed sources, predictions and \
opinions.
- why: under 15 words.
Then list conflicts: pairs of stories (by id) whose factual claims contradict each other, with \
what conflicts. Different opinions are not conflicts. Use only the text given."""


def max_per_day() -> int:
    try:
        return int(os.environ.get("ATLAS_BRAIN_QUALITY_MAX", "") or DEFAULT_MAX_PER_DAY)
    except ValueError:
        return DEFAULT_MAX_PER_DAY


def rule_label(title: str, body: str = "") -> dict[str, Any]:
    t = f" {title.lower()} "
    if any(w in t for w in RUMOR_WORDS):
        kind, why = "rumor", "attributed to unnamed sources or talks"
    elif any(w in t for w in OPINION_WORDS):
        kind, why = "opinion", "a view, rating or forecast"
    elif any(w in t for w in FACT_WORDS):
        kind, why = "fact", "reports an event"
    elif any(w in t for w in ANALYSIS_WORDS):
        kind, why = "analysis", "commentary on numbers"
    else:
        kind, why = "unclear", "no clear wording"
    return {
        "claim_type": kind,
        "key_claim": title[:120],
        "event_date": "",
        "verifiable": kind in ("fact", "analysis"),
        "why": f"keyword rules: {why}",
    }


def event_date(text: str, published: datetime) -> str | None:
    """A date stated in the text, if any (year assumed from publication)."""
    t = text.lower()
    m = _ISO.search(t)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = _MON_DAY.search(t)
    if m:
        month, day = _MONTHS[m.group(1)[:3]], int(m.group(2))
        if 1 <= day <= 31:
            year = published.year - (1 if month > published.month else 0)
            try:
                return datetime(year, month, day).date().isoformat()
            except ValueError:
                return None
    return None


def _confirming_filing(conn: sqlite3.Connection, rec: dict[str, Any]) -> str | None:
    when = datetime.fromisoformat(rec.get("published_at") or rec["retrieved_at"])
    row = conn.execute(
        "SELECT id, title FROM current_records WHERE category = 'filing' AND ticker = ?"
        " AND COALESCE(published_at, retrieved_at) BETWEEN ? AND ? ORDER BY published_at LIMIT 1",
        (
            rec["ticker"],
            iso(when - timedelta(days=CONFIRM_DAYS)),
            iso(when + timedelta(days=CONFIRM_DAYS)),
        ),
    ).fetchone()
    return row["id"] if row else None


def freshness(rec: dict[str, Any], day: str, ev: str | None) -> tuple[str, dict[str, Any]]:
    pub = datetime.fromisoformat(rec.get("published_at") or rec["retrieved_at"])
    ret = datetime.fromisoformat(rec["retrieved_at"])
    research = datetime.fromisoformat(day + "T23:59:59+00:00")
    lag_h = round((ret - pub).total_seconds() / 3600, 1)
    age_d = round((research - pub).total_seconds() / 86400, 1)
    info = {"retrieve_lag_hours": lag_h, "age_days_at_research": age_d, "event_date": ev}
    if ev:
        gap = (pub.date() - datetime.fromisoformat(ev).date()).days
        info["event_to_publish_days"] = gap
        if gap > OLD_EVENT_DAYS:
            return "old event", info
    if age_d > STALE_DAYS:
        return "stale", info
    return "fresh", info


def _labelled_today(conn: sqlite3.Connection, now: datetime) -> int:
    start = llm._day_start(now)  # noqa: SLF001 - same ET day as the spend caps
    return conn.execute(
        "SELECT COUNT(DISTINCT ticker) FROM record_quality WHERE source = 'claude' AND at >= ?",
        (iso(start),),
    ).fetchone()[0]


def _news(conn, ticker: str, day: str, days: int, until: datetime | None) -> list[dict]:
    end_of_day = datetime.fromisoformat(day + "T23:59:59+00:00")
    end = max(until, end_of_day) if until else end_of_day
    start = end_of_day - timedelta(days=days)
    recs = retrieval.recent(
        conn, retrieval.Filters(ticker=ticker, since=start, until=end), limit=100
    )
    return [r for r in recs if r["category"] == "news"]


def assess_ticker(
    conn: sqlite3.Connection,
    ticker: str,
    day: str,
    claude: llm.Claude | None = None,
    now: datetime | None = None,
    days: int = 10,
) -> dict[str, Any]:
    """Label this stock's unlabelled recent news. Returns what was done."""
    now = now or utcnow()
    ticker = ticker.upper()
    recs = _news(conn, ticker, day, days, now)
    done = {r[0] for r in conn.execute("SELECT DISTINCT record_id FROM record_quality")}
    todo = [r for r in recs if r["id"] not in done][:MAX_STORIES]
    if not todo:
        return {"labelled": 0, "source": None}
    labels: dict[str, dict] = {}
    conflicts: list[dict] = []
    source, model, status = "rules", "rules", "rules"
    if _labelled_today(conn, now) < max_per_day():
        claude = claude or llm.Claude(conn, now=now)
        r = claude.ask(
            "quality",
            "quick",
            INSTRUCTIONS,
            {
                "ticker": ticker,
                "stories": [
                    {
                        "id": x["id"],
                        "title": x["title"],
                        "summary": (x.get("body") or "")[:400],
                        "published": x.get("published_at"),
                    }
                    for x in todo
                ],
            },
            SCHEMA,
            PROMPT_VERSION,
        )
        status = r.status
        if r.ok and r.data:
            ids = {x["id"] for x in todo}
            labels = {i["id"]: i for i in r.data.get("items", []) if i.get("id") in ids}
            conflicts = [
                c
                for c in r.data.get("conflicts", [])
                if c.get("a") in ids and c.get("b") in ids and c["a"] != c["b"]
            ]
            source, model = "claude", r.model
    else:
        status = "quality_limit"
    rows = []
    for x in todo:
        lab = labels.get(x["id"])
        src = source if lab else "rules"
        lab = lab or rule_label(x["title"], x.get("body") or "")
        if lab["claim_type"] not in CLAIM_TYPES:
            lab["claim_type"] = "unclear"
        pub = datetime.fromisoformat(x.get("published_at") or x["retrieved_at"])
        ev = lab.get("event_date") or event_date(f"{x['title']} {x.get('body') or ''}", pub)
        if ev and not _ISO.fullmatch(ev):
            ev = None
        fresh, info = freshness(x, day, ev)
        rows.append(
            (
                iso(now),
                x["id"],
                ticker,
                src,
                model if src == "claude" else "rules",
                PROMPT_VERSION if src == "claude" else "rules-v1",
                lab["claim_type"],
                str(lab.get("key_claim") or "")[:200],
                ev,
                int(bool(lab.get("verifiable"))),
                _confirming_filing(conn, x),
                memory.coverage(conn, x["id"]),
                fresh,
                json.dumps({**info, "why": str(lab.get("why") or "")[:200]}),
            )
        )
    with conn:
        conn.executemany(
            "INSERT INTO record_quality (at, record_id, ticker, source, model, prompt_version,"
            " claim_type, key_claim, event_date, verifiable, confirmed_by, outlets, freshness,"
            " detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    for c in conflicts:
        memory.link(conn, c["a"], c["b"], "contradicts", now)
    return {
        "labelled": len(rows),
        "source": source,
        "status": status,
        "conflicts": len(conflicts),
    }


def latest(conn: sqlite3.Connection, record_ids: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(record_ids), 500):
        chunk = record_ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT * FROM record_quality WHERE record_id IN ({marks}) ORDER BY id",  # noqa: S608
            chunk,
        ):
            out[r["record_id"]] = {**dict(r), "detail": json.loads(r["detail"] or "{}")}
    return out


def conflicts_among(conn: sqlite3.Connection, record_ids: list[str]) -> list[tuple[str, str]]:
    if not record_ids:
        return []
    marks = ",".join("?" * len(record_ids))
    return [
        (r[0], r[1])
        for r in conn.execute(
            f"SELECT from_id, to_id FROM record_links WHERE relation = 'contradicts'"  # noqa: S608
            f" AND from_id IN ({marks}) AND to_id IN ({marks})",
            [*record_ids, *record_ids],
        )
    ]


def summarize(conn: sqlite3.Connection, recs: list[dict[str, Any]]) -> dict[str, Any]:
    """Quality of a set of news records (the ones an agent is about to use)."""
    news = [r for r in recs if r["category"] == "news"]
    q = latest(conn, [r["id"] for r in news])
    by_type: dict[str, int] = {}
    for x in q.values():
        by_type[x["claim_type"]] = by_type.get(x["claim_type"], 0) + 1
    titles = {r["id"]: r["title"] for r in news}
    pairs = conflicts_among(conn, list(titles))
    return {
        "news": len(news),
        "labelled": len(q),
        "by_type": by_type,
        "confirmed_by_filing": sum(1 for x in q.values() if x["confirmed_by"]),
        "unverifiable": sum(1 for x in q.values() if not x["verifiable"]),
        "stale": sum(1 for x in q.values() if x["freshness"] == "stale"),
        "old_events": sum(1 for x in q.values() if x["freshness"] == "old event"),
        "conflicts": [(titles[a], titles[b]) for a, b in pairs],
        "labels": q,
        "labelled_by": sorted({x["source"] for x in q.values()}),
    }


# ---------- dashboard ----------


def report(conn: sqlite3.Connection, now: datetime, days: int = 30) -> dict[str, Any]:
    since = iso(now - timedelta(days=days))
    rows = conn.execute(
        "SELECT q.*, r.source_id FROM record_quality q JOIN records r ON r.id = q.record_id"
        " WHERE q.at >= ? AND q.id IN (SELECT MAX(id) FROM record_quality GROUP BY record_id)",
        (since,),
    ).fetchall()
    n = len(rows)
    by_type: dict[str, int] = {}
    by_source: dict[str, dict[str, int]] = {}
    lags = []
    for r in rows:
        by_type[r["claim_type"]] = by_type.get(r["claim_type"], 0) + 1
        s = by_source.setdefault(
            r["source_id"] or "unknown", {"n": 0, "fact": 0, "unverifiable": 0}
        )
        s["n"] += 1
        s["fact"] += int(r["claim_type"] == "fact")
        s["unverifiable"] += int(not r["verifiable"])
        lag = json.loads(r["detail"] or "{}").get("retrieve_lag_hours")
        if lag is not None:
            lags.append(lag)
    lags.sort()
    conflicts = conn.execute(
        "SELECT COUNT(*) FROM record_links WHERE relation = 'contradicts' AND created_at >= ?",
        (since,),
    ).fetchone()[0]
    return {
        "days": days,
        "labelled": n,
        "by_claude": sum(1 for r in rows if r["source"] == "claude"),
        "by_type": by_type,
        "confirmed_by_filing": sum(1 for r in rows if r["confirmed_by"]),
        "unverifiable": sum(1 for r in rows if not r["verifiable"]),
        "stale": sum(1 for r in rows if r["freshness"] == "stale"),
        "old_events": sum(1 for r in rows if r["freshness"] == "old event"),
        "conflicts": conflicts,
        "median_retrieve_lag_hours": lags[len(lags) // 2] if lags else None,
        "by_source": by_source,
    }


def _pct(a: int, n: int) -> str:
    return f"{a} ({a / n * 100:.0f}%)" if n else "0"


def write_dashboard(vault: Path, conn: sqlite3.Connection, now: datetime | None = None) -> str:
    now = now or utcnow()
    rep = report(conn, now)
    n = rep["labelled"]
    lines = [
        "# Research quality",
        "",
        f"Last {rep['days']} days of news labels (newest label per story), from `record_quality`.",
        "Model labels are aids, not sources: only filings and news reports count as evidence.",
        "",
    ]
    if not n:
        lines.append("No news labelled yet. Stories are labelled when a stock is researched.")
    else:
        lines += [
            f"- Stories labelled: {n} ({rep['by_claude']} by Claude, "
            f"{n - rep['by_claude']} by rules)",
            "- Claim types: "
            + ", ".join(f"{k} {_pct(v, n)}" for k, v in sorted(rep["by_type"].items())),
            f"- Confirmed by a company filing within {CONFIRM_DAYS} days: "
            f"{_pct(rep['confirmed_by_filing'], n)}",
            f"- Can't be verified: {_pct(rep['unverifiable'], n)}",
            f"- Stale when researched (>{STALE_DAYS} days): {_pct(rep['stale'], n)}; "
            f"old events re-reported: {_pct(rep['old_events'], n)}",
            f"- Conflicting report pairs found: {rep['conflicts']}",
            f"- Median time from publication to retrieval: {rep['median_retrieve_lag_hours']} h",
            "",
            "| Source | Stories | Facts | Unverifiable |",
            "|---|---|---|---|",
        ]
        for s, v in sorted(rep["by_source"].items(), key=lambda kv: -kv[1]["n"]):
            lines.append(
                f"| {s} | {v['n']} | {_pct(v['fact'], v['n'])} | "
                f"{_pct(v['unverifiable'], v['n'])} |"
            )
    notes.write(
        vault, NOTE_PATH, {"kind": "dashboard", "updated": iso(now)}, "\n".join(lines) + "\n"
    )
    return NOTE_PATH
