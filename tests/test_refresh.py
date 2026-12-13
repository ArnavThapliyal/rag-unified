import json
from datetime import date

import httpx
import pytest
import respx

from stockpipe.collect.refresh import run_refresh, week_key
from stockpipe.config import Settings
from stockpipe.dalalos.client import CREDITS_HEADER, DalalosClient
from stockpipe.store import db

BASE = "https://api.test/v1"
SUN = date(2026, 12, 13)


def env(data, meta=None, credits=1):
    return httpx.Response(200, json={"status": "success", "stale": False, "data": data, "error": None,
                                     "reason_code": None, "meta": meta or {}},
                          headers={CREDITS_HEADER: str(credits)})


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    for s, inb in (("AAA", True), ("BBB", True), ("BIG", False)):
        c.execute("INSERT INTO bracket_daily (trade_date, symbol, in_target_bracket) VALUES (?, ?, ?)",
                  [date(2026, 12, 11), s, inb])
    c.execute("INSERT INTO bracket_daily (trade_date, symbol, in_target_bracket) VALUES ('2026-12-01', 'OLD', TRUE)")
    yield c
    c.close()


def client(conn, **kw):
    s = {"base_url": BASE, "plan": "pro", "monthly_budget": 10_000, "daily_snapshot_reserve": 0, "rate_per_min": 10_000}
    s.update(kw)
    return DalalosClient(conn, Settings(**s), api_key="k", sleep=lambda x: None, backoff_s=0)


def mock_routes(changes_pages):
    ev = respx.get(url__regex=rf"{BASE}/stocks/[^/]+/events").mock(side_effect=lambda req: env(
        {"events": [{"news_id": f"{req.url.path.split('/')[-2]}-1", "date": "2026-12-10", "headline": "x"}]}))
    ch = respx.get(f"{BASE}/changes/financials").mock(side_effect=changes_pages)
    fin = respx.get(url__regex=rf"{BASE}/stocks/[^/]+/financials").mock(return_value=env(
        {"periods": [{"period_end": "2026-09-30", "income": {"revenue": 1.0}}]}))
    sh = respx.get(url__regex=rf"{BASE}/stocks/[^/]+/shareholding").mock(return_value=env(
        {"periods": [{"quarter_end": "2026-09-30", "promoter": 50.0}]}))
    return ev, ch, fin, sh


def test_week_key():
    assert week_key(SUN) == "2026-W50"


@respx.mock
def test_refresh_events_and_changed_financials(conn):
    ev, ch, fin, sh = mock_routes([
        env({"changes": [{"symbol": "AAA", "version_id": 5}, {"symbol": "ZZZ", "version_id": 6}],
             "next_since": "2026-12-12T00:00:00Z", "next_after_id": 6, "has_more": True}),
        env({"changes": [], "next_since": "2026-12-13T00:00:00Z", "next_after_id": 9, "has_more": False}),
    ])
    c = client(conn)
    res = run_refresh(conn, c, today=SUN)
    assert res["status"] == "ok", res
    assert ev.call_count == 2  # AAA, BBB: latest bracket day only, in-target only
    assert all(call.request.url.params["days"] == "10" and "from" not in call.request.url.params
               for call in ev.calls)
    first = ch.calls[0].request.url.params
    assert first["symbols"] == "AAA,BBB" and "after_id" not in first
    assert ch.calls[1].request.url.params["after_id"] == "6"
    assert res["counts"]["changed_symbols"] == 1  # ZZZ is not in the bracket
    assert fin.call_count == 2 and sh.call_count == 1
    assert {c.request.url.params["period_type"] for c in fin.calls} == {"quarterly", "annual"}
    assert all("from_fy" not in c.request.url.params for c in fin.calls)
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM financials WHERE symbol='AAA'").fetchone()[0] >= 1
    detail = json.loads(conn.execute("SELECT detail_json FROM job_runs WHERE job='refresh'").fetchone()[0])
    assert detail["next_since"] == "2026-12-13T00:00:00Z" and detail["next_after_id"] == 9

    n = conn.execute("SELECT count(*) FROM api_calls").fetchone()[0]
    assert run_refresh(conn, c, today=SUN)["status"] == "noop"
    assert conn.execute("SELECT count(*) FROM api_calls").fetchone()[0] == n

    # Next week resumes the changes feed where this one stopped.
    respx.reset()
    _, ch2, _, _ = mock_routes([env({"changes": [], "has_more": False, "next_since": "2026-12-20T00:00:00Z"})])
    assert run_refresh(conn, c, today=date(2026, 12, 20))["status"] == "ok"
    p = ch2.calls[0].request.url.params
    assert p["since"] == "2026-12-13T00:00:00Z" and p["after_id"] == "9"


@respx.mock
def test_refresh_stops_on_budget(conn):
    route = respx.get(url__regex=r".*").mock(return_value=env({}))
    res = run_refresh(conn, client(conn, monthly_budget=0), today=SUN)
    assert res["status"] == "partial" and res["reason"].startswith("budget")
    assert route.call_count == 0
    assert not db.job_done(conn, "refresh", "2026-W50")


@respx.mock
def test_refresh_more_than_250_symbols_chunks_and_empty_chunk_does_not_hold_cursor():
    c = db.connect(":memory:")
    syms = [f"S{i:03d}" for i in range(260)]
    for s in syms:
        c.execute("INSERT INTO bracket_daily (trade_date, symbol, in_target_bracket) VALUES ('2026-12-11', ?, TRUE)",
                  [s])
    # Last week's run left the feed at 2026-12-06 / id 100.
    db.mark_job(c, "refresh", "2026-W49", "ok", detail={"next_since": "2026-12-06T00:00:00Z", "next_after_id": 100})

    def changes(request):
        chunk = request.url.params["symbols"].split(",")
        if len(chunk) == 250:  # first chunk: one change, the feed moves on
            return env({"changes": [{"symbol": "S001", "version_id": 120}],
                        "next_since": "2026-12-12T00:00:00Z", "next_after_id": 120, "has_more": False})
        return env({"changes": [], "has_more": False})  # second chunk: nothing, and no next_since

    ev = respx.get(url__regex=rf"{BASE}/stocks/[^/]+/events").mock(return_value=env({"events": []}))
    ch = respx.get(f"{BASE}/changes/financials").mock(side_effect=changes)
    respx.get(url__regex=rf"{BASE}/stocks/[^/]+/financials").mock(return_value=env({"periods": []}))
    respx.get(url__regex=rf"{BASE}/stocks/[^/]+/shareholding").mock(return_value=env({"periods": []}))

    res = run_refresh(c, client(c), today=SUN)
    assert res["status"] == "ok", res
    assert ev.call_count == 260
    sizes = [len(call.request.url.params["symbols"].split(",")) for call in ch.calls]
    assert sizes == [250, 10]
    assert all(call.request.url.params["since"] == "2026-12-06T00:00:00Z" for call in ch.calls)
    assert res["counts"]["changed_symbols"] == 1
    detail = json.loads(c.execute("SELECT detail_json FROM job_runs WHERE job='refresh' AND run_key='2026-W50'"
                                  ).fetchone()[0])
    assert detail["next_since"] == "2026-12-12T00:00:00Z" and detail["next_after_id"] == 120


@respx.mock
def test_refresh_no_chunk_advanced_keeps_previous_cursor(conn):
    db.mark_job(conn, "refresh", "2026-W49", "ok", detail={"next_since": "2026-12-06T00:00:00Z", "next_after_id": 7})
    mock_routes([env({"changes": [], "has_more": False})])
    assert run_refresh(conn, client(conn), today=SUN)["status"] == "ok"
    detail = json.loads(conn.execute("SELECT detail_json FROM job_runs WHERE run_key='2026-W50'").fetchone()[0])
    assert detail["next_since"] == "2026-12-06T00:00:00Z" and detail["next_after_id"] == 7


def test_refresh_without_bracket_is_noop():
    c = db.connect(":memory:")
    assert run_refresh(c, client(c), today=SUN)["status"] == "noop"
