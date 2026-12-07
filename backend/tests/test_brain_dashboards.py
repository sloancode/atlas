"""Trading Brain phase 2-I: Master, Strategy and System dashboards from stored records only."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.brain import activity, dashboards, db, portfolio, promotion
from tests.test_brain_journal import frame, put
from tests.test_brain_promotion import MOM, store

NOW = datetime(2026, 6, 1, 22, 0, tzinfo=UTC)
DAY = "2026-05-29"


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def read(tmp_path, rel):
    return (tmp_path / rel).read_text()


def test_empty_database_says_so_and_invents_nothing(conn, tmp_path):
    paths = dashboards.write_all(tmp_path, conn, DAY, None, NOW)
    assert paths == [dashboards.MASTER, dashboards.STRATEGY, dashboards.SYSTEM]
    m = read(tmp_path, dashboards.MASTER)
    assert "No prices stored yet" in m
    assert "0 recorded, 0 scored" in m and "too few to judge" in m
    s = read(tmp_path, dashboards.STRATEGY)
    assert "Not backtested yet: " in s and "momentum" in s
    sy = read(tmp_path, dashboards.SYSTEM)
    assert "No daily run recorded yet." in sy and "check: healthy" in sy


def test_strategy_rows_use_latest_test_backtest_and_stage(conn, tmp_path):
    store(conn, MOM, "test", total_return_pct=4.0, sharpe=0.3)
    store(conn, MOM, "test", total_return_pct=12.5, sharpe=1.1, trades=90)
    rows = {r["name"]: r for r in dashboards.strategy_rows(conn)}
    m = rows["momentum"]
    assert m["test_return_pct"] == 12.5 and m["test_sharpe"] == 1.1 and m["test_trades"] == 90
    assert m["spy_sharpe"] == 0.6 and m["verdict"] == "validated"
    assert m["stage_outcome"] == "not assessed" and m["live_forecasts"] == 0
    assert rows["breakout"]["verdict"] == "not backtested"
    promotion.assess(conn, MOM, None, NOW)
    m2 = {r["name"]: r for r in dashboards.strategy_rows(conn)}["momentum"]
    assert m2["stage"] is not None
    text = dashboards.strategy_body(dashboards.strategy_rows(conn), NOW)
    assert text.index("| momentum |") < text.index("| breakout |")  # sorted by Sharpe


def test_system_status_reads_freshness_errors_and_last_run(conn):
    put(conn, "SPY", frame([100 + i for i in range(30)], end="2026-05-20"))
    activity.record(conn, "ingest", "prices", "timeout", level="error", now=NOW)
    activity.record(conn, "automation", "daily", "day x; failed: ['scan']", "warning", now=NOW)
    s = dashboards.system_status(conn, None, NOW)
    assert s["prices"]["spy_last_day"] == "2026-05-20" and s["prices"]["stale"] is True
    assert len(s["errors_7d"]) == 1 and s["last_daily"]["level"] == "warning"
    att = dashboards.attention(conn, s, dashboards.strategy_rows(conn), NOW)
    assert any("stale" in a for a in att) and any("daily run had failures" in a for a in att)


def test_attention_lists_portfolio_breaches(conn):
    a = {"day": DAY, "equity": 1.0, "positions": 1, "breaches": ["SPY -10% would cost 20%"]}
    a |= {"exposure": {}, "scenarios": {}, "warnings": []}
    portfolio.record(conn, "live", a, NOW)
    s = dashboards.system_status(conn, None, NOW)
    att = dashboards.attention(conn, s, [], NOW)
    assert "Portfolio (live): SPY -10% would cost 20%" in att


def test_owner_decision_is_flagged(conn):
    rows = [{"name": "x", "stage": "promotion_review", "stage_outcome": "passed", "verdict": "v"}]
    s = dashboards.system_status(conn, None, NOW)
    assert any("waits for the owner" in a for a in dashboards.attention(conn, s, rows, NOW))


def test_system_page_counts_backups_and_size(conn, tmp_path):
    path = tmp_path / "brain.db"
    disk = db.connect(path)
    db.backup(disk, tmp_path / "brain-backups", NOW)
    s = dashboards.system_status(disk, path, NOW)
    assert s["db_size_mb"] is not None and len(s["backups"]) == 1
    assert "Backups kept: 1" in dashboards.system_body(s, NOW)
    disk.close()


def test_cli_writes_all_three(monkeypatch, tmp_path, capsys):
    from app.brain.__main__ import main

    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    assert main(["dashboards"]) == 0
    out = capsys.readouterr().out
    assert "Master Dashboard.md" in out and "System Dashboard.md" in out
