"""Deterministic pre-LLM screening rules implementing docs/port/biases_and_pitfalls.txt."""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import date
from typing import Any

import duckdb

from stockpipe import stepkit
from stockpipe.config import Settings, get_settings
from stockpipe.store import db

MIN_PROMOTER_PCT = 25.0
ZERO_PROMOTER_EXEMPT_MAX_PCT = 0.5
HIGH_PLEDGE_WARN_PCT = 25.0
PRICE_JUMP_THRESHOLD = 0.20
SHARE_JUMP_THRESHOLD = 0.05
MIN_EVENTS_FOR_DISCLOSURE = 2
HYSTERESIS_ENTER_RANK = 25
HYSTERESIS_EXIT_RANK = 50

_CLEAN_SURVEILLANCE_VALUES = frozenset({"", "none", "na", "n/a", "nil", "clear", "normal", "-"})


def select_statement_ttm(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    as_of_date: date,
) -> dict[str, Any]:
    """Compute TTM financials for a symbol using a single statement_type (consolidated first).

    Never mixes 'consolidated' and 'standalone' quarters in the same TTM calculation.
    """
    rows = conn.execute(
        """
        SELECT period_end, period_type, statement_type, section, item, value
        FROM financials
        WHERE symbol = ? AND period_end <= ?
        ORDER BY period_end DESC
        """,
        [symbol, as_of_date],
    ).fetchall()

    if not rows:
        return {
            "statement_type": None,
            "source": None,
            "quarters_used": 0,
            "ttm_complete": False,
            "items": {},
            "mixed_avoided": False,
        }

    by_stmt: dict[str, list[tuple[date, str, str, str, float | None]]] = defaultdict(list)
    for period_end, period_type, statement_type, section, item, value in rows:
        stmt = (statement_type or "").strip().lower()
        by_stmt[stmt].append((period_end, (period_type or "").strip().lower(), section, item, value))

    if "consolidated" in by_stmt:
        chosen_stmt = "consolidated"
        mixed_avoided = "standalone" in by_stmt
    elif "standalone" in by_stmt:
        chosen_stmt = "standalone"
        mixed_avoided = False
    else:
        chosen_stmt = next(iter(by_stmt))
        mixed_avoided = len(by_stmt) > 1

    stmt_rows = by_stmt[chosen_stmt]

    # Prefer explicit TTM rows within the chosen statement type only.
    ttm_rows = [r for r in stmt_rows if r[1] == "ttm"]
    if ttm_rows:
        latest_ttm_end = max(r[0] for r in ttm_rows)
        items: dict[str, float] = {}
        for period_end, _, _, item, value in ttm_rows:
            if period_end == latest_ttm_end and value is not None and math.isfinite(value):
                items[item] = float(value)
        return {
            "statement_type": chosen_stmt,
            "source": "ttm",
            "period_end": latest_ttm_end.isoformat(),
            "quarters_used": 4,
            "ttm_complete": True,
            "items": items,
            "mixed_avoided": mixed_avoided,
        }

    # Otherwise sum up to 4 most recent quarters strictly within chosen_stmt.
    quarterly_rows = [r for r in stmt_rows if r[1] == "quarterly"]
    quarter_dates = sorted({r[0] for r in quarterly_rows}, reverse=True)[:4]
    if quarter_dates:
        selected_dates = set(quarter_dates)
        totals: dict[str, float] = defaultdict(float)
        counts: dict[str, int] = defaultdict(int)
        for period_end, _, _, item, value in quarterly_rows:
            if period_end in selected_dates and value is not None and math.isfinite(value):
                totals[item] += float(value)
                counts[item] += 1
        return {
            "statement_type": chosen_stmt,
            "source": "quarterly_sum",
            "period_end": quarter_dates[0].isoformat(),
            "quarters_used": len(quarter_dates),
            "ttm_complete": len(quarter_dates) == 4,
            "items": {k: round(v, 4) for k, v in totals.items() if counts[k] > 0},
            "mixed_avoided": mixed_avoided,
        }

    # Fallback: latest annual rows within chosen_stmt (still never mixing statement types).
    annual_rows = [r for r in stmt_rows if r[1] == "annual"]
    if annual_rows:
        latest_ann = max(r[0] for r in annual_rows)
        items = {
            item: float(value)
            for period_end, _, _, item, value in annual_rows
            if period_end == latest_ann and value is not None and math.isfinite(value)
        }
        return {
            "statement_type": chosen_stmt,
            "source": "annual",
            "period_end": latest_ann.isoformat(),
            "quarters_used": 0,
            "ttm_complete": False,
            "items": items,
            "mixed_avoided": mixed_avoided,
        }

    return {
        "statement_type": chosen_stmt,
        "source": None,
        "quarters_used": 0,
        "ttm_complete": False,
        "items": {},
        "mixed_avoided": mixed_avoided,
    }


def _flag(rule: str, severity: str, detail: str) -> dict[str, str]:
    return {"rule": rule, "severity": severity, "detail": detail}


def _is_surveillance_active(val: str | None) -> bool:
    if val is None:
        return False
    return val.strip().lower() not in _CLEAN_SURVEILLANCE_VALUES


def _compute_percentile_scores(
    candidates: list[dict[str, Any]],
) -> dict[str, float]:
    """Compute deterministic 0..100 cross-sectional percentile score per symbol."""
    if not candidates:
        return {}

    # (field, weight, higher_is_better, require_positive)
    factors: tuple[tuple[str, float, bool, bool], ...] = (
        ("roe", 0.25, True, False),
        ("roce", 0.20, True, False),
        ("profit_growth", 0.20, True, False),
        ("revenue_growth", 0.15, True, False),
        ("debt_to_equity", 0.10, False, False),
        ("pe", 0.10, False, True),
    )

    factor_pcts: dict[str, dict[str, float]] = {}
    for field, _, higher_better, req_pos in factors:
        valid: list[tuple[str, float]] = []
        for row in candidates:
            v = row.get(field)
            if v is None or isinstance(v, bool):
                continue
            fval = float(v)
            if not math.isfinite(fval):
                continue
            if req_pos and fval <= 0:
                continue
            valid.append((row["symbol"], fval))

        if not valid:
            continue
        if len(valid) == 1:
            factor_pcts[field] = {valid[0][0]: 50.0}
            continue

        # Sort worst-to-best so higher index = better rank.
        valid.sort(key=lambda item: item[1], reverse=not higher_better)
        n = len(valid)
        pcts: dict[str, float] = {}
        pos = 0
        while pos < n:
            end = pos
            val = valid[pos][1]
            while end + 1 < n and valid[end + 1][1] == val:
                end += 1
            avg_pos = (pos + end) / 2.0
            pct = 100.0 * avg_pos / (n - 1)
            for k in range(pos, end + 1):
                pcts[valid[k][0]] = pct
            pos = end + 1
        factor_pcts[field] = pcts

    scores: dict[str, float] = {}
    for row in candidates:
        sym = row["symbol"]
        weighted_sum = 0.0
        total_weight = 0.0
        for field, weight, _, _ in factors:
            pct_map = factor_pcts.get(field)
            if pct_map and sym in pct_map:
                weighted_sum += weight * pct_map[sym]
                total_weight += weight
        scores[sym] = round(weighted_sum / total_weight, 4) if total_weight > 0 else 50.0
    return scores


def run_screen(
    conn: duckdb.DuckDBPyConnection,
    run_date: date | str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run deterministic bias & quality rules and rank candidates into screen_results."""
    cfg = settings or get_settings()

    if run_date is None:
        row = conn.execute("SELECT max(trade_date) FROM daily_snapshot").fetchone()
        target_dt = row[0] if row else None
        if target_dt is None:
            return stepkit.result(
                "screen",
                "noop",
                "no daily_snapshot rows",
                counts={"total": 0, "llm_candidates": 0, "quant_only_watch": 0, "rejected": 0},
                run_date=None,
                llm_candidates=[],
                quant_only_watch=[],
                rejected=[],
            )
    elif isinstance(run_date, str):
        target_dt = date.fromisoformat(run_date.strip()[:10])
    else:
        target_dt = run_date

    target_iso = target_dt.isoformat()
    snap_rows = conn.execute(
        """
        SELECT
            ds.symbol,
            COALESCE(ds.sector, sec.sector) AS sector,
            COALESCE(ds.series, sec.series) AS series,
            ds.close,
            ds.market_cap_cr,
            ds.pe,
            ds.pb,
            ds.roe,
            ds.roce,
            ds.debt_to_equity,
            ds.revenue_growth,
            ds.profit_growth,
            ds.promoter_pct,
            ds.pledge_pct,
            ds.surveillance
        FROM daily_snapshot ds
        LEFT JOIN securities sec ON ds.symbol = sec.symbol
        WHERE ds.trade_date = ?
        ORDER BY ds.symbol
        """,
        [target_dt],
    ).fetchall()

    if not snap_rows:
        return stepkit.result(
            "screen",
            "noop",
            f"no daily_snapshot rows for {target_iso}",
            counts={"total": 0, "llm_candidates": 0, "quant_only_watch": 0, "rejected": 0},
            run_date=None,
            llm_candidates=[],
            quant_only_watch=[],
            rejected=[],
        )

    # Require bracket_daily for target_dt; refuse to screen the whole market without bracket.
    bracket_rows = conn.execute(
        "SELECT symbol, in_target_bracket FROM bracket_daily WHERE trade_date = ?",
        [target_dt],
    ).fetchall()
    if not bracket_rows:
        return stepkit.result(
            "screen",
            "blocked",
            f"no bracket for {target_iso}: run bracket first",
            counts={"total": 0, "llm_candidates": 0, "quant_only_watch": 0, "rejected": 0},
            run_date=target_iso,
            llm_candidates=[],
            quant_only_watch=[],
            rejected=[],
        )
    bracket_map = {sym: bool(in_b) for sym, in_b in bracket_rows}

    # Per-stock backfill completion for disclosure datasets ('events' and 'profile').
    done_disclosure_datasets: dict[str, set[str]] = defaultdict(set)
    for sym_q, ds_name in conn.execute(
        "SELECT symbol, dataset FROM backfill_queue WHERE dataset IN ('events', 'profile') AND status = 'done'"
    ).fetchall():
        done_disclosure_datasets[sym_q].add(ds_name)

    # Batch-fetch event counts up to target_dt.
    event_counts = dict(
        conn.execute(
            """
            SELECT symbol, count(*)
            FROM events
            WHERE event_time IS NULL OR CAST(event_time AS DATE) <= ?
            GROUP BY symbol
            """,
            [target_dt],
        ).fetchall()
    )

    # Batch-fetch latest shareholding per symbol <= target_dt (promoter_pct, pledge_pct) and full series for jumps.
    sh_rows = conn.execute(
        """
        SELECT symbol, quarter_end, promoter_pct, pledge_pct, shares_total
        FROM shareholding
        WHERE quarter_end <= ?
        ORDER BY symbol ASC, quarter_end ASC
        """,
        [target_dt],
    ).fetchall()
    sh_by_sym: dict[str, list[tuple[date, float | None, float | None, float | None]]] = defaultdict(list)
    for sym, q_end, prom, pledge, shares_tot in sh_rows:
        sh_by_sym[sym].append((q_end, prom, pledge, shares_tot))

    # Batch-fetch adjusted price_history <= target_dt for >20% 1-day jump detection.
    px_rows = conn.execute(
        """
        SELECT symbol, trade_date, close
        FROM price_history
        WHERE adjusted = TRUE AND trade_date <= ? AND close IS NOT NULL
        ORDER BY symbol ASC, trade_date ASC
        """,
        [target_dt],
    ).fetchall()
    px_by_sym: dict[str, list[tuple[date, float]]] = defaultdict(list)
    for sym, td, close in px_rows:
        px_by_sym[sym].append((td, float(close)))

    # Previous screen_results for rank hysteresis (enter <= 25, exit > 50).
    prev_run_row = conn.execute(
        "SELECT max(run_date) FROM screen_results WHERE run_date < ?",
        [target_dt],
    ).fetchone()
    prev_run_date = prev_run_row[0] if prev_run_row else None
    prev_incumbents: set[str] = set()
    if prev_run_date is not None:
        prev_incumbents = {
            r[0]
            for r in conn.execute(
                "SELECT symbol FROM screen_results WHERE run_date = ? AND list_name = 'llm_candidates'",
                [prev_run_date],
            ).fetchall()
        }

    records: list[dict[str, Any]] = []
    passing_records: list[dict[str, Any]] = []

    for row in snap_rows:
        (
            sym,
            sector,
            series,
            _close,
            _mcap,
            pe,
            pb,
            roe,
            roce,
            d_to_e,
            rev_g,
            prof_g,
            prom_pct,
            pledge_pct,
            surveillance,
        ) = row
        flags: list[dict[str, str]] = []
        hard_reject = False

        # 1. Target bracket filter.
        if not bracket_map.get(sym, False):
            flags.append(_flag("outside_target_bracket", "reject", "not in target market-cap bracket"))
            hard_reject = True

        # 2. NSE series == 'EQ' + surveillance exclusion (Bias #2).
        norm_series = (series or "").strip().upper()
        if norm_series != "EQ":
            flags.append(_flag("series_not_eq", "reject", f"series={series!r}, expected 'EQ'"))
            hard_reject = True

        if _is_surveillance_active(surveillance):
            flags.append(_flag("surveillance_excluded", "reject", f"surveillance={surveillance}"))
            hard_reject = True

        # 3. Governance: promoter holding & zero-promoter exemption + pledge (Bias #8).
        sh_hist = sh_by_sym.get(sym, [])
        eff_prom = prom_pct
        if eff_prom is None and sh_hist:
            eff_prom = sh_hist[-1][1]
        eff_pledge = pledge_pct
        if eff_pledge is None and sh_hist:
            eff_pledge = sh_hist[-1][2]

        if eff_prom is not None:
            if eff_prom <= ZERO_PROMOTER_EXEMPT_MAX_PCT:
                flags.append(
                    _flag(
                        "zero_promoter_exempt",
                        "info",
                        f"promoter_pct={eff_prom:.2f}% (professionally managed exemption)",
                    )
                )
            elif eff_prom < MIN_PROMOTER_PCT:
                flags.append(
                    _flag(
                        "low_promoter_holding",
                        "warn",
                        f"promoter_pct={eff_prom:.2f}% < {MIN_PROMOTER_PCT:.1f}%",
                    )
                )

        if eff_pledge is not None and eff_pledge > HIGH_PLEDGE_WARN_PCT:
            flags.append(
                _flag(
                    "high_promoter_pledge",
                    "warn",
                    f"pledge_pct={eff_pledge:.2f}% > {HIGH_PLEDGE_WARN_PCT:.1f}%",
                )
            )

        # 4. Consolidated-first, never mixing statement types in TTM (Bias #3).
        ttm_info = select_statement_ttm(conn, sym, target_dt)
        if ttm_info["statement_type"] is not None:
            if ttm_info["mixed_avoided"]:
                flags.append(
                    _flag(
                        "consolidated_preferred",
                        "info",
                        f"used {ttm_info['statement_type']} only (standalone excluded from TTM)",
                    )
                )
            if ttm_info["source"] == "quarterly_sum" and not ttm_info["ttm_complete"]:
                flags.append(
                    _flag(
                        "incomplete_ttm_quarters",
                        "warn",
                        f"only {ttm_info['quarters_used']}/4 {ttm_info['statement_type']} quarters available",
                    )
                )

        # 5. >20% one-day adjusted price jump (last 3 years, most recent) & >5% share-count jump flags (Bias #4).
        try:
            cutoff_3y = target_dt.replace(year=target_dt.year - 3)
        except ValueError:
            cutoff_3y = target_dt.replace(year=target_dt.year - 3, day=28)

        px_hist = px_by_sym.get(sym, [])
        for idx in range(len(px_hist) - 1, 0, -1):
            prev_td, prev_close = px_hist[idx - 1]
            curr_td, curr_close = px_hist[idx]
            if curr_td < cutoff_3y:
                break
            if prev_close > 0:
                move = (curr_close - prev_close) / prev_close
                if abs(move) > PRICE_JUMP_THRESHOLD:
                    flags.append(
                        _flag(
                            "price_jump_20pct",
                            "warn",
                            f"{curr_td.isoformat()}: {move:+.1%} 1-day adjusted close jump (from {prev_td.isoformat()})",
                        )
                    )
                    break

        valid_shares = [(q_end, sh) for q_end, _, _, sh in sh_hist if sh is not None and sh > 0]
        for idx in range(1, len(valid_shares)):
            _, prev_sh = valid_shares[idx - 1]
            curr_q, curr_sh = valid_shares[idx]
            chg = (curr_sh - prev_sh) / prev_sh
            if abs(chg) > SHARE_JUMP_THRESHOLD:
                flags.append(
                    _flag(
                        "share_count_jump_5pct",
                        "warn",
                        f"{curr_q.isoformat()}: {chg:+.1%} shares_total jump",
                    )
                )
                break

        # 6. Thin disclosure check (Bias #5): tracked per stock via backfill_queue (events + profile done).
        ev_count = int(event_counts.get(sym, 0))
        disclosure_tracked = {"events", "profile"} <= done_disclosure_datasets[sym]
        thin_disclosure = False
        if disclosure_tracked:
            if ev_count < MIN_EVENTS_FOR_DISCLOSURE:
                thin_disclosure = True
                flags.append(
                    _flag(
                        "thin_disclosure",
                        "warn",
                        f"only {ev_count} events (< {MIN_EVENTS_FOR_DISCLOSURE}); routed to quant_only_watch",
                    )
                )
        elif ev_count < MIN_EVENTS_FOR_DISCLOSURE:
            flags.append(
                _flag(
                    "pending_data",
                    "info",
                    "events/profile backfill not done yet",
                )
            )

        rec = {
            "symbol": sym,
            "sector": sector,
            "roe": roe,
            "roce": roce,
            "profit_growth": prof_g,
            "revenue_growth": rev_g,
            "debt_to_equity": d_to_e,
            "pe": pe,
            "pb": pb,
            "hard_reject": hard_reject,
            "thin_disclosure": thin_disclosure,
            "flags": flags,
        }
        records.append(rec)
        if not hard_reject:
            passing_records.append(rec)

    # Score and rank all non-rejected records deterministically.
    scores = _compute_percentile_scores(passing_records)
    passing_records.sort(key=lambda r: (-scores[r["symbol"]], r["symbol"]))

    quant_ranks: dict[str, int] = {}
    for idx, rec in enumerate(passing_records, start=1):
        quant_ranks[rec["symbol"]] = idx

    # Rank hysteresis (enter <= 25, exit > 50) & sector cap over disclosure-adequate stocks.
    adequate_records = [r for r in passing_records if not r["thin_disclosure"]]
    llm_candidates: list[str] = []
    quant_only_watch: list[str] = []
    rejected: list[str] = []

    sector_counts: Counter[str] = Counter()
    has_prev_history = prev_run_date is not None and len(prev_incumbents) > 0

    for elig_rank, rec in enumerate(adequate_records, start=1):
        sym = rec["symbol"]
        sec_key = (rec["sector"] or "").strip() or "Unknown"
        is_incumbent = sym in prev_incumbents

        # Hysteresis check when prior screen run exists.
        if has_prev_history:
            if is_incumbent:
                if elig_rank > HYSTERESIS_EXIT_RANK:
                    rec["flags"].append(
                        _flag(
                            "hysteresis_exit",
                            "info",
                            f"rank {elig_rank} > {HYSTERESIS_EXIT_RANK} (incumbent exited)",
                        )
                    )
                    rec["list_name"] = "quant_only_watch"
                    rec["passed"] = False
                    quant_only_watch.append(sym)
                    continue
                if elig_rank > HYSTERESIS_ENTER_RANK:
                    rec["flags"].append(
                        _flag(
                            "hysteresis_hold",
                            "info",
                            f"rank {elig_rank} <= {HYSTERESIS_EXIT_RANK} (incumbent retained)",
                        )
                    )
            else:
                if elig_rank > HYSTERESIS_ENTER_RANK:
                    rec["flags"].append(
                        _flag(
                            "hysteresis_entry_blocked",
                            "info",
                            f"rank {elig_rank} > {HYSTERESIS_ENTER_RANK} (new entry requires top {HYSTERESIS_ENTER_RANK})",
                        )
                    )
                    rec["list_name"] = "quant_only_watch"
                    rec["passed"] = False
                    quant_only_watch.append(sym)
                    continue

        if len(llm_candidates) >= cfg.llm_candidates:
            rec["flags"].append(
                _flag(
                    "llm_candidate_cap",
                    "info",
                    f"exceeded llm_candidates cap ({cfg.llm_candidates})",
                )
            )
            rec["list_name"] = "quant_only_watch"
            rec["passed"] = False
            quant_only_watch.append(sym)
            continue

        if sector_counts[sec_key] >= cfg.sector_cap_llm_stage:
            rec["flags"].append(
                _flag(
                    "sector_cap_llm",
                    "info",
                    f"sector {sec_key!r} reached cap {cfg.sector_cap_llm_stage}",
                )
            )
            rec["list_name"] = "quant_only_watch"
            rec["passed"] = False
            quant_only_watch.append(sym)
            continue

        sector_counts[sec_key] += 1
        rec["list_name"] = "llm_candidates"
        rec["passed"] = True
        llm_candidates.append(sym)

    # Assign thin_disclosure and hard_reject stocks.
    for rec in passing_records:
        if rec["thin_disclosure"]:
            rec["list_name"] = "quant_only_watch"
            rec["passed"] = False
            quant_only_watch.append(rec["symbol"])

    for rec in records:
        if rec["hard_reject"]:
            rec["list_name"] = "rejected"
            rec["passed"] = False
            rejected.append(rec["symbol"])

    db_rows = [
        {
            "run_date": target_dt,
            "symbol": rec["symbol"],
            "passed": bool(rec["passed"]),
            "score": None if rec["hard_reject"] else scores[rec["symbol"]],
            "rank": None if rec["hard_reject"] else quant_ranks[rec["symbol"]],
            "flags_json": json.dumps(rec["flags"]),
            "list_name": rec["list_name"],
        }
        for rec in records
    ]

    conn.execute("DELETE FROM screen_results WHERE run_date = ?", [target_dt])
    db.upsert(conn, "screen_results", db_rows)

    return stepkit.result(
        "screen",
        "ok",
        f"screened {len(records)} stocks for {target_iso}",
        counts={
            "total": len(records),
            "llm_candidates": len(llm_candidates),
            "quant_only_watch": len(quant_only_watch),
            "rejected": len(rejected),
        },
        run_date=target_iso,
        llm_candidates=llm_candidates,
        quant_only_watch=quant_only_watch,
        rejected=rejected,
    )
