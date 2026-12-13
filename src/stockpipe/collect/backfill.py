"""Per-stock history pack for bracket stocks, worked off `backfill_queue` one (symbol, dataset) at a time.

    enqueue_bracket(conn, trade_date) -> int      new queue rows for that day's in-target-bracket stocks
    run_backfill(conn, client, limit=None) -> dict  limit = max stocks (each finished), 0 = none
    dataset_requests(symbol, years, today=None) -> [(dataset, route, params)]   what one stock's pack calls
                                                  (route is the template; path param q = symbol)

A done row is never fetched again (credits are money). Before each item `Budget.can_spend(est, 'backfill')` must
say yes (the daily-snapshot reserve is off limits to backfill); when it says no, the run stops cleanly with status
`partial` and a reason that starts with 'budget'. A 402 stops it the same way. not_found -> 'skipped'; any other
error -> attempts + 1, 'failed' after MAX_ATTEMPTS, else left pending.

Credit estimates (from the route descriptions in docs/dalalos/openapi.json): a from_fy/to_fy or from/to range costs
one less than the fiscal years in it (10 years: 9); days > 1825 on price/valuation history is priced per fiscal year
(estimated years + 1); everything else 1. The estimate only gates the call; the ledger records what was charged.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

import duckdb

from stockpipe import stepkit
from stockpipe.collect import parsers as P
from stockpipe.dalalos.client import BudgetExceeded, DalalosClient, DalalosError, QuotaExceeded
from stockpipe.store import db

JOB = "backfill"
MAX_ATTEMPTS = 3

# dataset -> priority (lower first). Cheap, high-value datasets first so a thin budget still gets the basics.
PRIORITY = {"profile": 10, "financials_q": 20, "financials_a": 30, "shareholding": 40, "price_history": 50,
            "corporate_actions": 60, "dividends": 70, "pledge_trend": 80, "financial_trends": 90,
            "valuation_history": 100, "delivery_trends": 110, "events": 120}
DATASETS = tuple(PRIORITY)


def fiscal_year(d: date) -> int:
    """Indian fiscal year ending March: Dec 2026 -> 2027."""
    return d.year + (1 if d.month > 3 else 0)


def dataset_requests(symbol: str, years: int, today: date | None = None) -> list[tuple[str, str, dict]]:
    """(dataset, route template, params) for one stock's `years`-year pack, in the order backfill runs it.
    `symbol` is the value for the route's {q}; it is not part of params."""
    del symbol  # every route takes it as the {q} path parameter
    today = today or db.today_ist()
    fy_to = fiscal_year(today)
    fy_from = fy_to - years + 1
    rng = {"from_fy": fy_from, "to_fy": fy_to}
    reqs = {
        "price_history": ("/stocks/{q}/price-history", {"days": min(3653, years * 366), "adjusted": "true"}),
        "financials_q": ("/stocks/{q}/financials", {**rng, "period_type": "quarterly", "limit": 40}),
        "financials_a": ("/stocks/{q}/financials", {**rng, "period_type": "annual", "limit": 40}),
        "shareholding": ("/stocks/{q}/shareholding", {**rng, "limit": 40}),
        "corporate_actions": ("/stocks/{q}/corporate-actions", {"years": min(10, years)}),
        "dividends": ("/stocks/{q}/dividends", {"years": min(10, years)}),
        "events": ("/stocks/{q}/events", {"from": f"{fy_from - 1}-04-01", "to": today.isoformat(), "limit": 1000}),
        "profile": ("/stocks/{q}/profile", {}),
        "valuation_history": ("/stocks/{q}/valuation-history", {"detail": "summary", "days": 1825}),
        "delivery_trends": ("/stocks/{q}/delivery-trends", {"days": 1825}),
        "pledge_trend": ("/stocks/{q}/pledge-trend", {"limit": 16}),
        "financial_trends": ("/stocks/{q}/financial-trends", {"period_type": "quarterly", "limit": 20}),
    }
    return [(ds, *reqs[ds]) for ds in DATASETS]


def estimate_credits(params: dict) -> int:
    if "from_fy" in params and "to_fy" in params:
        return max(1, int(params["to_fy"]) - int(params["from_fy"]))
    if "from" in params:
        start = P.to_date(params["from"])
        end = P.to_date(params.get("to")) or db.today_ist()
        if start:
            return max(1, fiscal_year(end) - fiscal_year(start))
    days = int(params.get("days") or 0)
    if days > 1825:
        return (days + 364) // 365 + 1
    return 1


def _store(conn: duckdb.DuckDBPyConnection, symbol: str, dataset: str, params: dict, data: Any, today: date) -> int:
    now = db.now_utc()
    parsers: dict[str, Callable[[], tuple[str, list[dict]]]] = {
        "price_history": lambda: ("price_history", P.parse_price_history(
            symbol, data, now, adjusted=str(params.get("adjusted", "false")).lower() == "true")),
        "financials_q": lambda: ("financials", P.parse_financials(symbol, data, now, "quarterly")),
        "financials_a": lambda: ("financials", P.parse_financials(symbol, data, now, "annual")),
        "shareholding": lambda: ("shareholding", P.parse_shareholding(symbol, data, now)),
        "corporate_actions": lambda: ("corporate_actions", P.parse_corporate_actions(symbol, data, now)),
        "dividends": lambda: ("corporate_actions", P.parse_corporate_actions(symbol, data, now, "dividend")),
        "events": lambda: ("events", P.parse_events(symbol, data, now)),
        "profile": lambda: ("profile", [{"symbol": symbol, "body_json": P.dumps(data), "fetched_at": now}]
                            if data else []),
    }
    for ds in ("valuation_history", "delivery_trends", "pledge_trend", "financial_trends"):
        source = ds.replace("_", "-")
        parsers[ds] = (lambda s=source: ("metric_series", P.parse_metric_series(symbol, s, data, now, today)))
    table, rows = parsers[dataset]()
    return db.upsert(conn, table, rows)


def fetch_dataset(conn: duckdb.DuckDBPyConnection, client: DalalosClient, symbol: str, dataset: str, route: str,
                  params: dict, job: str, today: date | None = None) -> tuple[int, int]:
    """One call (all cursor pages) + parse + upsert. Returns (rows stored, credits charged). Raises client errors."""
    res = client.get(route, path_params={"q": symbol}, params=params, job=job, symbol=symbol,
                     cost=estimate_credits(params), today=today)
    return _store(conn, symbol, dataset, params, res.data, today or db.today_ist()), res.credits


def enqueue_bracket(conn: duckdb.DuckDBPyConnection, trade_date: date) -> int:
    syms = [r[0] for r in conn.execute(
        "SELECT symbol FROM bracket_daily WHERE trade_date = ? AND in_target_bracket ORDER BY symbol",
        [trade_date]).fetchall()]
    if not syms:
        return 0
    before = conn.execute("SELECT count(*) FROM backfill_queue").fetchone()[0]
    now = db.now_utc()
    conn.executemany(
        "INSERT OR IGNORE INTO backfill_queue (symbol, dataset, status, priority, enqueued_at)"
        " VALUES (?, ?, 'pending', ?, ?)", [[s, ds, PRIORITY[ds], now] for s in syms for ds in DATASETS])
    return conn.execute("SELECT count(*) FROM backfill_queue").fetchone()[0] - before


def _update(conn, symbol: str, dataset: str, **fields: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE backfill_queue SET {sets} WHERE symbol = ? AND dataset = ?",
                 [*fields.values(), symbol, dataset])


def run_backfill(conn: duckdb.DuckDBPyConnection, client: DalalosClient, limit: int | None = None,
                 today: date | None = None) -> dict:
    """`limit` = at most this many stocks (None: all). A stock is worked to the end of its pending datasets, and
    stocks already started (some dataset no longer pending) come first, so a stopped run is finished before a new
    stock is begun. limit=0 does nothing."""
    today = today or db.today_ist()
    if limit is not None and limit <= 0:
        return stepkit.result(JOB, "noop", f"limit {limit}: no stocks requested", counts={"pending": None})
    order = conn.execute(
        "SELECT symbol FROM backfill_queue GROUP BY symbol HAVING bool_or(status = 'pending')"
        " ORDER BY bool_or(status <> 'pending') DESC, min(priority), symbol"
        + (f" LIMIT {int(limit)}" if limit is not None else "")).fetchall()
    syms = [r[0] for r in order]
    pending = conn.execute(
        "SELECT symbol, dataset, attempts FROM backfill_queue WHERE status = 'pending'").fetchall()
    rank = {s: i for i, s in enumerate(syms)}
    queue = sorted(((s, d, a) for s, d, a in pending if s in rank),
                   key=lambda r: (rank[r[0]], PRIORITY.get(r[1], 999), r[1]))
    if not queue:
        return stepkit.result(JOB, "noop", "backfill queue is empty", counts={"pending": 0})
    years = client.settings.history_years
    counts = {"done": 0, "skipped": 0, "failed": 0, "retry": 0, "rows": 0, "credits": 0}
    stop_reason = ""
    reqs_by_symbol: dict[str, dict[str, tuple[str, dict]]] = {}
    for symbol, dataset, attempts in queue:
        if symbol not in reqs_by_symbol:
            reqs_by_symbol[symbol] = {ds: (r, p) for ds, r, p in dataset_requests(symbol, years, today)}
        if dataset not in reqs_by_symbol[symbol]:
            _update(conn, symbol, dataset, status="skipped", last_error=f"unknown dataset {dataset}")
            counts["skipped"] += 1
            continue
        route, params = reqs_by_symbol[symbol][dataset]
        est = estimate_credits(params)
        if not client.budget.can_spend(est, JOB, today):
            stop_reason = (f"budget: {client.budget.remaining()} credits left this month, reserve "
                           f"{client.budget.reserve(today)}, next item needs ~{est}")
            break
        try:
            n, credits = fetch_dataset(conn, client, symbol, dataset, route, params, JOB, today)
        except BudgetExceeded as e:
            stop_reason = f"budget: {e}"
            break
        except QuotaExceeded as e:
            stop_reason = f"budget: DalalOS quota exceeded (402): {e}"
            break
        except DalalosError as e:
            if e.reason_code == "not_found" or e.http_status == 404:
                _update(conn, symbol, dataset, status="skipped", attempts=attempts + 1, last_error=str(e)[:500],
                        done_at=db.now_utc())
                counts["skipped"] += 1
            else:
                failed = attempts + 1 >= MAX_ATTEMPTS
                _update(conn, symbol, dataset, status="failed" if failed else "pending", attempts=attempts + 1,
                        last_error=str(e)[:500])
                counts["failed" if failed else "retry"] += 1
            continue
        _update(conn, symbol, dataset, status="done", attempts=attempts + 1, credits_spent=credits,
                done_at=db.now_utc(), last_error=None)
        counts["done"] += 1
        counts["rows"] += n
        counts["credits"] += credits
    counts["pending"] = conn.execute("SELECT count(*) FROM backfill_queue WHERE status = 'pending'").fetchone()[0]
    if stop_reason or counts["failed"] or counts["retry"]:
        status = "partial"
    else:
        status = "ok"
    reason = stop_reason or f"{counts['done']} done, {counts['skipped']} skipped, " \
                            f"{counts['failed'] + counts['retry']} errors, {counts['pending']} pending"
    return stepkit.result(JOB, status, reason, counts=counts,
                          next_suggested=["backfill"] if counts["pending"] and not stop_reason else [])
