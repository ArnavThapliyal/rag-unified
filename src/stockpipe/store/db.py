"""DuckDB access. One writer process at a time (the step locks and the scheduler make sure of that); the LLM
gets a read-only connection.

Interface (shared contract, keep stable):
    connect(path=None, read_only=False) -> duckdb.DuckDBPyConnection
    connect_llm(path=None) -> read-only, external access off, config locked (for model-written SQL)
    upsert(conn, table, rows) -> int                  # INSERT OR REPLACE on the table's primary key
    record_api_call(conn, **fields) -> int            # returns api_calls.id
    save_raw(conn, api_call_id, route, body, symbol=None, page=0)
    job_done(conn, job, run_key) -> bool              # a run with status ok/noop exists
    mark_job(conn, job, run_key, status, credits=0, detail=None, started_at=None)
    month_ist(ts=None) -> 'YYYY-MM'; today_ist() -> date
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb

from stockpipe.config import get_settings

IST = ZoneInfo("Asia/Kolkata")
SCHEMA = Path(__file__).with_name("schema.sql")


def now_utc() -> datetime:
    return datetime.now(UTC)


def today_ist() -> date:
    return datetime.now(IST).date()


def month_ist(ts: datetime | None = None) -> str:
    return (ts or now_utc()).astimezone(IST).strftime("%Y-%m")


def connect(path: str | Path | None = None, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the database (":memory:" works for tests). A writable connection applies the schema."""
    p = str(path) if path is not None else str(get_settings().db_path)
    if p != ":memory:":
        Path(p).parent.mkdir(parents=True, exist_ok=True)
    if read_only:
        return duckdb.connect(p, read_only=True)
    conn = duckdb.connect(p)
    conn.execute(SCHEMA.read_text())
    return conn


def connect_llm(path: str | Path | None = None) -> duckdb.DuckDBPyConnection:
    """Read-only connection for model-written SQL: no file/network access (read_text, read_csv, ATTACH, COPY,
    httpfs all raise PermissionException) and the configuration is locked so SQL cannot turn it back on."""
    p = str(path) if path is not None else str(get_settings().db_path)
    return duckdb.connect(p, read_only=True,
                          config={"enable_external_access": False, "lock_configuration": True})


def upsert(conn: duckdb.DuckDBPyConnection, table: str, rows: Iterable[Mapping[str, Any]]) -> int:
    rows = [dict(r) for r in rows]
    if not rows:
        return 0
    cols = sorted({k for r in rows for k in r})
    # Last row wins for duplicate keys, as row-by-row INSERT OR REPLACE would; one statement cannot hold the same
    # key twice, so keep only the last occurrence of each primary key.
    pk = _primary_key(conn, table)
    if pk and all(c in cols for c in pk):
        uniq = {tuple(r.get(c) for c in pk): r for r in rows}
        rows = list(uniq.values())
    # Multi-row VALUES in chunks: DuckDB's executemany runs one statement per row (~1 ms each).
    placeholder = "(" + ", ".join("?" for _ in cols) + ")"
    chunk = max(1, 2000 // max(1, len(cols)))
    head = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES "
    for i in range(0, len(rows), chunk):
        part = rows[i:i + chunk]
        conn.execute(head + ", ".join([placeholder] * len(part)), [r.get(c) for r in part for c in cols])
    return len(rows)


_PK_CACHE: dict[tuple[int, str], list[str]] = {}


def _primary_key(conn: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    key = (id(conn), table)
    if key not in _PK_CACHE:
        row = conn.execute("SELECT constraint_column_names FROM duckdb_constraints() WHERE table_name = ? AND"
                           " constraint_type = 'PRIMARY KEY'", [table]).fetchone()
        _PK_CACHE[key] = list(row[0]) if row else []
    return _PK_CACHE[key]


def record_api_call(conn: duckdb.DuckDBPyConnection, *, route: str, path: str, params: Mapping | None = None,
                    http_status: int | None = None, credits_charged: int = 0, reason_code: str | None = None,
                    duration_ms: int | None = None, job: str | None = None,
                    called_at: datetime | None = None) -> int:
    ts = called_at or now_utc()
    row = conn.execute(
        "INSERT INTO api_calls (called_at, month_ist, route, path, params_json, http_status, credits_charged,"
        " reason_code, duration_ms, job) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        [ts, month_ist(ts), route, path, json.dumps(params or {}, sort_keys=True, default=str), http_status,
         int(credits_charged or 0), reason_code, duration_ms, job],
    ).fetchone()
    return int(row[0])


def save_raw(conn: duckdb.DuckDBPyConnection, api_call_id: int, route: str, body: Any,
             symbol: str | None = None, page: int = 0) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO raw_responses (api_call_id, route, symbol, page, body_json) VALUES (?, ?, ?, ?, ?)",
        [api_call_id, route, symbol, page, body if isinstance(body, str) else json.dumps(body, default=str)],
    )


def job_done(conn: duckdb.DuckDBPyConnection, job: str, run_key: str) -> bool:
    row = conn.execute("SELECT status FROM job_runs WHERE job = ? AND run_key = ?", [job, run_key]).fetchone()
    return bool(row and row[0] in ("ok", "noop"))


def mark_job(conn: duckdb.DuckDBPyConnection, job: str, run_key: str, status: str, credits: int = 0,
             detail: Mapping | None = None, started_at: datetime | None = None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO job_runs (job, run_key, status, credits, started_at, finished_at, detail_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [job, run_key, status, credits, started_at or now_utc(), now_utc(),
         json.dumps(detail or {}, default=str)],
    )
