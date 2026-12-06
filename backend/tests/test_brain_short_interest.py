"""FINRA short interest: parsing either layout, finding the newest file, point in time."""

from datetime import UTC, date, datetime

import httpx
import pytest
import respx

from app.brain import agents, db, short_interest
from app.brain.fetch import Fetcher

NOW = datetime(2026, 12, 7, 23, 0, tzinfo=UTC)
PIPE = (
    "accountingYearMonthNumber|symbolCode|issueName|currentShortPositionQuantity|"
    "previousShortPositionQuantity|averageDailyVolumeQuantity|daysToCoverQuantity|settlementDate\n"
    "20261113|AAPL|Apple|120000000|100000000|50000000|2.4|2026-11-13\n"
    "20261113|GME|GameStop|60000000|58000000|6000000|10.0|2026-11-13\n"
    "20261113|ZZZZ|Other|5|5|1|5|2026-11-13\n"
)
COMMA = (
    "issueSymbolIdentifier,settlementDate,issueName,currentShortShareNumber,"
    'previousShortShareNumber,daysToCoverNumber\nAAPL,2026-10-31,Apple,"1,000",900,1.5\n'
)


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def fetcher(conn):
    return Fetcher(conn, "finra", sleep=lambda s: None, now=lambda: NOW, waits=(1, 1))


def test_parse_both_layouts_and_reject_unknown():
    rows = short_interest.parse(PIPE, {"AAPL", "GME"})
    assert [r["symbol"] for r in rows] == ["AAPL", "GME"]
    assert rows[1]["days_to_cover"] == 10.0 and rows[0]["previous_short_shares"] == 1e8
    c = short_interest.parse(COMMA)
    assert c[0]["short_shares"] == 1000 and c[0]["settlement_date"] == "2026-10-31"
    with pytest.raises(ValueError):
        short_interest.parse("<html>blocked</html>")


def test_candidate_days_are_mid_and_end_of_month_weekdays():
    days = short_interest.candidate_days(date(2026, 12, 7), None)
    assert days[0] == date(2026, 11, 30) and date(2026, 11, 13) in days
    assert all(d.weekday() < 5 for d in days) and date(2026, 11, 20) not in days
    assert short_interest.candidate_days(date(2026, 12, 7), date(2026, 11, 27)) == [
        date(2026, 11, 30)
    ]


@respx.mock
def test_update_finds_newest_file_past_missing_days(conn):
    respx.get(url__regex=r".*shrt2026113\d\.csv|.*shrt2026112\d\.csv").mock(
        return_value=httpx.Response(404)
    )
    respx.get(short_interest.FILE_URL.format(day="20261113")).mock(
        return_value=httpx.Response(200, text=PIPE)
    )
    respx.get(url__regex=r".*shrt202611(0|1[4-6]).*").mock(return_value=httpx.Response(404))
    out = short_interest.update(conn, fetcher(conn), ["AAPL", "GME"], NOW)
    assert out["stored"] == 2 and out["settlement"] == "2026-11-13"
    again = short_interest.update(conn, fetcher(conn), ["AAPL"], datetime(2026, 11, 20, tzinfo=UTC))
    assert again["fresh"]


@respx.mock
def test_nothing_found_is_reported_not_invented(conn):
    respx.get(url__regex=r".*cdn\.finra\.org.*").mock(return_value=httpx.Response(404))
    out = short_interest.update(conn, fetcher(conn), ["AAPL"], NOW)
    assert out["stored"] == 0 and out["errors"]
    assert conn.execute("SELECT COUNT(*) FROM short_interest").fetchone()[0] == 0


def test_latest_for_respects_publication_lag(conn):
    conn.execute(
        "INSERT INTO short_interest VALUES ('GME','2026-11-13',6e7,5.8e7,6e6,10.0,'u','t')"
    )
    assert short_interest.latest_for(conn, "GME", "2026-11-20") is None  # not published yet
    si = short_interest.latest_for(conn, "GME", "2026-12-01")
    assert si["days_to_cover"] == 10.0
    rep = agents.stock_analyst(conn, "GME", "2026-12-01", 25.0)
    assert rep.stance == "unavailable"  # no SEC numbers stored: short interest alone isn't enough
