from datetime import datetime

import pytest

from stockpipe.loop import Loop
from stockpipe.store.db import IST


@pytest.fixture(autouse=True)
def _logs(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCKPIPE_LOGS", str(tmp_path / "logs"))
    monkeypatch.setenv("STOCKPIPE_DB", str(tmp_path / "x.duckdb"))


def make(now, results=None):
    calls = []
    results = results or {}

    def runner(step, *args):
        calls.append(step)
        return results.get(step, {"step": step, "status": "ok"})

    lp = Loop(once=True, now_fn=lambda: now, runner=runner)
    return lp, calls


def test_before_snapshot_time_only_backfill():
    lp, calls = make(datetime(2026, 12, 14, 10, 0, tzinfo=IST))  # Monday morning
    lp.tick()
    assert calls == ["backfill"]


def test_evening_runs_daily_chain_once():
    now = datetime(2026, 12, 14, 19, 45, tzinfo=IST)
    lp, calls = make(now)
    lp.tick()
    assert calls == ["snapshot", "bracket", "screen", "backfill"]
    calls.clear()
    lp.tick()
    assert calls == ["backfill"]  # daily chain not repeated the same day


def test_holiday_noop_skips_bracket_and_screen():
    lp, calls = make(datetime(2026, 12, 14, 20, 0, tzinfo=IST),
                     {"snapshot": {"status": "noop", "reason": "not a trading day"}})
    lp.tick()
    assert calls == ["snapshot", "backfill"]


def test_budget_stop_pauses_backfill_for_the_month():
    lp, calls = make(datetime(2026, 12, 14, 10, 0, tzinfo=IST),
                     {"backfill": {"status": "partial", "reason": "stopped: monthly budget reached"}})
    lp.tick()
    calls.clear()
    lp.tick()
    assert "backfill" not in calls


def test_sunday_refresh_then_report():
    lp, calls = make(datetime(2026, 12, 13, 10, 0, tzinfo=IST))  # Sunday
    lp.tick()
    assert calls == ["backfill", "refresh", "report"]
    calls.clear()
    lp.tick()
    assert calls == ["backfill"]


def test_failed_refresh_blocks_report():
    lp, calls = make(datetime(2026, 12, 13, 10, 0, tzinfo=IST), {"refresh": {"status": "failed"}})
    lp.tick()
    assert "report" not in calls


def test_unpublished_snapshot_retries_after_half_an_hour():
    now = datetime(2026, 12, 14, 19, 45, tzinfo=IST)
    lp, calls = make(now, {"snapshot": {"status": "retry_later"}})
    lp.tick()
    assert calls[0] == "snapshot"
    calls.clear()
    lp.now_fn = lambda: datetime(2026, 12, 14, 20, 0, tzinfo=IST)
    lp.tick()
    assert "snapshot" not in calls
    lp.now_fn = lambda: datetime(2026, 12, 14, 20, 20, tzinfo=IST)
    lp.tick()
    assert "snapshot" in calls
