"""Tolerant parsers: DalalOS payload -> rows for the store tables.

The spec gives the envelope but not the per-route row shapes, so every parser picks the first matching key from a
list of candidates, coerces numbers and dates loosely, and keeps whatever it does not map (extra_json where the
table has one; always the raw body in raw_responses). Unknown shapes produce no rows rather than an exception.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

LIST_KEYS = ("rows", "results", "items", "data", "periods", "series", "points", "bars", "prices", "events",
             "announcements", "actions", "corporate_actions", "dividends", "quarters", "trend", "history",
             "changes", "flows")
DATE_KEYS = ("date", "trade_date", "obs_date", "period_end", "quarter_end", "as_of", "ex_date", "event_date")


def rows_of(data: Any, keys: Iterable[str] = LIST_KEYS) -> list[dict]:
    """The list of row dicts in a payload: the payload itself if it is a list, else the first list-of-dicts value
    under one of `keys`, else (columns + rows 'table' format) zipped rows."""
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("columns"), list) and isinstance(data.get("rows"), list) and data["rows"] \
            and isinstance(data["rows"][0], list):
        return [dict(zip(data["columns"], r)) for r in data["rows"]]
    for k in keys:
        v = data.get(k)
        if isinstance(v, list) and (not v or isinstance(v[0], dict)):
            return [r for r in v if isinstance(r, dict)]
        if isinstance(v, dict):
            inner = rows_of(v, keys)
            if inner:
                return inner
    return []


def unwrap(v: Any) -> Any:
    """{'value': x, ...} -> x (a few routes wrap figures with units or reasons)."""
    if isinstance(v, dict):
        for k in ("value", "pct", "percent", "val"):
            if k in v:
                return v[k]
    return v


def pick(row: Mapping, keys: Iterable[str], default: Any = None) -> Any:
    for k in keys:
        if k in row and row[k] is not None:
            return unwrap(row[k])
    return default


def num(v: Any) -> float | None:
    v = unwrap(v)
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def to_date(v: Any) -> date | None:
    v = unwrap(v)
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fn in (lambda x: date.fromisoformat(x[:10]), lambda x: datetime.fromisoformat(x).date()):
        try:
            return fn(s)
        except ValueError:
            continue
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%b %Y", "%Y-%m"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def to_ts(v: Any) -> datetime | None:
    v = unwrap(v)
    if v is None:
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        d = to_date(v)
        return datetime(d.year, d.month, d.day) if d else None


def text(v: Any) -> str | None:
    v = unwrap(v)
    return None if v is None else str(v)


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def extra(row: Mapping, used: Iterable[str]) -> str | None:
    rest = {k: v for k, v in row.items() if k not in set(used)}
    return dumps(rest) if rest else None


def flatten_numbers(obj: Any, prefix: str = "") -> dict[str, float]:
    """Numeric leaves of a nested dict as {'a.b': x}; lists and non-numbers are skipped."""
    out: dict[str, float] = {}
    if not isinstance(obj, dict):
        return out
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and not ("value" in v and len(v) <= 3):
            out.update(flatten_numbers(v, key + "."))
        elif not isinstance(v, (list, str, bool)):
            n = num(v)
            if n is not None:
                out[key] = n
    return out


def stable_id(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


# ----------------------------------------------------------------------------------------- per-dataset parsers
def parse_price_history(symbol: str, data: Any, fetched_at: datetime, adjusted: bool) -> list[dict]:
    isin = data.get("isin") if isinstance(data, dict) else None
    out = []
    for r in rows_of(data, ("bars", "prices", "series", "rows", "data", "history", "points")):
        d = to_date(pick(r, ("date", "trade_date", "timestamp")))
        if d is None:
            continue
        out.append({"symbol": symbol, "trade_date": d, "open": num(r.get("open")), "high": num(r.get("high")),
                    "low": num(r.get("low")), "close": num(r.get("close")),
                    "volume": num(pick(r, ("volume", "vol", "traded_qty"))), "adjusted": adjusted,
                    "isin": text(r.get("isin")) or isin, "fetched_at": fetched_at})
    return out


SECTION_SKIP = {"structural_events", "isin_history", "source_url", "provenance"}


def parse_financials(symbol: str, data: Any, fetched_at: datetime, period_type: str) -> list[dict]:
    """Long format: every numeric leaf of every period, section = its top-level key inside the period
    (income, balance, cashflow, margins, ...); top-level numbers go to section 'summary'. The TTM block, when
    present, becomes period_type 'ttm'."""
    default_st = (data.get("statement_type") if isinstance(data, dict) else None) or "consolidated"
    out: dict[tuple, dict] = {}

    def add(period: Mapping, ptype: str) -> None:
        pe = to_date(pick(period, ("period_end", "period", "end_date", "date", "quarter_end", "year_end")))
        if pe is None:
            return
        st = str(period.get("statement_type") or default_st)
        st = st if st in ("consolidated", "standalone") else default_st
        for k, v in period.items():
            if k in SECTION_SKIP:
                continue
            if isinstance(v, dict):
                section, items = k, flatten_numbers(v)
            else:
                n = None if isinstance(v, (list, str, bool)) else num(v)
                if n is None:
                    continue
                section, items = "summary", {k: n}
            for item, val in items.items():
                key = (symbol, pe, ptype, st, section, item)
                out[key] = {"symbol": symbol, "period_end": pe, "period_type": ptype, "statement_type": st,
                            "section": section, "item": item, "value": val, "fetched_at": fetched_at}

    for p in rows_of(data, ("periods", "rows", "data", "results", "quarters", "years")):
        add(p, period_type)
    if isinstance(data, dict) and isinstance(data.get("ttm"), dict):
        ttm = data["ttm"]
        add({"period_end": ttm.get("period_end"), "statement_type": ttm.get("statement_type"),
             "ttm": {k: v for k, v in ttm.items() if k not in ("period_end", "statement_type")}}, "ttm")
    return list(out.values())


def _holding(r: Mapping, names: Iterable[str]) -> float | None:
    for n in names:
        if n in r:
            v = r[n]
            if isinstance(v, dict):
                v = pick(v, ("pct", "percent", "value", "holding_pct", "current"))
            x = num(v)
            if x is not None:
                return x
    return None


def parse_shareholding(symbol: str, data: Any, fetched_at: datetime) -> list[dict]:
    cols = {
        "promoter_pct": ("promoter_pct", "promoter", "promoters", "promoter_holding"),
        "fii_pct": ("fii_pct", "fii", "fiis", "fpi", "fpi_pct"),
        "dii_pct": ("dii_pct", "dii", "diis"),
        "public_pct": ("public_pct", "public", "retail", "non_institutions"),
        "pledge_pct": ("pledge_pct", "pledged_pct", "promoter_pledge_pct", "pledged"),
        "shares_total": ("shares_total", "total_shares", "shares_outstanding"),
    }
    out = []
    for r in rows_of(data, ("periods", "quarters", "rows", "data", "series", "history")):
        q = to_date(pick(r, ("quarter_end", "period_end", "date", "quarter", "as_of")))
        if q is None:
            continue
        row = {"symbol": symbol, "quarter_end": q, "fetched_at": fetched_at}
        used = {"quarter_end", "period_end", "date", "quarter", "as_of"}
        for col, names in cols.items():
            row[col] = _holding(r, names)
            used.update(names)
        row["extra_json"] = extra(r, used)
        out.append(row)
    return out


def _action_row(symbol: str, r: Mapping, fetched_at: datetime, action_type: str | None) -> dict | None:
    ex = to_date(pick(r, ("ex_date", "date", "record_date", "effective_date", "announcement_date")))
    if ex is None:
        return None
    at = action_type or str(pick(r, ("action_type", "type", "action", "category"), "other")).lower()
    details = text(pick(r, ("details", "description", "purpose", "remarks", "subject"))) or ""
    return {"symbol": symbol, "ex_date": ex, "action_type": at, "details": details,
            "ratio": num(pick(r, ("ratio", "factor", "split_ratio", "bonus_ratio"))),
            "amount": num(pick(r, ("amount", "dividend", "dividend_per_share", "dps", "value"))),
            "fetched_at": fetched_at}


def parse_corporate_actions(symbol: str, data: Any, fetched_at: datetime, action_type: str | None = None
                            ) -> list[dict]:
    keys = ("dividends", "actions", "corporate_actions", "rows", "data", "events", "history") if action_type \
        else ("actions", "corporate_actions", "rows", "data", "events", "history")
    out: dict[tuple, dict] = {}
    for r in rows_of(data, keys):
        row = _action_row(symbol, r, fetched_at, action_type)
        if row:
            out[(row["ex_date"], row["action_type"], row["details"])] = row
    return list(out.values())


def parse_events(symbol: str, data: Any, fetched_at: datetime) -> list[dict]:
    out: dict[str, dict] = {}
    for r in rows_of(data, ("events", "announcements", "rows", "data", "items")):
        t = to_ts(pick(r, ("event_time", "datetime", "time", "published_at", "date", "filed_at")))
        headline = text(pick(r, ("headline", "title", "subject", "summary")))
        eid = text(pick(r, ("news_id", "event_id", "id"))) or stable_id(symbol, t, headline)
        out[eid] = {"symbol": symbol, "event_id": eid, "event_time": t,
                    "filing_type": text(r.get("filing_type")),
                    "category": text(pick(r, ("category", "sub_category", "subcategory"))),
                    "headline": headline, "url": text(pick(r, ("url", "source_url", "attachment_url", "pdf_url"))),
                    "fetched_at": fetched_at}
    return list(out.values())


def parse_metric_series(symbol: str, source: str, data: Any, fetched_at: datetime,
                        default_date: date | None = None) -> list[dict]:
    """Long rows (symbol, source, obs_date, metric, value). Series rows: every numeric field of a dated row.
    A payload with no dated rows (e.g. valuation-history detail=summary) is flattened as one observation at the
    payload's own date ('to' / 'as_of') or `default_date`."""
    out: dict[tuple, dict] = {}
    rows = rows_of(data, ("series", "points", "periods", "rows", "data", "trend", "history", "quarters"))
    dated = [(to_date(pick(r, DATE_KEYS + ("period", "quarter"))), r) for r in rows]
    dated = [(d, r) for d, r in dated if d is not None]
    if not dated and isinstance(data, dict):
        d = to_date(pick(data, ("to", "as_of", "date"))) or default_date
        if d is not None:
            dated = [(d, data)]
    for d, r in dated:
        for metric, val in flatten_numbers(r).items():
            out[(d, metric)] = {"symbol": symbol, "source": source, "obs_date": d, "metric": metric, "value": val,
                                "fetched_at": fetched_at}
    return list(out.values())
