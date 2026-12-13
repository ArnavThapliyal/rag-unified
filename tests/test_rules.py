"""Tests for stockpipe.screen.rules (biases_and_pitfalls.txt implementation)."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

from stockpipe.config import Settings
from stockpipe.screen.rules import run_screen, select_statement_ttm
from stockpipe.store import db

NOW = datetime.now(UTC)


def _snap(
    sym: str,
    *,
    trade_date: date = date(2026, 12, 11),
    series: str = "EQ",
    surveillance: str | None = None,
    sector: str | None = "IT",
    roe: float = 20.0,
    roce: float = 22.0,
    pe: float = 18.0,
    debt_to_equity: float = 0.2,
    revenue_growth: float = 15.0,
    profit_growth: float = 18.0,
    promoter_pct: float = 55.0,
    pledge_pct: float = 0.0,
    market_cap_cr: float = 5000.0,
) -> dict:
    return {
        "trade_date": trade_date,
        "symbol": sym,
        "name": f"{sym} Ltd",
        "sector": sector,
        "series": series,
        "close": 100.0,
        "market_cap_cr": market_cap_cr,
        "pe": pe,
        "pb": 3.0,
        "roe": roe,
        "roce": roce,
        "debt_to_equity": debt_to_equity,
        "revenue_growth": revenue_growth,
        "profit_growth": profit_growth,
        "promoter_pct": promoter_pct,
        "pledge_pct": pledge_pct,
        "surveillance": surveillance,
        "fetched_at": NOW,
    }


def _seed_bracket(conn, trade_date: date, symbols: list[str], *, in_bracket: bool = True) -> None:
    db.upsert(
        conn,
        "bracket_daily",
        [
            {
                "trade_date": trade_date,
                "symbol": sym,
                "market_cap_cr": 5000.0,
                "in_target_bracket": in_bracket,
            }
            for sym in symbols
        ],
    )


def _get_flags(conn, sym: str, run_date: date) -> list[dict]:
    row = conn.execute(
        "SELECT flags_json FROM screen_results WHERE run_date = ? AND symbol = ?",
        [run_date, sym],
    ).fetchone()
    return json.loads(row[0])


def test_no_bracket_returns_blocked_and_empty_noop() -> None:
    conn = db.connect(":memory:")
    assert run_screen(conn)["status"] == "noop"

    td = date(2026, 12, 11)
    db.upsert(conn, "daily_snapshot", [_snap("STK01", trade_date=td)])
    res = run_screen(conn, run_date=td)
    assert res["status"] == "blocked"
    assert res["reason"] == "no bracket for 2026-12-11: run bracket first"


def test_series_surveillance_and_zero_promoter_exemption() -> None:
    conn = db.connect(":memory:")
    td = date(2026, 12, 11)
    syms = ["GOOD_EQ", "PROF_MGD", "LOW_PROM", "SME_STK", "ASM_STK"]
    db.upsert(
        conn,
        "daily_snapshot",
        [
            _snap("GOOD_EQ", trade_date=td, promoter_pct=52.0, sector="IT"),
            _snap("PROF_MGD", trade_date=td, promoter_pct=0.0, sector="Banks"),  # zero-promoter exempt
            _snap("LOW_PROM", trade_date=td, promoter_pct=12.0, sector="Auto"),  # warn flag, NOT rejected
            _snap("SME_STK", trade_date=td, series="SM", sector="Pharma"),
            _snap("ASM_STK", trade_date=td, surveillance="ASM Stage 1", sector="Metals"),
        ],
    )
    _seed_bracket(conn, td, syms)

    res = run_screen(conn, run_date=td)
    assert res["status"] == "ok"
    assert set(res["llm_candidates"]) == {"GOOD_EQ", "PROF_MGD", "LOW_PROM"}
    assert set(res["rejected"]) == {"SME_STK", "ASM_STK"}

    assert "zero_promoter_exempt" in {f["rule"] for f in _get_flags(conn, "PROF_MGD", td)}
    low_prom_flags = _get_flags(conn, "LOW_PROM", td)
    assert any(f["rule"] == "low_promoter_holding" and f["severity"] == "warn" for f in low_prom_flags)
    assert "series_not_eq" in {f["rule"] for f in _get_flags(conn, "SME_STK", td)}
    assert "surveillance_excluded" in {f["rule"] for f in _get_flags(conn, "ASM_STK", td)}


def test_consolidated_first_never_mixes_ttm_statements() -> None:
    conn = db.connect(":memory:")
    as_of = date(2026, 12, 11)

    rows = [
        {
            "symbol": "MIXTEST",
            "period_end": date(2026, 9, 30),
            "period_type": "quarterly",
            "statement_type": "consolidated",
            "section": "income",
            "item": "revenue",
            "value": 100.0,
            "fetched_at": NOW,
        },
        {
            "symbol": "MIXTEST",
            "period_end": date(2026, 6, 30),
            "period_type": "quarterly",
            "statement_type": "consolidated",
            "section": "income",
            "item": "revenue",
            "value": 110.0,
            "fetched_at": NOW,
        },
    ]
    for qd in (date(2026, 9, 30), date(2026, 6, 30), date(2026, 3, 31), date(2025, 12, 31)):
        rows.append(
            {
                "symbol": "MIXTEST",
                "period_end": qd,
                "period_type": "quarterly",
                "statement_type": "standalone",
                "section": "income",
                "item": "revenue",
                "value": 999.0,
                "fetched_at": NOW,
            }
        )
    db.upsert(conn, "financials", rows)

    ttm = select_statement_ttm(conn, "MIXTEST", as_of)
    assert ttm["statement_type"] == "consolidated"
    assert ttm["quarters_used"] == 2
    assert ttm["ttm_complete"] is False
    assert ttm["mixed_avoided"] is True
    assert ttm["items"]["revenue"] == 210.0

    db.upsert(conn, "daily_snapshot", [_snap("MIXTEST", trade_date=as_of)])
    _seed_bracket(conn, as_of, ["MIXTEST"])
    run_screen(conn, run_date=as_of)
    rules = {f["rule"] for f in _get_flags(conn, "MIXTEST", as_of)}
    assert "consolidated_preferred" in rules
    assert "incomplete_ttm_quarters" in rules


def test_price_jump_last_3y_most_recent_and_share_count_jump_flags() -> None:
    conn = db.connect(":memory:")
    td = date(2026, 12, 11)
    syms = ["JUMPY", "OLD_JUMP", "STEADY"]
    db.upsert(
        conn,
        "daily_snapshot",
        [_snap("JUMPY", trade_date=td), _snap("OLD_JUMP", trade_date=td), _snap("STEADY", trade_date=td)],
    )
    _seed_bracket(conn, td, syms)

    db.upsert(
        conn,
        "price_history",
        [
            # JUMPY has two jumps in last 3 years: 2025-02-10 and 2026-12-10 -> must report most recent (2026-12-10)
            {"symbol": "JUMPY", "trade_date": date(2025, 2, 7), "close": 100.0, "adjusted": True, "fetched_at": NOW},
            {"symbol": "JUMPY", "trade_date": date(2025, 2, 10), "close": 130.0, "adjusted": True, "fetched_at": NOW},
            {"symbol": "JUMPY", "trade_date": date(2026, 12, 9), "close": 100.0, "adjusted": True, "fetched_at": NOW},
            {"symbol": "JUMPY", "trade_date": date(2026, 12, 10), "close": 125.0, "adjusted": True, "fetched_at": NOW},
            # OLD_JUMP only jumped >3 years ago -> must NOT be flagged
            {"symbol": "OLD_JUMP", "trade_date": date(2022, 1, 10), "close": 100.0, "adjusted": True, "fetched_at": NOW},
            {"symbol": "OLD_JUMP", "trade_date": date(2022, 1, 11), "close": 140.0, "adjusted": True, "fetched_at": NOW},
            {"symbol": "OLD_JUMP", "trade_date": date(2026, 12, 10), "close": 141.0, "adjusted": True, "fetched_at": NOW},
            # STEADY normal moves
            {"symbol": "STEADY", "trade_date": date(2026, 12, 9), "close": 100.0, "adjusted": True, "fetched_at": NOW},
            {"symbol": "STEADY", "trade_date": date(2026, 12, 10), "close": 103.0, "adjusted": True, "fetched_at": NOW},
        ],
    )
    db.upsert(
        conn,
        "shareholding",
        [
            {"symbol": "JUMPY", "quarter_end": date(2026, 6, 30), "shares_total": 10_000_000.0, "fetched_at": NOW},
            {"symbol": "JUMPY", "quarter_end": date(2026, 9, 30), "shares_total": 10_800_000.0, "fetched_at": NOW},
            {"symbol": "STEADY", "quarter_end": date(2026, 6, 30), "shares_total": 10_000_000.0, "fetched_at": NOW},
            {"symbol": "STEADY", "quarter_end": date(2026, 9, 30), "shares_total": 10_100_000.0, "fetched_at": NOW},
        ],
    )

    run_screen(conn, run_date=td)
    jumpy_flags = _get_flags(conn, "JUMPY", td)
    price_flags = [f for f in jumpy_flags if f["rule"] == "price_jump_20pct"]
    assert len(price_flags) == 1
    assert "2026-12-10" in price_flags[0]["detail"]
    assert "share_count_jump_5pct" in {f["rule"] for f in jumpy_flags}

    assert "price_jump_20pct" not in {f["rule"] for f in _get_flags(conn, "OLD_JUMP", td)}
    steady_rules = {f["rule"] for f in _get_flags(conn, "STEADY", td)}
    assert "price_jump_20pct" not in steady_rules
    assert "share_count_jump_5pct" not in steady_rules


def test_thin_disclosure_per_stock_tracking_and_pending_data() -> None:
    conn = db.connect(":memory:")
    td = date(2026, 12, 11)
    syms = ["RICH_DISC", "THIN_DISC", "PENDING_STK"]
    db.upsert(
        conn,
        "daily_snapshot",
        [
            _snap("RICH_DISC", trade_date=td, roe=18.0, sector="IT"),
            _snap("THIN_DISC", trade_date=td, roe=35.0, sector="Banks"),
            _snap("PENDING_STK", trade_date=td, roe=28.0, sector="Auto"),
        ],
    )
    _seed_bracket(conn, td, syms)

    ev_ts = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    db.upsert(
        conn,
        "events",
        [
            {"symbol": "RICH_DISC", "event_id": "e1", "event_time": ev_ts, "filing_type": "results", "fetched_at": NOW},
            {"symbol": "RICH_DISC", "event_id": "e2", "event_time": ev_ts, "filing_type": "comms", "fetched_at": NOW},
        ],
    )
    # RICH_DISC and THIN_DISC finished backfill (events + profile); PENDING_STK has events pending.
    db.upsert(
        conn,
        "backfill_queue",
        [
            {"symbol": "RICH_DISC", "dataset": "events", "status": "done", "enqueued_at": NOW},
            {"symbol": "RICH_DISC", "dataset": "profile", "status": "done", "enqueued_at": NOW},
            {"symbol": "THIN_DISC", "dataset": "events", "status": "done", "enqueued_at": NOW},
            {"symbol": "THIN_DISC", "dataset": "profile", "status": "done", "enqueued_at": NOW},
            {"symbol": "PENDING_STK", "dataset": "events", "status": "pending", "enqueued_at": NOW},
            {"symbol": "PENDING_STK", "dataset": "profile", "status": "done", "enqueued_at": NOW},
        ],
    )

    res = run_screen(conn, run_date=td)
    assert set(res["llm_candidates"]) == {"RICH_DISC", "PENDING_STK"}
    assert res["quant_only_watch"] == ["THIN_DISC"]
    assert "thin_disclosure" in {f["rule"] for f in _get_flags(conn, "THIN_DISC", td)}
    assert "pending_data" in {f["rule"] for f in _get_flags(conn, "PENDING_STK", td)}


def test_sector_cap_including_unknown_bucket() -> None:
    conn = db.connect(":memory:")
    td = date(2026, 12, 11)
    rows = [_snap(f"IT{i:02d}", trade_date=td, sector="IT", roe=30.0 - i) for i in range(5)]
    rows.extend([_snap(f"UNK{i:02d}", trade_date=td, sector=None, roe=20.0 - i) for i in range(4)])
    rows.append(_snap("BANK01", trade_date=td, sector="Banks", roe=15.0))
    db.upsert(conn, "daily_snapshot", rows)
    _seed_bracket(conn, td, [r["symbol"] for r in rows])

    cfg = Settings(sector_cap_llm_stage=3, llm_candidates=20)
    res = run_screen(conn, run_date=td, settings=cfg)

    assert [s for s in res["llm_candidates"] if s.startswith("IT")] == ["IT00", "IT01", "IT02"]
    assert [s for s in res["llm_candidates"] if s.startswith("UNK")] == ["UNK00", "UNK01", "UNK02"]
    assert "BANK01" in res["llm_candidates"]
    assert set(res["quant_only_watch"]) == {"IT03", "IT04", "UNK03"}


def test_rank_hysteresis_enter_25_exit_50() -> None:
    conn = db.connect(":memory:")
    day1 = date(2026, 12, 4)
    day2 = date(2026, 12, 11)

    day1_snaps = [
        _snap(f"S{i:02d}", trade_date=day1, sector=f"SEC{i:02d}", roe=100.0 - i, roce=100.0 - i)
        for i in range(60)
    ]
    db.upsert(conn, "daily_snapshot", day1_snaps)
    _seed_bracket(conn, day1, [r["symbol"] for r in day1_snaps])
    res1 = run_screen(conn, run_date=day1, settings=Settings(llm_candidates=50))
    assert "S35" in res1["llm_candidates"]
    assert "S55" not in res1["llm_candidates"]

    order = [f"S{i:02d}" for i in range(60) if i not in (5, 35, 55)]
    order.insert(9, "S55")
    order.insert(29, "NEW_MID")
    order.insert(34, "S35")
    order.insert(54, "S05")

    day2_snaps = [
        _snap(
            sym,
            trade_date=day2,
            sector=f"SEC{idx:02d}",
            roe=200.0 - idx,
            roce=200.0 - idx,
            profit_growth=200.0 - idx,
            revenue_growth=200.0 - idx,
            debt_to_equity=0.1,
            pe=10.0,
        )
        for idx, sym in enumerate(order)
    ]
    db.upsert(conn, "daily_snapshot", day2_snaps)
    _seed_bracket(conn, day2, order)
    res2 = run_screen(conn, run_date=day2, settings=Settings(llm_candidates=50))

    assert "S55" in res2["llm_candidates"]
    assert "S35" in res2["llm_candidates"]
    assert "NEW_MID" not in res2["llm_candidates"]
    assert "S05" not in res2["llm_candidates"]
    assert "hysteresis_hold" in {f["rule"] for f in _get_flags(conn, "S35", day2)}
    assert "hysteresis_entry_blocked" in {f["rule"] for f in _get_flags(conn, "NEW_MID", day2)}
    assert "hysteresis_exit" in {f["rule"] for f in _get_flags(conn, "S05", day2)}


def test_bracket_daily_rejection() -> None:
    conn = db.connect(":memory:")
    td = date(2026, 12, 11)
    db.upsert(conn, "daily_snapshot", [_snap("IN_B", trade_date=td), _snap("OUT_B", trade_date=td)])
    db.upsert(
        conn,
        "bracket_daily",
        [
            {"trade_date": td, "symbol": "IN_B", "market_cap_cr": 5000.0, "in_target_bracket": True},
            {"trade_date": td, "symbol": "OUT_B", "market_cap_cr": 50000.0, "in_target_bracket": False},
        ],
    )
    res = run_screen(conn, run_date=td)
    assert res["llm_candidates"] == ["IN_B"]
    assert res["rejected"] == ["OUT_B"]
