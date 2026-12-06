"""Trading Brain phase 9: reports, dashboard and the daily automation run."""

import math
import random
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from app.brain import automation, db, journal, market_data, notes, reports

NOW = datetime(2026, 5, 29, 22, 30, tzinfo=UTC)  # a Friday evening
ROOT = Path(__file__).resolve().parents[2]


def walk(n, seed, drift=0.0005, vol=0.01, start=100.0):
    rnd = random.Random(seed)  # noqa: S311 - test data
    out, p = [], start
    for _ in range(n):
        p *= math.exp(rnd.gauss(drift, vol))
        out.append(p)
    return out


def put(conn, sym, closes, end="2026-05-29"):
    idx = pd.bdate_range(end=end, periods=len(closes))
    rows = {sym: []}
    prev = closes[0]
    for d, c in zip(idx, closes, strict=True):
        o = prev
        rows[sym].append(
            {
                "t": f"{d.date()}T04:00:00Z",
                "o": o,
                "h": max(o, c) * 1.005,
                "l": min(o, c) * 0.995,
                "c": c,
                "v": 5e6,
            }
        )
        prev = c
    market_data.store(conn, rows, "iex", NOW)


def seeded(tmp_path):
    conn = db.connect(tmp_path / "brain.db")
    put(conn, "SPY", walk(300, 1))
    for i, s in enumerate(["AAPL", "MSFT", "NVDA"]):
        put(conn, s, walk(300, 10 + i, drift=0.002))
    return conn


def test_daily_report_states_what_is_missing(tmp_path):
    conn = db.connect(":memory:")
    rel, props, body = reports.daily(conn, "2026-05-29", NOW)
    assert rel == "01-Market-Intelligence/Daily-Market-Briefings/2026-05-29 briefing.md"
    assert "Unavailable: fewer than 200 days" in body
    assert "Scan not run today" in body and "Journal not reviewed today" in body
    assert props["kind"] == "daily"


def test_weekly_monthly_and_dashboard_render_with_no_history(tmp_path):
    conn = seeded(tmp_path)
    _, _, w = reports.weekly(conn, "2026-05-29", NOW)
    assert "2026-W22" in w and "None came due this week" in w
    _, _, m = reports.monthly(conn, "2026-04", NOW)
    assert "No predictions from this month have been scored yet" in m
    assert "30+ scored predictions" in m
    _, _, d = reports.dashboard(conn, "2026-05-29", NOW)
    assert "Validated strategies: none" in d and "$100,000" in d


def test_monthly_groups_scored_predictions_by_strategy(tmp_path):
    conn = seeded(tmp_path)
    from tests.test_brain_journal import fake_result  # same helper as the journal tests

    df = market_data.bars(conn, "AAPL")
    ref = str(df.index[-30].date())
    journal.record(conn, fake_result(day=ref, stop=1.0), NOW)
    journal.score_predictions(conn, NOW)
    _, props, body = reports.monthly(conn, ref[:7], NOW)
    assert props["scored"] == 2
    assert "## By strategy" in body and "| pullback | 1 |" in body


def test_daily_run_isolates_failures_and_writes_notes(tmp_path):
    conn = seeded(tmp_path)
    vault = tmp_path / "vault" / "Trading-Brain"
    lines = []
    out = automation.run_daily(
        conn,
        None,
        vault,
        tmp_path / "brain.db",
        now=NOW,
        steps=("prices",),
        progress=lines.append,
    )
    # no Alpaca keys: the download steps fail inside ingest, the rest still runs
    assert out["steps"]["ingest"] == "ok" and out["steps"]["scan"] == "ok"
    assert out["steps"]["journal"] == "ok" and out["steps"]["reports"] == "ok"
    assert out["day"] == "2026-05-29"
    assert Path(out["backup"]).exists()
    rels = set(out["notes"])
    assert "09-Dashboards/Dashboard.md" in rels
    assert any("weekly review" in r for r in rels)  # Friday
    _, body = notes.read(
        vault, "01-Market-Intelligence/Daily-Market-Briefings/2026-05-29 briefing.md"
    )
    assert "## Market" in body and "prices: FAILED" not in body
    assert "- prices: RuntimeError: Alpaca keys not set" in body
    log = (vault / "10-System-Logs/Automation-Logs/2026-05 automation log.md").read_text()
    assert "daily run for 2026-05-29" in log
    assert lines[0] == "ingest: running..."


def test_monthly_review_is_written_once_early_in_the_month(tmp_path):
    conn = seeded(tmp_path)
    put(conn, "SPY", walk(305, 1), end="2026-06-05")
    vault = tmp_path / "vault"
    now = datetime(2026, 6, 5, 22, 30, tzinfo=UTC)
    out = automation.run_daily(conn, None, vault, tmp_path / "brain.db", now=now, steps=())
    assert "06-Performance/Monthly-Performance/2026-05 monthly review.md" in out["notes"]
    out2 = automation.run_daily(conn, None, vault, tmp_path / "brain.db", now=now, steps=())
    assert not any("monthly" in r for r in out2["notes"])


def test_timer_units_are_installed_but_switched_on_by_the_owner():
    timer = (ROOT / "scripts/server/atlas-brain.timer").read_text()
    assert "OnCalendar=Mon..Fri 17:45 America/New_York" in timer and "Persistent=true" in timer
    service = (ROOT / "scripts/server/atlas-brain.service").read_text()
    assert "ExecStart=/usr/local/bin/atlas-bot brain daily" in service
    install = (ROOT / "scripts/server/install-units.sh").read_text()
    assert "atlas-brain.timer" in install and "enable" not in install
    helper = (ROOT / "scripts/server/atlas-bot").read_text()
    assert "enable -q --now atlas-brain.timer" in helper
