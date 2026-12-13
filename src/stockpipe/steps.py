"""The pipeline's steps. Each prints one JSON result (stepkit contract) and exits 0/1/2/75.

    snapshot   daily whole-market /screen (+ FII/DII, calendar) -> daily_snapshot        ~255 credits/trading day
    bracket    cross-sectional Z-factor of market cap -> bracket_daily; queues new bracket stocks
    backfill   10-year history pack for queued stocks, within the monthly budget        ~46 credits/stock
    refresh    weekly announcements + changed financials/shareholding for bracket stocks
    screen     biases_and_pitfalls rules -> screen_results (llm_candidates, quant_only_watch, rejected)
    report     LM Studio reads the candidates through read-only SQL -> reports/<date>.md (10 picks)
    status     what is stored, credits spent this month vs the plan                     0 credits
    probe      measure real credits on a few stocks and reprint the budget model          ~100 credits
"""
from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from datetime import date

from stockpipe import stepkit
from stockpipe.config import Settings, get_settings, load_api_key
from stockpipe.store import db

STEP_HELP = {
    "snapshot": "daily whole-market snapshot (skips non-trading days; noop if already done today)",
    "bracket": "Z-factor bracket for the latest snapshot; queue new bracket stocks for backfill",
    "backfill": "10-year history pack for queued stocks, within budget",
    "refresh": "weekly announcements + changed financials for bracket stocks",
    "screen": "apply the bias rules and pick the LLM candidates",
    "report": "LM Studio writes the 10-stock report",
    "status": "stored rows and credits used this month (read-only)",
    "probe": "measure real credit costs on a few stocks (spends ~100 credits)",
}
READ_ONLY = {"status"}


def _client(conn, s: Settings):
    from stockpipe.dalalos.client import DalalosClient
    return DalalosClient(conn, settings=s)


def _blocked_no_key(name: str) -> dict:
    return stepkit.result(name, "blocked", "no DalalOS key: set DALALOS_API_KEY or add it to "
                                           "~/.config/rag-unified/keys.env")


def step_snapshot(s: Settings, args) -> dict:
    if not load_api_key():
        return _blocked_no_key("snapshot")
    from stockpipe.collect.snapshot import run_snapshot
    conn = db.connect(s.db_path)
    client = _client(conn, s)
    return run_snapshot(conn, client, today=args.date)


def step_bracket(s: Settings, args) -> dict:
    from stockpipe.collect.backfill import enqueue_bracket
    from stockpipe.screen.bracket import compute_bracket
    conn = db.connect(s.db_path)
    res = compute_bracket(conn, trade_date=args.date)
    if res.get("status") in ("ok", "noop") and res.get("trade_date"):
        queued = enqueue_bracket(conn, res["trade_date"])
        res.setdefault("counts", {})["queued_for_backfill"] = queued
    return res


def step_backfill(s: Settings, args) -> dict:
    if not load_api_key():
        return _blocked_no_key("backfill")
    from stockpipe.collect.backfill import run_backfill
    conn = db.connect(s.db_path)
    client = _client(conn, s)
    return run_backfill(conn, client, limit=args.limit)


def step_refresh(s: Settings, args) -> dict:
    if not load_api_key():
        return _blocked_no_key("refresh")
    from stockpipe.collect.refresh import run_refresh
    conn = db.connect(s.db_path)
    client = _client(conn, s)
    return run_refresh(conn, client, today=args.date)


def step_screen(s: Settings, args) -> dict:
    from stockpipe.screen.rules import run_screen
    return run_screen(db.connect(s.db_path), run_date=args.date, settings=s)


def step_report(s: Settings, args) -> dict:
    from stockpipe.report.llm import generate_report
    ro = db.connect_llm(s.db_path)
    try:
        res = generate_report(ro, settings=s)
    finally:
        ro.close()
    row = res.pop("report_row", None)
    if row and res.get("status") in ("ok", "partial"):
        rw = db.connect(s.db_path)
        try:
            db.upsert(rw, "reports", [row])
        finally:
            rw.close()
    return res


def step_status(s: Settings, args) -> dict:
    if not s.db_path.exists():
        return stepkit.result("status", "noop", "no database yet: run ./rag step snapshot",
                              plan=s.plan, budget=s.budget)
    conn = db.connect(s.db_path, read_only=True)
    month = db.month_ist()
    tables = ["securities", "daily_snapshot", "price_history", "financials", "shareholding", "corporate_actions",
              "events", "metric_series", "bracket_daily", "screen_results", "reports"]
    counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
    spent = conn.execute("SELECT coalesce(sum(credits_charged), 0), count(*) FROM api_calls WHERE month_ist = ?",
                         [month]).fetchone()
    by_job = dict(conn.execute("SELECT coalesce(job, '?'), sum(credits_charged) FROM api_calls WHERE month_ist = ?"
                               " GROUP BY 1 ORDER BY 2 DESC", [month]).fetchall())
    queue = dict(conn.execute("SELECT status, count(*) FROM backfill_queue GROUP BY 1").fetchall())
    latest = conn.execute("SELECT max(trade_date) FROM daily_snapshot").fetchone()[0]
    in_bracket = conn.execute("SELECT count(*) FROM bracket_daily WHERE in_target_bracket AND trade_date ="
                              " (SELECT max(trade_date) FROM bracket_daily)").fetchone()[0]
    return stepkit.result("status", "ok", counts=counts, plan=s.plan, budget=s.budget, month=month,
                          credits_spent=int(spent[0]), api_calls=int(spent[1]), credits_by_job=by_job,
                          backfill_queue=queue, latest_snapshot=latest, bracket_size=in_bracket)


def step_probe(s: Settings, args) -> dict:
    if not load_api_key():
        return _blocked_no_key("probe")
    from stockpipe.probe import run_probe
    conn = db.connect(s.db_path)
    client = _client(conn, s)
    return run_probe(conn, client, settings=s, n_stocks=args.limit or (1 if s.plan == "free" else 3))


STEPS: dict[str, Callable] = {
    "snapshot": step_snapshot, "bracket": step_bracket, "backfill": step_backfill, "refresh": step_refresh,
    "screen": step_screen, "report": step_report, "status": step_status, "probe": step_probe,
}


def run(name: str, argv: list[str] | None = None) -> dict:
    if name not in STEPS:
        return stepkit.result(name, "failed", f"unknown step; known: {', '.join(STEPS)}")
    p = argparse.ArgumentParser(prog=f"rag step {name}", description=STEP_HELP[name])
    p.add_argument("--date", type=date.fromisoformat, default=None, help="YYYY-MM-DD (default: today / latest)")
    p.add_argument("--limit", type=int, default=None, help="max stocks (backfill, probe)")
    args = p.parse_args(argv or [])
    s = get_settings()
    if name in READ_ONLY:
        return stepkit.run_step(name, STEPS[name], None, s, args)
    return _run_locked(name, s, args)


def _run_locked(name: str, s: Settings, args) -> dict:
    # DuckDB allows one writer process; a single shared lock serialises the writing steps.
    started = stepkit.now_iso()
    try:
        with stepkit.step_lock(s.lock_dir, "db"):
            res = stepkit.run_step(name, STEPS[name], None, s, args)
    except stepkit.LockBusy:
        res = stepkit.result(name, "retry_later", "another writing step holds the database lock")
        res.update(started_at=started, finished_at=stepkit.now_iso(), duration_s=0)
    return res


def describe() -> str:
    return json.dumps({k: STEP_HELP[k] for k in STEPS}, indent=2)
