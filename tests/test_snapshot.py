import json
from datetime import date

import httpx
import pytest
import respx

from stockpipe.collect.snapshot import _calendar, map_screen_row, run_snapshot
from stockpipe.config import Settings
from stockpipe.dalalos.client import CREDITS_HEADER, DalalosClient
from stockpipe.store import db

BASE = "https://api.test/v1"
FRI = date(2026, 12, 11)


def env(data, meta=None, credits=1, as_of=None, status=200):
    body = {"status": "success", "stale": False, "data": data, "error": None, "reason_code": None,
            "meta": meta or {}}
    if as_of:
        body["as_of"] = as_of
    return httpx.Response(status, json=body, headers={CREDITS_HEADER: str(credits)})


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def client(conn, **kw):
    s = {"base_url": BASE, "plan": "pro", "monthly_budget": 10_000, "daily_snapshot_reserve": 0, "rate_per_min": 10_000}
    s.update(kw)
    return DalalosClient(conn, Settings(**s), api_key="k", sleep=lambda x: None, backoff_s=0)


ROW_A = {"symbol": "AAA", "isin": "INE000A01", "name": "Aaa Ltd", "sector": "IT", "industry": "Software",
         "series": "EQ", "close": 101.5, "market_cap": 5000.0, "pe": 21.0, "pb": 3.2, "roe": 0.18, "roce": 0.2,
         "debt_to_equity": 0.1, "yoy_revenue_growth": 0.12, "yoy_net_income_growth": 0.2,
         "promoter_holding": {"value": 55.5}, "pledged_pct": 0.0, "asm_stage": None, "beta": 1.1}
ROW_B = {"symbol": "BBB", "name": "Bbb Ltd", "sector": "Auto", "last_price": "250", "market_cap_cr": 9000,
         "pe_ttm": None, "surveillance": "ASM-1"}


def mock_all(screen_pages=None, as_of="2026-12-11"):
    pages = screen_pages or [
        env([ROW_A], meta={"next_cursor": "p2"}, credits=1, as_of=as_of),
        env([ROW_B], meta={"next_cursor": None}, credits=0, as_of=as_of),
    ]
    respx.get(f"{BASE}/screen/data-as-of").mock(return_value=env({}))
    screen = respx.get(f"{BASE}/screen").mock(side_effect=pages)
    fii = respx.get(f"{BASE}/market-fii-dii-flow").mock(return_value=env(
        [{"date": "2026-12-11", "fii_net": -1200.5, "dii_net": 900.0}], credits=1))
    cal = respx.get(f"{BASE}/calendar").mock(return_value=env(
        {"events": [{"date": "2026-12-15", "type": "results", "symbol": "AAA"}]}, credits=1))
    return screen, fii, cal


def test_map_screen_row_best_match_and_extra():
    snap, sec = map_screen_row(ROW_A, FRI, "ts")
    assert snap["market_cap_cr"] == 5000.0 and snap["revenue_growth"] == 0.12 and snap["profit_growth"] == 0.2
    assert snap["promoter_pct"] == 55.5 and snap["pledge_pct"] == 0.0 and snap["surveillance"] is None
    assert json.loads(snap["extra_json"]) == {"beta": 1.1}
    assert sec == {"industry": "Software", "bse_code": None}
    assert map_screen_row({"name": "no symbol"}, FRI, "ts") is None


@respx.mock
def test_snapshot_stores_market_and_is_idempotent(conn):
    screen, _fii, _cal = mock_all()
    c = client(conn)
    res = run_snapshot(conn, c, today=FRI)
    assert res["status"] == "ok", res
    assert res["counts"]["screen_rows"] == 2 and res["counts"]["screen_pages"] == 2
    assert screen.calls[0].request.url.params["limit"] == "100"
    assert screen.calls[1].request.url.params["cursor"] == "p2"
    rows = conn.execute("SELECT trade_date, symbol, close, market_cap_cr, surveillance FROM daily_snapshot"
                        " ORDER BY symbol").fetchall()
    assert rows == [(FRI, "AAA", 101.5, 5000.0, None), (FRI, "BBB", 250.0, 9000.0, "ASM-1")]
    assert conn.execute("SELECT symbol, industry, first_seen, last_seen FROM securities ORDER BY symbol"
                        ).fetchall() == [("AAA", "Software", FRI, FRI), ("BBB", None, FRI, FRI)]
    assert conn.execute("SELECT trade_date, segment, fii_net_cr, dii_net_cr FROM fii_dii").fetchall() == [
        (FRI, "cash", -1200.5, 900.0)]
    assert conn.execute("SELECT event_date, kind, symbol FROM market_calendar").fetchall() == [
        (date(2026, 12, 15), "results", "AAA")]
    assert db.job_done(conn, "snapshot", "2026-12-11")
    assert res["counts"]["credits"] == 4  # screen 1 + fii 1 + calendar 1 + data-as-of 1

    n_calls = conn.execute("SELECT count(*) FROM api_calls").fetchone()[0]
    again = run_snapshot(conn, c, today=FRI)
    assert again["status"] == "noop"
    assert conn.execute("SELECT count(*) FROM api_calls").fetchone()[0] == n_calls


@respx.mock
def test_first_seen_is_kept_on_later_days(conn):
    mock_all()
    c = client(conn)
    run_snapshot(conn, c, today=FRI)
    respx.reset()
    mock_all(screen_pages=[env([ROW_A], as_of="2026-12-14")])
    assert run_snapshot(conn, c, today=date(2026, 12, 14))["status"] == "ok"
    assert conn.execute("SELECT first_seen, last_seen FROM securities WHERE symbol='AAA'").fetchone() == (
        FRI, date(2026, 12, 14))


@respx.mock
def test_calendar_refetch_replaces_window_without_duplicates(conn):
    # A holiday loaded from elsewhere, on a date this fetch does not cover with a holiday, is kept.
    conn.execute("INSERT INTO market_calendar VALUES ('2026-12-28', 'holiday', NULL, 'other source', now())")
    payload = {"events": [{"date": "2026-12-25", "type": "holiday", "details": "Christmas"},
                          {"date": "2026-12-25", "type": "holiday", "details": "Christmas"},
                          {"date": "2026-12-15", "type": "results", "symbol": "AAA"}]}
    respx.get(f"{BASE}/calendar").mock(return_value=env(payload))
    c = client(conn)
    _calendar(conn, c, FRI, db.now_utc())
    _calendar(conn, c, FRI, db.now_utc())
    rows = conn.execute("SELECT event_date, kind, symbol FROM market_calendar ORDER BY event_date, kind").fetchall()
    assert rows == [(date(2026, 12, 15), "results", "AAA"), (date(2026, 12, 25), "holiday", None),
                    (date(2026, 12, 28), "holiday", None)]


@respx.mock
def test_non_trading_days_are_noop_without_calls(conn):
    route = respx.get(url__regex=r".*").mock(return_value=env([]))
    c = client(conn)
    assert run_snapshot(conn, c, today=date(2026, 12, 12))["status"] == "noop"  # Saturday
    conn.execute("INSERT INTO market_calendar VALUES ('2026-12-25', 'holiday', NULL, NULL, now())")
    assert run_snapshot(conn, c, today=date(2026, 12, 25))["status"] == "noop"
    assert route.call_count == 0


@respx.mock
def test_stale_screen_is_partial_and_rerunnable(conn):
    mock_all(screen_pages=[env([ROW_A], as_of="2026-12-10")])
    res = run_snapshot(conn, client(conn), today=FRI)
    assert res["status"] == "partial" and "stale" in res["reason"]
    assert conn.execute("SELECT trade_date FROM daily_snapshot").fetchall() == [(date(2026, 12, 10),)]
    assert not db.job_done(conn, "snapshot", "2026-12-11")


@respx.mock
def test_side_route_failure_is_partial(conn):
    respx.get(f"{BASE}/screen/data-as-of").mock(return_value=env({}))
    respx.get(f"{BASE}/screen").mock(return_value=env([ROW_A], as_of="2026-12-11"))
    respx.get(f"{BASE}/market-fii-dii-flow").mock(return_value=httpx.Response(
        400, json={"status": "error", "data": None, "error": "bad", "reason_code": "bad_request"}))
    respx.get(f"{BASE}/calendar").mock(return_value=env({"events": []}))
    res = run_snapshot(conn, client(conn), today=FRI)
    assert res["status"] == "partial" and "fii_dii" in res["reason"]
    assert res["counts"]["screen_rows"] == 1


@respx.mock
def test_budget_exhausted_is_blocked(conn):
    db.record_api_call(conn, route="/x", path="/x", credits_charged=10, job="backfill")
    route = respx.get(f"{BASE}/screen").mock(return_value=env([ROW_A]))
    res = run_snapshot(conn, client(conn, monthly_budget=10), today=FRI)
    assert res["status"] == "blocked" and "budget" in res["reason"]
    assert route.call_count == 0


@respx.mock
def test_holiday_costs_one_credit_and_unpublished_day_retries(conn):
    mock_all()
    c = client(conn)
    assert run_snapshot(conn, c, today=FRI)["status"] == "ok"
    respx.reset()
    asof = respx.get(f"{BASE}/screen/data-as-of").mock(return_value=env({"latest_trading_day": "2026-12-11"},
                                                                         credits=1))
    screen = respx.get(f"{BASE}/screen").mock(return_value=env([ROW_A]))
    mon = date(2026, 12, 14)
    # Evening, data not out yet: try again later, nothing spent on the screen.
    res = run_snapshot(conn, c, today=mon, now_hour_ist=20)
    assert res["status"] == "retry_later" and screen.call_count == 0
    # Late night and still no new day: a holiday, recorded so it is not retried.
    res = run_snapshot(conn, c, today=mon, now_hour_ist=23)
    assert res["status"] == "noop" and "holiday" in res["reason"] and screen.call_count == 0
    assert db.job_done(conn, "snapshot", mon.isoformat())
    assert asof.call_count == 2


@respx.mock
def test_calendar_fetched_at_most_weekly(conn):
    mock_all()
    c = client(conn)
    run_snapshot(conn, c, today=FRI)
    respx.reset()
    _, _, cal = mock_all(screen_pages=[env([ROW_A], as_of="2026-12-14")])
    run_snapshot(conn, c, today=date(2026, 12, 14))
    assert cal.call_count == 0  # fetched 3 days ago
