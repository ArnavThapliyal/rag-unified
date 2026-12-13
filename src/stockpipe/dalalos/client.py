"""DalalOS REST client: one place that spends credits, so one place that logs them.

Every HTTP attempt (retries and cursor pages included) is written to `api_calls` (db.record_api_call) with the
credits from the `X-DalalOS-Credits-Charged` header (the credit contract; `meta.credits_charged` is the fallback,
0 when neither is present), and its body is kept in `raw_responses` (db.save_raw) so parsers can change without
spending credits again.

    client = DalalosClient(conn)
    res = client.get("/stocks/{q}/financials", path_params={"q": "TCS"}, params={"limit": 8}, job="backfill",
                     symbol="TCS", cost=1)
    res.data, res.meta, res.credits, res.pages

- Paging: `meta.next_cursor` (or a top-level `next_cursor`) is followed while `all_pages=True`; a cursor
  continuation of what was already paid for costs no credit, so it is never budget-checked. `data` lists are
  concatenated across pages; for a dict payload, every list-valued key is concatenated and the other keys keep the
  first page's value.
- `meta` is the first page's `meta` object plus the envelope's `as_of`/`source`/`stale`/`cached_at` when the
  envelope carries them and `meta` does not; `next_cursor` is the last page's.
- Budget: before the first (paid) page `Budget.can_spend(cost, job)` must say yes, else `BudgetExceeded`.
- Limits: token bucket at settings.rate_per_min, a semaphore of settings.concurrency in-flight requests.
- Retries: 429, 5xx and transport errors are retried with exponential backoff (tenacity), honouring the
  Retry-After header (else the body's `retry_after_seconds`), capped at max_backoff_s.
  Those failed attempts are charged 0 credits by DalalOS; they are logged all the same.
- Errors: 402 -> QuotaExceeded; 4xx or an `error` envelope -> DalalosError (with http_status and reason_code);
  retries exhausted -> DalalosError.
"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import quote

import duckdb
import httpx
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt

from stockpipe.config import Settings, get_settings, load_api_key
from stockpipe.dalalos.budget import Budget
from stockpipe.store import db

CREDITS_HEADER = "X-DalalOS-Credits-Charged"
ENVELOPE_META_KEYS = ("as_of", "source", "stale", "cached_at", "data_age_seconds", "resolved_via")


class DalalosError(Exception):
    def __init__(self, message: str, http_status: int | None = None, reason_code: str | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.reason_code = reason_code


class QuotaExceeded(DalalosError):
    """HTTP 402: the account's monthly credits are used up (or this call cannot be afforded)."""


class BudgetExceeded(DalalosError):
    """Our own pre-check: the pipeline's monthly budget (minus the snapshot reserve) does not allow this call."""


class _Retryable(Exception):
    def __init__(self, message: str, retry_after: float = 0.0, http_status: int | None = None,
                 reason_code: str | None = None):
        super().__init__(message)
        self.retry_after = retry_after
        self.http_status = http_status
        self.reason_code = reason_code


@dataclass
class ApiResult:
    data: Any
    meta: dict = field(default_factory=dict)
    credits: int = 0
    http_status: int | None = None
    reason_code: str | None = None
    pages: int = 0


class TokenBucket:
    """`rate_per_min` tokens per minute, burst of the same size. Thread-safe."""

    def __init__(self, rate_per_min: int, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.capacity = float(max(1, rate_per_min))
        self.rate = self.capacity / 60.0
        self.tokens = self.capacity
        self.clock, self.sleep = clock, sleep
        self.last = clock()
        self.lock = threading.Lock()

    def acquire(self) -> float:
        """Take one token, sleeping until one is available. Returns the seconds slept."""
        slept = 0.0
        while True:
            with self.lock:
                now = self.clock()
                self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return slept
                wait = (1.0 - self.tokens) / self.rate
            self.sleep(wait)
            slept += wait


def _int(v: Any) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _next_cursor(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    return meta.get("next_cursor") or body.get("next_cursor") or None


def _merge(acc: Any, new: Any) -> Any:
    if acc is None:
        return new
    if isinstance(acc, list) and isinstance(new, list):
        return acc + new
    if isinstance(acc, dict) and isinstance(new, dict):
        out = dict(acc)
        for k, v in new.items():
            if isinstance(out.get(k), list) and isinstance(v, list):
                out[k] = out[k] + v
            elif k not in out:
                out[k] = v
        return out
    return acc


class DalalosClient:
    def __init__(self, conn: duckdb.DuckDBPyConnection, settings: Settings | None = None,
                 transport: httpx.BaseTransport | None = None, *, api_key: str | None = None,
                 budget: Budget | None = None, sleep: Callable[[float], None] = time.sleep,
                 max_attempts: int = 4, backoff_s: float = 1.0, max_backoff_s: float = 60.0):
        self.conn = conn
        self.settings = settings or get_settings()
        self.budget = budget or Budget(conn, self.settings)
        self.api_key = api_key if api_key is not None else load_api_key()
        self.sleep = sleep
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.max_backoff_s = max_backoff_s
        self.bucket = TokenBucket(self.settings.rate_per_min, sleep=sleep)
        self.sem = threading.Semaphore(max(1, self.settings.concurrency))
        self.db_lock = threading.Lock()
        headers = {"Accept": "application/json", "User-Agent": "stockpipe/2"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        self.http = httpx.Client(base_url=self.settings.base_url.rstrip("/"), headers=headers,
                                 timeout=self.settings.timeout_s, transport=transport)

    def close(self) -> None:
        self.http.close()

    # ---------------------------------------------------------------- public
    def get(self, route: str, *, path_params: Mapping[str, Any] | None = None,
            params: Mapping[str, Any] | None = None, job: str, symbol: str | None = None,
            all_pages: bool = True, cost: int = 1, today: date | None = None) -> ApiResult:
        """`today` is the caller's trading day, so the budget's snapshot reserve is worked out on the same date
        the caller used for its own checks (None: today in IST)."""
        if not self.api_key:
            raise DalalosError("no DalalOS API key (DALALOS_API_KEY or ~/.config/rag-unified/keys.env)")
        path = route.format(**{k: quote(str(v), safe="") for k, v in (path_params or {}).items()})
        base_params = {k: v for k, v in (params or {}).items() if v is not None}
        with self.db_lock:
            allowed = self.budget.can_spend(cost, job, today)
        if not allowed:
            raise BudgetExceeded(f"budget does not allow {cost} credit(s) for job {job} ({route})",
                                 reason_code="budget")
        data: Any = None
        meta: dict = {}
        credits, pages, status, reason = 0, 0, None, None
        cursor: str | None = None
        while True:
            p = dict(base_params)
            if cursor:
                p["cursor"] = cursor
            body, page_credits, status, reason = self._request(route, path, p, job, symbol, pages)
            credits += page_credits
            if pages == 0:
                meta = dict(body.get("meta") or {}) if isinstance(body.get("meta"), dict) else {}
                for k in ENVELOPE_META_KEYS:
                    if k in body and k not in meta:
                        meta[k] = body[k]
            data = _merge(data, body.get("data"))
            pages += 1
            cursor = _next_cursor(body)
            meta["next_cursor"] = cursor
            if not all_pages or not cursor:
                break
        return ApiResult(data=data, meta=meta, credits=credits, http_status=status, reason_code=reason, pages=pages)

    # ---------------------------------------------------------------- internals
    def _request(self, route: str, path: str, params: dict, job: str, symbol: str | None,
                 page: int) -> tuple[dict, int, int, str | None]:
        retrying = Retrying(stop=stop_after_attempt(self.max_attempts), wait=self._wait,
                            retry=retry_if_exception_type(_Retryable), sleep=self.sleep, reraise=True)
        try:
            return retrying(self._attempt, route, path, params, job, symbol, page)
        except _Retryable as e:
            raise DalalosError(f"{route}: gave up after {self.max_attempts} attempts: {e}",
                               http_status=e.http_status, reason_code=e.reason_code) from e

    def _wait(self, retry_state) -> float:
        exp = min(self.max_backoff_s, self.backoff_s * (2 ** (retry_state.attempt_number - 1)))
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        ra = getattr(exc, "retry_after", 0.0) or 0.0
        return max(exp, min(ra, self.max_backoff_s))

    def _attempt(self, route: str, path: str, params: dict, job: str, symbol: str | None,
                 page: int) -> tuple[dict, int, int, str | None]:
        self.bucket.acquire()
        t0 = time.monotonic()
        with self.sem:
            try:
                resp = self.http.get(path, params=params)
            except httpx.TransportError as e:
                self._log(route, path, params, None, 0, "transport_error", t0, job, symbol, page,
                          {"transport_error": repr(e)})
                raise _Retryable(f"transport error: {e!r}") from e
        try:
            body = resp.json()
        except ValueError:
            body = {"status": "error", "data": None, "error": resp.text[:2000], "reason_code": None}
        if not isinstance(body, dict):
            body = {"status": "success", "data": body}
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        hdr = _int(resp.headers.get(CREDITS_HEADER))
        credits = hdr if hdr is not None else (_int(meta.get("credits_charged")) or 0)
        reason = body.get("reason_code")
        self._log(route, path, params, resp.status_code, credits, reason, t0, job, symbol, page, body)

        sc = resp.status_code
        if sc == 429 or sc >= 500:
            ra = _int(resp.headers.get("Retry-After"))
            if ra is None:  # fallback: the body's retry_after_seconds (top level or meta)
                ra = _int(body.get("retry_after_seconds", meta.get("retry_after_seconds")))
            ra = ra or 0
            raise _Retryable(f"HTTP {sc} {reason or ''}".strip(), retry_after=float(ra), http_status=sc,
                             reason_code=reason)
        if sc == 402:
            raise QuotaExceeded(f"{route}: HTTP 402 {reason or ''} {body.get('error') or ''}".strip(),
                                http_status=sc, reason_code=reason or "quota_exceeded")
        if sc >= 400 or body.get("status") == "error":
            raise DalalosError(f"{route}: HTTP {sc} {reason or ''} {body.get('error') or ''}".strip(),
                               http_status=sc, reason_code=reason)
        return body, credits, sc, reason

    def _log(self, route: str, path: str, params: dict, status: int | None, credits: int, reason: str | None,
             t0: float, job: str, symbol: str | None, page: int, body: Any) -> None:
        with self.db_lock:
            call_id = db.record_api_call(self.conn, route=route, path=path, params=params, http_status=status,
                                         credits_charged=credits, reason_code=reason,
                                         duration_ms=int((time.monotonic() - t0) * 1000), job=job)
            db.save_raw(self.conn, call_id, route, json.dumps(body, default=str), symbol=symbol, page=page)
