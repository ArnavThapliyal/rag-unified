import random
from datetime import date

import httpx

from stockpipe.simulate import FakeDalalos, Rules, Watchlist, data_years, make_universe


def _get(fake, path, **params):
    client = httpx.Client(transport=httpx.MockTransport(fake), base_url="https://x/v1")
    r = client.get(path, params=params)
    return int(r.headers["X-DalalOS-Credits-Charged"]), r.json()


def _sym_with_years(n):
    return next(f"S{i:04d}" for i in range(5000) if data_years(f"S{i:04d}") == n)


def test_ranged_cost_counts_only_years_with_data():
    fake = FakeDalalos(Rules(), make_universe()[0])
    fake.today = date(2027, 1, 4)
    full, short = _sym_with_years(9), _sym_with_years(3)
    assert _get(fake, f"/stocks/{full}/financials", from_fy=2018, to_fy=2027)[0] == 8   # 9 FYs held -> 8
    assert _get(fake, f"/stocks/{short}/financials", from_fy=2018, to_fy=2027)[0] == 2  # 3 FYs held -> 2
    assert _get(fake, f"/stocks/{full}/financials", limit=8)[0] == 1                    # unranged
    assert _get(fake, f"/stocks/{full}/financial-trends")[0] == 4


def test_price_history_rule_switch_and_free_pages():
    ranged = FakeDalalos(Rules(price_history_ranged=True), [])
    flat = FakeDalalos(Rules(price_history_ranged=False), [])
    sym = _sym_with_years(9)
    assert _get(ranged, f"/stocks/{sym}/price-history", days=3653)[0] == 8  # 9 FYs held -> 8
    assert _get(flat, f"/stocks/{sym}/price-history", days=3653)[0] == 1
    assert _get(ranged, f"/stocks/{sym}/price-history", days=3653, cursor="1000")[0] == 0


def test_screen_pages_paid_or_free():
    uni = make_universe()[0]
    paid, free = FakeDalalos(Rules(screen_pages_paid=True), uni), FakeDalalos(Rules(screen_pages_paid=False), uni)
    assert _get(paid, "/screen", limit=100)[0] == 4
    assert _get(paid, "/screen", limit=100, cursor="100")[0] == 4
    assert _get(free, "/screen", limit=100, cursor="100")[0] == 0


def test_watchlist_enters_after_two_passes_and_leaves_after_two_fails():
    wl = Watchlist.__new__(Watchlist)
    wl.q, wl.enter, wl.exit, wl.noise, wl.threshold = {"A": 0.0}, 2, 2, 0.0, 0.0
    wl.rng = random.Random(0)
    from collections import defaultdict
    wl.passes, wl.fails, wl.members = defaultdict(int), defaultdict(int), set()
    wl.q["A"] = 1.0
    assert wl.evaluate()[0] == set()          # 1 pass: not yet
    assert wl.evaluate()[0] == {"A"}          # 2 passes: in
    wl.q["A"] = -1.0
    assert wl.evaluate()[0] == {"A"}          # 1 fail: stays
    assert wl.evaluate()[0] == set()          # 2 fails: out


def test_calibrated_list_is_near_target():
    _, quality = make_universe()
    wl = Watchlist(quality, 2, 2, 300, 0.6, seed=5)
    assert 240 <= len(wl.members) <= 380


def test_short_simulation_end_to_end():
    from types import SimpleNamespace

    from stockpipe.simulate import simulate

    args = SimpleNamespace(list_size=20, enter=2, exit=2, noise=0.6, years=10, year=2027, days=95, universe=400,
                           coverage="dalalos", snapshot="daily", qual_source="credits", price_history_ranged=True,
                           screen_pages_paid=True)
    res = simulate(args)
    months = [m["month"] for m in res["months"]]
    assert months == ["2027-01", "2027-02", "2027-03", "2027-04"]
    # Jan 1 - Apr 5 2027 has 67 weekdays, 3 of them (Jan 26, Mar 9, Mar 26) approximate NSE holidays.
    assert res["snapshots"] == 64
    assert res["refresh_month_avg"] == res["months"][2]["total"]           # March: list refresh
    assert res["usual_month_avg"] == round((res["months"][1]["total"] + res["months"][3]["total"]) / 2)


def test_quotes_and_calendar_are_bulk_priced():
    fake = FakeDalalos(Rules(), [])
    fake.today = date(2027, 2, 1)  # results season
    syms = ",".join(f"S{i:04d}" for i in range(20))
    assert _get(fake, "/quotes", symbols=syms)[0] == 2
    season = _get(fake, "/calendar", **{"from": "2027-02-01", "to": "2027-03-02", "limit": 2000})[0]
    fake.today = date(2027, 6, 20)
    quiet = _get(fake, "/calendar", **{"from": "2027-06-20", "to": "2027-07-10", "limit": 2000})[0]
    assert season > 50 and quiet < season
