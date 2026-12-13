from datetime import UTC, date, datetime

import pytest

from stockpipe.config import Settings
from stockpipe.dalalos.budget import Budget
from stockpipe.store import db


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def settings(**kw):
    base = {"plan": "pro", "monthly_budget": 1000, "daily_snapshot_reserve": 10}
    base.update(kw)
    return Settings(**base)


def spend(conn, credits, called_at=None, job="backfill"):
    db.record_api_call(conn, route="/x", path="/x", credits_charged=credits, job=job, called_at=called_at)


def test_spent_by_month_and_remaining(conn):
    spend(conn, 7)
    spend(conn, 3)
    spend(conn, 100, called_at=datetime(2020, 1, 15, tzinfo=UTC))
    b = Budget(conn, settings())
    assert b.spent() == 10
    assert b.spent("2020-01") == 100
    assert b.remaining() == 990


def test_budget_defaults_to_plan_minus_margin(conn):
    b = Budget(conn, Settings(plan="pro", monthly_budget=None))
    assert b.remaining() == 19_000


def test_trading_days_left_skips_weekends_holidays_and_done_snapshots(conn):
    # 2026-12-21 is a Monday; the weekdays left in December from it: 21,22,23,24,25,28,29,30,31 = 9.
    b = Budget(conn, settings())
    assert b.trading_days_left(date(2026, 12, 21)) == 9
    conn.execute("INSERT INTO market_calendar VALUES ('2026-12-25', 'holiday', NULL, 'Christmas', now())")
    assert b.trading_days_left(date(2026, 12, 21)) == 8
    db.mark_job(conn, "snapshot", "2026-12-21", "ok")
    assert b.trading_days_left(date(2026, 12, 21)) == 7
    assert b.trading_days_left(date(2026, 12, 31)) == 1
    assert b.reserve(date(2026, 12, 21)) == 70


def test_can_spend_snapshot_may_use_reserve_others_may_not(conn):
    spend(conn, 900)  # 100 left
    b = Budget(conn, settings())
    today = date(2026, 12, 21)  # 9 trading days left -> reserve 90
    assert b.can_spend(10, "backfill", today)
    assert not b.can_spend(11, "backfill", today)
    assert not b.can_spend(11, "refresh", today)
    assert b.can_spend(100, "snapshot", today)
    assert not b.can_spend(101, "snapshot", today)
