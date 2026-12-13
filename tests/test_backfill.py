from datetime import date

import httpx
import pytest
import respx

from stockpipe.collect.backfill import DATASETS, dataset_requests, enqueue_bracket, estimate_credits, run_backfill
from stockpipe.config import Settings
from stockpipe.dalalos.client import CREDITS_HEADER, DalalosClient
from stockpipe.store import db

BASE = "https://api.test/v1"
TODAY = date(2026, 12, 13)


def env(data, meta=None, credits=1):
    return httpx.Response(200, json={"status": "success", "stale": False, "data": data, "error": None,
                                     "reason_code": None, "meta": meta or {}},
                          headers={CREDITS_HEADER: str(credits)})


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def client(conn, **kw):
    s = {"base_url": BASE, "plan": "pro", "monthly_budget": 10_000, "daily_snapshot_reserve": 0, "rate_per_min": 10_000,
             "history_years": 10}
    s.update(kw)
    return DalalosClient(conn, Settings(**s), api_key="k", sleep=lambda x: None, backoff_s=0)


def add_bracket(conn, syms, d=TODAY):
    for s in syms:
        conn.execute("INSERT INTO bracket_daily (trade_date, symbol, market_cap_cr, in_target_bracket)"
                     " VALUES (?, ?, 5000, TRUE)", [d, s])
    conn.execute("INSERT INTO bracket_daily (trade_date, symbol, market_cap_cr, in_target_bracket)"
                 " VALUES (?, 'BIGCO', 900000, FALSE)", [d])


def fin_payload(request):
    annual = request.url.params.get("period_type") == "annual"
    pe = "2026-03-31" if annual else "2026-09-30"
    return env({"statement_type": "consolidated",
                "periods": [{"period_end": pe, "income": {"revenue": 100.0, "net_profit": 10.0, "eps": 2.5},
                             "balance": {"total_assets": 500.0}, "structural_events": [],
                             "margins": {"opm": 0.21}}],
                "ttm": {"period_end": "2026-09-30", "revenue": 400.0, "ttm_basis": "quarters"}}, credits=9)


def mock_pack():
    r = respx
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/price-history").mock(return_value=env(
        {"isin": "INE1", "bars": [{"date": "2026-12-10", "open": 1, "high": 2, "low": 0.5, "close": 1.5,
                                   "volume": 1000}]}, credits=11))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/financials").mock(side_effect=fin_payload)
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/shareholding").mock(return_value=env(
        {"periods": [{"quarter_end": "2026-09-30", "promoter": {"pct": 51.0}, "fii": 12.0, "dii": 10.0,
                      "public": 27.0, "pledged_pct": 1.5, "source_url": "u"}]}, credits=9))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/corporate-actions").mock(return_value=env(
        [{"ex_date": "2024-05-01", "type": "Split", "details": "10 -> 2", "ratio": 5}]))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/dividends").mock(return_value=env(
        {"dividends": [{"ex_date": "2025-07-01", "amount": 4.0}], "yield_history": []}))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/events").mock(side_effect=[
        env({"events": [{"news_id": "n1", "date": "2026-11-01T10:00:00+05:30", "filing_type": "results",
                         "headline": "Q2"}]}, meta={"next_cursor": "e2"}, credits=9),
        env({"events": [{"news_id": "n2", "date": "2026-11-02", "headline": "Board"}]}, credits=0),
    ] * 10)
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/profile").mock(return_value=env({"name": "Aaa", "sector": "IT"}))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/valuation-history").mock(return_value=env(
        {"from": "2021-12-13", "to": "2026-12-11", "pe": {"today": 20.0, "median": 25.0}}))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/delivery-trends").mock(return_value=env(
        {"series": [{"date": "2026-12-10", "delivery_pct": 45.0}]}))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/pledge-trend").mock(return_value=env(
        [{"quarter_end": "2026-09-30", "pledged_pct": 1.5}]))
    r.get(url__regex=rf"{BASE}/stocks/[^/]+/financial-trends").mock(return_value=env(
        {"periods": [{"period_end": "2026-09-30", "yoy_revenue_growth": 0.1, "eps": 2.5}]}))


def test_dataset_requests_cover_every_dataset_with_ranges():
    reqs = dataset_requests("AAA", 10, today=TODAY)
    assert [r[0] for r in reqs] == list(DATASETS)
    by = {ds: (route, params) for ds, route, params in reqs}
    assert by["price_history"] == ("/stocks/{q}/price-history", {"days": 3653, "adjusted": "true"})
    assert by["financials_q"][1] == {"from_fy": 2018, "to_fy": 2027, "period_type": "quarterly", "limit": 40}
    assert by["financials_a"][1]["period_type"] == "annual"
    assert by["events"][1]["from"] == "2017-04-01"
    assert all(route.startswith("/stocks/{q}/") for _, route, _ in reqs)


def test_estimate_credits_follows_spec_rules():
    assert estimate_credits({"from_fy": 2018, "to_fy": 2027}) == 9
    assert estimate_credits({"from": "2017-04-01", "to": "2026-12-13"}) == 9  # FY2018..FY2027
    assert estimate_credits({"days": 3653}) == 12
    assert estimate_credits({"days": 1825}) == 1
    assert estimate_credits({}) == 1


def test_enqueue_bracket_is_idempotent(conn):
    add_bracket(conn, ["AAA", "BBB"])
    assert enqueue_bracket(conn, TODAY) == 2 * len(DATASETS)
    assert enqueue_bracket(conn, TODAY) == 0
    assert enqueue_bracket(conn, date(2020, 1, 1)) == 0
    assert conn.execute("SELECT count(*) FROM backfill_queue WHERE symbol = 'BIGCO'").fetchone()[0] == 0


@respx.mock
def test_run_backfill_fills_tables_and_never_refetches(conn):
    mock_pack()
    add_bracket(conn, ["AAA"])
    enqueue_bracket(conn, TODAY)
    c = client(conn)
    res = run_backfill(conn, c, today=TODAY)
    assert res["status"] == "ok", res
    assert res["counts"]["done"] == len(DATASETS) and res["counts"]["pending"] == 0
    q = lambda sql: conn.execute(sql).fetchall()
    assert q("SELECT trade_date, close, adjusted, isin FROM price_history") == [(date(2026, 12, 10), 1.5, True,
                                                                                  "INE1")]
    fin = {(r[0], r[1], r[2]): r[3] for r in q(
        "SELECT period_type, section, item, value FROM financials")}
    assert fin[("quarterly", "income", "revenue")] == 100.0
    assert fin[("annual", "balance", "total_assets")] == 500.0
    assert fin[("ttm", "ttm", "revenue")] == 400.0
    assert q("SELECT promoter_pct, fii_pct, pledge_pct FROM shareholding") == [(51.0, 12.0, 1.5)]
    assert sorted(q("SELECT action_type, amount, ratio FROM corporate_actions")) == [
        ("dividend", 4.0, None), ("split", None, 5.0)]
    assert sorted(r[0] for r in q("SELECT event_id FROM events")) == ["n1", "n2"]
    assert q("SELECT count(*) FROM profile") == [(1,)]
    sources = {r[0] for r in q("SELECT DISTINCT source FROM metric_series")}
    assert sources == {"valuation-history", "delivery-trends", "pledge-trend", "financial-trends"}
    assert ("pe.median", 25.0) in q("SELECT metric, value FROM metric_series WHERE source='valuation-history'")
    spent = q("SELECT credits_spent FROM backfill_queue WHERE dataset = 'financials_q'")[0][0]
    assert spent == 9

    n = q("SELECT count(*) FROM api_calls")[0][0]
    assert run_backfill(conn, c, today=TODAY)["status"] == "noop"
    assert q("SELECT count(*) FROM api_calls")[0][0] == n


@respx.mock
def test_backfill_stops_cleanly_on_budget(conn):
    route = respx.get(url__regex=r".*").mock(return_value=env({}))
    add_bracket(conn, ["AAA"])
    enqueue_bracket(conn, TODAY)
    res = run_backfill(conn, client(conn, monthly_budget=0), today=TODAY)
    assert res["status"] == "partial" and "budget" in res["reason"]
    assert route.call_count == 0
    assert conn.execute("SELECT count(*) FROM backfill_queue WHERE status='pending'").fetchone()[0] == len(DATASETS)


@respx.mock
def test_backfill_402_stops_with_budget_reason(conn):
    respx.get(url__regex=r".*").mock(return_value=httpx.Response(
        402, json={"status": "error", "data": None, "error": "credits_needed", "reason_code": "credits_needed"}))
    add_bracket(conn, ["AAA"])
    enqueue_bracket(conn, TODAY)
    res = run_backfill(conn, client(conn), today=TODAY)
    assert res["status"] == "partial" and "budget" in res["reason"]


@respx.mock
def test_backfill_not_found_skips_and_errors_retry_then_fail(conn):
    respx.get(url__regex=rf"{BASE}/stocks/GONE/.*").mock(return_value=httpx.Response(
        404, json={"status": "error", "data": None, "error": "unknown", "reason_code": "not_found"}))
    respx.get(url__regex=rf"{BASE}/stocks/BAD/.*").mock(return_value=httpx.Response(
        400, json={"status": "error", "data": None, "error": "bad", "reason_code": "bad_request"}))
    add_bracket(conn, ["BAD", "GONE"])
    enqueue_bracket(conn, TODAY)
    c = client(conn)
    res = run_backfill(conn, c, today=TODAY)
    assert res["status"] == "partial"
    assert res["counts"]["skipped"] == len(DATASETS) and res["counts"]["retry"] == len(DATASETS)
    run_backfill(conn, c, today=TODAY)
    run_backfill(conn, c, today=TODAY)
    st = dict(conn.execute("SELECT symbol, max(status) FROM backfill_queue GROUP BY symbol").fetchall())
    assert st == {"BAD": "failed", "GONE": "skipped"}
    assert run_backfill(conn, c, today=TODAY)["status"] == "noop"


def _done_by_symbol(conn):
    return dict(conn.execute("SELECT symbol, count(*) FILTER (WHERE status = 'done') FROM backfill_queue"
                             " GROUP BY symbol").fetchall())


@respx.mock
def test_backfill_limit_counts_stocks_and_finishes_each(conn):
    mock_pack()
    add_bracket(conn, ["AAA", "BBB", "CCC"])
    enqueue_bracket(conn, TODAY)
    c = client(conn)
    res = run_backfill(conn, c, limit=2, today=TODAY)
    assert res["status"] == "ok"
    assert res["counts"]["done"] == 2 * len(DATASETS) and res["counts"]["pending"] == len(DATASETS)
    assert _done_by_symbol(conn) == {"AAA": len(DATASETS), "BBB": len(DATASETS), "CCC": 0}


@respx.mock
def test_backfill_limit_zero_does_nothing(conn):
    route = respx.get(url__regex=r".*").mock(return_value=env({}))
    add_bracket(conn, ["AAA"])
    enqueue_bracket(conn, TODAY)
    res = run_backfill(conn, client(conn), limit=0, today=TODAY)
    assert res["status"] == "noop" and route.call_count == 0
    assert _done_by_symbol(conn) == {"AAA": 0}


@respx.mock
def test_backfill_started_stock_is_finished_first(conn):
    mock_pack()
    add_bracket(conn, ["AAA", "BBB"])
    enqueue_bracket(conn, TODAY)
    # BBB was half done by an earlier run that stopped (e.g. for budget); AAA has not started.
    conn.execute("UPDATE backfill_queue SET status = 'done' WHERE symbol = 'BBB' AND dataset = 'profile'")
    res = run_backfill(conn, client(conn), limit=1, today=TODAY)
    assert res["counts"]["done"] == len(DATASETS) - 1
    assert _done_by_symbol(conn) == {"AAA": 0, "BBB": len(DATASETS)}


@respx.mock
def test_backfill_budget_check_uses_callers_today(conn):
    # Reserve 10 per snapshot still to come. On 2026-12-31 one is left (10); on 2026-12-01, 23 are (230).
    # With 100 credits left a 1-credit item fits on the 31st but not on the 1st, in run_backfill and in the client.
    respx.get(url__regex=r".*").mock(return_value=env({"name": "x"}, credits=0))
    add_bracket(conn, ["AAA"])
    enqueue_bracket(conn, TODAY)
    c = client(conn, monthly_budget=100, daily_snapshot_reserve=10)
    early = run_backfill(conn, c, limit=1, today=date(2026, 12, 1))
    assert early["status"] == "partial" and "budget" in early["reason"]
    late = run_backfill(conn, c, limit=1, today=date(2026, 12, 31))
    assert late["counts"]["done"] >= 1
