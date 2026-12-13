"""Tests for stockpipe.report.dossier."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime

from stockpipe.report.dossier import MAX_DOSSIER_CHARS, build_dossier
from stockpipe.store import db

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def test_build_dossier_includes_dated_sections_and_stays_compact() -> None:
    conn = db.connect(":memory:")
    td = date(2026, 12, 11)
    db.upsert(
        conn,
        "securities",
        [{"symbol": "ACME", "isin": "INE001A01011", "name": "Acme Corp", "sector": "IT", "series": "EQ"}],
    )
    db.upsert(
        conn,
        "daily_snapshot",
        [
            {
                "trade_date": td,
                "symbol": "ACME",
                "name": "Acme Corp",
                "sector": "IT",
                "series": "EQ",
                "close": 450.5,
                "market_cap_cr": 6200.0,
                "pe": 21.3,
                "pb": 4.1,
                "roe": 24.5,
                "roce": 28.0,
                "debt_to_equity": 0.15,
                "revenue_growth": 18.2,
                "profit_growth": 22.4,
                "promoter_pct": 54.0,
                "pledge_pct": 0.0,
                "fetched_at": NOW,
            }
        ],
    )
    db.upsert(
        conn,
        "financials",
        [
            {
                "symbol": "ACME",
                "period_end": date(2026, 9, 30),
                "period_type": "ttm",
                "statement_type": "consolidated",
                "section": "income",
                "item": "revenue",
                "value": 1500.0,
                "fetched_at": NOW,
            },
            {
                "symbol": "ACME",
                "period_end": date(2026, 9, 30),
                "period_type": "ttm",
                "statement_type": "standalone",
                "section": "income",
                "item": "revenue",
                "value": 9999.0,
                "fetched_at": NOW,
            },
        ],
    )
    db.upsert(
        conn,
        "shareholding",
        [
            {
                "symbol": "ACME",
                "quarter_end": date(2026, 9, 30),
                "promoter_pct": 54.0,
                "fii_pct": 12.5,
                "dii_pct": 8.0,
                "pledge_pct": 0.0,
                "shares_total": 137_600_000.0,
                "fetched_at": NOW,
            }
        ],
    )
    db.upsert(
        conn,
        "events",
        [
            {
                "symbol": "ACME",
                "event_id": "ev1",
                "event_time": NOW,
                "filing_type": "results",
                "headline": "Q2 FY27 consolidated results approved",
                "fetched_at": NOW,
            }
        ],
    )
    db.upsert(
        conn,
        "profile",
        [{"symbol": "ACME", "body_json": json.dumps({"description": "Enterprise software exporter."}), "fetched_at": NOW}],
    )
    db.upsert(
        conn,
        "metric_series",
        [
            {
                "symbol": "ACME",
                "source": "delivery-trends",
                "obs_date": td,
                "metric": "delivery_pct",
                "value": 58.4,
                "fetched_at": NOW,
            }
        ],
    )

    md = build_dossier(conn, "acme")
    assert len(md) <= MAX_DOSSIER_CHARS
    assert "ACME — Acme Corp" in md
    assert "2026-12-11" in md
    assert "2026-09-30" in md
    assert "As reported: ROE=24.50 | ROCE=28.00 | D/E=0.15 | RevG=18.20 | ProfG=22.40" in md
    assert "Promoter=54.00% | Pledge=0.00%" in md
    assert "consolidated only" in md
    assert "1500.00" in md
    assert "9999.00" not in md  # standalone excluded when consolidated exists
    assert "delivery-trends.delivery_pct" in md


def test_build_dossier_missing_symbol_and_truncation() -> None:
    conn = db.connect(":memory:")
    missing = build_dossier(conn, "NOPE")
    assert "No data found" in missing

    db.upsert(
        conn,
        "events",
        [
            {
                "symbol": "BIG",
                "event_id": f"e{i}",
                "event_time": NOW,
                "filing_type": "comms",
                "headline": "Long disclosure " + ("X" * 300),
                "fetched_at": NOW,
            }
            for i in range(6)
        ],
    )
    capped = build_dossier(conn, "BIG", max_chars=250)
    assert len(capped) <= 250
    assert capped.endswith("...(truncated)")
