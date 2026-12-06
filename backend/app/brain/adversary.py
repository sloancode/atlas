"""Independent adversarial reviewer and the research agent's rebuttal (Phase 2-C).

For every proposed trade that the research agents did not already reject, a separate Claude
agent (Sonnet, through llm.py and its spend caps) tries to break the thesis. It sees the thesis
and every agent's facts and warnings, but **not** the research verdict, the agents' stances or
any confidence, so it can't anchor on them. It must answer the six required questions and cite
the data; generic bearishness is not allowed, and weak objections must be called weak.

When the objections are substantial, the research side writes one rebuttal (a second call that
does see the verdict, since it defends it): accept, dispute or partly accept each objection.

Nothing is forced into agreement. Both texts are stored (append-only `adversarial_reviews`) and
written into the research note. The only effects on the verdict, both one-way:
  * a strong candidate becomes watchlist while the reviewer recommends reject or further review
    (an open disagreement is not a strong candidate);
  * if the rebuttal itself abandons the thesis, the idea becomes rejected.
The reviewer can never upgrade an idea and never touches the independent risk check.

If Claude is unavailable (no key, a cap, an error, the daily review limit) a rule-based review
fills in the same fields from the agents' own warnings. It is labelled as such and never
changes the verdict.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.brain import llm, notes
from app.brain.db import iso, utcnow

PROMPT_VERSION = "adversary-v1"
REBUTTAL_VERSION = "rebuttal-v1"
DEFAULT_MAX_PER_DAY = 5
REVIEWED = ("strong_candidate", "watchlist")
NOTE_PATH = "05-Trade-Intelligence/Trade-Proposals/Adversarial reviews.md"

CHECKS = (
    "contradicting_evidence",
    "priced_in",
    "hidden_risks",
    "technical_deteriorating",
    "fundamentals_weaker",
    "regime_unfavorable",
    "history_misleading",
    "outdated_information",
    "sources_not_independent",
)

_CHECK = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "enum": ["yes", "no", "unclear"]},
        "evidence": {"type": "string"},
    },
    "required": ["answer", "evidence"],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "checks": {
            "type": "object",
            "properties": {k: _CHECK for k in CHECKS},
            "required": list(CHECKS),
            "additionalProperties": False,
        },
        "strongest_argument": {"type": "string"},
        "overlooked_risk": {"type": "string"},
        "invalidation_evidence": {"type": "string"},
        "alternative_interpretation": {"type": "string"},
        "similar_failures": {"type": "array", "items": {"type": "string"}},
        "severity": {"type": "string", "enum": ["substantial", "minor"]},
        "recommendation": {"type": "string", "enum": ["reject", "monitor", "further_review"]},
        "reasoning": {"type": "string"},
    },
    "required": [
        "checks",
        "strongest_argument",
        "overlooked_risk",
        "invalidation_evidence",
        "alternative_interpretation",
        "similar_failures",
        "severity",
        "recommendation",
        "reasoning",
    ],
    "additionalProperties": False,
}

REBUTTAL_SCHEMA = {
    "type": "object",
    "properties": {
        "responses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "objection": {"type": "string"},
                    "response": {"type": "string", "enum": ["accept", "partly", "dispute"]},
                    "evidence": {"type": "string"},
                },
                "required": ["objection", "response", "evidence"],
                "additionalProperties": False,
            },
        },
        "revised_view": {"type": "string", "enum": ["unchanged", "weaker", "abandon"]},
        "summary": {"type": "string"},
    },
    "required": ["responses", "revised_view", "summary"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You are the adversarial reviewer for a stock research system that runs in \
research and paper-trading mode only (no real money). Your only job is to find out why the \
proposed trade below could fail. You work independently: you are not told what the research \
agents concluded or how confident they are, and you should not guess it.

Investigate, using only the data given:
- contradicting_evidence: which facts contradict the thesis?
- priced_in: has the price already moved on the catalyst?
- hidden_risks: earnings dates, liquidity, gaps, concentration, events the thesis ignores.
- technical_deteriorating: is the setup weakening (trend, momentum, volume, distance to stop)?
- fundamentals_weaker: are the company numbers weaker than the thesis implies?
- regime_unfavorable: is the overall market working against this kind of trade?
- history_misleading: are the similar past setups few, overlapping, or no better than average?
- outdated_information: is any key fact old relative to the as_of date?
- sources_not_independent: do the supporting points come from the same underlying data?
Answer each with yes, no or unclear, and the specific fact (with its number or date) behind it.

Then give:
1. strongest_argument: the strongest argument against the trade.
2. overlooked_risk: the most important risk the thesis overlooks.
3. invalidation_evidence: what observable evidence would prove the thesis wrong.
4. alternative_interpretation: another reasonable reading of the same data.
5. similar_failures: past cases from similar_past_setups.worst_cases that went badly, quoted \
with symbol, date and result. Use only those given; if none are given, return an empty list.
6. recommendation: "reject" (the evidence argues against it), "monitor" (objections are minor; \
keep watching), or "further_review" (a real open question the data can't settle).
severity: "substantial" if at least one objection is backed by specific data and could \
plausibly sink the trade, otherwise "minor".

Rules: every argument must name a fact from the data. Do not write generic bearish boilerplate \
("markets are uncertain", "stocks can fall"). If the case against is weak, say so plainly and \
use severity "minor". Keep each text under 60 words."""

REBUTTAL_INSTRUCTIONS = """You speak for the research side of a stock research system \
(research and paper trading only). An independent adversarial reviewer challenged the trade \
thesis below. Respond to each substantial objection once: "accept" if the objection is right, \
"partly" if it is partly right, "dispute" only when a specific fact in the data contradicts it \
(quote that fact). Do not defend the thesis by repetition or confidence. Then give your \
revised_view: "unchanged", "weaker", or "abandon" if the objections sink the thesis. Keep each \
text under 60 words. Disagreeing is allowed; you do not need to reach agreement."""


def max_per_day() -> int:
    try:
        return int(os.environ.get("ATLAS_BRAIN_ADVERSARY_MAX", "") or DEFAULT_MAX_PER_DAY)
    except ValueError:
        return DEFAULT_MAX_PER_DAY


def _reports(result: dict) -> dict[str, dict]:
    return {r["agent"]: r for r in result.get("reports", [])}


def evidence_package(result: dict[str, Any]) -> dict[str, Any]:
    """What the reviewer sees: the thesis and the facts. No verdict, stances or confidence."""
    p = result.get("proposal") or {}
    reps = result.get("reports", [])
    hist = _reports(result).get("history", {}).get("metrics", {})
    return {
        "as_of": result["as_of"],
        "thesis": {
            "ticker": result["ticker"],
            "side": p.get("side", "long"),
            "entry_price": p.get("price"),
            "price_day": p.get("price_day"),
            "stop": p.get("stop"),
            "invalidation": p.get("invalidation"),
            "hold_days": p.get("hold_days"),
            "strategy": result.get("strategy"),
            "arguments_for": [
                i for r in reps if r["stance"] == "supportive" for i in r["interpretation"]
            ],
        },
        "evidence": [
            {
                "agent": r["agent"],
                "facts": r["findings"],
                "warnings": r["warnings"],
                "data_used": r["data_used"],
            }
            for r in reps
        ],
        "similar_past_setups": {
            k: hist.get(k)
            for k in (
                "observations",
                "avg_fwd20_pct",
                "hit_rate_pct",
                "baseline_avg_fwd20_pct",
                "baseline_hit_rate_pct",
                "edge_t_stat",
            )
        }
        | {"worst_cases": hist.get("worst_similar") or []},
    }


def rule_review(result: dict[str, Any], why: str) -> dict[str, Any]:
    """Same fields from the agents' own words; used only when Claude can't be asked."""
    reps = result.get("reports", [])
    by = _reports(result)
    against = [r for r in reps if r["stance"] in ("against", "rejected")]
    warnings = [w for r in reps for w in r["warnings"]]
    if against and against[0]["findings"]:
        strongest = f"{against[0]['agent']}: {against[0]['findings'][0]}"
    elif warnings:
        strongest = warnings[0]
    else:
        strongest = "No agent argued against it; the rules found no specific objection."
    risk_w = [
        w for a in ("risk", "catalyst", "technical") for w in by.get(a, {}).get("warnings", [])
    ]
    hist = by.get("history", {}).get("metrics", {})
    t = hist.get("edge_t_stat")
    if t is not None and abs(t) < 2:
        alt = (
            "Similar past setups did no better than an average day (t < 2): the edge may be noise."
        )
    else:
        label = by.get("regime", {}).get("metrics", {}).get("label")
        alt = f"Market regime: {label}." if label else "No alternative reading from the rules."
    p = result.get("proposal") or {}
    return {
        "checks": {},
        "strongest_argument": strongest,
        "overlooked_risk": risk_w[0] if risk_w else "None flagged by the rules.",
        "invalidation_evidence": p.get("invalidation") or "No stop level available.",
        "alternative_interpretation": alt,
        "similar_failures": [
            f"{w['symbol']} {w['day']}: {w['fwd20_pct']:+.2f}% in 20 days"
            for w in hist.get("worst_similar") or []
        ],
        "severity": "minor",
        "recommendation": "further_review" if against else "monitor",
        "reasoning": f"Rule-based fallback ({why}); not an independent review.",
    }


def _objections(rv: dict) -> list[str]:
    out = [rv["strongest_argument"], rv["overlooked_risk"], rv["alternative_interpretation"]]
    out += [
        f"{k.replace('_', ' ')}: {c['evidence']}"
        for k, c in rv.get("checks", {}).items()
        if c.get("answer") == "yes"
    ]
    return out


def _reviews_today(conn: sqlite3.Connection, now: datetime) -> int:
    start = llm._day_start(now)  # noqa: SLF001 - same ET day as the spend caps
    return conn.execute(
        "SELECT COUNT(*) FROM adversarial_reviews WHERE source = 'claude' AND created_at >= ?",
        (iso(start),),
    ).fetchone()[0]


def review(
    conn: sqlite3.Connection,
    result: dict[str, Any],
    claude: llm.Claude | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Challenge one research result. Returns None when there is nothing to review."""
    if result.get("conclusion") not in REVIEWED or not result.get("proposal"):
        return None
    now = now or utcnow()
    claude = claude or llm.Claude(conn, now=now)
    out: dict[str, Any] = {
        "conclusion_before": result["conclusion"],
        "rebuttal": None,
        "cost_usd": 0.0,
        "model": "",
    }
    if _reviews_today(conn, now) >= max_per_day():
        r = llm.Result(False, "review_limit", reason=f"{max_per_day()} Claude reviews today")
    else:
        r = claude.ask(
            "adversary",
            "review",
            INSTRUCTIONS,
            evidence_package(result),
            SCHEMA,
            PROMPT_VERSION,
        )
    out["cost_usd"] += r.cost_usd
    if r.ok and r.data:
        out.update(source="claude", status=r.status, model=r.model, review=r.data)
    else:
        out.update(source="rules", status=r.status, review=rule_review(result, r.status))
        out["conclusion_after"] = result["conclusion"]
        return out

    rv = out["review"]
    if rv.get("severity") == "substantial":
        rb = claude.ask(
            "research_rebuttal",
            "review",
            REBUTTAL_INSTRUCTIONS,
            {
                "thesis": evidence_package(result)["thesis"],
                "research_verdict": result["conclusion"],
                "research_reasons": result["review"]["reasons"],
                "evidence": evidence_package(result)["evidence"],
                "objections": _objections(rv),
                "reviewer_recommendation": rv["recommendation"],
            },
            REBUTTAL_SCHEMA,
            REBUTTAL_VERSION,
        )
        out["cost_usd"] += rb.cost_usd
        out["rebuttal"] = rb.data if rb.ok else {"unavailable": rb.status}

    after = result["conclusion"]
    rebuttal = out["rebuttal"] or {}
    if rebuttal.get("revised_view") == "abandon":
        after = "rejected"
    elif after == "strong_candidate" and rv["recommendation"] in ("reject", "further_review"):
        after = "watchlist"
    out["conclusion_after"] = after
    return out


def apply(result: dict[str, Any], adv: dict[str, Any] | None) -> dict[str, Any]:
    """Attach the review and apply its one-way effect on the verdict."""
    result["adversary"] = adv
    if adv is None or adv["conclusion_after"] == result["conclusion"]:
        return result
    rv, rb = adv["review"], adv.get("rebuttal") or {}
    if adv["conclusion_after"] == "rejected":
        why = "the research side abandoned the thesis after the adversarial review"
    else:
        why = (
            f"the adversarial reviewer recommends {rv['recommendation'].replace('_', ' ')} "
            f"({rv['strongest_argument'][:160]}); the disagreement stays open"
        )
        if rb.get("revised_view"):
            why += f", research view {rb['revised_view']}"
    result["conclusion"] = adv["conclusion_after"]
    result["review"] = dict(result["review"])
    result["review"]["reasons"] = list(result["review"]["reasons"]) + [why]
    return result


def record(
    conn: sqlite3.Connection,
    result: dict[str, Any],
    journal_id: str | None,
    now: datetime | None = None,
) -> int | None:
    adv = result.get("adversary")
    if not adv:
        return None
    rv = adv["review"]
    with conn:
        cur = conn.execute(
            "INSERT INTO adversarial_reviews (created_at, journal_id, record_id, ticker, as_of,"
            " source, model, prompt_version, status, recommendation, severity,"
            " conclusion_before, conclusion_after, review, rebuttal, cost_usd)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                iso(now or utcnow()),
                journal_id,
                result.get("record_id"),
                result["ticker"],
                result["as_of"],
                adv["source"],
                adv.get("model") or "rules",
                PROMPT_VERSION if adv["source"] == "claude" else "rules-v1",
                adv["status"],
                rv["recommendation"],
                rv["severity"],
                adv["conclusion_before"],
                adv["conclusion_after"],
                json.dumps(rv),
                json.dumps(adv["rebuttal"]) if adv.get("rebuttal") else None,
                round(adv.get("cost_usd", 0.0), 6),
            ),
        )
    return cur.lastrowid


# ---------- notes ----------


def _q(text: str, max_len: int) -> str:
    """Outside or model text, made harmless and kept on one line."""
    return notes.untrusted(" ".join(str(text or "").split()), max_len)[2:]


def note_lines(adv: dict[str, Any]) -> list[str]:
    rv = adv["review"]
    who = (
        f"independent Claude reviewer ({adv['model']}, {PROMPT_VERSION})"
        if adv["source"] == "claude"
        else f"rule-based fallback, not an independent review ({adv['status']})"
    )
    lines = [
        "",
        "## Adversarial review",
        "",
        f"*By the {who}. It did not see the research verdict or confidence.*",
        "",
        f"**Recommendation: {rv['recommendation'].replace('_', ' ')}** "
        f"(objections {rv['severity']}). Verdict before review: "
        f"{adv['conclusion_before'].replace('_', ' ')}; after: "
        f"{adv['conclusion_after'].replace('_', ' ')}.",
        "",
        f"1. **Strongest argument against:** {_q(rv['strongest_argument'], 400)}",
        f"2. **Overlooked risk:** {_q(rv['overlooked_risk'], 400)}",
        f"3. **What would invalidate it:** {_q(rv['invalidation_evidence'], 400)}",
        f"4. **Alternative reading:** {_q(rv['alternative_interpretation'], 400)}",
        "5. **Similar past failures:** "
        + ("; ".join(_q(x, 200) for x in rv["similar_failures"]) or "none given"),
        f"6. **Reasoning:** {_q(rv['reasoning'], 400)}",
    ]
    yes = [(k, c) for k, c in rv.get("checks", {}).items() if c.get("answer") != "no"]
    if yes:
        lines += ["", "| Question | Answer | Evidence |", "|---|---|---|"]
        for k, c in yes:
            ev = _q(c["evidence"], 300).replace("|", "/")
            lines.append(f"| {k.replace('_', ' ')} | {c['answer']} | {ev} |")
    rb = adv.get("rebuttal")
    if rb:
        lines += ["", "## Research side's rebuttal", ""]
        if "unavailable" in rb:
            lines.append(f"Not available ({rb['unavailable']}).")
        else:
            lines.append(f"**Revised view: {rb['revised_view']}.** {_q(rb['summary'], 400)}")
            for x in rb["responses"]:
                lines.append(
                    f"- *{x['response']}*: {_q(x['objection'], 200)} → {_q(x['evidence'], 300)}"
                )
    if adv["source"] == "claude" and rv["recommendation"] != "monitor":
        lines += [
            "",
            "*The disagreement is kept as it is. Neither side's view replaced the other.*",
        ]
    return lines


def index_note(conn: sqlite3.Connection, now: datetime, days: int = 30) -> tuple[dict, str]:
    rows = conn.execute(
        "SELECT created_at, ticker, as_of, source, recommendation, severity, conclusion_before,"
        " conclusion_after, rebuttal, cost_usd FROM adversarial_reviews WHERE created_at >= ?"
        " ORDER BY id DESC",
        (iso(now - timedelta(days=days)),),
    ).fetchall()
    lines = [
        "# Adversarial reviews",
        "",
        f"Last {days} days, newest first. Each research note has the full review and rebuttal.",
        "",
    ]
    if not rows:
        lines.append("No reviews yet.")
    else:
        lines += [
            "| Day | Ticker | Reviewer | Recommends | Objections | Verdict before → after |"
            " Rebuttal | Cost |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for r in rows:
            rb = json.loads(r["rebuttal"]) if r["rebuttal"] else {}
            lines.append(
                f"| {r['as_of']} | {r['ticker']} | {r['source']} | {r['recommendation']} | "
                f"{r['severity']} | {r['conclusion_before']} → {r['conclusion_after']} | "
                f"{rb.get('revised_view', '-')} | ${r['cost_usd']:.4f} |"
            )
        n_claude = sum(1 for r in rows if r["source"] == "claude")
        downgraded = sum(1 for r in rows if r["conclusion_before"] != r["conclusion_after"])
        lines += [
            "",
            f"{len(rows)} reviews ({n_claude} by Claude, {len(rows) - n_claude} rule fallback); "
            f"{downgraded} changed the verdict.",
        ]
    return {"kind": "dashboard", "updated": iso(now)}, "\n".join(lines) + "\n"


def write_index(vault: Path, conn: sqlite3.Connection, now: datetime | None = None) -> str:
    now = now or utcnow()
    props, body = index_note(conn, now)
    notes.write(vault, NOTE_PATH, props, body)
    return NOTE_PATH
