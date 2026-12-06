"""SEC EDGAR: company numbers as filed, filing events, and insider trades. Free, no key.

The SEC requires a User-Agent with a name and email: ATLAS_BRAIN_SEC_USER_AGENT (research
only; the trading bot's own SEC_USER_AGENT is separate, so setting this can't change trading).
Without it every SEC step reports "unavailable". The SEC allows 10 requests a second; this
module stays well under that (one request every 0.25 s) and caches answers.

    fundamentals   XBRL company facts: revenue, earnings, cash flow, debt, equity, shares.
                   Each value keeps its `filed` date, so research can ask "what was known
                   on day X" (point in time) instead of using later restated numbers.
    filings        recent 8-K / 10-Q / 10-K filings as memory records (evidence "verified":
                   the company's own filing); 8-K item 2.02 = an earnings release.
    insider        Form 4 trades: who, role, buy or sell (code P / S), shares, price.

Remote XML is read with small regexes for the few fields needed; it never reaches an XML
parser, and nothing in a filing is ever followed as an instruction.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from app.brain import memory
from app.brain.db import iso, utcnow
from app.brain.fetch import Fetcher, FetchError

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SUBMISSIONS_PAGE = "https://data.sec.gov/submissions/{name}"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
FILING_INDEX = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"

CONCEPTS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "GrossProfit",
    "OperatingIncomeLoss",
    "NetIncomeLoss",
    "EarningsPerShareDiluted",
    "NetCashProvidedByUsedInOperatingActivities",
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "CashAndCashEquivalentsAtCarryingValue",
    "LongTermDebtNoncurrent",
    "LongTermDebt",
    "StockholdersEquity",
    "WeightedAverageNumberOfDilutedSharesOutstanding",
)
FORMS_AS_EVENTS = ("8-K", "10-Q", "10-K", "6-K", "20-F")
ROLE_ORDER = ("CEO", "CFO", "Officer", "Director", "10% owner", "Other")


class SecUnavailable(RuntimeError):
    pass


def user_agent() -> str:
    ua = os.environ.get("ATLAS_BRAIN_SEC_USER_AGENT", "").strip()
    if not ua or "@" not in ua:
        raise SecUnavailable(
            "SEC data unavailable: set ATLAS_BRAIN_SEC_USER_AGENT to 'Your Name you@email'"
        )
    return ua


def fetcher(conn: sqlite3.Connection, **kw) -> Fetcher:
    return Fetcher(conn, "sec", user_agent=user_agent(), min_interval=0.25, **kw)


def register_source(conn: sqlite3.Connection) -> None:
    memory.add_source(
        conn, "sec_edgar", "SEC EDGAR", "filing", url="https://www.sec.gov/edgar", reliability=0.95
    )


def ticker_map(f: Fetcher) -> dict[str, int]:
    """{"AAPL": 320193, ...}. Alpaca writes BRK.B; the SEC writes BRK-B: both are mapped."""
    data = json.loads(f.text(TICKERS_URL, ttl=7 * 86400))
    out: dict[str, int] = {}
    for row in data.values():
        t = str(row.get("ticker", "")).upper()
        if t and row.get("cik_str"):
            out[t] = int(row["cik_str"])
            out[t.replace("-", ".")] = int(row["cik_str"])
    return out


# ---------- fundamentals ----------


def parse_facts(data: dict, ticker: str, now: datetime) -> list[tuple]:
    cik = int(data.get("cik") or 0)
    gaap = (data.get("facts") or {}).get("us-gaap") or {}
    rows = []
    for concept in CONCEPTS:
        units = (gaap.get(concept) or {}).get("units") or {}
        for unit, items in units.items():
            for it in items:
                try:
                    val = float(it["val"])
                    end, filed, accn, form = it["end"], it["filed"], it["accn"], it["form"]
                    date.fromisoformat(end)
                    date.fromisoformat(filed)
                except (KeyError, TypeError, ValueError):
                    continue
                rows.append(
                    (
                        cik,
                        ticker.upper(),
                        concept,
                        unit,
                        it.get("start"),
                        end,
                        it.get("fy"),
                        it.get("fp"),
                        form,
                        filed,
                        accn,
                        val,
                        iso(now),
                    )
                )
    return rows


def update_fundamentals(
    conn: sqlite3.Connection,
    f: Fetcher,
    tickers: Iterable[str],
    now: datetime | None = None,
    progress=None,
) -> dict[str, Any]:
    now = now or utcnow()
    cmap = ticker_map(f)
    added, errors, missing = 0, [], []
    tickers = list(tickers)
    for n_done, t in enumerate(tickers):
        if progress and n_done and n_done % 50 == 0:
            progress(f"  {n_done}/{len(tickers)} companies")
        cik = cmap.get(t.upper())
        if not cik:
            missing.append(t)
            continue
        if _checked_recently(conn, f"facts_checked:{t.upper()}", now, FACTS_EVERY):
            continue
        try:
            data = json.loads(f.text(FACTS_URL.format(cik=cik), ttl=7 * 86400))
        except (FetchError, ValueError) as exc:
            errors.append(f"{t}: {exc}")
            if "not responding" in str(exc):
                break
            continue
        rows = parse_facts(data, t, now)
        before = conn.total_changes
        with conn:
            conn.executemany(
                "INSERT OR IGNORE INTO fundamentals (cik, ticker, concept, unit, period_start,"
                " period_end, fiscal_year, fiscal_period, form, filed, accession, value,"
                " fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
        added += conn.total_changes - before
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (key, fetched_at, value) VALUES (?, ?, ?)",
                (f"facts_checked:{t.upper()}", iso(now), "1"),
            )
    return {"added": added, "errors": errors[:20], "not_at_sec": missing}


FACTS_EVERY = timedelta(days=7)  # company numbers change at most quarterly


def _checked_recently(conn: sqlite3.Connection, key: str, now: datetime, every: timedelta) -> bool:
    row = conn.execute("SELECT fetched_at FROM cache WHERE key = ?", (key,)).fetchone()
    if not row:
        return False
    return now - datetime.fromisoformat(row[0]) < every


def known_on(
    conn: sqlite3.Connection, ticker: str, concept: str, day: str, quarterly: bool = True
) -> list[dict[str, Any]]:
    """Values of a concept that had been FILED by `day` (point in time), newest period first.
    For each period only the latest filing known on that day counts (restatements later
    than `day` are ignored)."""
    dur = "AND fiscal_period != 'FY'" if quarterly else "AND fiscal_period = 'FY'"
    rows = conn.execute(
        f"SELECT period_start, period_end, fiscal_period, form, filed, value, unit "  # noqa: S608
        f"FROM fundamentals WHERE ticker = ? AND concept = ? AND filed <= ? {dur} "
        f"ORDER BY period_end DESC, filed DESC",
        (ticker.upper(), concept, day),
    ).fetchall()
    seen, out = set(), []
    for r in rows:
        key = (r["period_start"], r["period_end"])
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(r))
    return out


# ---------- filings as memory records ----------


def _known(conn: sqlite3.Connection, ticker: str, concept: str, day: str) -> list[dict[str, Any]]:
    """Every period of a concept filed by `day`, the latest filing per period (any form)."""
    rows = conn.execute(
        "SELECT period_start, period_end, fiscal_period, form, filed, value, unit "
        "FROM fundamentals WHERE ticker = ? AND concept = ? AND filed <= ? "
        "ORDER BY period_end DESC, filed DESC",
        (ticker.upper(), concept, day),
    ).fetchall()
    seen, out = set(), []
    for r in rows:
        key = (r["period_start"], r["period_end"])
        if key not in seen:
            seen.add(key)
            out.append(dict(r))
    return out


def _days(r: dict[str, Any]) -> int:
    return (date.fromisoformat(r["period_end"]) - date.fromisoformat(r["period_start"])).days


def quarters(conn: sqlite3.Connection, ticker: str, concept: str, day: str) -> list[dict[str, Any]]:
    """Three-month values known on `day`, newest first.

    Filings often state only year-to-date amounts (cash flow in a 10-Q covers 6 or 9 months;
    a 10-K covers the year), so a missing quarter is derived from two cumulative periods that
    start on the same day: 9 months minus 6 months, the year minus 9 months. Those are marked
    derived=True and carry the later filing's date."""
    known = [r for r in _known(conn, ticker, concept, day) if r.get("period_start")]
    out = {r["period_end"]: dict(r, derived=False) for r in known if 80 <= _days(r) <= 100}
    by_start: dict[str, list[dict[str, Any]]] = {}
    for r in known:
        by_start.setdefault(r["period_start"], []).append(r)
    for rows in by_start.values():
        rows.sort(key=lambda r: r["period_end"])
        for prev, cur in zip(rows, rows[1:], strict=False):
            if cur["period_end"] in out or not 80 <= _days(cur) - _days(prev) <= 100:
                continue
            start = date.fromisoformat(prev["period_end"]) + timedelta(days=1)
            out[cur["period_end"]] = dict(
                cur,
                period_start=start.isoformat(),
                value=cur["value"] - prev["value"],
                filed=max(cur["filed"], prev["filed"]),
                derived=True,
            )
    return sorted(out.values(), key=lambda r: r["period_end"], reverse=True)


SUE_CONCEPT = "EarningsPerShareDiluted"
SUE_MIN_HISTORY = 4  # past year-over-year changes needed to judge how unusual this one is


def _yoy_changes(rows: list[dict[str, Any]]) -> list[float]:
    """Per quarter (newest first): value minus the same quarter a year earlier."""
    out = []
    for i, r in enumerate(rows):
        end = date.fromisoformat(r["period_end"])
        prior = next(
            (
                x
                for x in rows[i + 1 :]
                if abs((end - date.fromisoformat(x["period_end"])).days - 364) < 20
            ),
            None,
        )
        if prior is None:
            break
        out.append(r["value"] - prior["value"])
    return out


def surprise(rows: list[dict[str, Any]]) -> float | None:
    """Standardized unexpected earnings (SUE) for the newest quarter in `rows` (newest first):
    its change vs the same quarter a year earlier, divided by how much those yearly changes
    usually vary (standard deviation of the previous up to 8). None without enough history."""
    ch = _yoy_changes(rows)
    if len(ch) < SUE_MIN_HISTORY + 1:
        return None
    past = ch[1:9]
    mean = sum(past) / len(past)
    sd = (sum((x - mean) ** 2 for x in past) / (len(past) - 1)) ** 0.5
    if sd <= 0:
        return None
    return ch[0] / sd


def sue_events(
    conn: sqlite3.Connection, tickers: Iterable[str] | None = None
) -> dict[str, dict[str, float]]:
    """{filing day: {ticker: SUE}} for each 10-Q/10-K that reported a new quarter's diluted
    EPS. Point in time: each SUE uses only numbers filed by that day. The XBRL filing often
    comes after the earnings press release, so a strategy using this trades later than PEAD."""
    if tickers is None:
        tickers = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT ticker FROM fundamentals WHERE concept = ?", (SUE_CONCEPT,)
            )
        ]
    out: dict[str, dict[str, float]] = {}
    for t in tickers:
        days = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT filed FROM fundamentals WHERE ticker = ? AND concept = ?"
                " AND form IN ('10-Q', '10-K', '10-Q/A', '10-K/A') ORDER BY filed",
                (t.upper(), SUE_CONCEPT),
            )
        ]
        for d in days:
            rows = quarters(conn, t, SUE_CONCEPT, d)
            if not rows or rows[0]["filed"] != d:
                continue  # nothing new that day (a restatement of older periods)
            s = surprise(rows)
            if s is not None:
                out.setdefault(d, {})[t.upper()] = round(s, 3)
    return out


def ttm(rows: list[dict[str, Any]]) -> float | None:
    """Sum of the latest four consecutive quarters (from `quarters`), else None."""
    if len(rows) < 4:
        return None
    four = rows[:4]
    span = (
        date.fromisoformat(four[0]["period_end"]) - date.fromisoformat(four[-1]["period_start"])
    ).days
    return sum(r["value"] for r in four) if 350 <= span <= 380 else None


def latest_instant(
    conn: sqlite3.Connection, ticker: str, concept: str, day: str
) -> dict[str, Any] | None:
    """Most recent balance-sheet value (no period start) known on `day`."""
    rows = [r for r in _known(conn, ticker, concept, day) if not r.get("period_start")]
    return rows[0] if rows else None


def recent_filings(sub: dict) -> list[dict[str, Any]]:
    """Rows of a submissions file: its "recent" block, or a whole older page (same columns)."""
    rec = ((sub.get("filings") or {}).get("recent")) or sub
    keys = ("accessionNumber", "filingDate", "form", "primaryDocument", "items", "reportDate")
    cols = [rec.get(k) or [] for k in keys]
    n = min(len(c) for c in cols[:4]) if all(cols[:4]) else 0
    out = []
    for i in range(n):
        out.append({k: (c[i] if i < len(c) else "") for k, c in zip(keys, cols, strict=False)})
    return out


def update_filings(
    conn: sqlite3.Connection,
    f: Fetcher,
    tickers: Iterable[str],
    days: int = 30,
    now: datetime | None = None,
    progress=None,
) -> dict[str, Any]:
    """New 8-K/10-Q/10-K filings (last `days`) as records; Form 4 trades into insider_trades."""
    now = now or utcnow()
    register_source(conn)
    cmap = ticker_map(f)
    since = (now - timedelta(days=days)).date().isoformat()
    new_records, insider_rows, errors = 0, 0, []
    tickers = list(tickers)
    for n_done, t in enumerate(tickers):
        if progress and n_done and n_done % 50 == 0:
            progress(f"  {n_done}/{len(tickers)} companies")
        cik = cmap.get(t.upper())
        if not cik:
            continue
        try:
            sub = json.loads(f.text(SUBMISSIONS_URL.format(cik=cik), ttl=12 * 3600))
        except (FetchError, ValueError) as exc:
            errors.append(f"{t}: {exc}")
            if "not responding" in str(exc):
                break
            continue
        for fl in recent_filings(sub):
            if fl["filingDate"] < since:
                continue
            acc = fl["accessionNumber"].replace("-", "")
            if fl["form"] in FORMS_AS_EVENTS:
                new_records += _filing_record(conn, t, cik, fl, acc, now)
            elif fl["form"] == "4":
                insider_rows += _form4(conn, f, t, cik, fl, acc, now, errors)
    return {"new_records": new_records, "insider_rows": insider_rows, "errors": errors[:20]}


def backfill_earnings(
    conn: sqlite3.Connection,
    f: Fetcher,
    tickers: Iterable[str],
    years: int = 10,
    now: datetime | None = None,
    progress=None,
) -> dict[str, Any]:
    """One-time: past earnings releases (8-K item 2.02) for the last `years`, from each
    company's full SEC filing list (the "recent" block plus older pages). Only earnings
    8-Ks are stored; a filing already stored is skipped. Safe to run again."""
    now = now or utcnow()
    register_source(conn)
    cmap = ticker_map(f)
    since = (now - timedelta(days=365 * years)).date().isoformat()
    added, companies, errors = 0, 0, []
    tickers = list(tickers)
    for n_done, t in enumerate(tickers):
        if progress and n_done and n_done % 50 == 0:
            progress(f"  {n_done}/{len(tickers)} companies")
        cik = cmap.get(t.upper())
        if not cik:
            continue
        try:
            sub = json.loads(f.text(SUBMISSIONS_URL.format(cik=cik), ttl=12 * 3600))
            rows = recent_filings(sub)
            for page in (sub.get("filings") or {}).get("files") or []:
                if str(page.get("filingTo", "9999")) < since or not page.get("name"):
                    continue
                older = json.loads(
                    f.text(SUBMISSIONS_PAGE.format(name=page["name"]), ttl=30 * 86400)
                )
                rows += recent_filings(older)
        except (FetchError, ValueError) as exc:
            errors.append(f"{t}: {exc}")
            if "not responding" in str(exc):
                break
            continue
        companies += 1
        for fl in rows:
            if (
                fl["form"] == "8-K"
                and fl["filingDate"] >= since
                and "2.02" in str(fl.get("items") or "")
            ):
                added += _filing_record(
                    conn, t, cik, fl, fl["accessionNumber"].replace("-", ""), now
                )
    return {"earnings_added": added, "companies": companies, "errors": errors[:20]}


def _filing_record(conn, ticker: str, cik: int, fl: dict, acc: str, now: datetime) -> int:
    items = str(fl.get("items") or "")
    is_earnings = fl["form"] == "8-K" and "2.02" in items
    title = f"{ticker} filed {fl['form']}" + (f" (items {items})" if items else "")
    if is_earnings:
        title += ": earnings release"
    published = datetime.fromisoformat(fl["filingDate"] + "T21:00:00+00:00")
    rec = memory.NewRecord(
        category="filing",
        title=title,
        ticker=ticker,
        market="us_equities",
        event_type="earnings" if is_earnings else fl["form"].lower(),
        source_id="sec_edgar",
        source_url=FILING_INDEX.format(cik=cik, acc=acc),
        published_at=min(published, now),
        retrieved_at=now,
        evidence="verified",
        story_key=f"sec:{acc}:{ticker.upper()}",
        tags=["filing", fl["form"]],
        meta={
            "accession": fl["accessionNumber"],
            "items": items,
            "report_date": fl.get("reportDate"),
            "time_note": "filing day only; time unknown",
        },
    )
    _, created = memory.add(conn, rec, now=now)
    return int(created)


# ---------- Form 4 ----------

_TXN = re.compile(r"<nonDerivativeTransaction>(.*?)</nonDerivativeTransaction>", re.S)


def _val(block: str, *path: str) -> str:
    for tag in path:
        m = re.search(rf"<{tag}>(.*?)</{tag}>", block, re.S)
        if not m:
            return ""
        block = m.group(1)
    v = re.search(r"<value>(.*?)</value>", block, re.S)
    return (v.group(1) if v else block).strip()


def _role(xml: str) -> str:
    title = _val(xml, "reportingOwnerRelationship", "officerTitle").upper()
    if "CHIEF EXECUTIVE" in title or re.search(r"\bCEO\b", title):
        return "CEO"
    if "CHIEF FINANCIAL" in title or re.search(r"\bCFO\b", title):
        return "CFO"
    rel = re.search(r"<reportingOwnerRelationship>(.*?)</reportingOwnerRelationship>", xml, re.S)
    rel_text = rel.group(1) if rel else ""

    def flag(tag: str) -> bool:
        m = re.search(rf"<{tag}>\s*(1|true)\s*</{tag}>", rel_text, re.I)
        return bool(m)

    if flag("isOfficer"):
        return "Officer"
    if flag("isDirector"):
        return "Director"
    if flag("isTenPercentOwner"):
        return "10% owner"
    return "Other"


def parse_form4(xml: str) -> list[dict[str, Any]]:
    """Non-derivative transactions: owner, role, date, code, shares, price, acquired."""
    if "<ownershipDocument" not in xml[:5000]:
        raise FetchError("not a Form 4 document")
    owner = re.sub(r"<[^>]+>", "", _val(xml, "reportingOwner", "rptOwnerName"))[:120]
    role = _role(xml)
    out = []
    for i, block in enumerate(_TXN.findall(xml)):
        try:
            shares = float(_val(block, "transactionAmounts", "transactionShares"))
            day = _val(block, "transactionDate")[:10]
            date.fromisoformat(day)
        except ValueError:
            continue
        price_raw = _val(block, "transactionAmounts", "transactionPricePerShare")
        try:
            price = float(price_raw) if price_raw else None
        except ValueError:
            price = None
        code = _val(block, "transactionCoding", "transactionCode")[:2]
        ad = _val(block, "transactionAmounts", "transactionAcquiredDisposedCode")
        out.append(
            {
                "line": i,
                "owner": owner or "unknown",
                "role": role,
                "date": day,
                "code": code or "?",
                "shares": shares,
                "price": price,
                "acquired": 1 if ad == "A" else 0,
            }
        )
    return out


def _form4(
    conn, f: Fetcher, ticker: str, cik: int, fl: dict, acc: str, now: datetime, errors: list[str]
) -> int:
    if conn.execute(
        "SELECT 1 FROM insider_trades WHERE accession = ? LIMIT 1", (fl["accessionNumber"],)
    ).fetchone():
        return 0
    doc = str(fl.get("primaryDocument") or "")
    doc = doc.split("/")[-1]  # "xslF345X05/form4.xml" is the styled view; the raw XML is form4.xml
    if not doc.endswith(".xml"):
        return 0
    url = ARCHIVE_URL.format(cik=cik, acc=acc, doc=doc)
    try:
        txns = parse_form4(f.text(url, ttl=30 * 86400))
    except FetchError as exc:
        errors.append(f"{ticker} form 4: {exc}")
        return 0
    rows = [
        (
            fl["accessionNumber"],
            t["line"],
            ticker.upper(),
            t["owner"],
            t["role"],
            t["date"],
            t["code"],
            t["shares"],
            t["price"],
            t["acquired"],
            fl["filingDate"],
            url,
            iso(now),
        )
        for t in txns
    ]
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO insider_trades (accession, line, ticker, owner, role,"
            " trade_date, code, shares, price, acquired, filed, url, fetched_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


def insider_summary(
    conn: sqlite3.Connection, ticker: str, day: str, days: int = 90
) -> dict[str, Any]:
    """Open-market buys (P) and sales (S) FILED in the `days` before `day` (point in time)."""
    start = (date.fromisoformat(day) - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT code, COUNT(DISTINCT owner) AS people, SUM(shares * COALESCE(price, 0)) AS usd"
        " FROM insider_trades WHERE ticker = ? AND filed > ? AND filed <= ? AND code IN ('P','S')"
        " GROUP BY code",
        (ticker.upper(), start, day),
    ).fetchall()
    by = {r["code"]: dict(r) for r in rows}
    return {
        "buyers": (by.get("P") or {}).get("people", 0),
        "buy_usd": round((by.get("P") or {}).get("usd") or 0.0, 2),
        "sellers": (by.get("S") or {}).get("people", 0),
        "sell_usd": round((by.get("S") or {}).get("usd") or 0.0, 2),
        "window_days": days,
        "note": "open-market trades only (codes P and S); awards and option exercises excluded",
    }
