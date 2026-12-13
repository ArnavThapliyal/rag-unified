"""Tests for stockpipe.screen.bracket (ported from docs/port/test_z_factor_brackets.py + DuckDB compute_bracket)."""
from __future__ import annotations

import math
from datetime import UTC, date, datetime

import pytest

from stockpipe.config import Settings
from stockpipe.screen.bracket import (
    DEFAULT_NSE_MAINBOARD_LOG_MEAN,
    DEFAULT_NSE_MAINBOARD_LOG_STD,
    TargetBracketCalibration,
    calibrate_target_bracket,
    compute_bracket,
    compute_cross_sectional_z_factors,
    normalize_bracket_bounds,
    summarize_historical_brackets,
)
from stockpipe.store import db


def _synthetic_cross_section(trade_date: str, median_cr: float, std_log: float = 2.45, n: int = 21) -> list[dict]:
    """Generate a symmetric log-normal market-cap cross-section centered at median_cr."""
    mu = math.log(median_cr)
    half = n // 2
    raw_zs = [float(i - half) for i in range(n)]
    scale = math.sqrt(sum(z * z for z in raw_zs) / n)
    zs = [z / scale for z in raw_zs]
    return [
        {
            "symbol": f"STK{idx:02d}",
            "series": "EQ",
            "trade_date": trade_date,
            "market_cap_cr": round(math.exp(mu + std_log * z), 4),
        }
        for idx, z in enumerate(zs)
    ]


def _seed_snapshot(conn, rows: list[dict]) -> None:
    now = datetime.now(UTC)
    db.upsert(
        conn,
        "daily_snapshot",
        [
            {
                "trade_date": date.fromisoformat(r["trade_date"]),
                "symbol": r["symbol"],
                "series": r.get("series", "EQ"),
                "market_cap_cr": r["market_cap_cr"],
                "fetched_at": now,
            }
            for r in rows
        ],
    )


def test_bound_normalization_and_validation() -> None:
    assert normalize_bracket_bounds(12500, 3500) == (3500.0, 12500.0)
    assert normalize_bracket_bounds(3500, 12500) == (3500.0, 12500.0)

    for bad_a, bad_b in (
        (0, 12500),
        (-100, 3500),
        (3500, 3500),
        (math.nan, 12500),
        (math.inf, 12500),
        (True, 12500),
    ):
        with pytest.raises(ValueError):
            normalize_bracket_bounds(bad_a, bad_b)


def test_15_year_nse_growth_bracket_translation() -> None:
    rows_2010 = _synthetic_cross_section("2010-06-01", median_cr=120.0)
    rows_2017 = _synthetic_cross_section("2017-06-01", median_cr=380.0)
    rows_2025 = _synthetic_cross_section("2025-06-01", median_cr=950.0)

    scored = compute_cross_sectional_z_factors(
        rows_2010 + rows_2017 + rows_2025,
        target_bracket_cr=(12500, 3500),
    )
    schedule = summarize_historical_brackets(
        rows_2010 + rows_2017 + rows_2025,
        target_bracket_cr=(3500, 12500),
    )
    by_date = {row["trade_date"]: row for row in schedule}

    assert by_date["2010-06-01"]["implied_min_cr"] < 600.0
    assert by_date["2010-06-01"]["implied_max_cr"] < 2000.0
    assert by_date["2017-06-01"]["implied_min_cr"] > by_date["2010-06-01"]["implied_min_cr"]
    assert by_date["2025-06-01"]["implied_min_cr"] > 3400.0
    assert by_date["2025-06-01"]["implied_max_cr"] < 13000.0

    matches_2010 = [r for r in scored if r["trade_date"] == "2010-06-01" and r["in_target_bracket"]]
    matches_2017 = [r for r in scored if r["trade_date"] == "2017-06-01" and r["in_target_bracket"]]
    matches_2025 = [r for r in scored if r["trade_date"] == "2025-06-01" and r["in_target_bracket"]]

    assert len(matches_2010) >= 1
    assert {r["mcap_rank"] for r in matches_2010} == {r["mcap_rank"] for r in matches_2017}
    assert {r["mcap_rank"] for r in matches_2017} == {r["mcap_rank"] for r in matches_2025}

    for row in scored:
        if row["in_target_bracket"]:
            assert row["equivalent_mcap_cr"] >= 3500.0 - 1e-3
            assert row["equivalent_mcap_cr"] <= 12500.0 + 1e-3
            assert row["target_bracket_distance_z"] == 0.0
        else:
            assert row["target_bracket_distance_z"] != 0.0


def test_empirical_reference_window_calibration() -> None:
    rows_2010 = _synthetic_cross_section("2010-06-01", median_cr=120.0)
    rows_2024 = _synthetic_cross_section("2024-06-01", median_cr=944.0)
    rows_2025 = _synthetic_cross_section("2025-06-01", median_cr=950.0)
    rows_2026 = _synthetic_cross_section("2026-06-01", median_cr=960.0)

    cal = calibrate_target_bracket(
        rows_2010 + rows_2024 + rows_2025 + rows_2026,
        target_bracket_cr=(3500.0, 12500.0),
        reference_years=3,
    )
    assert cal.source == "reference_window"
    assert cal.reference_dates_count == 3
    assert cal.ref_log_center == pytest.approx(math.log(950.0), abs=1e-3)
    assert cal.ref_log_scale == pytest.approx(2.45, abs=1e-3)

    scored = compute_cross_sectional_z_factors(rows_2010 + rows_2025, calibration=cal)
    matches_2010 = [r for r in scored if r["trade_date"] == "2010-06-01" and r["in_target_bracket"]]
    matches_2025 = [r for r in scored if r["trade_date"] == "2025-06-01" and r["in_target_bracket"]]
    assert [r["symbol"] for r in matches_2010] == [r["symbol"] for r in matches_2025]


def test_strict_zero_lookahead_with_causal_trailing_days() -> None:
    rows_2010 = [
        *_synthetic_cross_section("2010-01-01", median_cr=115.0),
        *_synthetic_cross_section("2010-01-02", median_cr=118.0),
        *_synthetic_cross_section("2010-01-03", median_cr=120.0),
    ]
    rows_2026_boom = _synthetic_cross_section("2026-01-01", median_cr=12000.0)
    rows_2026_crash = _synthetic_cross_section("2026-01-01", median_cr=120.0)

    fixed_cal = TargetBracketCalibration.from_fixed_z(
        (math.log(3500.0) - DEFAULT_NSE_MAINBOARD_LOG_MEAN) / DEFAULT_NSE_MAINBOARD_LOG_STD,
        (math.log(12500.0) - DEFAULT_NSE_MAINBOARD_LOG_MEAN) / DEFAULT_NSE_MAINBOARD_LOG_STD,
    )

    keys = (
        "z_factor",
        "mcap_rank",
        "equivalent_mcap_cr",
        "in_target_bracket",
        "target_bracket_distance_z",
        "implied_bracket_min_cr",
        "implied_bracket_max_cr",
    )
    for cal in (None, fixed_cal):
        base = compute_cross_sectional_z_factors(rows_2010, calibration=cal, trailing_days=3)
        with_boom = compute_cross_sectional_z_factors(rows_2010 + rows_2026_boom, calibration=cal, trailing_days=3)[
            : len(rows_2010)
        ]
        with_crash = compute_cross_sectional_z_factors(rows_2010 + rows_2026_crash, calibration=cal, trailing_days=3)[
            : len(rows_2010)
        ]
        for a, b, c in zip(base, with_boom, with_crash):
            for k in keys:
                assert a[k] == b[k]
                assert a[k] == c[k]


def test_sme_microcap_distortion_immunity() -> None:
    mainboard_2025 = _synthetic_cross_section("2025-06-01", median_cr=950.0)
    sme_swarm = [
        {
            "symbol": f"SME{i:03d}",
            "series": "SM" if i % 2 == 0 else "ST",
            "trade_date": "2025-06-01",
            "market_cap_cr": 25.0 + i,
        }
        for i in range(60)
    ]

    baseline = compute_cross_sectional_z_factors(mainboard_2025, mainboard_only_stats=True)
    with_sme = compute_cross_sectional_z_factors(mainboard_2025 + sme_swarm, mainboard_only_stats=True)[
        : len(mainboard_2025)
    ]
    for b, w in zip(baseline, with_sme):
        assert b["z_factor"] == w["z_factor"]
        assert b["in_target_bracket"] == w["in_target_bracket"]
        assert b["implied_bracket_min_cr"] == w["implied_bracket_min_cr"]
        assert b["implied_bracket_max_cr"] == w["implied_bracket_max_cr"]


def test_compute_bracket_duckdb_and_zero_lookahead() -> None:
    conn = db.connect(":memory:")
    # Empty snapshot -> noop
    empty_res = compute_bracket(conn)
    assert empty_res["status"] == "noop"
    assert empty_res["trade_date"] is None

    _seed_snapshot(conn, _synthetic_cross_section("2025-06-01", median_cr=950.0))
    res1 = compute_bracket(conn, trade_date=date(2025, 6, 1))
    assert res1["step"] == "bracket"
    assert res1["status"] == "ok"
    assert res1["trade_date"] == "2025-06-01"
    assert res1["counts"]["rows_written"] == 21
    assert res1["counts"]["in_target_bracket"] > 0

    rows_before = conn.execute(
        "SELECT symbol, z_factor_mcap, size_bracket, equivalent_mcap_cr, in_target_bracket "
        "FROM bracket_daily WHERE trade_date = DATE '2025-06-01' ORDER BY symbol"
    ).fetchall()

    # Idempotent second run -> noop, identical DB rows
    res2 = compute_bracket(conn, trade_date="2025-06-01")
    assert res2["status"] == "noop"
    assert res2["trade_date"] == "2025-06-01"

    # Future snapshot added (boom day) must not affect past date when recomputed
    _seed_snapshot(conn, _synthetic_cross_section("2026-06-01", median_cr=25000.0))
    conn.execute("DELETE FROM bracket_daily WHERE trade_date = DATE '2025-06-01'")
    compute_bracket(conn, trade_date=date(2025, 6, 1))
    rows_after = conn.execute(
        "SELECT symbol, z_factor_mcap, size_bracket, equivalent_mcap_cr, in_target_bracket "
        "FROM bracket_daily WHERE trade_date = DATE '2025-06-01' ORDER BY symbol"
    ).fetchall()
    assert rows_before == rows_after

    # Default trade_date=None picks latest snapshot date (2026-06-01)
    res_latest = compute_bracket(conn, settings=Settings())
    assert res_latest["status"] == "ok"
    assert res_latest["trade_date"] == "2026-06-01"


def test_compute_bracket_handles_null_mcap() -> None:
    conn = db.connect(":memory:")
    rows = _synthetic_cross_section("2025-06-01", median_cr=950.0)
    rows.append({"symbol": "BADMCAP", "series": "EQ", "trade_date": "2025-06-01", "market_cap_cr": None})
    _seed_snapshot(conn, rows)

    res = compute_bracket(conn)
    assert res["status"] == "ok"
    bad_row = conn.execute(
        "SELECT z_factor_mcap, in_target_bracket FROM bracket_daily WHERE symbol = 'BADMCAP'"
    ).fetchone()
    assert bad_row == (None, False)
