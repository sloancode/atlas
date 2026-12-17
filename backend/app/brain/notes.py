"""Obsidian notes for the Trading Brain: safe reading and writing inside Trading-Brain/.

Safety rules:
  * every path must stay inside the Trading-Brain folder (no "..", no absolute paths);
  * writes are atomic (temp file + rename), so Obsidian or git never sees half a note;
  * the bot only rewrites notes it generated itself (property `generated: true`); a note a
    person wrote is never overwritten;
  * "create once" notes (theses, system docs the owner may edit) are never rewritten;
  * text from news, filings and web pages goes through `untrusted()`: it is quoted, and
    anything Obsidian could run or render as markup (code blocks, HTML, embeds, links) is
    neutralised.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.brain.db import BrainDBError

FOLDERS: dict[str, tuple[str, ...]] = {
    "00-System": (),
    "01-Market-Intelligence": (
        "Daily-Market-Briefings",
        "Weekly-Market-Reviews",
        "Market-Regimes",
        "Economic-Indicators",
        "Federal-Reserve",
        "Interest-Rates",
        "Inflation",
        "Employment",
        "Geopolitical-Developments",
        "Market-Sentiment",
    ),
    "02-Company-Research": (
        "Company-Profiles",
        "Earnings-Reports",
        "Financial-Statements",
        "Valuation-Analysis",
        "Management-Changes",
        "Insider-Activity",
        "Institutional-Activity",
        "Competitive-Analysis",
    ),
    "03-Sector-Intelligence": (
        "Technology",
        "Semiconductors",
        "Artificial-Intelligence",
        "Energy",
        "Financials",
        "Healthcare",
        "Consumer",
        "Industrials",
        "Other-Sectors",
    ),
    "04-Strategies": (
        "Strategy-Library",
        "Momentum",
        "Trend-Following",
        "Mean-Reversion",
        "Breakout-Research",
        "Event-Driven",
        "Strategy-Experiments",
        "Strategy-Performance",
    ),
    "05-Trade-Intelligence": (
        "Opportunity-Scanner",
        "Trade-Proposals",
        "Approved-Paper-Trades",
        "Rejected-Trades",
        "Open-Positions",
        "Closed-Positions",
        "Trade-Journal",
    ),
    "06-Performance": (
        "Daily-Performance",
        "Weekly-Performance",
        "Monthly-Performance",
        "Strategy-Attribution",
        "Prediction-Accuracy",
        "Risk-Analytics",
        "Benchmark-Comparisons",
    ),
    "07-Learning": (
        "Successful-Patterns",
        "Failed-Patterns",
        "Research-Mistakes",
        "Model-Evaluations",
        "Strategy-Improvements",
        "Lessons-Learned",
    ),
    "08-Data-Archive": (
        "Historical-Prices",
        "Historical-News",
        "Earnings-History",
        "Economic-Data",
        "Backtest-Results",
    ),
    "09-Dashboards": (),
    "10-System-Logs": (
        "Agent-Activity",
        "API-Errors",
        "Data-Quality",
        "Model-Changes",
        "Automation-Logs",
    ),
}

FOLDER_PURPOSE = {
    "00-System": "How the Trading Brain works: rules, philosophy, risk limits, data sources.",
    "01-Market-Intelligence": "Market briefings, regimes and macro (rates, inflation, jobs).",
    "02-Company-Research": "One folder per kind of company research; notes link to tickers.",
    "03-Sector-Intelligence": "Sector strength, rotation and developments.",
    "04-Strategies": "Strategy write-ups: hypothesis, rules, backtests, validation, weaknesses.",
    "05-Trade-Intelligence": "Scanner results and trade proposals, including rejected ones.",
    "06-Performance": "Results from the database: paper trades, predictions, risk, benchmarks.",
    "07-Learning": "What worked, what failed, recurring mistakes, improvements under test.",
    "08-Data-Archive": "Summaries and links only. Raw data stays in the database.",
    "09-Dashboards": "Overview pages built from database records.",
    "10-System-Logs": "Agent activity, data errors and data-quality checks.",
}

_SAFE_NAME = re.compile(r"[^A-Za-z0-9 ._()&+-]+")


class NoteError(BrainDBError):
    pass


def safe_name(title: str, max_len: int = 80) -> str:
    """A file name Obsidian and git both accept (no slashes, colons, brackets or hashes)."""
    name = _SAFE_NAME.sub(" ", title).strip(" .")
    name = re.sub(r"\s+", " ", name)[:max_len].strip(" .")
    if not name:
        raise NoteError("Note title has no usable characters.")
    return name


def resolve(root: Path, rel: str | Path) -> Path:
    """Absolute path of a note inside `root`; refuses anything that would leave it."""
    rel = Path(rel)
    if rel.is_absolute() or ".." in rel.parts:
        raise NoteError(f"Refusing note path outside the vault: {rel}")
    path = (root / rel).resolve()
    if root.resolve() not in path.parents:
        raise NoteError(f"Refusing note path outside the vault: {rel}")
    if path.suffix != ".md":
        raise NoteError("Notes must be .md files.")
    return path


def wikilink(target: str, label: str | None = None) -> str:
    target = target.replace("[", "").replace("]", "").replace("|", " ")
    return f"[[{target}|{label}]]" if label else f"[[{target}]]"


def untrusted(text: str, max_len: int = 2000) -> str:
    """Outside text as a harmless quote: no code blocks, HTML, embeds, links or templates."""
    t = (text or "")[:max_len]
    t = t.replace("```", "'''").replace("~~~", "'''")
    t = t.replace("<", "&lt;").replace(">", "&gt;")
    t = t.replace("[[", "[ [").replace("]]", "] ]").replace("![", "! [")
    t = t.replace("{{", "{ {").replace("%%", "% %").replace("$$", "$ $")
    t = re.sub(r"(?m)^\s*(dataview|dataviewjs|tasks)\b", r"\\\1", t)
    lines = [ln.rstrip() for ln in t.splitlines()] or [""]
    return "\n".join(f"> {ln}" if ln else ">" for ln in lines)


# ---------- front matter (a small YAML subset: scalars and lists) ----------


def _scalar(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    return json.dumps(str(v), ensure_ascii=False)  # JSON strings are valid YAML


def front_matter(props: Mapping[str, Any]) -> str:
    out = ["---"]
    for k, v in props.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", k):
            raise NoteError(f"Bad property name: {k!r}")
        if isinstance(v, list | tuple | set):
            items = sorted(v) if isinstance(v, set) else list(v)
            out.append(f"{k}:" if items else f"{k}: []")
            out.extend(f"  - {_scalar(i)}" for i in items)
        else:
            out.append(f"{k}: {_scalar(v)}")
    out.append("---")
    return "\n".join(out) + "\n"


def _parse_scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw in ("null", "~", ""):
        return None
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith('"'):
        try:
            return json.loads(raw)
        except ValueError:
            return raw.strip('"')
    if raw == "[]":
        return []
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw.strip("'")


def parse(text: str) -> tuple[dict[str, Any], str]:
    """(properties, body). Notes without front matter have no properties."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end < 0:
        return {}, text
    props: dict[str, Any] = {}
    key = None
    for line in text[4:end].splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2)
            props[key] = [] if val.strip() == "" else _parse_scalar(val)
        elif key and re.match(r"^\s+-\s", line):
            if not isinstance(props.get(key), list):
                props[key] = []
            props[key].append(_parse_scalar(line.split("-", 1)[1]))
    body = text[end + 4 :].lstrip("\n")
    return props, body


def read(root: Path, rel: str | Path) -> tuple[dict[str, Any], str] | None:
    path = resolve(root, rel)
    if not path.exists():
        return None
    return parse(path.read_text(encoding="utf-8"))


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write(
    root: Path,
    rel: str | Path,
    props: Mapping[str, Any],
    body: str,
    *,
    once: bool = False,
) -> str:
    """Write a bot note. Returns "created", "updated", "unchanged", or "kept" (not written:
    a person's note, or a create-once note that already exists)."""
    path = resolve(root, rel)
    props = {**props, "generated": True}
    text = front_matter(props) + "\n" + body.rstrip() + "\n"
    if path.exists():
        old = path.read_text(encoding="utf-8")
        if once or parse(old)[0].get("generated") is not True:
            return "kept"
        if old == text:
            return "unchanged"
        _atomic_write(path, text)
        return "updated"
    _atomic_write(path, text)
    return "created"


def append(root: Path, rel: str | Path, lines: list[str], header: str = "") -> int:
    """Add lines to the end of a log-style note (created with `header` if missing)."""
    if not lines:
        return 0
    path = resolve(root, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", encoding="utf-8") as f:
        if new and header:
            f.write(header.rstrip() + "\n\n")
        f.write("\n".join(lines) + "\n")
    return len(lines)


# ---------- memory records as notes ----------


def record_note(
    rec: Mapping[str, Any], flags: list[str] | None = None, coverage: int = 1
) -> tuple[dict[str, Any], str]:
    """(properties, body) for one memory record. Outside text is quoted as untrusted."""
    props = {
        "id": rec["id"],
        "version": rec["version"],
        "category": rec["category"],
        "ticker": rec.get("ticker"),
        "sector": rec.get("sector"),
        "event_type": rec.get("event_type"),
        "evidence": rec["evidence"],
        "confidence": rec.get("confidence"),
        "source": rec.get("source_id"),
        "source_url": rec.get("source_url"),
        "published": rec.get("published_at"),
        "retrieved": rec["retrieved_at"],
        "created": rec["created_at"],
        "flags": flags or [],
        "tags": rec.get("tags") or [],
    }
    lines = [f"# {safe_name(rec['title'], 200)}", ""]
    lines.append(
        f"*Historical record written {rec['created_at'][:10]}. Check the dates before treating "
        "it as current.*"
    )
    if flags:
        lines.append(f"\n**Flags:** {', '.join(flags)}")
    if rec.get("supersedes"):
        lines.append(f"\nCorrects version {rec['version'] - 1} ({rec['supersedes']}).")
    if coverage > 1:
        lines.append(f"\nReported by {coverage} outlets (counted as one piece of evidence).")
    if rec.get("body"):
        if rec["evidence"] in ("reported", "verified") and rec.get("source_url"):
            lines += ["", "Source text (untrusted):", "", untrusted(rec["body"])]
        else:
            lines += ["", untrusted(rec["body"])]
    if rec.get("source_url"):
        lines += ["", f"Source: <{rec['source_url']}>"]
    return props, "\n".join(lines)


# ---------- scaffold ----------


def scaffold(root: Path, system_docs: Mapping[str, str]) -> dict[str, int]:
    """Create the folder tree, one index note per top folder, and the 00-System docs.
    Existing notes are never touched."""
    made = {"folders": 0, "notes": 0}
    for top, subs in FOLDERS.items():
        for folder in (root / top, *(root / top / s for s in subs)):
            if not folder.exists():
                folder.mkdir(parents=True)
                made["folders"] += 1
            if folder.parent != root and not any(folder.iterdir()):
                (folder / ".gitkeep").touch()  # git doesn't keep empty folders
        body = [f"# {top}", "", FOLDER_PURPOSE.get(top, "")]
        if subs:
            body += ["", "Folders:", *(f"- {s}" for s in subs)]
        if (
            write(root, f"{top}/{top}.md", {"kind": "index"}, "\n".join(body), once=True)
            == "created"
        ):
            made["notes"] += 1
    for name, text in system_docs.items():
        if write(root, f"00-System/{name}", {"kind": "system"}, text, once=True) == "created":
            made["notes"] += 1
    return made


# ---------- tying records and system docs to the vault ----------

CATEGORY_FOLDER = {
    "news": "08-Data-Archive/Historical-News",
    "filing": "02-Company-Research/Earnings-Reports",
    "insider": "02-Company-Research/Insider-Activity",
    "institutional": "02-Company-Research/Institutional-Activity",
    "fundamentals": "02-Company-Research/Financial-Statements",
    "company": "02-Company-Research/Company-Profiles",
    "macro": "01-Market-Intelligence/Economic-Indicators",
    "regime": "01-Market-Intelligence/Market-Regimes",
    "sentiment": "01-Market-Intelligence/Market-Sentiment",
    "sector": "03-Sector-Intelligence/Other-Sectors",
    "strategy": "04-Strategies/Strategy-Library",
    "lesson": "07-Learning/Lessons-Learned",
    "mistake": "07-Learning/Research-Mistakes",
    "data_quality": "10-System-Logs/Data-Quality",
}
DEFAULT_FOLDER = "07-Learning/Lessons-Learned"


def record_path(rec: Mapping[str, Any]) -> str:
    """e.g. 08-Data-Archive/Historical-News/2026-12-06 ACME Acme beats estimates v1.md"""
    folder = CATEGORY_FOLDER.get(rec["category"], DEFAULT_FOLDER)
    day = (rec.get("published_at") or rec["retrieved_at"])[:10]
    who = f"{rec['ticker']} " if rec.get("ticker") else ""
    name = safe_name(f"{day} {who}{rec['title']}", 90)
    return f"{folder}/{name} v{rec['version']}.md"


def export_record(conn, root: Path, record_id: str) -> str | None:
    """Write one record as a note (create once: history is never rewritten). Returns its
    path, or None if the record doesn't exist."""
    from app.brain import memory

    rec = memory.get(conn, record_id)
    if rec is None:
        return None
    props, body = record_note(rec, memory.flags(conn, record_id), memory.coverage(conn, record_id))
    rel = record_path(rec)
    write(root, rel, props, body, once=True)
    return rel


def changelog(root: Path, entry: str, when: datetime) -> None:
    append(root, "00-System/CHANGELOG.md", [f"- {when:%Y-%m-%d %H:%M} UTC: {entry}"])


def init_vault(root: Path, when: datetime) -> dict[str, int]:
    """Create the Trading-Brain tree (once) and refresh the generated system notes."""
    from app.brain import system_docs

    first = not (root / "00-System" / "CHANGELOG.md").exists()
    made = scaffold(root, system_docs.OWNER_DOCS)
    for name, text in system_docs.generated().items():
        if write(root, f"00-System/{name}", {"kind": "system"}, text) in ("created", "updated"):
            made["notes"] += 1
    if first:
        changelog(root, "Trading Brain notes created (phase 3).", when)
    return made


# ---------- strategy and backtest notes ----------


def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:,.2f}"
    return str(v)


METRIC_ROWS = (
    ("total_return_pct", "Total return %"),
    ("annual_return_pct", "Annual return %"),
    ("max_drawdown_pct", "Max drawdown %"),
    ("sharpe", "Sharpe"),
    ("sortino", "Sortino"),
    ("profit_factor", "Profit factor"),
    ("win_rate_pct", "Win rate %"),
    ("avg_win", "Avg win $"),
    ("avg_loss", "Avg loss $"),
    ("expectancy", "Expectancy $/trade"),
    ("trades", "Trades"),
    ("avg_hold_days", "Avg hold (days)"),
    ("turnover_x", "Turnover (x/yr)"),
    ("exposure_pct", "Exposure %"),
    ("costs", "Costs $"),
)


def significance_min() -> str:
    from app.brain.significance import MIN_DSR

    return f"{MIN_DSR:.2f}"


def strategy_note(
    desc: Mapping[str, Any], rules: Mapping[str, str], result: Mapping[str, Any], when: datetime
) -> tuple[dict[str, Any], str]:
    """A generated strategy page built from one evaluate() result (numbers from the database
    run, never typed in)."""
    splits = result.get("splits") or {}
    wf = result.get("walk_forward") or {}
    cols = [
        ("train", splits.get("train")),
        ("validation", splits.get("validation")),
        ("test", splits.get("test")),
        ("walk-forward", wf),
    ]
    head = "| Metric | " + " | ".join(c for c, _ in cols) + " |"
    lines = [head, "|---|" + "---|" * len(cols)]
    for key, label in METRIC_ROWS:
        lines.append(f"| {label} | " + " | ".join(_fmt((m or {}).get(key)) for _, m in cols) + " |")
    bench = [(c, (m or {}).get("benchmark") or {}) for c, m in cols]
    lines.append(
        "| SPY buy-and-hold return % | "
        + " | ".join(_fmt(b.get("total_return_pct")) for _, b in bench)
        + " |"
    )
    lines.append(
        "| SPY buy-and-hold Sharpe | " + " | ".join(_fmt(b.get("sharpe")) for _, b in bench) + " |"
    )
    periods = " · ".join(
        f"{c}: {m['period'][0]} to {m['period'][1]}" for c, m in cols[:3] if m and m.get("period")
    )
    regime = (splits.get("test") or {}).get("by_regime") or {}
    reg_lines = [
        f"| {k} | {v['days']} | {v['annualized_pct']} |" for k, v in sorted(regime.items())
    ]
    body = [
        f"# {desc['name']} (v{desc['version']})",
        "",
        f"*Generated {when:%Y-%m-%d %H:%M} UTC from the backtest database; edits here are lost.*",
        "",
        f"**Verdict:** {result.get('verdict', 'n/a')}"
        + ("" if not result.get("reasons") else " because " + "; ".join(result["reasons"])),
        "",
        'Passing would only mean "worth paper-testing". It never changes live trading.',
        "",
        "## Hypothesis",
        desc["hypothesis"],
        "",
        f"- **May work when:** {desc['works_when']}",
        f"- **May fail when:** {desc['fails_when']}",
        f"- **Entry:** {rules.get('entry', 'n/a')} (filled at the next day's open)",
        f"- **Exit:** {rules.get('exit', 'n/a')}",
        "- **Sizing:** 1% of equity at risk to the stop, at most 15% per position and 8 positions",
        f"- **Parameters:** `{json.dumps(desc.get('params', {}), sort_keys=True)}`",
        "- **Data needed:** daily bars"
        + (f", {', '.join(desc['needs'])}" if desc.get("needs") else ""),
        "",
        "## Results",
        periods,
        "",
        *lines,
        "",
        f"Walk-forward: {wf.get('windows', 0)} windows, {wf.get('combos_tried', 0)} parameter runs tried "
        "(more tries = more chance of a lucky result).",
    ]
    sig = (splits.get("test") or {}).get("significance") or {}
    if sig:
        d, led = sig.get("deflated_sharpe") or {}, sig.get("ledger") or {}
        bs = sig.get("bootstrap") or {}
        diff, mc = bs.get("sharpe_minus_spy") or {}, bs.get("monte_carlo") or {}
        body += [
            "",
            "## Luck check (test period)",
            "",
            f"- **Tries so far:** {led.get('trials')} strategy/parameter runs across"
            f" {led.get('strategy_versions')} strategy versions. Luck alone would reach a Sharpe"
            f" of about {_fmt(d.get('luck_hurdle_sharpe'))}.",
            f"- **Deflated Sharpe:** {_fmt(d.get('probability'))} chance the edge is real"
            f" (need {significance_min()}){'' if d.get('probability') is not None else ': ' + str(d.get('why'))}.",
        ]
        if diff:
            body.append(
                f"- **Sharpe minus SPY (95% range, {bs.get('reps')} resamples):**"
                f" {diff['low']} to {diff['high']}; above zero in"
                f" {diff['share_above_zero']:.0%} of resamples."
            )
        if mc:
            body.append(
                f"- **Monte Carlo:** return {mc['return_pct']['p5']}% (bad case) to"
                f" {mc['return_pct']['p95']}% (good case); max drawdown typically"
                f" {mc['max_drawdown_pct']['p50']}%, bad case {mc['max_drawdown_pct']['p95']}%."
            )
    att = (splits.get("test") or {}).get("attribution") or {}
    if att and "error" not in att:
        body += [
            "",
            f"- **Market vs edge:** beta {att['beta']} to SPY (R² {att['r2']}); leftover edge"
            f" {att['alpha_annual_pct']}%/yr, t-stat {_fmt(att['alpha_t'])}"
            f" (edge {att['edge']}).",
        ]
    if reg_lines:
        body += [
            "",
            "## Test period by market regime (SPY trend / volatility)",
            "",
            "| Regime | Days | Annualized % |",
            "|---|---|---|",
            *reg_lines,
        ]
    body += ["", "## Known weaknesses", *(f"- {c}" for c in result.get("caveats") or [])]
    props = {
        "kind": "strategy",
        "strategy": desc["name"],
        "version": desc["version"],
        "verdict": result.get("verdict"),
        "validated_on": when.date().isoformat(),
        "test_sharpe": (splits.get("test") or {}).get("sharpe"),
        "test_trades": (splits.get("test") or {}).get("trades"),
    }
    return props, "\n".join(body)


def write_strategy_notes(
    root: Path,
    results: list[Mapping[str, Any]],
    strategies: Mapping,
    rules: Mapping,
    when: datetime,
) -> list[str]:
    paths, rows = [], []
    for res in results:
        if res.get("error"):
            rows.append(f"| {res['strategy']} | n/a | n/a | n/a | {res['error']} |")
            continue
        desc = strategies[res["strategy"]].describe()
        props, body = strategy_note(desc, rules.get(res["strategy"], {}), res, when)
        rel = f"04-Strategies/{desc['family']}/{safe_name(desc['name'])}.md"
        write(root, rel, props, body)
        paths.append(rel)
        t = (res.get("splits") or {}).get("test") or {}
        rows.append(
            f"| {wikilink(desc['name'])} | {_fmt(t.get('total_return_pct'))} | {_fmt(t.get('sharpe'))} "
            f"| {_fmt(t.get('trades'))} | {res.get('verdict')} |"
        )
    summary = [
        "# Strategy performance",
        "",
        f"*Generated {when:%Y-%m-%d %H:%M} UTC from the backtest database (test period = last 20% of "
        "the data, never used for tuning).*",
        "",
        "| Strategy | Test return % | Test Sharpe | Test trades | Verdict |",
        "|---|---|---|---|---|",
        *rows,
    ]
    write(
        root,
        "04-Strategies/Strategy-Performance/Strategy performance.md",
        {"kind": "dashboard"},
        "\n".join(summary),
    )
    paths.append("04-Strategies/Strategy-Performance/Strategy performance.md")
    return paths
