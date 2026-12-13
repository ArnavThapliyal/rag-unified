"""Monthly credit budget, read from the api_calls ledger (the client records every call's charged credits).

- spent(month)            credits charged in that IST month ('YYYY-MM', default this month)
- remaining()             settings.budget - spent()
- trading_days_left(today) weekdays from today to the month's end, minus market_calendar holidays, minus days whose
                          snapshot already ran (job_runs ok/noop): the snapshots still to come this month
- reserve(today)          settings.daily_snapshot_reserve per snapshot still to come (the setting is read as
                          credits per daily snapshot)
- can_spend(credits, job) the snapshot job may use the reserve; every other job (backfill, refresh, ...) may not
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

import duckdb

from stockpipe.config import Settings, get_settings
from stockpipe.store import db

RESERVE_JOBS = frozenset({"snapshot"})


class Budget:
    def __init__(self, conn: duckdb.DuckDBPyConnection, settings: Settings | None = None):
        self.conn = conn
        self.settings = settings or get_settings()

    def spent(self, month: str | None = None) -> int:
        m = month or db.month_ist()
        row = self.conn.execute("SELECT COALESCE(SUM(credits_charged), 0) FROM api_calls WHERE month_ist = ?",
                                [m]).fetchone()
        return int(row[0])

    def remaining(self) -> int:
        return self.settings.budget - self.spent()

    def _holidays(self, start: date, end: date) -> set[date]:
        rows = self.conn.execute(
            "SELECT DISTINCT event_date FROM market_calendar WHERE kind = 'holiday' AND event_date BETWEEN ? AND ?",
            [start, end]).fetchall()
        return {r[0] for r in rows}

    def trading_days_left(self, today: date | None = None) -> int:
        today = today or db.today_ist()
        end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        holidays = self._holidays(today, end)
        n, d = 0, today
        while d <= end:
            if d.weekday() < 5 and d not in holidays and not db.job_done(self.conn, "snapshot", d.isoformat()):
                n += 1
            d += timedelta(days=1)
        return n

    def reserve(self, today: date | None = None) -> int:
        return self.settings.daily_snapshot_reserve * self.trading_days_left(today)

    def can_spend(self, credits: int, job: str, today: date | None = None) -> bool:
        avail = self.remaining()
        if job not in RESERVE_JOBS:
            avail -= self.reserve(today)
        return credits <= avail
