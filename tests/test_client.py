import json
import threading
import time
from datetime import date

import httpx
import pytest
import respx

from stockpipe.config import Settings
from stockpipe.dalalos.client import (
    CREDITS_HEADER,
    BudgetExceeded,
    DalalosClient,
    DalalosError,
    QuotaExceeded,
    TokenBucket,
)
from stockpipe.store import db

BASE = "https://api.test/v1"


def settings(**kw):
    base = {"base_url": BASE, "plan": "pro", "monthly_budget": 10_000, "daily_snapshot_reserve": 0,
            "rate_per_min": 10_000, "concurrency": 4, "timeout_s": 5}
    base.update(kw)
    return Settings(**base)


def env(data, meta=None, credits=1, status=200, reason=None, error=None, headers=True):
    body = {"status": "error" if error else "success", "stale": False, "data": data, "error": error,
            "reason_code": reason}
    if meta is not None:
        body["meta"] = meta
    h = {CREDITS_HEADER: str(credits)} if headers else {}
    return httpx.Response(status, json=body, headers=h)


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def make(conn, **kw):
    return DalalosClient(conn, settings(**kw), api_key="isk_test", sleep=lambda s: None, backoff_s=0)


def calls(conn):
    return conn.execute("SELECT route, path, http_status, credits_charged, reason_code, job FROM api_calls"
                        " ORDER BY id").fetchall()


@respx.mock
def test_get_logs_call_and_raw_and_reads_header_credits(conn):
    route = respx.get(f"{BASE}/stocks/TCS/profile").mock(return_value=env({"name": "TCS"}, credits=1))
    res = make(conn).get("/stocks/{q}/profile", path_params={"q": "TCS"}, job="backfill", symbol="TCS")
    assert res.data == {"name": "TCS"} and res.credits == 1 and res.pages == 1 and res.http_status == 200
    assert route.calls[0].request.headers["Authorization"] == "Bearer isk_test"
    assert calls(conn) == [("/stocks/{q}/profile", "/stocks/TCS/profile", 200, 1, None, "backfill")]
    raw = conn.execute("SELECT route, symbol, page, body_json FROM raw_responses").fetchall()
    assert raw[0][:3] == ("/stocks/{q}/profile", "TCS", 0)
    assert json.loads(raw[0][3])["data"] == {"name": "TCS"}


@respx.mock
def test_cursor_pages_are_followed_and_merged(conn):
    route = respx.get(f"{BASE}/screen").mock(side_effect=[
        env([{"symbol": "A"}], meta={"next_cursor": "c1"}, credits=1),
        env([{"symbol": "B"}], meta={"next_cursor": None}, credits=0),
    ])
    res = make(conn).get("/screen", params={"limit": 100}, job="snapshot")
    assert [r["symbol"] for r in res.data] == ["A", "B"]
    assert res.pages == 2 and res.credits == 1
    assert "cursor" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["cursor"] == "c1"
    assert route.calls[1].request.url.params["limit"] == "100"
    assert [c[3] for c in calls(conn)] == [1, 0]
    assert [r[0] for r in conn.execute("SELECT page FROM raw_responses ORDER BY page").fetchall()] == [0, 1]


@respx.mock
def test_dict_payload_lists_concatenate_and_all_pages_false_stops(conn):
    respx.get(f"{BASE}/stocks/X/events").mock(side_effect=[
        env({"events": [{"id": 1}], "symbol": "X"}, meta={"next_cursor": "n"}),
        env({"events": [{"id": 2}], "symbol": "X"}, meta={"next_cursor": None}, credits=0),
    ])
    c = make(conn)
    res = c.get("/stocks/{q}/events", path_params={"q": "X"}, job="backfill")
    assert res.data == {"events": [{"id": 1}, {"id": 2}], "symbol": "X"}

    respx.get(f"{BASE}/stocks/Y/events").mock(return_value=env([1], meta={"next_cursor": "more"}))
    one = c.get("/stocks/{q}/events", path_params={"q": "Y"}, job="backfill", all_pages=False)
    assert one.pages == 1 and one.meta["next_cursor"] == "more"


@respx.mock
def test_meta_credits_fallback_and_envelope_as_of(conn):
    respx.get(f"{BASE}/screen").mock(return_value=httpx.Response(
        200, json={"status": "success", "stale": False, "data": [], "as_of": "2026-12-11",
                   "meta": {"credits_charged": 3}}))
    res = make(conn).get("/screen", job="snapshot")
    assert res.credits == 3 and res.meta["as_of"] == "2026-12-11"


@respx.mock
def test_retries_429_then_succeeds(conn):
    respx.get(f"{BASE}/profile").mock(side_effect=[
        env(None, status=429, reason="rate_limited", error="slow down", credits=0),
        env({"ok": True}, credits=1),
    ])
    res = make(conn).get("/profile", job="probe")
    assert res.data == {"ok": True} and res.credits == 1
    assert [(c[2], c[3]) for c in calls(conn)] == [(429, 0), (200, 1)]


@respx.mock
def test_5xx_exhausted_raises(conn):
    respx.get(f"{BASE}/x").mock(return_value=env(None, status=503, error="down", credits=0))
    c = make(conn)
    with pytest.raises(DalalosError) as ei:
        c.get("/x", job="probe")
    assert ei.value.http_status == 503
    assert len(calls(conn)) == c.max_attempts


@respx.mock
def test_transport_error_retried(conn):
    respx.get(f"{BASE}/x").mock(side_effect=[httpx.ConnectError("boom"), env([1])])
    assert make(conn).get("/x", job="probe").data == [1]
    assert [c[4] for c in calls(conn)] == ["transport_error", None]


@respx.mock
def test_402_raises_quota_exceeded_without_retry(conn):
    route = respx.get(f"{BASE}/x").mock(return_value=env(None, status=402, reason="quota_exceeded",
                                                         error="no credits", credits=0))
    with pytest.raises(QuotaExceeded):
        make(conn).get("/x", job="backfill")
    assert route.call_count == 1


@respx.mock
def test_404_and_error_envelope_raise_dalalos_error(conn):
    respx.get(f"{BASE}/stocks/NOPE/profile").mock(
        return_value=env(None, status=404, reason="not_found", error="unknown", credits=0))
    respx.get(f"{BASE}/y").mock(return_value=env(None, status=200, reason="bad_request", error="bad"))
    c = make(conn)
    with pytest.raises(DalalosError) as ei:
        c.get("/stocks/{q}/profile", path_params={"q": "NOPE"}, job="backfill")
    assert ei.value.reason_code == "not_found" and ei.value.http_status == 404
    with pytest.raises(DalalosError):
        c.get("/y", job="probe")


@respx.mock
def test_budget_precheck_blocks_before_http(conn):
    route = respx.get(f"{BASE}/x").mock(return_value=env([]))
    c = make(conn, monthly_budget=5)
    with pytest.raises(BudgetExceeded):
        c.get("/x", job="backfill", cost=9)
    assert route.call_count == 0 and calls(conn) == []
    assert c.get("/x", job="backfill", cost=5).pages == 1


@respx.mock
def test_path_params_are_quoted(conn):
    route = respx.get(f"{BASE}/stocks/M%26M/profile").mock(return_value=env({}))
    make(conn).get("/stocks/{q}/profile", path_params={"q": "M&M"}, job="probe")
    assert route.called


def test_missing_api_key_raises(conn):
    c = DalalosClient(conn, settings(), api_key="")
    with pytest.raises(DalalosError):
        c.get("/x", job="probe")


def test_token_bucket_waits_when_empty():
    t = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        t[0] += s

    b = TokenBucket(60, clock=lambda: t[0], sleep=sleep)  # 1 token per second, burst 60
    for _ in range(60):
        assert b.acquire() == 0.0
    waited = b.acquire()
    assert waited == pytest.approx(1.0)
    assert slept == [pytest.approx(1.0)]


@respx.mock
def test_retry_after_header_sets_the_wait(conn):
    respx.get(f"{BASE}/x").mock(side_effect=[
        httpx.Response(429, json={"status": "error", "data": None, "reason_code": "rate_limited"},
                       headers={"Retry-After": "7"}),
        env([1]),
    ])
    slept = []
    c = DalalosClient(conn, settings(), api_key="k", sleep=slept.append, backoff_s=0)
    assert c.get("/x", job="probe").data == [1]
    assert slept == [7.0]


@respx.mock
def test_retry_after_body_fallback_and_cap(conn):
    respx.get(f"{BASE}/x").mock(side_effect=[
        httpx.Response(429, json={"status": "error", "data": None, "retry_after_seconds": 3}),
        httpx.Response(503, json={"status": "error", "data": None, "meta": {"retry_after_seconds": 500}}),
        env([1]),
    ])
    slept = []
    c = DalalosClient(conn, settings(), api_key="k", sleep=slept.append, backoff_s=0, max_backoff_s=60)
    assert c.get("/x", job="probe").data == [1]
    assert slept == [3.0, 60.0]


@respx.mock
def test_backoff_without_retry_after_is_exponential(conn):
    respx.get(f"{BASE}/x").mock(side_effect=[env(None, status=500, error="e", credits=0)] * 3 + [env([1])])
    slept = []
    c = DalalosClient(conn, settings(), api_key="k", sleep=slept.append, backoff_s=1.0)
    c.get("/x", job="probe")
    assert slept == [1.0, 2.0, 4.0]


@respx.mock
def test_semaphore_caps_in_flight_requests(conn):
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def slow(request):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return env([1], credits=0)

    respx.get(f"{BASE}/x").mock(side_effect=slow)
    c = make(conn, concurrency=2)
    errors = []

    def worker():
        try:
            c.get("/x", job="probe")
        except DalalosError as e:  # surfaced by the assert below
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert state["max"] == 2
    assert conn.execute("SELECT count(*) FROM api_calls").fetchone()[0] == 6


@respx.mock
def test_get_passes_callers_today_to_budget(conn):
    seen = []

    class FakeBudget:
        def can_spend(self, credits, job, today=None):
            seen.append((credits, job, today))
            return True

    respx.get(f"{BASE}/x").mock(return_value=env([]))
    c = DalalosClient(conn, settings(), api_key="k", budget=FakeBudget(), sleep=lambda s: None)
    c.get("/x", job="backfill", cost=4, today=date(2026, 12, 21))
    assert seen == [(4, "backfill", date(2026, 12, 21))]
