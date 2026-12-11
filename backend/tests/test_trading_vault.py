"""Obsidian vault notes: owner rules, journal and status notes, git sync (no network)."""

import subprocess
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

from app.services.trading import server, vault

RULES = """# Bot rules

## Never buy

List one ticker per line, like `- TSLA`.

- tsla
- `GME`
- [ ] BTC/USD
- not a ticker at all
-

## Notes for the analyst

Anything written here is shown to the Claude analyst with every trade it reviews
(only when the analyst is turned on with an Anthropic key). Plain sentences work best.
For example: "Be extra careful with tiny biotech stocks."
Avoid Chinese small caps.
"""

NOW = datetime(2026, 12, 7, 15, 30, tzinfo=UTC)  # 10:30 New York


def test_parse_rules():
    r = vault.parse_rules(RULES)
    assert r.never_buy == {"TSLA", "GME", "BTC/USD"}
    assert r.analyst_notes == "Avoid Chinese small caps."
    assert vault.parse_rules("no headings here") == vault.Rules()


def test_read_rules_missing_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_VAULT_DIR", raising=False)
    assert vault.read_rules() == vault.Rules()
    assert vault.read_rules(tmp_path) == vault.Rules()  # no rules note yet
    (tmp_path / vault.RULES_FILE).write_text(RULES)
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path))
    assert "TSLA" in vault.read_rules().never_buy


def test_filter_entries_only_blocks_new_entries():
    acts = [
        SimpleNamespace(action="buy", symbol="TSLA"),
        SimpleNamespace(action="sell", symbol="TSLA"),
        SimpleNamespace(action="crypto_buy", symbol="BTC/USD"),
        SimpleNamespace(action="buy", symbol="AAPL"),
    ]
    skipped = []
    out = vault.filter_entries(acts, {"TSLA", "BTCUSD"}, skipped)
    assert [(a.action, a.symbol) for a in out] == [("sell", "TSLA"), ("buy", "AAPL")]
    assert [s["symbol"] for s in skipped] == ["TSLA", "BTC/USD"]
    assert vault.filter_entries(acts, set(), skipped) is acts


def _report():
    return {
        "market_regime": "confirmed uptrend",
        "rounds": [
            {
                "summary": {
                    "equity": 101234.5,
                    "day_pnl_pct": 0.4,
                    "drawdown_pct": 1.2,
                    "positions": 3,
                    "longs": 3,
                    "shorts": 0,
                    "entries_today": 2,
                    "strategies": {
                        "nl": {"status": "active", "mult": 1.0, "trades": 12, "avg_ret_pct": 1.5}
                    },
                },
                "skipped": [{"symbol": "TSLA", "reason": "on your Never buy list (Bot rules.md)"}],
                "results": [
                    {"action": "buy", "symbol": "AAPL", "ok": True, "result": "bought 10 AAPL"},
                    {"action": "cancel", "symbol": "MSFT", "ok": True, "result": "cancelled"},
                    {"action": "buy", "symbol": "NVDA", "ok": True, "result": "already placed"},
                    {"action": "short", "symbol": "XYZ", "ok": False, "result": "not shortable"},
                ],
            }
        ],
        "analyst": {
            "decisions": {
                "AMD": {"verdict": "reject", "size": 0, "reason": "old news"},
                "AAPL": {"verdict": "approve", "size": 1, "reason": "fine"},
            }
        },
        "predictions": {
            "orders": [
                {"placed": True, "action": "buy", "qty": 5, "symbol": "KX1", "outcome": "yes"}
            ]
        },
    }


def test_record_cycle_writes_journal_and_status(tmp_path):
    vault.record_cycle(_report(), NOW, "market open | placed: bought 10 AAPL", tmp_path)
    journal = (tmp_path / "Journal" / "2026-12-07.md").read_text()
    assert journal.startswith("# Monday December 7, 2026")
    assert "10:30 ✅ buy AAPL: bought 10 AAPL" in journal
    assert "❌ failed short XYZ: not shortable" in journal
    assert "🧠 analyst reject AMD: old news" in journal
    assert "🎲 prediction buy 5 KX1 yes" in journal
    assert "🚫 skipped TSLA" in journal
    assert "MSFT" not in journal and "NVDA" not in journal and "approve" not in journal
    status = (tmp_path / "Status.md").read_text()
    assert "Equity: $101,234.50" in status
    assert "| nl | active | 12 | 1.50 | 1.00 |" in status
    assert "confirmed uptrend" in status


def test_quiet_cycle_adds_nothing_and_errors_are_not_repeated(tmp_path):
    vault.record_cycle({"rounds": [{"summary": {}}]}, NOW, "market closed", tmp_path)
    assert not (tmp_path / "Journal").exists()
    for _ in range(3):
        vault.record_cycle({"error": "Alpaca 503"}, NOW, "ERROR Alpaca 503", tmp_path)
    journal = (tmp_path / "Journal" / "2026-12-07.md").read_text()
    assert journal.count("cycle error: Alpaca 503") == 1
    assert "Last cycle failed" in (tmp_path / "Status.md").read_text()


class FakeGit:
    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def __call__(self, args, cwd):
        self.calls.append(args[0])
        code = 1 if args[0] in self.fail else 0
        return subprocess.CompletedProcess(args, code, "", "boom" if code else "")


def test_sync_once(tmp_path):
    git = FakeGit(fail={"diff"})  # "diff --quiet" fails = there are changes to commit
    assert vault.sync_once(tmp_path, git) == "ok"
    assert git.calls == ["add", "diff", "commit", "pull", "push"]
    git = FakeGit(fail={"pull"})
    assert vault.sync_once(tmp_path, git).startswith("pull failed")
    assert git.calls[-1] == "rebase"  # aborted, retried next time
    assert vault.sync_once(tmp_path, FakeGit(fail={"push"})).startswith("push failed")


def test_syncer_waits_between_syncs(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_VAULT_SYNC_MINUTES", "10")
    t = [0.0]
    logs = []
    git = FakeGit()
    s = vault.Syncer(tmp_path, logs.append, clock=lambda: t[0], run=git)
    assert s.maybe_sync(background=False)
    assert not s.maybe_sync(background=False)
    t[0] = 601
    assert s.maybe_sync(background=False)
    assert s.maybe_sync(force=True, background=False)
    assert logs == ["vault sync: ok"]  # logged once, not every time


def test_serve_writes_vault_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_VAULT_DIR", str(tmp_path))
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path / "state"))
    synced = []
    monkeypatch.setattr(vault, "sync_once", lambda folder, run=None: synced.append(folder) or "ok")
    stop = threading.Event()

    def cycle(key, secret, dry_run, why):
        stop.set()
        return _report()

    n = server.serve(
        "k", "s", dry_run=True, stop=stop, trigger=server.Trigger(), cycle=cycle, buzz=False
    )
    assert n == 1
    assert (tmp_path / "Status.md").exists()
    assert synced  # final sync on stop


def test_repeat_rejections_not_journaled():
    report = {
        "analyst": {
            "decisions": {
                "LTC/USD": {"verdict": "reject", "size": 0.0, "reason": "again", "repeat": True},
                "DOT/USD": {"verdict": "reject", "size": 0.0, "reason": "weak breakout"},
            }
        }
    }
    lines = vault.journal_lines(report, NOW)
    assert len(lines) == 1 and "DOT/USD" in lines[0]


def test_advice_only_verdicts_labelled_in_journal():
    report = {
        "analyst": {
            "advise_only": True,
            "decisions": {"AAA": {"verdict": "reject", "size": 0.0, "reason": "weak"}},
        }
    }
    [line] = vault.journal_lines(report, NOW)
    assert "would reject (advice only) AAA: weak" in line


def test_reject_kept_small_labelled_in_journal():
    report = {
        "analyst": {
            "advise_only": False,
            "reject_mult": 0.25,
            "decisions": {"AAA": {"verdict": "reject", "size": 0.0, "reason": "weak"}},
        }
    }
    [line] = vault.journal_lines(report, NOW)
    assert "analyst reject (kept at x0.25 to keep learning) AAA: weak" in line
