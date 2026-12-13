"""`./rag step probe`: spend a few real credits to measure what DalalOS charges, then project the year.

It runs every route the pipeline uses on `n_stocks` stocks and reads `X-DalalOS-Credits-Charged` from each
answer (the client records it in api_calls). It also measures the three rules the docs state two ways:
  - /screen: the first page, and one cursor continuation (is a continuation free?)
  - /quotes: one 20-symbol batch (bulk pricing)
  - /stocks/{q}/price-history over 1825 days (priced per fiscal year, or 1 credit?) - needs Pro or above
the snapshot's side routes (/screen/data-as-of, /market-fii-dii-flow, a 3-day /calendar window), the weekly
/changes/financials feed, and the qualitative routes whose price is not published (/documents, /calls,
/calls/{quarter}, /brsr, /disclosure-search, /filings/{news_id}/extract|context|pages/1).

Works on the free plan (50 REST credits, 10 req/min, 3 years of history): `DALALOS_PLAN=free STOCKPIPE_HISTORY_YEARS=3
./rag step probe --limit 1` spends about 40 credits. Every response is kept in raw_responses and every key path the API returned
is written to logs/probe_keys.json, to map DalalOS's field names to the ones the report wants.
"""
from __future__ import annotations

import json

from stockpipe import stepkit
from stockpipe.collect.backfill import dataset_requests
from stockpipe.config import PLAN_CREDITS, Settings

DEFAULT_STOCKS = ["KPITTECH", "CDSL", "DIXON", "TATAELXSI", "COFORGE"]
QUOTE_SYMBOLS = ["KPITTECH", "CDSL", "DIXON", "TATAELXSI", "COFORGE", "PERSISTENT", "POLYCAB", "ASTRAL", "LALPATHLAB",
                 "MPHASIS", "TRENT", "PAGEIND", "SUPREMEIND", "DEEPAKNTR", "BALKRISIND", "ABBOTINDIA", "CROMPTON",
                 "AARTIIND", "METROPOLIS", "SONACOMS"]
PLAN_HISTORY_YEARS = {"free": 3, "plus": 5, "pro": 10, "business": 10, "business_plus": 10}
QUAL_ROUTES = [
    ("documents", "/stocks/{q}/documents", {"limit": 50}),
    ("calls", "/stocks/{q}/calls", {}),
    ("brsr", "/stocks/{q}/brsr", {}),
    ("disclosure_search", "/stocks/{q}/disclosure-search", {"search_text": "guidance", "limit": 5}),
]
TRADING_DAYS_PER_MONTH = 22


def scenarios(pack: float, snapshot_per_day: float, bracket: int, universe: int) -> list[dict]:
    """Simple projection kept for `./rag status` style answers; `./rag simulate` is the detailed model."""
    upkeep = 5.0
    daily = snapshot_per_day * TRADING_DAYS_PER_MONTH
    out = []
    for label, n in (("list", bracket), ("all", universe)):
        churn = 0.05 * n * pack if label == "list" else 0
        steady = daily + n * upkeep + churn
        backfill = n * pack
        out.append({"scenario": label, "tracked": n, "backfill": round(backfill), "monthly_steady": round(steady),
                    "month_1": round(backfill + steady), "plan_month_1": _plan_for(backfill + steady),
                    "plan_after": _plan_for(steady)})
    return out


def _plan_for(credits: float) -> str:
    for name in ("pro", "business", "business_plus"):
        if credits <= PLAN_CREDITS[name] * 0.95:
            return name
    return "over business_plus"


def _key_paths(obj, prefix: str = "", out: set | None = None, depth: int = 0) -> set:
    out = set() if out is None else out
    if depth > 6:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(prefix + k)
            _key_paths(v, prefix + k + ".", out, depth + 1)
    elif isinstance(obj, list) and obj:
        _key_paths(obj[0], prefix + "[].", out, depth + 1)
    return out


def run_probe(conn, client, settings: Settings, n_stocks: int = 3, list_size: int = 300) -> dict:
    years = min(settings.history_years, PLAN_HISTORY_YEARS.get(settings.plan, 10))
    stocks = DEFAULT_STOCKS[:max(1, n_stocks)]
    per_route: dict[str, list[dict]] = {}
    keys: dict[str, set] = {}
    spent = 0

    def measure(label: str, route: str, sym: str | None, params: dict, all_pages: bool = True):
        nonlocal spent
        res = client.get(route, path_params={"q": sym} if sym else None, params=params, job="probe", symbol=sym,
                         all_pages=all_pages)
        spent += res.credits
        per_route.setdefault(label, []).append({"symbol": sym, "credits": res.credits, "pages": res.pages,
                                                "params": params})
        keys.setdefault(label, set()).update(_key_paths(res.data))
        return res

    def optional(label: str, route: str, sym: str | None, params: dict, **kw):
        try:
            return measure(label, route, sym, params, **kw)
        except Exception as e:  # noqa: BLE001 - a disabled route (not_found) must not end the probe
            per_route.setdefault(label, []).append({"symbol": sym, "error": str(e)[:200]})
            return None

    for sym in stocks:
        news_id = None
        for label, route, params in dataset_requests(sym, years):
            res = measure(label, route, sym, params)
            if label == "events" and news_id is None:
                rows = res.data if isinstance(res.data, list) else (res.data or {}).get("events", [])
                news_id = next((r.get("news_id") or r.get("event_id") for r in rows if isinstance(r, dict)
                                and (r.get("news_id") or r.get("event_id"))), None)
        calls = None
        for label, route, params in QUAL_ROUTES:
            res = optional(label, route, sym, params)
            if label == "calls":
                calls = res
        rows = calls.data if calls and isinstance(calls.data, list) else ((calls.data or {}).get("calls", [])
                                                                          if calls else [])
        quarter = next((r.get("quarter") for r in rows if isinstance(r, dict) and r.get("quarter")), None)
        if quarter:
            optional("call_quarter", f"/stocks/{{q}}/calls/{quarter}", sym, {})
        if news_id:
            for label, tail in (("filing_extract", "extract"), ("filing_context", "context"),
                                ("filing_page", "pages/1")):
                optional(label, f"/stocks/{{q}}/filings/{news_id}/{tail}", sym, {})

    from datetime import timedelta

    from stockpipe.store import db as _db
    today = _db.today_ist()
    optional("data_as_of", "/screen/data-as-of", None, {})
    fii = optional("fii_dii", "/market-fii-dii-flow", None, {"from": (today - timedelta(days=7)).isoformat(),
                                                             "to": today.isoformat(), "segment": "cash"})
    cal = optional("calendar_3d", "/calendar", None, {"from": today.isoformat(),
                                                     "to": (today + timedelta(days=3)).isoformat(), "limit": 50})
    optional("changes_financials", "/changes/financials", None, {"symbols": ",".join(stocks)}, all_pages=False)

    first = measure("screen_page_1", "/screen", None, {"limit": 100}, all_pages=False)
    cont_credits = None
    nxt = (first.meta or {}).get("next_cursor")
    if nxt:
        cont = measure("screen_page_2", "/screen", None, {"limit": 100, "cursor": nxt}, all_pages=False)
        cont_credits = cont.credits
    quotes = measure("quotes_20", "/quotes", None, {"symbols": ",".join(QUOTE_SYMBOLS)}, all_pages=False)

    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    keys_path = settings.logs_dir / "probe_keys.json"
    keys_path.write_text(json.dumps({k: sorted(v) for k, v in keys.items()}, indent=1))

    avg = {k: round(sum(x.get("credits", 0) for x in v) / len(v), 2) for k, v in per_route.items()}
    # The per-company pack: history routes + qualitative routes measured per stock (not the market-wide ones,
    # and not the one-off filing/concall reads, which are counted per filing in the qualitative estimate).
    per_stock = {lbl for lbl, _r, _p in dataset_requests("X", years)} | {lbl for lbl, _r, _p in QUAL_ROUTES}
    pack = sum(v for k, v in avg.items() if k in per_stock)
    rows = (first.meta or {}).get("total") or (first.meta or {}).get("total_rows") or 5707
    pages = -(-int(rows) // 100)
    page_cost = first.credits
    side = (fii.credits if fii else 1) + 1  # FII/DII + data-as-of; the calendar is weekly, reported separately
    snapshot = page_cost + (pages - 1) * (cont_credits if cont_credits is not None else page_cost) + side
    findings = {
        "screen_continuation_free": cont_credits == 0 if cont_credits is not None else None,
        "price_history_rule_testable": years * 365 > 1825,
        "history_years_probed": years,
    }
    if years * 365 > 1825:
        ph = avg.get("price_history")
        findings["price_history_ranged"] = bool(ph and ph > 1)
    sim_flags = ["--screen-pages-free" if findings["screen_continuation_free"] else "--screen-pages-paid"]
    if "price_history_ranged" in findings:
        sim_flags.append("--price-history-ranged" if findings["price_history_ranged"] else "--price-history-flat")
    return stepkit.result(
        "probe", "ok", f"measured on {len(stocks)} stock(s) at {years}y history", counts={"credits_spent": spent},
        stocks=stocks, credits_per_route=avg, calls=per_route, pack_credits_per_stock=round(pack, 1),
        screen_first_page_credits=page_cost, screen_continuation_credits=cont_credits, screen_rows=int(rows),
        snapshot_credits_per_day=snapshot, quotes_20_credits=quotes.credits,
        calendar_3day_credits=cal.credits if cal else None, findings=findings,
        keys_file=str(keys_path), scenarios=scenarios(pack, snapshot, list_size, int(rows)),
        next_suggested=[f"./rag simulate {' '.join(sim_flags)}"])
