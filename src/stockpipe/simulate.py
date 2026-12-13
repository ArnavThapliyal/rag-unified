"""`./rag simulate`: a dry run of a whole year of collection against a fake DalalOS, counting credits.

The pipeline's real code runs (DalalosClient, run_snapshot, enqueue_bracket, run_backfill, run_refresh); only the
HTTP layer is replaced by a fake server that charges credits by DalalOS's published rules
(docs/dalalos/openapi.json, read 2026-12-13). No network, no key, no credits.

What it models
- Universe: 5,707 companies (DalalOS /sources, companies_covered, read 2026-12-13).
- Watchlist ("the list"): each quarter every company's metric pass/fail is drawn from a hidden quality score plus
  noise. A company ENTERS after passing `--enter` quarters in a row and LEAVES after failing `--exit` quarters in a
  row. The pass threshold is calibrated so the list holds about `--list-size` companies. The list is re-evaluated
  every 3 months; newly entered companies get the history backfill.
- Data history per company follows DalalOS's coverage: ~39 % have results back to FY2018-19, ~28 % to FY2021-22,
  the rest ~3 years. Ranged calls are charged only for fiscal years with data.
- Results season: each company files once in the 45 days after quarter end; /changes/financials reports it then.
- Qualitative work not yet in the collector (documents, concall pages, filing extracts) is issued through the
  same client so it is counted the same way.

Unknowns are switches (each is a rule the docs state two ways, or do not state):
  --price-history-ranged / --price-history-flat   spec: >1825 days priced per fiscal year; pricing page: 1 credit
  --screen-pages-paid / --screen-pages-free       whether /screen continuation pages cost credits
  --snapshot daily|weekly                         whole-market snapshot cadence
  --qual-source credits|free-reports              recurring qualitative via metered routes, or the free
                                                  unmetered /reports/{symbol}
"""
from __future__ import annotations

import argparse
import json
import math
import random
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import httpx

from stockpipe.collect.backfill import enqueue_bracket, fiscal_year, run_backfill
from stockpipe.collect.refresh import run_refresh
from stockpipe.collect.snapshot import run_snapshot
from stockpipe.config import Settings
from stockpipe.dalalos.client import DalalosClient
from stockpipe.store import db

UNIVERSE = 5707
SECTORS = ["IT", "Pharma", "Banks", "NBFC", "Auto", "FMCG", "Metals", "Chemicals", "Capital Goods", "Cement",
           "Realty", "Textiles", "Power", "Telecom", "Consumer Durables", "Logistics"]
QUANT_ROUTES = ("/screen", "/market-fii-dii-flow", "/calendar", "price-history", "financials", "shareholding",
                "corporate-actions", "dividends", "profile", "valuation-history", "delivery-trends", "pledge-trend",
                "financial-trends", "/changes/financials", "/quotes")
SEASONS = [((1, 15), (2, 28)), ((4, 15), (5, 31)), ((7, 15), (8, 31)), ((10, 15), (11, 30))]
EVAL_DATES = [(3, 2), (6, 2), (9, 2), (12, 2)]  # list re-evaluated after each results season


def _h(s: str) -> int:
    return zlib.crc32(s.encode())


COVERAGE = {"mode": "dalalos"}  # "full": every company holds 10 years (upper bound)
# Approximate NSE trading holidays on weekdays in 2027 (the exact list is published by NSE each December).
HOLIDAYS_2027 = {date(2027, m, d) for m, d in [(1, 26), (3, 9), (3, 26), (4, 14), (4, 16), (5, 1), (6, 17), (8, 16),
                                              (9, 6), (10, 2), (10, 11), (10, 29), (11, 15), (12, 25)]}


def data_years(symbol: str) -> int:
    """Fiscal years of results history DalalOS holds (history-and-credits: annual results to FY2018-19 for ~2,250
    of ~5,800 companies, to FY2021-22 for ~3,900)."""
    if COVERAGE["mode"] == "full":
        return 10
    u = (_h(symbol) % 1000) / 1000
    return 9 if u < 0.39 else 6 if u < 0.67 else 3


def shareholding_years(symbol: str) -> int:
    """Shareholding history: to 2018 for ~1,300 companies, to 2022 for ~4,000 (of ~5,800)."""
    if COVERAGE["mode"] == "full":
        return 10
    u = (_h(symbol + "sh") % 1000) / 1000
    return 9 if u < 0.22 else 5 if u < 0.69 else 3


def is_trading(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS_2027


def last_trading_day(d: date) -> date:
    while not is_trading(d):
        d -= timedelta(days=1)
    return d


def in_season(d: date) -> bool:
    return any(date(d.year, *a) <= d <= date(d.year, *b) for a, b in SEASONS)


@dataclass
class Rules:
    price_history_ranged: bool = True
    screen_pages_paid: bool = True


class FakeDalalos:
    """httpx transport handler: answers every route with a small valid envelope and the credits header."""

    def __init__(self, rules: Rules, universe: list[dict], seed: int = 7):
        self.rules = rules
        self.universe = universe
        self.today = date(2027, 1, 1)
        self.rng = random.Random(seed)
        self.filed: dict[str, date] = {}  # symbol -> filing date this season
        self.credits = defaultdict(lambda: defaultdict(int))  # month -> bucket -> credits
        self.calls = defaultdict(lambda: defaultdict(int))
        self.by_route = defaultdict(int)

    # ---- pricing -----------------------------------------------------------------------------------------
    def _ranged(self, symbol: str, n_fy_requested: int, route: str = "") -> int:
        years = shareholding_years(symbol) if route.endswith("shareholding") else data_years(symbol)
        held = min(n_fy_requested, years)
        return max(1, held - 1)

    def _calendar_rows(self, q: dict) -> int:
        """Market-wide results + corporate-action events in the window: ~5,700 results dates per season."""
        start = date.fromisoformat(q.get("from", self.today.isoformat()))
        end = date.fromisoformat(q.get("to", (start + timedelta(days=30)).isoformat()))
        rows, d = 0, start
        while d <= end:
            rows += 125 if in_season(d) else 12  # ~5,700 filings spread over 45 days; corporate actions off-season
            d += timedelta(days=1)
        return rows

    def _price(self, route: str, symbol: str | None, q: dict, page: int) -> int:
        if page > 0 and route != "/screen":
            return 0  # cursor continuations are free
        if route == "/screen":
            if page > 0 and not self.rules.screen_pages_paid:
                return 0
            return max(2, math.ceil(int(q.get("limit", 25)) / 25))
        if route == "/calendar":
            return max(2, math.ceil(min(self._calendar_rows(q), int(q.get("limit", 2000))) / 25))
        if route == "/quotes":
            return max(2, math.ceil(len(q.get("symbols", "").split(",")) / 25))
        if route.endswith("financial-trends"):
            return 4
        if "from_fy" in q and "to_fy" in q:
            return self._ranged(symbol, int(q["to_fy"]) - int(q["from_fy"]) + 1, route)
        if "from" in q and route.endswith(("/events", "/documents")):
            start = date.fromisoformat(q["from"])
            end = date.fromisoformat(q["to"]) if q.get("to") else self.today
            return self._ranged(symbol, fiscal_year(end) - fiscal_year(start) + 1)
        if route.endswith("price-history") and int(q.get("days", 90)) > 1825 and self.rules.price_history_ranged:
            return self._ranged(symbol, math.ceil(int(q["days"]) / 365))
        return 1

    # ---- data --------------------------------------------------------------------------------------------
    def _screen_page(self, q: dict) -> tuple[list[dict], str | None]:
        limit = int(q.get("limit", 25))
        start = int(q.get("cursor", "0") or 0)
        rows = self.universe[start:start + limit]
        nxt = str(start + limit) if start + limit < len(self.universe) else None
        return rows, nxt

    def _changes(self, q: dict) -> dict:
        syms = q.get("symbols", "").split(",")
        changed = []
        for s in syms:
            f = self.filed.get(s)
            if f and self.today - timedelta(days=7) < f <= self.today:
                changed.append({"symbol": s, "version_id": _h(s + str(f))})
            elif not in_season(self.today) and self.rng.random() < 0.02:
                changed.append({"symbol": s, "version_id": _h(s + str(self.today))})
        return {"changes": changed, "next_since": self.today.isoformat() + "T00:00:00+00:00",
                "next_after_id": 1, "has_more": False}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        u = urlparse(str(request.url))
        path = u.path.split("/v1", 1)[-1]
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        parts = path.strip("/").split("/")
        symbol = parts[1] if parts[0] == "stocks" and len(parts) > 1 else None
        route = "/stocks/{q}/" + "/".join(parts[2:]) if symbol else path
        page = 1 if q.get("cursor") else 0
        meta: dict = {"next_cursor": None}
        data: object = []
        if route == "/screen":
            rows, nxt = self._screen_page(q)
            data, meta["next_cursor"] = rows, nxt
        elif route == "/changes/financials":
            data = self._changes(q)
        elif route == "/screen/data-as-of":
            data = {"latest_trading_day": last_trading_day(self.today).isoformat()}
        elif route == "/calendar":
            end = date.fromisoformat(q.get("to", self.today.isoformat()))
            data = {"events": [{"date": h.isoformat(), "type": "holiday"} for h in sorted(HOLIDAYS_2027)
                               if self.today <= h <= end]}
        elif route.endswith("price-history"):
            # A 10-year series is ~2,500 bars: limit 1000 per page -> 3 pages (continuations free).
            total = min(int(q.get("days", 90)), data_years(symbol) * 365) * 250 // 365
            served = int(q.get("cursor", "0") or 0)
            meta["next_cursor"] = str(served + 1000) if served + 1000 < total else None
            data = [{"date": self.today.isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]
        else:
            data = []
        credits = self._price(route, symbol, q, page)
        month = self.today.strftime("%Y-%m")
        bucket = "quant" if any(k in route for k in QUANT_ROUTES) else "qual"
        self.credits[month][bucket] += credits
        self.calls[month][bucket] += 1
        self.by_route[route] += credits
        body = {"status": "ok", "data": data, "meta": meta, "as_of": last_trading_day(self.today).isoformat()}
        return httpx.Response(200, json=body, headers={"X-DalalOS-Credits-Charged": str(credits)})


def make_universe(size: int = UNIVERSE, seed: int = 11) -> tuple[list[dict], dict[str, float]]:
    rng = random.Random(seed)
    rows, quality = [], {}
    for i in range(size):
        sym = f"S{i:04d}"
        quality[sym] = rng.gauss(0, 1)
        rows.append({"symbol": sym, "isin": f"INE{i:07d}", "name": f"Company {i}", "sector": SECTORS[i % 16],
                     "series": "EQ", "close": round(rng.uniform(20, 3000), 2),
                     "market_cap": round(10 ** rng.uniform(1.5, 5.5), 1), "pe": round(rng.uniform(5, 90), 1),
                     "roe": round(rng.uniform(-0.1, 0.4), 3)})
    return rows, quality


class Watchlist:
    """Enter after `enter` consecutive passing quarters, leave after `exit` consecutive failing quarters."""

    def __init__(self, quality: dict[str, float], enter: int, exit_: int, target: int, noise: float, seed: int):
        self.q, self.enter, self.exit, self.target, self.noise = quality, enter, exit_, target, noise
        self.rng = random.Random(seed)
        self.threshold = self._calibrate()
        self.passes = defaultdict(int)
        self.fails = defaultdict(int)
        self.members: set[str] = set()
        for _ in range(8):  # warm up on 2 years of history so day 0 has a settled list
            self.evaluate()

    def _calibrate(self) -> float:
        lo, hi = 0.0, 4.0
        for _ in range(30):
            mid = (lo + hi) / 2
            sim = Watchlist.__new__(Watchlist)
            sim.q, sim.enter, sim.exit, sim.noise = self.q, self.enter, self.exit, self.noise
            sim.rng, sim.threshold = random.Random(99), mid
            sim.passes, sim.fails, sim.members = defaultdict(int), defaultdict(int), set()
            sizes = [len(sim.evaluate()[0]) for _ in range(16)]
            if sum(sizes[8:]) / 8 > self.target:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    def evaluate(self) -> tuple[set[str], set[str], set[str]]:
        entered, left = set(), set()
        for s, qual in self.q.items():
            ok = qual + self.rng.gauss(0, self.noise) > self.threshold
            self.passes[s] = self.passes[s] + 1 if ok else 0
            self.fails[s] = 0 if ok else self.fails[s] + 1
            if s not in self.members and self.passes[s] >= self.enter:
                self.members.add(s)
                entered.add(s)
            elif s in self.members and self.fails[s] >= self.exit:
                self.members.discard(s)
                left.add(s)
        return set(self.members), entered, left


QUAL_BACKFILL = (  # per newly listed company, not yet in the collector
    ("/stocks/{q}/documents", "range"), ("/stocks/{q}/calls", None),
    *((f"/stocks/{{q}}/calls/q{n}", None) for n in range(8)), ("/stocks/{q}/brsr", None),
)
QUAL_ON_RESULTS = ("/stocks/{q}/documents", "/stocks/{q}/filings/1/extract", "/stocks/{q}/calls/latest")


def simulate(args) -> dict:
    try:
        return _simulate(args)
    finally:
        COVERAGE["mode"] = "dalalos"


def _simulate(args) -> dict:
    rules = Rules(price_history_ranged=args.price_history_ranged, screen_pages_paid=args.screen_pages_paid)
    COVERAGE["mode"] = args.coverage
    universe, quality = make_universe(args.universe)
    fake = FakeDalalos(rules, universe)
    settings = Settings(monthly_budget=10 ** 9, rate_per_min=10 ** 7, concurrency=1,
                        history_years=args.years, daily_snapshot_reserve=0)
    conn = db.connect(":memory:")
    client = DalalosClient(conn, settings=settings, transport=httpx.MockTransport(fake), api_key="sim",
                           sleep=lambda s: None)
    wl = Watchlist(quality, args.enter, args.exit, args.list_size, args.noise, seed=5)
    rng = random.Random(3)
    start = date(args.year, 1, 1)
    end = min(date(args.year, 12, 31), start + timedelta(days=args.days - 1))
    history_done: set[str] = set()
    list_sizes, entries = [], []
    members: set[str] = set()

    def set_list(d: date, syms: set[str]) -> None:
        conn.execute("DELETE FROM bracket_daily")
        db.upsert(conn, "bracket_daily", [{"trade_date": d, "symbol": s, "in_target_bracket": True}
                                          for s in sorted(syms)])
        enqueue_bracket(conn, d)

    def qual(route: str, sym: str, params: dict | None = None) -> None:
        client.get(route, path_params={"q": sym}, params=params or {}, job="qual", symbol=sym, today=fake.today)

    d = start
    while d <= end:
        fake.today = d
        # Each listed company files its results once in each season.
        for a, _b in SEASONS:
            if d == date(d.year, *a):
                fake.filed = {s: d + timedelta(days=rng.randint(0, 44)) for s in universe_syms(universe)}
        if d == start or (d.month, d.day) in EVAL_DATES:
            new_members, entered, _left = (wl.members, set(wl.members), set()) if d == start else wl.evaluate()
            members = set(new_members)
            set_list(d, members)
            list_sizes.append(len(members))
            entries.append(len(entered))
            # Document and concall history exists only on metered routes, whatever --qual-source says.
            fy_to = fiscal_year(d)
            for s in sorted(entered - history_done):
                history_done.add(s)
                for route, kind in QUAL_BACKFILL:
                    p = {"from": f"{fy_to - args.years}-04-01", "to": d.isoformat()} if kind == "range" else {}
                    qual(route, s, p)
        weekday = d.weekday()
        snap_today = weekday < 5 if args.snapshot == "daily" else weekday == 4
        if snap_today:
            run_snapshot(conn, client, today=d, now_hour_ist=23)
        elif args.snapshot == "weekly" and is_trading(d) and members:
            # Daily prices for the list only: /quotes takes 20 symbols per call (bulk-priced, min 2).
            syms = sorted(members)
            for i in range(0, len(syms), 20):
                client.get("/quotes", params={"symbols": ",".join(syms[i:i + 20])}, job="quotes", today=d)
        if members:
            run_backfill(conn, client, today=d)
        if weekday == 6 and members:
            run_refresh(conn, client, today=d)
            # Weekly deep read of the LLM's ~50 candidates.
            if args.qual_source == "credits":
                for s in sorted(members)[:50]:
                    qual("/stocks/{q}/disclosure-search", s, {"search_text": "guidance"})
                    qual("/stocks/{q}/filings/1/context", s)
                    qual("/stocks/{q}/filings/2/context", s)
        # Qualitative pulls on each listed company's results filing day.
        if args.qual_source == "credits":
            for s in members:
                if fake.filed.get(s) == d:
                    for route in QUAL_ON_RESULTS:
                        qual(route, s)
        d += timedelta(days=1)

    months = sorted(fake.credits)
    table = [{"month": m, "quant": fake.credits[m]["quant"], "qual": fake.credits[m]["qual"],
              "total": fake.credits[m]["quant"] + fake.credits[m]["qual"],
              "calls": fake.calls[m]["quant"] + fake.calls[m]["qual"]} for m in months]
    totals = [r["total"] for r in table]
    steady = table[1:]  # month 1 carries the initial backfill
    refresh_months = {f"{m:02d}" for m, _ in EVAL_DATES}  # the list is re-evaluated (new entrants backfilled)
    usual = [r["total"] for r in steady if r["month"][-2:] not in refresh_months]
    refresh = [r["total"] for r in steady if r["month"][-2:] in refresh_months]
    return {
        "settings": {"coverage": args.coverage, "list_size_target": args.list_size, "enter_after": args.enter, "exit_after": args.exit,
                     "history_years": args.years, "snapshot": args.snapshot, "qual_source": args.qual_source,
                     "price_history_ranged": args.price_history_ranged,
                     "screen_pages_paid": args.screen_pages_paid},
        "list_sizes_by_quarter": list_sizes, "entries_by_quarter": entries,
        "months": table, "year_total": sum(totals), "month_1": totals[0],
        "usual_month_avg": round(sum(usual) / len(usual)) if usual else None,
        "refresh_month_avg": round(sum(refresh) / len(refresh)) if refresh else None,
        "snapshots": conn.execute("SELECT count(*) FROM job_runs WHERE job = 'snapshot' AND status IN"
                                  " ('ok', 'partial')").fetchone()[0],
        "peak_month": max(steady, key=lambda r: r["total"]) if steady else None,
        "top_routes": sorted(fake.by_route.items(), key=lambda kv: -kv[1])[:12],
    }


def universe_syms(universe: list[dict]) -> list[str]:
    return [r["symbol"] for r in universe]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rag simulate", description=__doc__.split("\n\n")[0])
    p.add_argument("--list-size", type=int, default=300)
    p.add_argument("--enter", type=int, default=2, help="consecutive passing quarters to enter the list")
    p.add_argument("--exit", type=int, default=2, help="consecutive failing quarters to leave the list")
    p.add_argument("--noise", type=float, default=0.6, help="quarter-to-quarter noise in the metric")
    p.add_argument("--years", type=int, default=10, help="history depth for listed companies")
    p.add_argument("--year", type=int, default=2027)
    p.add_argument("--days", type=int, default=365, help="simulate only the first N days (tests)")
    p.add_argument("--universe", type=int, default=UNIVERSE, help="companies in the market (tests use fewer)")
    p.add_argument("--coverage", choices=["dalalos", "full"], default="dalalos",
                   help="history DalalOS holds: its published coverage, or 10 years for everyone (upper bound)")
    p.add_argument("--snapshot", choices=["daily", "weekly"], default="daily")
    p.add_argument("--qual-source", choices=["credits", "free-reports"], default="credits")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--price-history-ranged", dest="price_history_ranged", action="store_true", default=True)
    g.add_argument("--price-history-flat", dest="price_history_ranged", action="store_false")
    g2 = p.add_mutually_exclusive_group()
    g2.add_argument("--screen-pages-paid", dest="screen_pages_paid", action="store_true", default=True)
    g2.add_argument("--screen-pages-free", dest="screen_pages_paid", action="store_false")
    p.add_argument("--json", action="store_true", help="print the full result as JSON")
    a = p.parse_args(argv)
    res = simulate(a)
    if a.json:
        print(json.dumps(res, indent=2, default=str))
        return 0
    print(json.dumps(res["settings"]))
    print(f"list size by quarter: {res['list_sizes_by_quarter']}  entries: {res['entries_by_quarter']}")
    print(f"{'month':8} {'quant':>8} {'qual':>8} {'total':>8} {'calls':>8}")
    for r in res["months"]:
        print(f"{r['month']:8} {r['quant']:8,} {r['qual']:8,} {r['total']:8,} {r['calls']:8,}")
    print(f"month 1: {res['month_1']:,} | usual month avg: {res['usual_month_avg']:,} | "
          f"refresh month avg: {res['refresh_month_avg']} | year: {res['year_total']:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
