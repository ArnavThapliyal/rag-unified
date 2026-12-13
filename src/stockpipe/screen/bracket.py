"""Point-in-time cross-sectional Z-factor standardization (zero lookahead bias).

Ported from docs/port/z_factor.py onto DuckDB daily_snapshot -> bracket_daily.
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

import duckdb

from stockpipe import stepkit
from stockpipe.config import Settings, get_settings
from stockpipe.store import db

DEFAULT_TARGET_BRACKET_CR: tuple[float, float] = (3500.0, 12500.0)
DEFAULT_NSE_MAINBOARD_LOG_MEAN: float = 6.85
DEFAULT_NSE_MAINBOARD_LOG_STD: float = 2.45
SME_SERIES: frozenset[str] = frozenset({"SM", "ST", "SZ"})


def normalize_bracket_bounds(bound_a: float, bound_b: float) -> tuple[float, float]:
    """Validate and sort market-cap bracket bounds into (low_cr, high_cr)."""
    if isinstance(bound_a, bool) or isinstance(bound_b, bool):
        raise ValueError("Target bracket bounds must be positive finite numbers.")  # noqa: TRY004
    try:
        a = float(bound_a)
        b = float(bound_b)
    except (TypeError, ValueError) as exc:
        raise ValueError("Target bracket bounds must be positive finite numbers.") from exc
    if not (math.isfinite(a) and math.isfinite(b)) or a <= 0 or b <= 0:
        raise ValueError("Target bracket bounds must be positive finite numbers.")
    low, high = min(a, b), max(a, b)
    if low == high:
        raise ValueError("Target bracket lower and upper bounds must differ.")
    return low, high


@dataclass(frozen=True)
class TargetBracketCalibration:
    """Mapping between a modern rupee target bracket and cross-sectional Z-score bounds."""

    target_min_cr: float
    target_max_cr: float
    ref_log_center: float
    ref_log_scale: float
    z_min: float
    z_max: float
    source: str
    reference_start: str | None = None
    reference_end: str | None = None
    reference_dates_count: int = 0
    robust: bool = False
    mainboard_only_stats: bool = True
    trailing_days: int = 1
    z_buffer: float = 0.0
    value_field: str = "market_cap_cr"

    @classmethod
    def default_nse(
        cls,
        target_bracket_cr: tuple[float, float] = DEFAULT_TARGET_BRACKET_CR,
        robust: bool = False,
        mainboard_only_stats: bool = True,
        trailing_days: int = 1,
        z_buffer: float = 0.0,
        value_field: str = "market_cap_cr",
    ) -> TargetBracketCalibration:
        """Build a zero-lookahead calibration from the default modern NSE mainboard prior."""
        low, high = normalize_bracket_bounds(*target_bracket_cr)
        z_min = (math.log(low) - DEFAULT_NSE_MAINBOARD_LOG_MEAN) / DEFAULT_NSE_MAINBOARD_LOG_STD
        z_max = (math.log(high) - DEFAULT_NSE_MAINBOARD_LOG_MEAN) / DEFAULT_NSE_MAINBOARD_LOG_STD
        return cls(
            target_min_cr=low,
            target_max_cr=high,
            ref_log_center=DEFAULT_NSE_MAINBOARD_LOG_MEAN,
            ref_log_scale=DEFAULT_NSE_MAINBOARD_LOG_STD,
            z_min=z_min,
            z_max=z_max,
            source="nse_prior",
            robust=robust,
            mainboard_only_stats=mainboard_only_stats,
            trailing_days=trailing_days,
            z_buffer=z_buffer,
            value_field=value_field,
        )

    @classmethod
    def from_fixed_z(
        cls,
        z_min: float,
        z_max: float,
        target_bracket_cr: tuple[float, float] = DEFAULT_TARGET_BRACKET_CR,
        robust: bool = False,
        mainboard_only_stats: bool = True,
        trailing_days: int = 1,
        z_buffer: float = 0.0,
        value_field: str = "market_cap_cr",
    ) -> TargetBracketCalibration:
        """Build a calibration from fixed explicit Z-score bounds."""
        low, high = normalize_bracket_bounds(*target_bracket_cr)
        if isinstance(z_min, bool) or isinstance(z_max, bool):
            raise ValueError("z_min and z_max must be finite numbers.")  # noqa: TRY004
        z_a, z_b = float(z_min), float(z_max)
        if not (math.isfinite(z_a) and math.isfinite(z_b)):
            raise ValueError("z_min and z_max must be finite numbers.")
        z_lo, z_hi = min(z_a, z_b), max(z_a, z_b)
        if z_hi <= z_lo:
            raise ValueError("z_max must be greater than z_min.")
        ref_log_scale = (math.log(high) - math.log(low)) / (z_hi - z_lo)
        ref_log_center = math.log(low) - ref_log_scale * z_lo
        return cls(
            target_min_cr=low,
            target_max_cr=high,
            ref_log_center=ref_log_center,
            ref_log_scale=ref_log_scale,
            z_min=z_lo,
            z_max=z_hi,
            source="fixed_z",
            robust=robust,
            mainboard_only_stats=mainboard_only_stats,
            trailing_days=trailing_days,
            z_buffer=z_buffer,
            value_field=value_field,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_exp(x: float) -> float | None:
    """Compute round(exp(x), 4) without raising OverflowError on extreme exponents."""
    if not math.isfinite(x) or x > 700.0:
        return None
    try:
        val = math.exp(x)
    except OverflowError:
        return None
    return round(val, 4) if math.isfinite(val) else None


def classify_size_bracket(z_factor: float | None) -> str | None:
    """Map a cross-sectional Z-factor to a canonical market-cap bracket."""
    if z_factor is None:
        return None
    if z_factor >= 1.5:
        return "MEGA_CAP"
    if z_factor >= 0.5:
        return "LARGE_CAP"
    if z_factor >= -0.5:
        return "MID_CAP"
    if z_factor >= -1.5:
        return "SMALL_CAP"
    return "MICRO_CAP"


def calibrate_target_bracket(
    records: Sequence[Mapping[str, Any]],
    target_bracket_cr: tuple[float, float] = DEFAULT_TARGET_BRACKET_CR,
    reference_start: str | None = None,
    reference_end: str | None = None,
    reference_years: int = 3,
    value_field: str = "market_cap_cr",
    date_field: str = "trade_date",
    robust: bool = False,
    mainboard_only_stats: bool = True,
    trailing_days: int = 1,
    z_buffer: float = 0.0,
) -> TargetBracketCalibration:
    """Calibrate Z-score bracket bounds from a recent multi-stock NSE reference window."""
    if reference_years < 1:
        raise ValueError("reference_years must be >= 1.")
    low, high = normalize_bracket_bounds(*target_bracket_cr)

    grouped: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for rec in records:
        date_key = _clean_date_key(rec.get(date_field))
        if not date_key:
            continue
        raw_val = _parse_valid_number(rec.get(value_field), require_positive=True)
        if raw_val is None:
            continue
        series = _extract_series(rec)
        grouped[date_key].append((raw_val, series))

    if not grouped:
        raise ValueError(
            "Insufficient multi-stock reference-window data to calibrate target bracket; "
            "ingest recent market-cap data or use TargetBracketCalibration.default_nse()."
        )

    all_dates = sorted(grouped)
    ref_end = reference_end.strip() if reference_end else None
    ref_start = reference_start.strip() if reference_start else None

    if ref_end is None:
        ref_end = all_dates[-1]
    if ref_start is None:
        end_dt = date.fromisoformat(ref_end[:10])
        try:
            start_dt = end_dt.replace(year=end_dt.year - reference_years)
        except ValueError:
            start_dt = end_dt.replace(year=end_dt.year - reference_years, day=28)
        ref_start = start_dt.isoformat()

    mu_values: list[float] = []
    sigma_values: list[float] = []
    for date_key in all_dates:
        if not (ref_start <= date_key <= ref_end):
            continue
        items = grouped[date_key]
        pool = _select_stats_pool(items, mainboard_only_stats=mainboard_only_stats)
        xs = [math.log(val) for val, _ in pool]
        center, scale = _compute_distribution_stats(xs, robust=robust)
        if scale > 0:
            mu_values.append(center)
            sigma_values.append(scale)

    if not mu_values:
        raise ValueError(
            "Insufficient multi-stock reference-window data to calibrate target bracket; "
            "ingest recent market-cap data or use TargetBracketCalibration.default_nse()."
        )

    ref_log_center = statistics.median(mu_values)
    ref_log_scale = statistics.median(sigma_values)
    z_min = (math.log(low) - ref_log_center) / ref_log_scale
    z_max = (math.log(high) - ref_log_center) / ref_log_scale

    return TargetBracketCalibration(
        target_min_cr=low,
        target_max_cr=high,
        ref_log_center=ref_log_center,
        ref_log_scale=ref_log_scale,
        z_min=z_min,
        z_max=z_max,
        source="reference_window",
        reference_start=ref_start,
        reference_end=ref_end,
        reference_dates_count=len(mu_values),
        robust=robust,
        mainboard_only_stats=mainboard_only_stats,
        trailing_days=trailing_days,
        z_buffer=z_buffer,
        value_field=value_field,
    )


def compute_cross_sectional_z_factors(
    records: Sequence[Mapping[str, Any]],
    value_field: str = "market_cap_cr",
    date_field: str = "trade_date",
    log_transform: bool = True,
    robust: bool = False,
    anchor_date: str | None = None,
    target_bracket_cr: tuple[float, float] = DEFAULT_TARGET_BRACKET_CR,
    calibration: TargetBracketCalibration | None = None,
    mainboard_only_stats: bool = True,
    trailing_days: int = 1,
    z_buffer: float = 0.0,
) -> list[dict[str, Any]]:
    """Compute strictly point-in-time Z-scores, percentiles, brackets, and target-bracket matches.

    Each trade_date is standardized exclusively using the active cross-section observed
    on that exact date (or a causal trailing median over dates <= t when trailing_days > 1),
    preventing lookahead bias across 15+ year horizons.
    """
    if trailing_days < 1:
        raise ValueError("trailing_days must be >= 1.")
    if z_buffer < 0:
        raise ValueError("z_buffer must be >= 0.")
    if not records:
        return []

    if log_transform and calibration is None:
        calibration = TargetBracketCalibration.default_nse(
            target_bracket_cr=target_bracket_cr,
            robust=robust,
            mainboard_only_stats=mainboard_only_stats,
        )

    output: list[dict[str, Any]] = [
        {
            **dict(rec),
            "z_factor": None,
            "percentile": None,
            "mcap_rank": None,
            "size_bracket": None,
            "deflated_value": None,
            "equivalent_mcap_cr": None,
            "in_target_bracket": None,
            "target_bracket_distance_z": None,
            "implied_bracket_min_cr": None,
            "implied_bracket_max_cr": None,
        }
        for rec in records
    ]

    grouped_indices: dict[str, list[tuple[int, float, str]]] = defaultdict(list)
    for idx, rec in enumerate(records):
        date_key = _clean_date_key(rec.get(date_field))
        if not date_key:
            continue
        raw_val = _parse_valid_number(rec.get(value_field), require_positive=log_transform)
        if raw_val is None:
            continue
        grouped_indices[date_key].append((idx, raw_val, _extract_series(rec)))

    if not grouped_indices:
        return output

    date_medians: dict[str, float] = {}
    for date_key, items in grouped_indices.items():
        stats_items = _select_stats_pool_with_index(items, mainboard_only_stats=mainboard_only_stats)
        pos_values = [raw for _, raw, _ in stats_items if raw > 0]
        if not pos_values:
            pos_values = [raw for _, raw, _ in items if raw > 0]
        if pos_values:
            date_medians[date_key] = statistics.median(pos_values)

    sorted_dates = sorted(grouped_indices)
    anchor_median: float | None = None
    if anchor_date is not None:
        if anchor_date not in grouped_indices:
            raise ValueError(f"anchor_date {anchor_date!r} not found in valid dates.")
        anchor_median = date_medians.get(anchor_date)
    else:
        for d in sorted_dates:
            if d in date_medians and date_medians[d] > 0:
                anchor_median = date_medians[d]
                break

    history_centers: list[float] = []
    history_scales: list[float] = []

    for date_key in sorted_dates:
        items = grouped_indices[date_key]
        stats_items = _select_stats_pool_with_index(items, mainboard_only_stats=mainboard_only_stats)
        stats_xs = [math.log(raw) if log_transform else raw for _, raw, _ in stats_items]
        center_t, scale_t = _compute_distribution_stats(stats_xs, robust=robust)
        history_centers.append(center_t)
        history_scales.append(scale_t)

        if trailing_days == 1:
            eff_center, eff_scale = center_t, scale_t
        else:
            eff_center = statistics.median(history_centers[-trailing_days:])
            eff_scale = statistics.median(history_scales[-trailing_days:])

        transformed = [(idx, raw, math.log(raw) if log_transform else raw) for idx, raw, _ in items]
        z_values = [(x - eff_center) / eff_scale if eff_scale > 0 else 0.0 for _, _, x in transformed]
        percentiles = _compute_percentiles([x for _, _, x in transformed])
        ranks = _compute_descending_ranks([raw for _, raw, _ in items])
        date_median = date_medians.get(date_key)

        implied_min_cr: float | None = None
        implied_max_cr: float | None = None
        if log_transform and calibration is not None and eff_scale > 0:
            implied_min_cr = _safe_exp(eff_center + eff_scale * calibration.z_min)
            implied_max_cr = _safe_exp(eff_center + eff_scale * calibration.z_max)

        for (idx, raw, _), z_val, pct, rank in zip(transformed, z_values, percentiles, ranks):
            z_rounded = round(z_val, 6)
            if z_rounded == 0:
                z_rounded = 0.0

            deflated: float | None = None
            if (
                anchor_median is not None
                and anchor_median > 0
                and date_median is not None
                and date_median > 0
                and raw > 0
            ):
                deflated = round(raw * (anchor_median / date_median), 6)

            output[idx]["z_factor"] = z_rounded
            output[idx]["percentile"] = round(pct, 4)
            output[idx]["mcap_rank"] = rank
            output[idx]["size_bracket"] = classify_size_bracket(z_rounded)
            output[idx]["deflated_value"] = deflated

            if log_transform and calibration is not None:
                equivalent_cr = _safe_exp(calibration.ref_log_center + calibration.ref_log_scale * z_val)
                in_bracket = (calibration.z_min - z_buffer) <= z_val <= (calibration.z_max + z_buffer)
                if calibration.z_min <= z_val <= calibration.z_max:
                    dist_z = 0.0
                elif z_val < calibration.z_min:
                    dist_z = round(z_val - calibration.z_min, 6)
                else:
                    dist_z = round(z_val - calibration.z_max, 6)
                if dist_z == 0:
                    dist_z = 0.0

                output[idx]["equivalent_mcap_cr"] = equivalent_cr
                output[idx]["in_target_bracket"] = in_bracket
                output[idx]["target_bracket_distance_z"] = dist_z
                output[idx]["implied_bracket_min_cr"] = implied_min_cr
                output[idx]["implied_bracket_max_cr"] = implied_max_cr

    return output


def summarize_historical_brackets(
    records: Sequence[Mapping[str, Any]],
    value_field: str = "market_cap_cr",
    date_field: str = "trade_date",
    robust: bool = False,
    target_bracket_cr: tuple[float, float] = DEFAULT_TARGET_BRACKET_CR,
    calibration: TargetBracketCalibration | None = None,
    mainboard_only_stats: bool = True,
    trailing_days: int = 1,
    z_buffer: float = 0.0,
) -> list[dict[str, Any]]:
    """Summarize the equivalent rupee bracket and match counts for each historical date."""
    if calibration is None:
        calibration = TargetBracketCalibration.default_nse(
            target_bracket_cr=target_bracket_cr,
            robust=robust,
            mainboard_only_stats=mainboard_only_stats,
        )

    scored = compute_cross_sectional_z_factors(
        records,
        value_field=value_field,
        date_field=date_field,
        log_transform=True,
        robust=robust,
        target_bracket_cr=(calibration.target_min_cr, calibration.target_max_cr),
        calibration=calibration,
        mainboard_only_stats=mainboard_only_stats,
        trailing_days=trailing_days,
        z_buffer=z_buffer,
    )

    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in scored:
        date_key = _clean_date_key(row.get(date_field))
        if not date_key or row.get("z_factor") is None:
            continue
        by_date[date_key].append(row)

    schedule: list[dict[str, Any]] = []
    for date_key in sorted(by_date):
        day_rows = by_date[date_key]
        mainboard_raws: list[float] = []
        all_raws: list[float] = []
        for r in day_rows:
            val = float(r[value_field])
            all_raws.append(val)
            if _extract_series(r) not in SME_SERIES:
                mainboard_raws.append(val)

        median_pool = mainboard_raws if mainboard_raws else all_raws
        schedule.append(
            {
                "trade_date": date_key,
                "universe_count": len(day_rows),
                "mainboard_count": len(mainboard_raws),
                "median_mcap_cr": round(statistics.median(median_pool), 4),
                "implied_min_cr": day_rows[0]["implied_bracket_min_cr"],
                "implied_max_cr": day_rows[0]["implied_bracket_max_cr"],
                "z_min": round(calibration.z_min, 6),
                "z_max": round(calibration.z_max, 6),
                "matching_companies_count": sum(1 for r in day_rows if r["in_target_bracket"] is True),
                "nominal_naive_count": sum(
                    1
                    for r in day_rows
                    if calibration.target_min_cr <= float(r[value_field]) <= calibration.target_max_cr
                ),
            }
        )
    return schedule


def compute_bracket(
    conn: duckdb.DuckDBPyConnection,
    trade_date: date | str | None = None,
    settings: Settings | None = None,
    *,
    calibration: TargetBracketCalibration | None = None,
    trailing_days: int = 1,
    robust: bool = False,
    mainboard_only_stats: bool = True,
    z_buffer: float = 0.0,
) -> dict[str, Any]:
    """Compute cross-sectional Z-factors on daily_snapshot for a single date and write bracket_daily.

    Enforces strict zero lookahead: only rows with trade_date <= target_date are read (only target_date
    when trailing_days == 1), and only target_date is written to bracket_daily.
    """
    if trailing_days < 1:
        raise ValueError("trailing_days must be >= 1.")

    cfg = settings or get_settings()
    target_bracket_cr = (cfg.bracket_low_cr, cfg.bracket_high_cr)

    if trade_date is None:
        row = conn.execute("SELECT max(trade_date) FROM daily_snapshot").fetchone()
        target_dt = row[0] if row else None
        if target_dt is None:
            return stepkit.result(
                "bracket",
                "noop",
                "no daily_snapshot rows",
                counts={"rows_written": 0, "total_stocks": 0, "in_target_bracket": 0},
                trade_date=None,
            )
    elif isinstance(trade_date, str):
        target_dt = date.fromisoformat(trade_date.strip()[:10])
    else:
        target_dt = trade_date

    # Zero lookahead: query strictly <= target_dt (exact date when trailing_days == 1).
    if trailing_days == 1:
        raw_rows = conn.execute(
            "SELECT trade_date, symbol, series, market_cap_cr FROM daily_snapshot WHERE trade_date = ? ORDER BY symbol",
            [target_dt],
        ).fetchall()
    else:
        raw_rows = conn.execute(
            """
            WITH recent_dates AS (
                SELECT DISTINCT trade_date
                FROM daily_snapshot
                WHERE trade_date <= ?
                ORDER BY trade_date DESC
                LIMIT ?
            )
            SELECT ds.trade_date, ds.symbol, ds.series, ds.market_cap_cr
            FROM daily_snapshot ds
            JOIN recent_dates rd ON ds.trade_date = rd.trade_date
            ORDER BY ds.trade_date ASC, ds.symbol ASC
            """,
            [target_dt, trailing_days],
        ).fetchall()

    target_iso = target_dt.isoformat()
    if not raw_rows or not any(r[0] == target_dt for r in raw_rows):
        return stepkit.result(
            "bracket",
            "noop",
            f"no daily_snapshot rows for {target_iso}",
            counts={"rows_written": 0, "total_stocks": 0, "in_target_bracket": 0},
            trade_date=None,
        )

    records = [
        {
            "trade_date": r[0].isoformat() if isinstance(r[0], date) else str(r[0]),
            "symbol": r[1],
            "series": r[2],
            "market_cap_cr": r[3],
        }
        for r in raw_rows
    ]

    cal = calibration or TargetBracketCalibration.default_nse(
        target_bracket_cr=target_bracket_cr,
        robust=robust,
        mainboard_only_stats=mainboard_only_stats,
        trailing_days=trailing_days,
        z_buffer=z_buffer,
    )
    scored = compute_cross_sectional_z_factors(
        records,
        value_field="market_cap_cr",
        date_field="trade_date",
        log_transform=True,
        robust=robust,
        target_bracket_cr=(cal.target_min_cr, cal.target_max_cr),
        calibration=cal,
        mainboard_only_stats=mainboard_only_stats,
        trailing_days=trailing_days,
        z_buffer=z_buffer,
    )

    target_rows = [
        {
            "trade_date": target_dt,
            "symbol": r["symbol"],
            "market_cap_cr": r["market_cap_cr"],
            "z_factor_mcap": r["z_factor"],
            "size_bracket": r["size_bracket"],
            "equivalent_mcap_cr": r["equivalent_mcap_cr"],
            "in_target_bracket": bool(r["in_target_bracket"]),
        }
        for r in scored
        if r["trade_date"] == target_iso
    ]

    existing = conn.execute(
        """
        SELECT symbol, market_cap_cr, z_factor_mcap, size_bracket, equivalent_mcap_cr, in_target_bracket
        FROM bracket_daily
        WHERE trade_date = ?
        ORDER BY symbol
        """,
        [target_dt],
    ).fetchall()
    expected_tuples = [
        (
            r["symbol"],
            r["market_cap_cr"],
            r["z_factor_mcap"],
            r["size_bracket"],
            r["equivalent_mcap_cr"],
            r["in_target_bracket"],
        )
        for r in target_rows
    ]

    in_bracket_count = sum(1 for r in target_rows if r["in_target_bracket"])
    if existing == expected_tuples and len(target_rows) > 0:
        return stepkit.result(
            "bracket",
            "noop",
            f"bracket_daily already up to date for {target_iso}",
            counts={
                "rows_written": 0,
                "total_stocks": len(target_rows),
                "in_target_bracket": in_bracket_count,
            },
            trade_date=target_iso,
        )

    conn.execute("DELETE FROM bracket_daily WHERE trade_date = ?", [target_dt])
    written = db.upsert(conn, "bracket_daily", target_rows)
    return stepkit.result(
        "bracket",
        "ok",
        f"computed bracket for {target_iso}",
        counts={
            "rows_written": written,
            "total_stocks": len(target_rows),
            "in_target_bracket": in_bracket_count,
        },
        trade_date=target_iso,
    )


def _clean_date_key(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _extract_series(rec: Mapping[str, Any]) -> str:
    val = rec.get("effective_series")
    if val is None:
        val = rec.get("series")
    return str(val or "").strip().upper()


def _select_stats_pool(
    items: Sequence[tuple[float, str]], *, mainboard_only_stats: bool
) -> list[tuple[float, str]]:
    if not mainboard_only_stats:
        return list(items)
    non_sme = [item for item in items if item[1] not in SME_SERIES]
    return non_sme if non_sme else list(items)


def _select_stats_pool_with_index(
    items: Sequence[tuple[int, float, str]], *, mainboard_only_stats: bool
) -> list[tuple[int, float, str]]:
    if not mainboard_only_stats:
        return list(items)
    non_sme = [item for item in items if item[2] not in SME_SERIES]
    return non_sme if non_sme else list(items)


def _compute_distribution_stats(
    xs: Sequence[float], *, robust: bool
) -> tuple[float, float]:
    if not xs:
        return 0.0, 0.0
    if robust:
        center = statistics.median(xs)
        mad = statistics.median(abs(x - center) for x in xs)
        scale = 1.4826 * mad
        if scale <= 0:
            mean_x = statistics.mean(xs)
            pstdev_x = statistics.pstdev(xs) if len(xs) > 1 else 0.0
            return mean_x, pstdev_x
        return center, scale
    center = statistics.mean(xs)
    scale = statistics.pstdev(xs) if len(xs) > 1 else 0.0
    return center, scale


def _parse_valid_number(value: Any, *, require_positive: bool) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if require_positive and num <= 0:
        return None
    return num


def _compute_percentiles(values: Sequence[float]) -> list[float]:
    n = len(values)
    if n == 0:
        return []
    if n == 1:
        return [50.0]
    indexed = sorted(enumerate(values), key=lambda item: item[1])
    percentiles = [0.0] * n
    pos = 0
    while pos < n:
        end = pos
        val = indexed[pos][1]
        while end + 1 < n and indexed[end + 1][1] == val:
            end += 1
        avg_rank = (pos + end) / 2.0
        pct = 100.0 * avg_rank / (n - 1)
        for k in range(pos, end + 1):
            percentiles[indexed[k][0]] = pct
        pos = end + 1
    return percentiles


def _compute_descending_ranks(values: Sequence[float]) -> list[int]:
    n = len(values)
    if n == 0:
        return []
    indexed = sorted(enumerate(values), key=lambda item: item[1], reverse=True)
    ranks = [0] * n
    current_rank = 1
    for pos, (orig_idx, val) in enumerate(indexed):
        if pos > 0 and val != indexed[pos - 1][1]:
            current_rank = pos + 1
        ranks[orig_idx] = current_rank
    return ranks
