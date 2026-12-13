"""Daily snapshot: the whole market from /screen (paged by cursor) -> daily_snapshot + securities; market FII/DII
flow -> fii_dii; /calendar (next 30 days) -> market_calendar.

/screen row key -> daily_snapshot column (first key present wins; a {"value": x} wrapper is unwrapped; every key not
used for a column is kept in extra_json):

    symbol          symbol, nse_symbol, ticker, bse_code
    isin            isin
    name            name, company_name, company
    sector          sector, sector_name, industry_group
    series          series
    close           close, last_price, price, ltp, cmp
    market_cap_cr   market_cap_cr, market_cap, mcap, market_cap_crore   (read as INR crore, the API's unit)
    pe              pe, pe_ttm, price_to_earnings
    pb              pb, price_to_book
    roe             roe, roe_ttm
    roce            roce
    debt_to_equity  debt_to_equity, de_ratio, debt_equity
    revenue_growth  revenue_growth, yoy_revenue_growth, revenue_growth_yoy, sales_growth
    profit_growth   profit_growth, yoy_net_income_growth, net_income_growth, profit_growth_yoy
    promoter_pct    promoter_pct, promoter_holding, promoter_holding_pct
    pledge_pct      pledge_pct, pledged_pct, promoter_pledge_pct
    surveillance    surveillance, surveillance_stage, asm_stage, gsm_stage, asm
    industry        industry, industry_name                                (securities only)
    bse_code        bse_code                                               (securities only)

trade_date = the row's own date key (trade_date, date, as_of) if present, else the envelope's `as_of`, else the
snapshot day. When the screen's data is older than the snapshot day the rows are stored under their own date and
the run is `partial` (reason stale) so the scheduler tries again later; job_runs is keyed on the snapshot day.

Non-trading days (Saturday, Sunday, a market_calendar 'holiday') and days whose snapshot already ran return
`noop` without a call.

Before the ~235-credit whole-market screen, `/screen/data-as-of` (1 credit) says which trading day the data is for.
If that day is older than today and already stored: before 23:00 IST the run returns `retry_later` (today's data is
not published yet); from 23:00 IST, or for a past date, today is taken as a market holiday and the run is `noop`.
The 30-day `/calendar` (bulk-priced per row, thousands of rows in results season) is fetched at most once a week.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import duckdb

from stockpipe import stepkit
from stockpipe.collect.parsers import dumps, num, pick, rows_of, text, to_date
from stockpipe.dalalos.client import BudgetExceeded, DalalosClient, DalalosError, QuotaExceeded
from stockpipe.store import db

JOB = "snapshot"
SCREEN_PAGE = 100  # /screen limit max
CALENDAR_EVERY_DAYS = 7
HOLIDAY_AFTER_HOUR_IST = 23
ASOF_KEYS = ("latest_trading_day", "last_trading_day", "latest_trade_date", "trading_day", "trade_date", "as_of")

FIELD_MAP: dict[str, tuple[str, ...]] = {
    "symbol": ("symbol", "nse_symbol", "ticker", "bse_code"),
    "isin": ("isin",),
    "name": ("name", "company_name", "company"),
    "sector": ("sector", "sector_name", "industry_group"),
    "series": ("series",),
    "close": ("close", "last_price", "price", "ltp", "cmp"),
    "market_cap_cr": ("market_cap_cr", "market_cap", "mcap", "market_cap_crore"),
    "pe": ("pe", "pe_ttm", "price_to_earnings"),
    "pb": ("pb", "price_to_book"),
    "roe": ("roe", "roe_ttm"),
    "roce": ("roce",),
    "debt_to_equity": ("debt_to_equity", "de_ratio", "debt_equity"),
    "revenue_growth": ("revenue_growth", "yoy_revenue_growth", "revenue_growth_yoy", "sales_growth"),
    "profit_growth": ("profit_growth", "yoy_net_income_growth", "net_income_growth", "profit_growth_yoy"),
    "promoter_pct": ("promoter_pct", "promoter_holding", "promoter_holding_pct"),
    "pledge_pct": ("pledge_pct", "pledged_pct", "promoter_pledge_pct"),
    "surveillance": ("surveillance", "surveillance_stage", "asm_stage", "gsm_stage", "asm"),
}
TEXT_COLS = {"symbol", "isin", "name", "sector", "series", "surveillance"}
SEC_ONLY = {"industry": ("industry", "industry_name"), "bse_code": ("bse_code",)}
ROW_DATE_KEYS = ("trade_date", "date", "as_of")


def is_trading_day(conn: duckdb.DuckDBPyConnection, d: date) -> bool:
    if d.weekday() >= 5:
        return False
    row = conn.execute("SELECT 1 FROM market_calendar WHERE kind = 'holiday' AND event_date = ? LIMIT 1",
                       [d]).fetchone()
    return row is None


def map_screen_row(row: dict, trade_date: date, fetched_at) -> tuple[dict, dict] | None:
    """(daily_snapshot row, securities fields) for one /screen row; None when it has no symbol."""
    out: dict[str, Any] = {}
    used: set[str] = set()
    for col, keys in FIELD_MAP.items():
        # Every candidate key is a known column (a null or a second spelling adds nothing to extra_json).
        used.update(k for k in keys if k in row)
        v = pick(row, keys)
        out[col] = text(v) if col in TEXT_COLS else num(v)
    if not out["symbol"]:
        return None
    sec = {c: text(pick(row, keys)) for c, keys in SEC_ONLY.items()}
    used.update(k for keys in SEC_ONLY.values() for k in keys if k in row)
    d = to_date(pick(row, ROW_DATE_KEYS)) or trade_date
    used.update(k for k in ROW_DATE_KEYS if k in row)
    rest = {k: v for k, v in row.items() if k not in used}
    out.update(trade_date=d, extra_json=dumps(rest) if rest else None, fetched_at=fetched_at)
    return out, sec


def _store_securities(conn: duckdb.DuckDBPyConnection, snaps: list[dict], secs: list[dict], fetched_at) -> int:
    first = dict(conn.execute("SELECT symbol, first_seen FROM securities").fetchall())
    rows = []
    for s, extra in zip(snaps, secs):
        rows.append({"symbol": s["symbol"], "isin": s["isin"], "bse_code": extra.get("bse_code"),
                     "name": s["name"], "sector": s["sector"], "industry": extra.get("industry"),
                     "series": s["series"], "first_seen": first.get(s["symbol"]) or s["trade_date"],
                     "last_seen": s["trade_date"], "fetched_at": fetched_at})
    return db.upsert(conn, "securities", rows)


def _fii_dii(conn, client: DalalosClient, today: date, fetched_at) -> int:
    res = client.get("/market-fii-dii-flow", params={"from": (today - timedelta(days=7)).isoformat(),
                                                     "to": today.isoformat(), "segment": "cash"}, job=JOB,
                     today=today)
    rows = []
    for r in rows_of(res.data, ("rows", "flows", "data", "series", "history", "days")):
        d = to_date(pick(r, ("trade_date", "date")))
        if d is None:
            continue
        rows.append({"trade_date": d, "segment": text(r.get("segment")) or "cash",
                     "fii_net_cr": num(pick(r, ("fii_net_cr", "fii_net", "fii_net_value", "fpi_net", "fii"))),
                     "dii_net_cr": num(pick(r, ("dii_net_cr", "dii_net", "dii_net_value", "dii"))),
                     "fetched_at": fetched_at})
    return db.upsert(conn, "fii_dii", rows)


def _calendar(conn, client: DalalosClient, today: date, fetched_at, days: int = 30) -> int:
    end = today + timedelta(days=days)
    res = client.get("/calendar", params={"from": today.isoformat(), "to": end.isoformat(), "limit": 2000}, job=JOB,
                     today=today)
    seen: dict[tuple, list] = {}
    for r in rows_of(res.data, ("events", "rows", "data", "items", "calendar")):
        d = to_date(pick(r, ("event_date", "date", "ex_date", "result_date")))
        if d is None:
            continue
        kind = str(pick(r, ("kind", "type", "event_type", "category"), "event")).lower()
        sym, details = text(pick(r, ("symbol", "nse_symbol"))), dumps(r)
        seen[(d, kind, sym, details)] = [d, kind, sym, details, fetched_at]
    rows = list(seen.values())
    # market_calendar has no key, so the fetched window is replaced rather than appended to: every non-holiday row
    # in it, and holiday rows on the dates this fetch returns a holiday for. Holidays loaded from elsewhere on
    # other dates are kept (the trading-day check and the budget read them).
    holiday_dates = sorted({r[0] for r in rows if r[1] == "holiday"})
    conn.execute("DELETE FROM market_calendar WHERE event_date BETWEEN ? AND ? AND kind <> 'holiday'", [today, end])
    for d in holiday_dates:
        conn.execute("DELETE FROM market_calendar WHERE kind = 'holiday' AND event_date = ?", [d])
    if rows:
        conn.executemany("INSERT INTO market_calendar (event_date, kind, symbol, details, fetched_at)"
                         " VALUES (?, ?, ?, ?, ?)", rows)
    return len(rows)


def _data_trading_day(client: DalalosClient, today: date) -> date | None:
    """The trading day the screener's data is for (1 credit), or None when the answer can't be read."""
    try:
        res = client.get("/screen/data-as-of", job=JOB, today=today)
    except (BudgetExceeded, QuotaExceeded):
        raise
    except DalalosError:
        return None
    src = res.data if isinstance(res.data, dict) else {}
    return to_date(pick(src, ASOF_KEYS)) or to_date(pick(res.meta or {}, ASOF_KEYS))


def _calendar_due(conn: duckdb.DuckDBPyConnection, today: date) -> bool:
    """Keyed on the snapshot day of the last fetch (job_runs 'calendar'), not the wall clock."""
    row = conn.execute("SELECT max(run_key) FROM job_runs WHERE job = 'calendar' AND status = 'ok'").fetchone()
    if not row or row[0] is None:
        return True
    return (today - date.fromisoformat(row[0])).days >= CALENDAR_EVERY_DAYS


def run_snapshot(conn: duckdb.DuckDBPyConnection, client: DalalosClient, today: date | None = None,
                 now_hour_ist: int | None = None) -> dict:
    real_today = db.today_ist()
    today = today or real_today
    key = today.isoformat()
    if not is_trading_day(conn, today):
        return stepkit.result(JOB, "noop", f"{key} is not a trading day", trade_date=key)
    if db.job_done(conn, JOB, key):
        return stepkit.result(JOB, "noop", f"snapshot for {key} already done", trade_date=key)
    spent_before = client.budget.spent()
    try:
        data_day = _data_trading_day(client, today)
    except (BudgetExceeded, QuotaExceeded) as e:
        return stepkit.result(JOB, "blocked", f"budget: {e}", trade_date=key)
    if data_day is not None and data_day < today:
        stored = conn.execute("SELECT 1 FROM daily_snapshot WHERE trade_date = ? LIMIT 1", [data_day]).fetchone()
        if stored:
            hour = now_hour_ist if now_hour_ist is not None else datetime.now(db.IST).hour
            if today < real_today or hour >= HOLIDAY_AFTER_HOUR_IST:
                db.mark_job(conn, JOB, key, "noop", detail={"holiday": True, "data_day": data_day.isoformat()})
                return stepkit.result(JOB, "noop", f"no new trading day since {data_day.isoformat()}: holiday",
                                      trade_date=key)
            return stepkit.result(JOB, "retry_later", f"data for {key} not published yet (latest "
                                  f"{data_day.isoformat()})", trade_date=key)
    started = db.now_utc()
    fetched_at = started
    credits = client.budget.spent() - spent_before  # the data-as-of check
    try:
        res = client.get("/screen", params={"limit": SCREEN_PAGE, "sort_by": "market_cap", "order": "desc"},
                         job=JOB, all_pages=True, today=today)
    except (BudgetExceeded, QuotaExceeded) as e:
        db.mark_job(conn, JOB, key, "blocked", detail={"error": str(e)}, started_at=started)
        return stepkit.result(JOB, "blocked", f"budget: {e}", trade_date=key)
    except DalalosError as e:
        db.mark_job(conn, JOB, key, "failed", detail={"error": str(e)}, started_at=started)
        return stepkit.result(JOB, "failed", f"screen: {e}", trade_date=key)
    credits += res.credits
    as_of = to_date(res.meta.get("as_of")) or today
    snaps, secs = [], []
    for r in rows_of(res.data):
        mapped = map_screen_row(r, as_of, fetched_at)
        if mapped:
            snaps.append(mapped[0])
            secs.append(mapped[1])
    # Duplicate symbols across pages: the last one wins (upsert on the key).
    n_snap = db.upsert(conn, "daily_snapshot", snaps)
    n_sec = _store_securities(conn, snaps, secs, fetched_at)

    problems: list[str] = []
    counts = {"screen_rows": n_snap, "screen_pages": res.pages, "securities": n_sec}
    extras = [("fii_dii", _fii_dii)] + ([("calendar", _calendar)] if _calendar_due(conn, today) else [])
    for name, fn in extras:
        before = client.budget.spent()
        try:
            counts[name] = fn(conn, client, today, fetched_at)
            if name == "calendar":
                db.mark_job(conn, "calendar", key, "ok")
        except DalalosError as e:
            problems.append(f"{name}: {e}")
        credits += client.budget.spent() - before
    if not snaps:
        problems.append("screen returned no rows")
    latest = max((s["trade_date"] for s in snaps), default=None)
    if latest is not None and latest < today:
        problems.append(f"stale: screen data as of {latest.isoformat()}, snapshot day {key}")
    status = "ok" if not problems else "partial"
    counts["credits"] = credits
    db.mark_job(conn, JOB, key, status, credits=credits, detail={"counts": counts, "problems": problems},
                started_at=started)
    return stepkit.result(JOB, status, "; ".join(problems) or f"{n_snap} rows for {key}", counts=counts,
                          trade_date=key, next_suggested=["bracket"] if snaps else [])
