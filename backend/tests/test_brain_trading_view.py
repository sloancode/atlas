"""Trading Dashboard: live paper account drawn as dark tiles and inline SVG charts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.brain import dashboards, db, trading_view
from app.services.trading.learning import Trade

NOW = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)


def trade(sym, kind, entry, exit_, day, side="long", qty=10):
    ts = datetime(2026, 12, day, 15, 0, tzinfo=UTC).isoformat()
    return Trade(sym, kind, side, entry, exit_, (exit_ / entry - 1) * 100, ts, ts, qty, "bot exit")


def equity(vals, start=datetime(2026, 11, 30, 5, 0, tzinfo=UTC)):
    return [(start + timedelta(days=i), v) for i, v in enumerate(vals)]


def view():
    trades = [
        trade("AAPL", "nl", 100, 110, 1),  # +100
        trade("TSLA", "nl", 200, 190, 2),  # -100
        trade("NVDA", "ml", 50, 60, 3),  # +100
        trade("<b>X", "ms", 20, 18, 4, side="short"),  # +20 (short)
    ]
    return trading_view.from_inputs(
        trades, equity([100000, 100100, 99900, 100050, 100200]), [], NOW
    )


def test_numbers_come_from_the_trades_and_equity():
    v = view()
    assert v.card["trades"] == 4 and v.card["wins"] == 3
    assert round(v.card["pnl"]) == 120  # minus tiny estimated TAF fees
    assert trading_view.daily_changes(v.equity)[0][1] == 100
    dd = trading_view.drawdowns(v.equity)
    assert dd[2][1] == round((99900 / 100100 - 1) * 100, 2)
    cards = {c["name"]: c for c in trading_view.strategy_cards(v.trades)}
    assert cards["news long"]["trades"] == 2 and cards["news long"]["badge"] == "too few"
    assert cards["momentum short"]["pnl"] > 0


def test_page_has_tiles_charts_calendar_cards_and_escapes_text():
    text = trading_view.body(view())
    for want in ("Net P&amp;L", "Profit factor", "<svg", "December 2026", "ad-cards", "ad-table"):
        assert want in text
    assert "<b>X" not in text and "&lt;b&gt;X" in text  # ticker text is escaped
    assert "id=" not in text  # no SVG ids (they collide in Obsidian reading view)
    html_lines = [ln for ln in text.splitlines() if ln.startswith("<div")]
    assert html_lines and all("\n" not in ln for ln in html_lines)


def test_empty_account_says_so():
    v = trading_view.from_inputs([], [], [], NOW)
    text = trading_view.body(v)
    assert "No closed trades yet." in text and "No account history yet." in text


class Broken:
    def account(self):
        raise RuntimeError("401 unauthorized")


def test_unreachable_account_writes_no_numbers_and_snippet_lands_in_vault(tmp_path):
    vault = tmp_path / "Trading-Brain"
    vault.mkdir()
    conn = db.connect(":memory:")
    paths = dashboards.write_all(vault, conn, "2026-12-05", None, NOW, broker=Broken())
    assert trading_view.NOTE in paths
    page = (vault / trading_view.NOTE).read_text()
    assert "could not be read" in page and "401" in page and "$" not in page
    assert 'cssclasses:\n  - "atlas-dash"' in page
    css = tmp_path / ".obsidian" / "snippets" / "atlas-dashboard.css"
    assert ".atlas-dash" in css.read_text()
    master = (vault / dashboards.MASTER).read_text()
    assert "atlas-dash" in master and "[[Trading Dashboard]]" in master
