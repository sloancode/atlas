"""Trading Brain foundation: config/modes, schema, append-only history, memory records."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.brain import activity, db, memory
from app.brain.__main__ import main as cli
from app.brain.config import BrainConfig, Mode, ModeError, parse_mode

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def news(title="Acme beats estimates, raises guidance - Reuters", **kw):
    base = dict(
        category="news",
        title=title,
        retrieved_at=NOW,
        published_at=NOW - timedelta(hours=1),
        evidence="reported",
        ticker="ACME",
        source_url="https://example.com/a",
        story_key=memory.story_key(title, "ACME"),
    )
    base.update(kw)
    return memory.NewRecord(**base)


# ---------- config and modes ----------


def test_mode_defaults_to_research_and_live_is_refused(monkeypatch, tmp_path):
    assert parse_mode(None) is Mode.RESEARCH
    assert parse_mode(" Paper ") is Mode.PAPER
    with pytest.raises(ModeError, match="disabled"):
        parse_mode("live")
    with pytest.raises(ModeError, match="Unknown"):
        parse_mode("yolo")
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("ATLAS_BRAIN_DB", raising=False)
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path / "vault"))
    cfg = BrainConfig.from_env()
    assert cfg.db_path == tmp_path / "brain.db"
    assert cfg.vault_dir == tmp_path / "vault" / "Trading-Brain"
    with pytest.raises(ModeError):
        cfg.require(Mode.PAPER)  # research mode can't track paper trades
    with pytest.raises(ModeError):
        BrainConfig(cfg.db_path, None, Mode.PAPER).require(Mode.LIVE)
    BrainConfig(cfg.db_path, None, Mode.PAPER).require(Mode.PAPER)


# ---------- schema and history rules ----------


def test_schema_is_created_once_and_healthy(tmp_path):
    path = tmp_path / "brain.db"
    c = db.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db.check(c) == []
    c.close()
    c = db.connect(path)  # reopening doesn't redo or break anything
    assert db.check(c) == []
    c.close()


def test_newer_schema_is_refused(tmp_path):
    path = tmp_path / "brain.db"
    c = sqlite3.connect(path)
    c.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    c.close()
    with pytest.raises(db.BrainDBError, match="newer"):
        db.connect(path)


@pytest.mark.parametrize("table", db.APPEND_ONLY)
def test_every_history_table_has_both_guards(conn, table):
    sql = {
        r["name"]: r["sql"]
        for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")
    }
    for op in ("update", "delete"):
        assert f"BEFORE {op.upper()} ON {table}" in sql[f"{table}_no_{op}"]
        assert "RAISE(ABORT" in sql[f"{table}_no_{op}"]


def test_sources_and_activity_refuse_changes(conn):
    memory.add_source(conn, "alpaca_news", "Alpaca news", "news")
    activity.record(conn, "system", "start", now=NOW)
    for sql in (
        "UPDATE sources SET reliability = 1",
        "DELETE FROM sources",
        "UPDATE activity_log SET detail = 'x'",
        "DELETE FROM activity_log",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)


def test_cache_rows_may_be_replaced(conn):
    conn.execute("INSERT OR REPLACE INTO cache VALUES ('k', '2026-12-06', '1')")
    conn.execute("INSERT OR REPLACE INTO cache VALUES ('k', '2026-12-07', '2')")
    assert conn.execute("SELECT value FROM cache").fetchone()[0] == "2"


def test_records_cannot_be_rewritten_or_deleted(conn):
    rid, _ = memory.add(conn, news(), now=NOW)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE records SET title = 'changed' WHERE id = ?", (rid,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM records WHERE id = ?", (rid,))
    assert memory.get(conn, rid)["title"].startswith("Acme beats")


def test_naive_timestamps_are_refused(conn):
    with pytest.raises(db.BrainDBError, match="time zone"):
        memory.add(conn, news(retrieved_at=datetime(2026, 12, 6, 12, 0)), now=NOW)


def test_check_reports_a_missing_guard(conn):
    conn.execute("DROP TRIGGER records_no_update")
    assert "append-only guard missing: records_no_update" in db.check(conn)


def test_backup_and_restore_roundtrip(tmp_path):
    c = db.connect(tmp_path / "brain.db")
    rid, _ = memory.add(c, news(), now=NOW)
    for i in range(3):
        out = db.backup(c, tmp_path / "bk", now=NOW + timedelta(minutes=i), keep=2)
    assert len(list((tmp_path / "bk").glob("*.gz"))) == 2  # oldest pruned
    target = tmp_path / "restored.db"
    db.restore(out, target)
    r = db.connect(target)
    assert memory.get(r, rid)["ticker"] == "ACME" and db.check(r) == []
    with pytest.raises(db.BrainDBError, match="already exists"):
        db.restore(out, target)  # never overwrites
    c.close()
    r.close()


# ---------- memory records ----------


def test_record_has_required_fields(conn):
    rid, created = memory.add(conn, news(tags=["earnings", "guidance", "earnings"]), now=NOW)
    rec = memory.get(conn, rid)
    assert created and rec["version"] == 1 and rec["root_id"] == rid
    assert rec["created_at"] == "2026-12-06T18:00:00+00:00"
    assert rec["retrieved_at"] and rec["published_at"] and rec["source_url"]
    assert rec["tags"] == ["earnings", "guidance"]
    cur = conn.execute("SELECT * FROM current_records WHERE id = ?", (rid,)).fetchone()
    assert cur["first_created_at"] == cur["last_updated_at"] == rec["created_at"]


@pytest.mark.parametrize(
    "bad",
    [
        dict(evidence="rumour"),
        dict(confidence=1.5),
        dict(title="  "),
        dict(published_at=NOW + timedelta(days=1)),  # published after we read it
    ],
)
def test_invalid_records_are_refused(conn, bad):
    with pytest.raises(db.BrainDBError):
        memory.add(conn, news(**bad), now=NOW)


def test_same_story_from_another_outlet_is_not_new_evidence(conn):
    a, created_a = memory.add(conn, news(), now=NOW)
    b, created_b = memory.add(
        conn,
        news(
            title="ACME Beats Estimates; Raises Guidance - Yahoo Finance",
            source_url="https://example.com/b",
        ),
        now=NOW,
    )
    assert created_a and not created_b and a == b
    assert memory.coverage(conn, a) == 2  # two outlets ...
    other, _ = memory.add(conn, news(title="Acme names new CFO"), now=NOW)
    assert memory.independent_evidence(conn, [a, b, other]) == 2  # ... but one story


def test_correction_is_a_new_version_and_the_original_stays(conn):
    rid, _ = memory.add(conn, news(), now=NOW)
    fixed = news(title="Acme beats estimates, keeps guidance", evidence="verified")
    with pytest.raises(db.BrainDBError, match="reason"):
        memory.correct(conn, rid, fixed, reason=" ")
    v2 = memory.correct(
        conn, rid, fixed, reason="guidance was kept, not raised", now=NOW + timedelta(hours=2)
    )
    hist = memory.history(conn, v2)
    assert [h["version"] for h in hist] == [1, 2]
    assert hist[0]["title"].startswith("Acme beats estimates, raises")  # untouched
    assert hist[1]["supersedes"] == rid
    assert hist[1]["meta"]["correction_reason"] == "guidance was kept, not raised"
    with pytest.raises(db.BrainDBError, match="not the latest"):
        memory.correct(conn, rid, fixed, reason="again")
    cur = conn.execute("SELECT * FROM current_records WHERE root_id = ?", (rid,)).fetchall()
    assert [c["id"] for c in cur] == [v2]
    assert cur[0]["first_created_at"] < cur[0]["last_updated_at"]
    assert memory.independent_evidence(conn, [rid, v2]) == 1


def test_flags_are_added_never_removed(conn):
    rid, _ = memory.add(conn, news(), now=NOW)
    memory.flag(conn, rid, "outdated", "guidance changed")
    memory.flag(conn, rid, "disputed", "company denied")
    assert memory.flags(conn, rid) == ["disputed", "outdated"]
    memory.flag(conn, rid, "cleared", "rechecked")
    assert memory.flags(conn, rid) == []
    assert conn.execute("SELECT COUNT(*) FROM record_flags").fetchone()[0] == 3
    with pytest.raises(db.BrainDBError):
        memory.flag(conn, rid, "wrong", "x")
    with pytest.raises(db.BrainDBError, match="No record"):
        memory.flag(conn, "rec_missing", "outdated", "x")


def test_missing_records_are_never_invented(conn):
    assert memory.get(conn, "rec_nope") is None
    assert memory.history(conn, "rec_nope") == []
    with pytest.raises(db.BrainDBError):
        memory.link(conn, "rec_nope", "rec_other")
    with pytest.raises(db.BrainDBError):
        memory.correct(conn, "rec_nope", news(), reason="x")


def test_age_label_separates_current_from_historical(conn):
    rid, _ = memory.add(conn, news(), now=NOW)
    rec = memory.get(conn, rid)
    assert memory.age_label(rec, NOW) == "current"
    assert memory.age_label(rec, NOW + timedelta(days=40)) == "historical (40 days old)"


def test_keyword_index_is_filled_on_insert(conn):
    rid, _ = memory.add(conn, news(body="Revenue up 30% on data-center demand"), now=NOW)
    hit = conn.execute(
        "SELECT r.id FROM records_fts f JOIN records r ON r.rowid = f.rowid"
        " WHERE records_fts MATCH 'datacenter OR \"data center\"'"
    ).fetchall()
    assert [h["id"] for h in hit] == [rid]


# ---------- activity, usage, CLI ----------


def test_activity_log_scrubs_secrets(conn):
    activity.record(conn, "news", "fetch", "url?apikey=SECRET123&x=1", level="warning", now=NOW)
    row = conn.execute("SELECT * FROM activity_log").fetchone()
    assert "SECRET123" not in row["detail"] and row["level"] == "warning"


def test_usage_summary_counts_calls_and_failures(conn):
    activity.usage(conn, "alpaca", "/v2/stocks/bars", ok=True, calls=3, now=NOW)
    activity.usage(conn, "alpaca", "/v2/stocks/bars", ok=False, now=NOW)
    activity.usage(conn, "sec", "companyfacts", ok=True, now=NOW - timedelta(days=60))
    assert activity.usage_summary(conn, now=NOW) == [
        {"provider": "alpaca", "calls": 4, "failed": 1, "cost_usd": 0.0}
    ]


def test_cli_status_check_backup(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ATLAS_BRAIN_DB", str(tmp_path / "b.db"))
    monkeypatch.delenv("ATLAS_BRAIN_MODE", raising=False)
    assert cli(["status"]) == 0 and '"mode": "research"' in capsys.readouterr().out
    assert cli(["check"]) == 0 and "healthy" in capsys.readouterr().out
    assert cli(["backup"]) == 0
    assert list((tmp_path / "brain-backups").glob("brain-*.db.gz"))
    monkeypatch.setenv("ATLAS_BRAIN_MODE", "live")
    assert cli(["status"]) == 2 and "disabled" in capsys.readouterr().err
