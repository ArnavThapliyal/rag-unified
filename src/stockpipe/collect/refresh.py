"""Weekly upkeep for the bracket stocks (latest bracket_daily day, in_target_bracket):

1. events without a range (`days`=RECENT_EVENT_DAYS, 1 credit each) -> events
2. /changes/financials for the bracket as a watchlist (<= 250 symbols per call), from where the last refresh left
   off (`next_since` + `next_after_id` kept in job_runs.detail_json; first run: 7 days back), paged with
   has_more -> for each changed symbol, re-pull recent quarterly + annual financials and shareholding (unranged
   calls, 1 credit each, instead of the 9-credit 10-year range).

Run key = ISO week (e.g. '2026-W50'): a second run in the same week is a noop. Every call is budget-checked with
job 'refresh' (the snapshot reserve is off limits); when the budget says no the run stops with status partial and a
reason starting with 'budget'. Without a cursor to resume from, a partial week is re-run next time.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta

import duckdb

from stockpipe import stepkit
from stockpipe.collect import parsers as P
from stockpipe.collect.backfill import fetch_dataset
from stockpipe.dalalos.client import BudgetExceeded, DalalosClient, DalalosError, QuotaExceeded
from stockpipe.store import db

JOB = "refresh"
RECENT_EVENT_DAYS = 10
WATCHLIST_MAX = 250
CHANGES_LIMIT = 500
MAX_CHANGE_PAGES = 50

REPULL = (
    ("financials_q", "/stocks/{q}/financials", {"period_type": "quarterly", "limit": 8}),
    ("financials_a", "/stocks/{q}/financials", {"period_type": "annual", "limit": 3}),
    ("shareholding", "/stocks/{q}/shareholding", {"limit": 8}),
)


class _Stop(Exception):
    pass


def week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def bracket_symbols(conn: duckdb.DuckDBPyConnection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT symbol FROM bracket_daily WHERE in_target_bracket AND trade_date ="
        " (SELECT max(trade_date) FROM bracket_daily) ORDER BY symbol").fetchall()]


def _last_cursor(conn: duckdb.DuckDBPyConnection) -> tuple[str | None, int | None]:
    rows = conn.execute("SELECT detail_json FROM job_runs WHERE job = ? ORDER BY finished_at DESC NULLS LAST",
                        [JOB]).fetchall()
    for (detail,) in rows:
        try:
            d = json.loads(detail or "{}")
        except ValueError:
            continue
        if d.get("next_since"):
            return d["next_since"], d.get("next_after_id")
    return None, None


def _changed_symbols(data, meta: dict) -> tuple[set[str], str | None, int | None, bool]:
    rows = P.rows_of(data, ("changes", "rows", "data", "items", "versions"))
    syms = {str(s) for r in rows if (s := P.pick(r, ("symbol", "nse_symbol", "bse_code", "isin")))}
    src = data if isinstance(data, dict) else {}
    next_since = src.get("next_since") or meta.get("next_since")
    next_after = src.get("next_after_id") or meta.get("next_after_id")
    if next_after is None and rows:
        next_after = P.pick(rows[-1], ("version_id", "id"))
    has_more = bool(src.get("has_more", meta.get("has_more", False)))
    return syms, next_since, next_after, has_more


def run_refresh(conn: duckdb.DuckDBPyConnection, client: DalalosClient, today: date | None = None) -> dict:
    today = today or db.today_ist()
    key = week_key(today)
    if db.job_done(conn, JOB, key):
        return stepkit.result(JOB, "noop", f"refresh for {key} already done", run_key=key)
    syms = bracket_symbols(conn)
    if not syms:
        return stepkit.result(JOB, "noop", "no bracket stocks yet (run snapshot + bracket first)", run_key=key)
    started = db.now_utc()
    counts = {"symbols": len(syms), "events": 0, "changed_symbols": 0, "repulled": 0, "errors": 0, "credits": 0}
    errors: list[str] = []
    stop_reason = ""
    cursors: list[tuple[str, int | None]] = []

    def call(symbol: str, dataset: str, route: str, params: dict) -> None:
        if not client.budget.can_spend(1, JOB, today):
            raise _Stop(f"budget: {client.budget.remaining()} credits left, reserve {client.budget.reserve(today)}")
        try:
            n, credits = fetch_dataset(conn, client, symbol, dataset, route, params, JOB, today)
        except (BudgetExceeded, QuotaExceeded) as e:
            raise _Stop(f"budget: {e}") from e
        except DalalosError as e:
            counts["errors"] += 1
            errors.append(f"{symbol}/{dataset}: {e}"[:300])
            return
        counts["credits"] += credits
        if dataset == "events":
            counts["events"] += n
        else:
            counts["repulled"] += 1

    since, after_id = _last_cursor(conn)
    resumed = bool(since)
    if not since:
        since = datetime.combine(today - timedelta(days=7), time(0), tzinfo=UTC).isoformat()
    try:
        for s in syms:
            call(s, "events", "/stocks/{q}/events", {"days": RECENT_EVENT_DAYS})

        bracket = set(syms)
        changed: set[str] = set()
        for i in range(0, len(syms), WATCHLIST_MAX):
            chunk = syms[i:i + WATCHLIST_MAX]
            c_since, c_after = since, after_id
            advanced = False
            for _ in range(MAX_CHANGE_PAGES):
                if not client.budget.can_spend(1, JOB, today):
                    raise _Stop(f"budget: {client.budget.remaining()} credits left before /changes/financials")
                params = {"symbols": ",".join(chunk), "since": c_since, "limit": CHANGES_LIMIT}
                if c_after is not None:
                    params["after_id"] = c_after
                try:
                    res = client.get("/changes/financials", params=params, job=JOB, all_pages=False, today=today)
                except (BudgetExceeded, QuotaExceeded) as e:
                    raise _Stop(f"budget: {e}") from e
                counts["credits"] += res.credits
                got, n_since, n_after, more = _changed_symbols(res.data, res.meta)
                changed |= got & bracket
                if n_since:
                    c_since, c_after, advanced = n_since, n_after, True
                if not more or not n_since:
                    break
            # A chunk that reported no next_since (nothing for its symbols) says nothing about where the feed
            # stands, so it must not hold the stored cursor back at the old `since`.
            if advanced:
                cursors.append((c_since, c_after))
        counts["changed_symbols"] = len(changed)
        for s in sorted(changed):
            for dataset, route, params in REPULL:
                call(s, dataset, route, params)
    except _Stop as e:
        stop_reason = str(e)
    except DalalosError as e:
        errors.append(f"changes/financials: {e}"[:300])
        counts["errors"] += 1

    status = "partial" if stop_reason or errors else "ok"
    detail = {"counts": counts, "errors": errors[:20], "stop": stop_reason}
    if status == "ok":
        # Several watchlist chunks read the same feed: resume from the earliest chunk that advanced, so nothing is
        # skipped; when none advanced, keep the cursor we started from (if it was a stored one).
        if cursors:
            new_since, new_after = min(cursors, key=lambda c: (str(c[0]), c[1] or 0))
        else:
            new_since, new_after = (since, after_id) if resumed else (None, None)
        if new_since:
            detail.update(next_since=new_since, next_after_id=new_after)
    db.mark_job(conn, JOB, key, status, credits=counts["credits"], detail=detail, started_at=started)
    reason = stop_reason or (f"{len(errors)} errors" if errors else
                             f"{counts['events']} events, {counts['changed_symbols']} changed symbols")
    return stepkit.result(JOB, status, reason, counts=counts, run_key=key)
