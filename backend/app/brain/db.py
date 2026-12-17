"""The Trading Brain's SQLite database: schema, append-only rules and backups.

History is never rewritten. Every table that holds research, predictions, trade theses,
outcomes or test results refuses UPDATE and DELETE (SQLite triggers). A correction is a new
row that points at the row it supersedes; a stale record gets a new flag row. The only rows
that may change are cache rows (`cache` table), which hold no research.

All timestamps are stored as UTC ISO-8601 strings ("2026-12-06T17:30:00+00:00").
"""

from __future__ import annotations

import gzip
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 13

# Tables whose rows may never be changed or deleted once written.
APPEND_ONLY = (
    "sources",
    "records",
    "record_sources",
    "record_links",
    "record_flags",
    "predictions",
    "prediction_outcomes",
    "proposals",
    "trade_events",
    "risk_checks",
    "strategy_versions",
    "backtests",
    "activity_log",
    "api_usage",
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

SCHEMA = """
-- Where information came from. reliability: 0..1, set by hand or by the source evaluator.
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,  -- market_data | news | filing | macro | breadth | derived | human
    url TEXT,
    reliability REAL NOT NULL DEFAULT 0.5 CHECK (reliability BETWEEN 0 AND 1),
    created_at TEXT NOT NULL
);

-- One memory record = one versioned fact, finding, summary or hypothesis.
-- root_id groups all versions; version 1 has supersedes NULL.
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    supersedes TEXT REFERENCES records(id),
    created_at TEXT NOT NULL,
    category TEXT NOT NULL,          -- news | filing | research | regime | lesson | note | ...
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    ticker TEXT,                     -- or NULL for market-wide records
    market TEXT,                     -- us_equities | macro | crypto | ...
    sector TEXT,
    event_type TEXT,                 -- earnings | guidance | m&a | fed | cpi | ...
    strategy TEXT,
    regime TEXT,
    source_id TEXT REFERENCES sources(id),
    source_url TEXT,
    published_at TEXT,               -- when the source published it (NULL if unknown)
    retrieved_at TEXT NOT NULL,      -- when the bot read it
    evidence TEXT NOT NULL CHECK (evidence IN ('verified','reported','derived','hypothesis')),
    confidence REAL CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    story_key TEXT,                  -- same underlying story -> same key (dedupe)
    tags TEXT NOT NULL DEFAULT '[]', -- JSON list
    meta TEXT NOT NULL DEFAULT '{}', -- JSON object
    UNIQUE (root_id, version)
);
CREATE INDEX IF NOT EXISTS records_ticker ON records(ticker, published_at);
CREATE INDEX IF NOT EXISTS records_category ON records(category, created_at);
CREATE INDEX IF NOT EXISTS records_story ON records(story_key);
CREATE INDEX IF NOT EXISTS records_root ON records(root_id, version);

-- Extra outlets that covered the same story. They are NOT extra evidence.
CREATE TABLE IF NOT EXISTS record_sources (
    id INTEGER PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES records(id),
    source_id TEXT REFERENCES sources(id),
    url TEXT,
    published_at TEXT,
    retrieved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS record_links (
    id INTEGER PRIMARY KEY,
    from_id TEXT NOT NULL REFERENCES records(id),
    to_id TEXT NOT NULL REFERENCES records(id),
    relation TEXT NOT NULL,          -- related | supports | contradicts | derived_from | ...
    created_at TEXT NOT NULL
);

-- Flags are added, never removed: outdated | disputed | duplicate | cleared
CREATE TABLE IF NOT EXISTS record_flags (
    id INTEGER PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES records(id),
    flag TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Latest version of every record, with when the first version was written.
CREATE VIEW IF NOT EXISTS current_records AS
SELECT r.*,
       (SELECT MIN(created_at) FROM records f WHERE f.root_id = r.root_id) AS first_created_at,
       r.created_at AS last_updated_at
FROM records r
WHERE r.version = (SELECT MAX(version) FROM records v WHERE v.root_id = r.root_id);

-- Keyword search (BM25). Filled by trigger; records never change, so insert is enough.
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    title, body, tags, content='records', content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS records_fts_insert AFTER INSERT ON records BEGIN
    INSERT INTO records_fts(rowid, title, body, tags)
    VALUES (new.rowid, new.title, new.body, new.tags);
END;

-- A prediction: a measurable claim with a fixed horizon, written before the outcome.
CREATE TABLE IF NOT EXISTS predictions (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    record_id TEXT REFERENCES records(id),
    proposal_id TEXT REFERENCES proposals(id),
    ticker TEXT,
    statement TEXT NOT NULL,
    metric TEXT NOT NULL,            -- e.g. return_pct, close_above, max_drawdown_pct
    direction TEXT NOT NULL,         -- above | below
    threshold REAL NOT NULL,
    horizon_days INTEGER NOT NULL CHECK (horizon_days > 0),
    due_at TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    reference_price REAL,
    reference_at TEXT,
    model_version TEXT NOT NULL,
    data_timestamp TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prediction_outcomes (
    id INTEGER PRIMARY KEY,
    prediction_id TEXT NOT NULL REFERENCES predictions(id),
    scored_at TEXT NOT NULL,
    actual REAL,
    hit INTEGER CHECK (hit IN (0, 1)),  -- NULL = could not be scored (missing data)
    note TEXT NOT NULL DEFAULT ''
);

-- A trade proposal (thesis), accepted or rejected, recorded before its outcome is known.
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('long', 'short')),
    strategy TEXT NOT NULL,
    strategy_version TEXT,
    regime TEXT,
    price REAL NOT NULL,
    price_at TEXT NOT NULL,
    entry TEXT NOT NULL,             -- JSON: entry conditions
    exit TEXT NOT NULL,              -- JSON: exit conditions
    invalidation TEXT NOT NULL,
    hold_days INTEGER,
    confidence REAL CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    evidence_for TEXT NOT NULL DEFAULT '[]',
    evidence_against TEXT NOT NULL DEFAULT '[]',
    catalysts TEXT NOT NULL DEFAULT '[]',
    risks TEXT NOT NULL DEFAULT '[]',
    comparisons TEXT NOT NULL DEFAULT '[]',
    sources TEXT NOT NULL DEFAULT '[]',
    verdict TEXT NOT NULL CHECK (verdict IN
        ('strong_candidate','watchlist','insufficient_evidence','rejected')),
    model_version TEXT NOT NULL,
    data_timestamp TEXT NOT NULL
);
-- Simulated paper-trade life of a proposal: open, close, note. Never real orders.
CREATE TABLE IF NOT EXISTS trade_events (
    id INTEGER PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('open', 'close', 'note')),
    price REAL,
    qty REAL,
    fees REAL,
    slippage REAL,
    detail TEXT NOT NULL DEFAULT '{}'  -- JSON: mfe, mae, thesis_valid, followed_plan, lesson
);

CREATE TABLE IF NOT EXISTS risk_checks (
    id INTEGER PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    created_at TEXT NOT NULL,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    reasons TEXT NOT NULL DEFAULT '[]',
    limits TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS strategy_versions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,            -- research | validated | rejected | approved
    approved_by TEXT,                -- a person, for approved versions
    UNIQUE (name, version)
);

CREATE TABLE IF NOT EXISTS backtests (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    strategy_version_id TEXT REFERENCES strategy_versions(id),
    config TEXT NOT NULL,            -- JSON: full configuration, so the run can be repeated
    data_start TEXT NOT NULL,
    data_end TEXT NOT NULL,
    split TEXT NOT NULL,             -- train | validation | test | walk_forward | full
    metrics TEXT NOT NULL,           -- JSON
    code_version TEXT,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    agent TEXT NOT NULL,
    level TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 1,
    ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
    cost_usd REAL NOT NULL DEFAULT 0
);

-- The only table rows may be replaced in: short-lived downloads (prices, feeds).
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    value TEXT NOT NULL
);
"""


# Schema v2 (phase 5): market data, macro series, SEC company facts and insider trades.
# daily_bars and macro_series are re-downloadable market data, not research: rows may be
# replaced (split adjustments change old prices). fundamentals and insider_trades are facts as
# filed with the SEC, so they are append-only; an amended filing is a new row.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS daily_bars (
    symbol TEXT NOT NULL,
    day TEXT NOT NULL,               -- trading day, YYYY-MM-DD (New York)
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
    volume REAL NOT NULL,
    vwap REAL,
    trades INTEGER,
    feed TEXT NOT NULL,              -- iex | sip
    adjustment TEXT NOT NULL,        -- all = split and dividend adjusted
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, day),
    CHECK (high >= low AND close > 0 AND volume >= 0)
);
CREATE TABLE IF NOT EXISTS macro_series (
    series TEXT NOT NULL,            -- FRED id, e.g. DGS10
    day TEXT NOT NULL,
    value REAL NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (series, day)
);
CREATE TABLE IF NOT EXISTS fundamentals (
    id INTEGER PRIMARY KEY,
    cik INTEGER NOT NULL,
    ticker TEXT,
    concept TEXT NOT NULL,           -- us-gaap tag, e.g. Revenues
    unit TEXT NOT NULL,
    period_start TEXT,
    period_end TEXT NOT NULL,
    fiscal_year INTEGER,
    fiscal_period TEXT,              -- FY | Q1 | Q2 | Q3
    form TEXT NOT NULL,
    filed TEXT NOT NULL,             -- when the market could first know it (point in time)
    accession TEXT NOT NULL,
    value REAL NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE (cik, concept, unit, period_end, period_start, accession)
);
CREATE INDEX IF NOT EXISTS fundamentals_ticker ON fundamentals(ticker, concept, filed);
CREATE TABLE IF NOT EXISTS insider_trades (
    id INTEGER PRIMARY KEY,
    accession TEXT NOT NULL,
    line INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    owner TEXT NOT NULL,
    role TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    code TEXT NOT NULL,  -- P open-market buy, S open-market sale, A award, M option, ...
    shares REAL NOT NULL,
    price REAL,
    acquired INTEGER NOT NULL CHECK (acquired IN (0, 1)),
    filed TEXT NOT NULL,
    url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE (accession, line)
);
CREATE INDEX IF NOT EXISTS insider_ticker ON insider_trades(ticker, trade_date);
"""

# Schema v3: FINRA short interest (twice-monthly market data, re-downloadable, replaceable).
SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS short_interest (
    symbol TEXT NOT NULL,
    settlement_date TEXT NOT NULL,
    short_shares REAL NOT NULL,
    previous_short_shares REAL,
    avg_daily_volume REAL,
    days_to_cover REAL,
    source_url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, settlement_date)
);
"""

# Schema v4 (Phase 2 truth engine): one row per forecast and horizon, written before the
# outcome is known; outcomes are separate rows. Both append-only.
SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS forecasts (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('research', 'scan', 'live_bot')),
    proposal_id TEXT,
    ticker TEXT NOT NULL,
    sector TEXT,
    strategy TEXT,
    regime TEXT,
    direction TEXT NOT NULL CHECK (direction IN ('up', 'down')),
    expected_move_pct REAL,          -- NULL when no honest estimate exists
    horizon_days INTEGER NOT NULL CHECK (horizon_days > 0),
    due_at TEXT NOT NULL,
    confidence REAL CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    reference_price REAL NOT NULL,
    reference_day TEXT NOT NULL,
    stop REAL,
    actionable INTEGER NOT NULL CHECK (actionable IN (0, 1)),
    evidence_for TEXT NOT NULL DEFAULT '[]',
    evidence_against TEXT NOT NULL DEFAULT '[]',
    model_version TEXT NOT NULL,
    prompt_version TEXT,
    data_timestamp TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS forecasts_due ON forecasts(due_at);
CREATE TABLE IF NOT EXISTS forecast_outcomes (
    id INTEGER PRIMARY KEY,
    forecast_id TEXT NOT NULL REFERENCES forecasts(id),
    scored_at TEXT NOT NULL,
    exit_day TEXT,
    actual_return_pct REAL,          -- price change over the horizon (NULL: couldn't score)
    direction_hit INTEGER CHECK (direction_hit IN (0, 1)),
    error_pct REAL,                  -- actual minus expected move (NULL without an estimate)
    trade_return_pct REAL,           -- what a trade would have made: stop, costs, side
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS forecast_outcomes_f ON forecast_outcomes(forecast_id);
"""

SCHEMA_V5 = """
-- Every research-side Claude attempt, including refused ones (caps, no key) and cache hits.
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    agent TEXT NOT NULL,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    status TEXT NOT NULL,
    reached_api INTEGER NOT NULL CHECK (reached_api IN (0, 1)),
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS llm_calls_at ON llm_calls(at);
"""

SCHEMA_V6 = """
-- Independent challenge of each proposed trade, and the research side's rebuttal.
CREATE TABLE IF NOT EXISTS adversarial_reviews (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    journal_id TEXT,
    record_id TEXT,
    ticker TEXT NOT NULL,
    as_of TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('claude', 'rules')),
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    status TEXT NOT NULL,
    recommendation TEXT NOT NULL CHECK (recommendation IN ('reject', 'monitor', 'further_review')),
    severity TEXT NOT NULL CHECK (severity IN ('substantial', 'minor')),
    conclusion_before TEXT NOT NULL,
    conclusion_after TEXT NOT NULL,
    review TEXT NOT NULL,
    rebuttal TEXT,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS adversarial_reviews_at ON adversarial_reviews(created_at);
"""

SCHEMA_V7 = """
-- Strategy promotion history: one row per stage per assessment, plus owner approvals.
CREATE TABLE IF NOT EXISTS strategy_stages (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    strategy TEXT NOT NULL,
    version TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('idea', 'backtest', 'robustness', 'paper',
                                         'promotion_review', 'approved')),
    outcome TEXT NOT NULL CHECK (outcome IN ('passed', 'failed', 'waiting')),
    reasons TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL DEFAULT '{}',
    decided_by TEXT NOT NULL,
    CHECK (stage != 'approved' OR decided_by LIKE 'owner:%')
);
CREATE INDEX IF NOT EXISTS strategy_stages_s ON strategy_stages(strategy, id);
"""

SCHEMA_V8 = """
-- Meaning vectors for memory records (a derived index, rebuilt at will; not history).
CREATE TABLE IF NOT EXISTS record_embeddings (
    record_id TEXT NOT NULL REFERENCES records(id),
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (record_id, model)
);
"""

SCHEMA_V9 = """
-- News quality labels: claim type, verifiability, primary-source confirmation, freshness.
CREATE TABLE IF NOT EXISTS record_quality (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    record_id TEXT NOT NULL REFERENCES records(id),
    ticker TEXT,
    source TEXT NOT NULL CHECK (source IN ('claude', 'rules')),
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    claim_type TEXT NOT NULL CHECK (claim_type IN ('fact', 'opinion', 'rumor', 'analysis',
                                                   'unclear')),
    key_claim TEXT NOT NULL DEFAULT '',
    event_date TEXT,                 -- when the event happened, if the text says
    verifiable INTEGER NOT NULL CHECK (verifiable IN (0, 1)),
    confirmed_by TEXT,               -- id of a company filing within 3 days, else NULL
    outlets INTEGER NOT NULL DEFAULT 1,
    freshness TEXT NOT NULL CHECK (freshness IN ('fresh', 'stale', 'old event')),
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS record_quality_r ON record_quality(record_id);
"""

SCHEMA_V10 = """
-- Portfolio stress tests (market/sector shocks, events, volatility), one row per assessment.
CREATE TABLE IF NOT EXISTS portfolio_risk (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('research', 'live')),
    day TEXT NOT NULL,
    equity REAL NOT NULL,
    breaches TEXT NOT NULL DEFAULT '[]',
    result TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS portfolio_risk_s ON portfolio_risk(scope, id);
"""

SCHEMA_V11 = """
-- How far each scored forecast went for and against it on the way (MFE/MAE), and how it did
-- against SPY and its sector ETF over the same days. Measured once from stored prices, next to
-- the outcome (outcomes themselves are never rewritten). Signed for the forecast's direction.
CREATE TABLE IF NOT EXISTS forecast_excursions (
    forecast_id TEXT PRIMARY KEY REFERENCES forecasts(id),
    measured_at TEXT NOT NULL,
    days_held INTEGER NOT NULL,
    mfe_pct REAL NOT NULL,           -- best point reached, in the forecast's favor
    mae_pct REAL NOT NULL,           -- worst point reached, against it (<= 0)
    spy_return_pct REAL,             -- SPY over the same days (NULL: no SPY prices)
    vs_spy_pct REAL,                 -- direction-signed move minus the same bet on SPY
    sector_etf TEXT,
    sector_return_pct REAL,
    vs_sector_pct REAL
);
"""

SCHEMA_V12 = """
-- What each paper-account fill really cost vs a reference price (quote midpoint at submission,
-- the stop, or the limit). Positive slippage_bps = cost. One row per filled order, never edited.
CREATE TABLE IF NOT EXISTS fill_costs (
    order_id TEXT PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT,
    role TEXT NOT NULL CHECK (role IN ('entry', 'exit')),
    order_type TEXT,
    submitted_at TEXT,
    filled_at TEXT NOT NULL,
    qty REAL NOT NULL,
    fill_price REAL NOT NULL,
    reference_price REAL,            -- NULL: nothing to compare with (no quote found)
    reference_kind TEXT NOT NULL,    -- quote_mid | stop | limit | other
    slippage_bps REAL,
    notional REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS fill_costs_t ON fill_costs(filled_at);
"""

# v13: one-time cleanup. v12's quote lookup used Alpaca's default start (today), so market
# fills from earlier days were stored with no price. Those rows held no measurement; they are
# removed once so the fixed lookup can price them. Every other row is kept, and the
# append-only guard is restored right after (connect() re-creates it).
SCHEMA_V13 = """
DROP TRIGGER IF EXISTS fill_costs_no_delete;
DELETE FROM fill_costs WHERE slippage_bps IS NULL AND reference_kind = 'quote_mid';
"""

MIGRATIONS = {
    1: SCHEMA,
    2: SCHEMA_V2,
    3: SCHEMA_V3,
    4: SCHEMA_V4,
    5: SCHEMA_V5,
    6: SCHEMA_V6,
    7: SCHEMA_V7,
    8: SCHEMA_V8,
    9: SCHEMA_V9,
    10: SCHEMA_V10,
    11: SCHEMA_V11,
    12: SCHEMA_V12,
    13: SCHEMA_V13,
}


class BrainDBError(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    """UTC ISO text. Naive datetimes are refused: a time without a zone is ambiguous."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise BrainDBError("Timestamps must include a time zone.")
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _guards(tables: tuple[str, ...] = APPEND_ONLY) -> str:
    out = []
    for t in tables:
        for op in ("UPDATE", "DELETE"):
            out.append(
                f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} BEGIN "
                f"SELECT RAISE(ABORT, '{t} is append-only: add a new version instead'); END;"
            )
    return "\n".join(out)


def connect(path: Path | str) -> sqlite3.Connection:
    """Open (and create or upgrade) the database."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(str(path), timeout=30)
    except sqlite3.Error as exc:
        raise BrainDBError(f"Cannot open the brain database: {exc}") from None
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise BrainDBError(
            f"Database schema v{current} is newer than this code (v{SCHEMA_VERSION}); update Atlas."
        )
    if current == SCHEMA_VERSION:
        return
    with conn:
        for version in range(current + 1, SCHEMA_VERSION + 1):
            conn.executescript(MIGRATIONS[version])
        conn.executescript(_guards())
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def check(conn: sqlite3.Connection) -> list[str]:
    """Problems found (empty = healthy): integrity, foreign keys, missing guards."""
    problems = []
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if ok != "ok":
        problems.append(f"integrity check: {ok}")
    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        problems.append(f"{len(bad)} rows point at missing rows")
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    for t in APPEND_ONLY:
        for op in ("update", "delete"):
            if f"{t}_no_{op}" not in triggers:
                problems.append(f"append-only guard missing: {t}_no_{op}")
    return problems


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in APPEND_ONLY}  # noqa: S608


def backup(
    conn: sqlite3.Connection, folder: Path, now: datetime | None = None, keep: int = 7
) -> Path:
    """Write a consistent gzipped copy to folder/brain-YYYYMMDD-HHMM.db.gz; keep the newest few."""
    now = now or utcnow()
    folder.mkdir(parents=True, exist_ok=True)
    raw = folder / f"brain-{now:%Y%m%d-%H%M}.db"
    dest = sqlite3.connect(str(raw))
    try:
        conn.backup(dest)
    finally:
        dest.close()
    out = raw.with_suffix(".db.gz")
    with raw.open("rb") as src, gzip.open(out, "wb") as gz:
        shutil.copyfileobj(src, gz)
    raw.unlink()
    for old in sorted(folder.glob("brain-*.db.gz"))[:-keep] if keep > 0 else []:
        old.unlink()
    return out


def restore(backup_file: Path, target: Path) -> None:
    """Unpack a backup to `target` (which must not exist yet, so nothing is overwritten)."""
    if target.exists():
        raise BrainDBError(f"{target} already exists; move it away first.")
    with gzip.open(backup_file, "rb") as gz, target.open("wb") as out:
        shutil.copyfileobj(gz, out)
